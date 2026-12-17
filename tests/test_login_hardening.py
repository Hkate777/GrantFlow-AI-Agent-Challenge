"""登入加固本輪（P2/P3）的單元測試：挑戰上限、風險摘要入庫、時區判定。

涵蓋：
- 每賬號活躍挑戰數上限（``MAX_ACTIVE_PER_ACCOUNT``）：超限拋
  ``ChallengeError("limit")``、消費／過期後釋放名額；
- ``risk_note`` 欄位：隨挑戰入庫、verify 成功後原樣回傳；舊庫（無此列）
  冪等升級；
- ``decide`` 的 ``tz`` 參數：非工作時段按指定 IANA 時區判定，無效時降級
  伺服器本地時間。

端點層行為（401 統一語義、challenge_limit_hit 審計、OIDC fragment）由
``test_enterprise_api.py`` 與 ``test_login_challenge.py`` 覆蓋。
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from kkg.login_guard import (ChallengeError, LoginChallengeStore,
                             MAX_ACTIVE_PER_ACCOUNT, _local_hour, decide)


def _store(tmp_path):
    return LoginChallengeStore(tmp_path / "auth.sqlite3")


def test_per_account_challenge_limit_blocks_fourth(tmp_path):
    store = _store(tmp_path)
    tokens = [store.create("acct-1", ip_hash=f"h{i}", region="8.8.8.0/24",
                           now=1000.0, risk_note=f"risk=40 reasons=remote n={i}")
              for i in range(MAX_ACTIVE_PER_ACCOUNT)]
    assert len(tokens) == MAX_ACTIVE_PER_ACCOUNT
    # 第 4 次觸發：達上限，拒絕（端點層會轉為統一 401）。
    with pytest.raises(ChallengeError) as caught:
        store.create("acct-1", now=1001.0)
    assert str(caught.value) == "limit"
    # 其他賬號不受影響（上限按賬號計，不按 IP／全域）。
    store.create("acct-2", now=1001.0)


def test_limit_poc_five_consecutive_keeps_active_below_cap(tmp_path):
    """PoC：連續 5 次異地登入觸發，活躍挑戰數始終 ≤ 上限。"""
    store = _store(tmp_path)
    now = 1000.0
    for _ in range(5):
        try:
            store.create("acct-1", now=now)
        except ChallengeError as exc:
            assert str(exc) == "limit"
        now += 1
        active = store._connect()  # 診斷計數僅用於斷言，隨即關閉
        try:
            count = active.execute(
                "SELECT COUNT(*) FROM login_challenges"
                " WHERE account_id='acct-1' AND consumed=0 AND expires_at>?",
                (now,)).fetchone()[0]
        finally:
            active.close()
        assert count <= MAX_ACTIVE_PER_ACCOUNT


def test_limit_released_after_verify_consumes_challenge(tmp_path):
    store = _store(tmp_path)
    first = store.create("acct-1", now=1000.0, risk_note="risk=40 reasons=remote")
    store.create("acct-1", now=1000.0)
    store.create("acct-1", now=1000.0)
    with pytest.raises(ChallengeError):
        store.create("acct-1", now=1001.0)
    # 正確 OTP 消費一個挑戰 → 名額釋放，可再建立。
    token, otp = first
    result = store.verify(token, otp, now=1005.0)
    assert result["risk_note"] == "risk=40 reasons=remote"
    store.create("acct-1", now=1006.0)  # 不再拋 limit


def test_limit_released_after_expiry(tmp_path):
    store = _store(tmp_path)
    for _ in range(MAX_ACTIVE_PER_ACCOUNT):
        store.create("acct-1", now=1000.0, ttl=600)
    with pytest.raises(ChallengeError):
        store.create("acct-1", now=1500.0)  # 仍在有效期內
    store.create("acct-1", now=1700.0)  # 全部過期後名額釋放


def test_risk_note_missing_in_old_database_is_upgraded(tmp_path):
    """舊庫（無 risk_note 列）開啟 store 後冪等補列，既有挑戰不丟失。"""
    import sqlite3
    path = tmp_path / "auth.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE login_challenges ("
        " token_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL,"
        " ip_hash TEXT NOT NULL, region TEXT NOT NULL, otp_hash TEXT NOT NULL,"
        " created_at TEXT NOT NULL, expires_at TEXT NOT NULL,"
        " attempts INTEGER NOT NULL DEFAULT 0, consumed INTEGER NOT NULL DEFAULT 0)")
    connection.commit()
    connection.close()
    store = LoginChallengeStore(path)
    token, otp = store.create("acct-1", now=1000.0, risk_note="risk=50 reasons=blacklist")
    result = store.verify(token, otp, now=1005.0)
    assert result["risk_note"] == "risk=50 reasons=blacklist"


def test_decide_uses_account_timezone_for_offhours():
    """非工作時段按賬號時區判定：同一瞬間，香港深夜加分、紐約白天不加分。"""
    night_utc = datetime(2026, 12, 17, 17, 30, tzinfo=timezone.utc)  # 香港 01:30
    night_now = lambda tzinfo=None: (
        night_utc.astimezone(tzinfo) if tzinfo else night_utc.replace(tzinfo=None))
    # 香港（UTC+8）01:30：深夜，offhours 加分。
    assert _local_hour(night_now, "Asia/Hong_Kong") == 1
    late = decide("8.8.8.0/24", "9.9.9.0/24", "always", ip="8.8.8.8",
                  hour=_local_hour(night_now, "Asia/Hong_Kong"))
    assert "offhours" in late["reasons"]
    # 同一 UTC 時刻紐約（UTC-5）是白天 12:30 → 不加分。
    day = decide("8.8.8.0/24", "9.9.9.0/24", "always", ip="8.8.8.8",
                 hour=_local_hour(night_now, "America/New_York"))
    assert "offhours" not in day["reasons"]
    # 反向例子：UTC 23:30 時香港已是次日 07:30（辦公時段）→ 不加分。
    morning_utc = datetime(2026, 12, 17, 23, 30, tzinfo=timezone.utc)
    morning_now = lambda tzinfo=None: (
        morning_utc.astimezone(tzinfo) if tzinfo else morning_utc.replace(tzinfo=None))
    assert _local_hour(morning_now, "Asia/Hong_Kong") == 7
    fine = decide("8.8.8.0/24", "9.9.9.0/24", "always", ip="8.8.8.8",
                  hour=_local_hour(morning_now, "Asia/Hong_Kong"))
    assert "offhours" not in fine["reasons"]


def test_decide_invalid_timezone_falls_back_to_server_local():
    """無效時區名／缺 tzdata：降級伺服器本地時間，登入流程不受影響。"""
    result = decide("8.8.8.0/24", "9.9.9.0/24", "always", ip="8.8.8.8",
                    tz="Not/A_Zone")
    assert result["need_challenge"] is True  # mode=always 仍照常挑戰
    assert _local_hour(lambda tzinfo=None: datetime(2026, 1, 1, 3),
                       "Not/A_Zone") == 3
    assert _local_hour(lambda tzinfo=None: datetime(2026, 1, 1, 3), None) == 3


# ---------------------------------------------------------------------------
# P3 併發加固：create() 的 COUNT＋INSERT 必須在同一寫交易內
# ---------------------------------------------------------------------------

def test_concurrent_create_respects_active_limit(tmp_path):
    """PoC 回歸：8 執行緒 Barrier 同時 create 同一賬號，成功數恰為上限 3。

    修復前 COUNT 與 INSERT 分屬兩條 autocommit 語句，寫鎖未握住，8 個請求
    全部成功；修復後 BEGIN IMMEDIATE 串行化，剩餘 5 個統一回 limit。
    """
    from concurrent.futures import ThreadPoolExecutor
    import threading

    store = _store(tmp_path)
    threads = 8
    barrier = threading.Barrier(threads)

    def worker(index):
        barrier.wait(timeout=10)  # 所有執行緒同時衝擊
        try:
            store.create("acct-concurrent", ip_hash=f"hash-{index}",
                         region="8.8.8.0/24", now=1000.0,
                         risk_note=f"risk=40 n={index}")
            return "ok"
        except ChallengeError as exc:
            assert str(exc) == "limit"
            return "limit"

    with ThreadPoolExecutor(max_workers=threads) as pool:
        results = list(pool.map(worker, range(threads)))

    assert results.count("ok") == MAX_ACTIVE_PER_ACCOUNT
    assert results.count("limit") == threads - MAX_ACTIVE_PER_ACCOUNT
    connection = store._connect()
    try:
        active = connection.execute(
            "SELECT COUNT(*) FROM login_challenges"
            " WHERE account_id='acct-concurrent' AND consumed=0 AND expires_at>1000.0"
        ).fetchone()[0]
        total = connection.execute("SELECT COUNT(*) FROM login_challenges").fetchone()[0]
    finally:
        connection.close()
    assert active == MAX_ACTIVE_PER_ACCOUNT
    assert total == MAX_ACTIVE_PER_ACCOUNT  # 沒有多余行被插入
    # 併發後 store 仍可用，且沒有懸掛交易：過期後可再建立。
    store.create("acct-concurrent", now=2000.0)  # 舊挑戰已過期，名額釋放


def test_create_failure_leaves_no_open_transaction(tmp_path):
    """例外路徑（含 unique 衝突）回滾後連線可立即重用，不留懸掛交易。"""
    import hashlib
    store = _store(tmp_path)
    token, _ = store.create("acct-1", now=1000.0)
    connection = store._connect()
    try:
        # 手動插入與即將建立挑戰相同的 token_hash，製造 INSERT 衝突。
        connection.execute(
            "INSERT INTO login_challenges"
            " (token_hash, account_id, ip_hash, region, otp_hash, created_at, expires_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (hashlib.sha256(b"collision-token").hexdigest(), "x", "", "", "", 1.0, 2.0))
        connection.commit()
    finally:
        connection.close()
    # 用 monkeypatch 令 secrets.token_urlsafe 回傳固定值，觸發 UNIQUE 約束。
    import kkg.login_guard as guard
    original = guard.secrets.token_urlsafe

    def fake_token(_):
        return "collision-token"

    guard.secrets.token_urlsafe = fake_token
    try:
        with pytest.raises(Exception):
            store.create("acct-2", now=1000.0)
    finally:
        guard.secrets.token_urlsafe = original
    # 同一 store 後續操作仍正常（無懸掛交易／鎖）。
    assert store.fail_count(token) == 0
    store.create("acct-2", now=1000.0)
