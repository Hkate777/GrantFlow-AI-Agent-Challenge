"""登入路徑熱查詢的索引驗證（P2 性能加固）。

用 ``EXPLAIN QUERY PLAN`` 直接證明兩件事：
- 審計庫上 ``_last_success_region`` 的 ``(action, subject)`` 查詢走
  ``idx_audit_action_subject``，審計條數上萬後登入不再全表掃描；
- ``login_challenges`` 的過期清理（``prune``）走 ``login_challenges_expires``。

同時驗證索引建立是冪等的：老庫（已有資料的表）重複升級不報錯、不重建。
"""
from __future__ import annotations

import sqlite3

import pytest

from kkg.audit import append, ensure_schema as ensure_audit_schema
from kkg.login_guard import LoginChallengeStore


def _plan(connection: sqlite3.Connection, sql: str, params: tuple = ()) -> str:
    """回傳 EXPLAIN QUERY PLAN 的完整文字（多行拼為一行便於斷言）。"""
    rows = connection.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    return " ".join(str(row[-1]) for row in rows)


def test_login_path_audit_query_uses_action_subject_index(tmp_path):
    connection = sqlite3.connect(tmp_path / "audit.sqlite3")
    ensure_audit_schema(connection)
    # 鋪 5000 條無關事件 + 目標事件，證明索引真的被選中而非小表全掃。
    for index in range(5000):
        append(connection, actor_id="system", actor_name="系統",
               action="case_reviewed", subject=f"case-{index}", detail="noise")
    append(connection, actor_id="u", actor_name="用戶",
           action="login_succeeded", subject="acct-1",
           detail="via=local region=8.8.8.0/24")
    plan = _plan(connection,
                 "SELECT detail FROM audit_events WHERE action='login_succeeded'"
                 " AND subject=? ORDER BY seq DESC LIMIT 1", ("acct-1",))
    # 走複合索引而非全表掃描（SCAN audit_events）。
    assert "idx_audit_action_subject" in plan
    assert "SCAN audit_events" not in plan
    # 結果仍正確：取到最近一條目標事件。
    row = connection.execute(
        "SELECT detail FROM audit_events WHERE action='login_succeeded'"
        " AND subject=? ORDER BY seq DESC LIMIT 1", ("acct-1",)).fetchone()
    assert row[0] == "via=local region=8.8.8.0/24"
    connection.close()


def test_audit_index_migration_is_idempotent(tmp_path):
    path = tmp_path / "audit.sqlite3"
    connection = sqlite3.connect(path)
    ensure_audit_schema(connection)
    append(connection, actor_id="a", actor_name="A", action="login_succeeded",
           subject="acct-1", detail="region=1.1.1.0/24")
    # 老庫重複升級：不報錯、索引不重建（IF NOT EXISTS）。
    ensure_audit_schema(connection)
    ensure_audit_schema(connection)
    indexes = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='audit_events'")}
    assert "idx_audit_action_subject" in indexes
    connection.close()


def test_challenge_expiry_prune_uses_expires_index(tmp_path):
    store = LoginChallengeStore(tmp_path / "auth.sqlite3")
    store.create("acct-1", now=1000.0, ttl=600)
    connection = store._connect()
    try:
        plan = _plan(connection,
                     "DELETE FROM login_challenges WHERE expires_at<=?", (2000.0,))
        assert "login_challenges_expires" in plan
    finally:
        connection.close()
    # 清理行為不變：到期挑戰被刪除。
    assert store.prune(now=2000.0) == 1
    assert store.prune(now=2000.0) == 0


def test_challenge_index_migration_is_idempotent(tmp_path):
    store = LoginChallengeStore(tmp_path / "auth.sqlite3")
    # 重建 store（同一檔案）：模擬舊庫重複啟動升級。
    LoginChallengeStore(tmp_path / "auth.sqlite3")
    connection = store._connect()
    try:
        indexes = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
            " AND tbl_name='login_challenges'")}
    finally:
        connection.close()
    assert {"login_challenges_account", "login_challenges_expires"} <= indexes
