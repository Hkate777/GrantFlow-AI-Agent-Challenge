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
