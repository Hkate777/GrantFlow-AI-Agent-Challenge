"""通知佇列：schema、冪等、CAS 領取與狀態轉移。"""
import json

import pytest

from kkg import delivery
from kkg.storage import CaseStore


def _store(tmp_path):
    return CaseStore(tmp_path / "cases.sqlite3")


def _insert(store, key="k1"):
    with store.transaction(write=True) as connection:
        delivery.ensure_schema(connection)
        row, created = delivery.insert_notification(
            connection, case_id="case-1", decision_at="2026-11-24T02:00:00+00:00",
            rule_version="abc", recipients=json.dumps([{"kind": "applicant",
            "address": "a@example.test", "source": "x"}]), subject="s", body="b",
            body_hash="h", idempotency_key=key)
    return row


def test_insert_is_idempotent_by_key(tmp_path):
    store = _store(tmp_path)
    first = _insert(store, "k1")
    with store.transaction(write=True) as connection:
        second, created = delivery.insert_notification(
            connection, case_id="case-1", decision_at="x", rule_version="abc",
            recipients="[]", subject="s2", body="b2", body_hash="h2", idempotency_key="k1")
    assert first["id"] == second["id"]
    assert created is False
    assert second["subject"] == "s" and second["body"] == "b"   # 既有列不被第二次插入覆寫


def test_due_and_claim_only_once(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction() as connection:
        due = delivery.due_notifications(connection, "2099-01-01T00:00:00+00:00")
        assert [item["id"] for item in due] == [row["id"]]
    with store.transaction(write=True) as connection:
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is True
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is False
        assert delivery.get_notification(connection, row["id"])["state"] == "sending"


def test_list_count_and_find_projection(tmp_path):
    store = _store(tmp_path)
    row = _insert(store, "k1")
    with store.transaction() as connection:
        assert delivery.find_notification(connection, "k1")["id"] == row["id"]
        assert delivery.find_notification(connection, "k2") is None
        assert delivery.get_notification(connection, "no-such-id") is None
        assert delivery.count_notifications(connection) == 1
        assert delivery.count_notifications(connection, states=["queued"]) == 1
        assert delivery.count_notifications(connection, case_id="case-1") == 1
        assert delivery.count_notifications(connection, case_id="case-2") == 0
        assert [item["id"] for item in delivery.list_notifications(connection, case_id="case-1")] == [row["id"]]
        assert delivery.list_notifications(connection, states=["sent"]) == []
        assert delivery.list_notifications(connection, limit=1, offset=1) == []
        assert delivery.count_notifications(connection, case_id="") == 0   # 空字串照常篩選
        assert delivery.list_notifications(connection, case_id="") == []


def test_mark_retry_then_sent_records_attempts(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction(write=True) as connection:
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is True
        assert delivery.record_attempt(connection, row["id"], attempt_no=1, transport="fake",
                                        started_at="t0", finished_at="t1",
                                        outcome="retryable", detail="x",
                                        remote_ref="mid-1") is None
        assert delivery.mark_retry(connection, row["id"], attempts=1,
                                   next_attempt_at="2099-01-01T00:01:00+00:00", error="x") is True
        assert delivery.get_notification(connection, row["id"])["state"] == "retry_wait"
    with store.transaction(write=True) as connection:
        remaining = delivery.due_notifications(connection, "2099-01-01T00:02:00+00:00")
        assert [item["id"] for item in remaining] == [row["id"]]
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:02:00+00:00") is True
        delivery.record_attempt(connection, row["id"], attempt_no=2, transport="fake",
                                started_at="t2", finished_at="t3", outcome="sent",
                                detail="", remote_ref="mid-2")
        assert delivery.mark_sent(connection, row["id"], sent_at="2099-01-01T00:02:05+00:00",
                                  attempts=2, remote_ref="mid-2") is True
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "sent" and saved["attempts"] == 2
        assert saved["sent_at"] == "2099-01-01T00:02:05+00:00" and saved["last_error"] is None
        attempts = connection.execute(
            "SELECT attempt_no, transport, outcome, remote_ref FROM notification_attempts "
            "WHERE notification_id=? ORDER BY attempt_no", (row["id"],)).fetchall()
        assert attempts == [(1, "fake", "retryable", "mid-1"), (2, "fake", "sent", "mid-2")]


def test_terminal_transitions_are_state_guarded(tmp_path):
    """狀態守衛：worker 遲到的結果不得覆寫操作員已作的決定。"""
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction(write=True) as connection:
        # 未領取（queued）：只有取消合法，寄出／重試／判死／退信都被拒
        assert delivery.mark_sent(connection, row["id"], sent_at="t", attempts=1) is False
        assert delivery.mark_retry(connection, row["id"], attempts=1,
                                   next_attempt_at="t", error="x") is False
        assert delivery.mark_dead(connection, row["id"], attempts=1, error="x") is False
        assert delivery.mark_bounced(connection, row["id"], note="退信") is False
        assert delivery.mark_cancelled(connection, row["id"], reason="操作員取消") is True
        # 已取消後，遲到的領取與寄出結果都不得覆寫狀態
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is False
        assert delivery.mark_sent(connection, row["id"], sent_at="t", attempts=1) is False
        assert delivery.get_notification(connection, row["id"])["state"] == "cancelled"
    sent = _insert(store, "k2")
    with store.transaction(write=True) as connection:
        # 已寄出：僅退信可轉；不得再取消或重試
        assert delivery.claim_notification(connection, sent["id"], "2099-01-01T00:00:00+00:00") is True
        assert delivery.mark_sent(connection, sent["id"], sent_at="t", attempts=1) is True
        assert delivery.mark_cancelled(connection, sent["id"], reason="x") is False
        assert delivery.mark_retry(connection, sent["id"], attempts=2,
                                   next_attempt_at="t", error="x") is False
        assert delivery.mark_bounced(connection, sent["id"], note="收件人不存在") is True
        assert delivery.get_notification(connection, sent["id"])["state"] == "bounced"


def test_requeue_resets_attempts_and_error(tmp_path):
    """人工重排：計數歸零、清除錯誤與下次時間；已寄出者不可重排。"""
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction(write=True) as connection:
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is True
        assert delivery.mark_dead(connection, row["id"], attempts=3, error="永久失敗") is True
        assert delivery.get_notification(connection, row["id"])["attempts"] == 3
        assert delivery.requeue_notification(connection, row["id"], "2099-01-02T00:00:00+00:00") is True
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "queued" and saved["attempts"] == 0
        assert saved["last_error"] is None
        assert saved["next_attempt_at"] == "2099-01-02T00:00:00+00:00"
        # 已寄出者不可重排
        assert delivery.claim_notification(connection, row["id"], "2099-01-02T00:00:00+00:00") is True
        assert delivery.mark_sent(connection, row["id"], sent_at="t", attempts=1) is True
        assert delivery.requeue_notification(connection, row["id"], "2099-01-03T00:00:00+00:00") is False


def test_schema_and_insert_roll_back_with_caller(tmp_path):
    """建表與寫入必須加入呼叫端的交易：區塊內失敗時不得留下任何通知。"""
    store = _store(tmp_path)
    with pytest.raises(RuntimeError):
        with store.transaction(write=True) as connection:
            delivery.ensure_schema(connection)
            delivery.insert_notification(
                connection, case_id="case-1", decision_at="d", rule_version="abc",
                recipients="[]", subject="s", body="b", body_hash="h",
                idempotency_key="rollback")
            raise RuntimeError("交易內失敗，驗證未提交")
    with store.transaction() as connection:
        assert delivery.count_notifications(connection) == 0


def test_stale_sending_is_reported(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction(write=True) as connection:
        delivery.claim_notification(connection, row["id"], "2000-01-01T00:00:00+00:00")
        stale = delivery.stale_sending(connection, "2000-01-01T00:01:00+00:00")
        assert [item["id"] for item in stale] == [row["id"]]
