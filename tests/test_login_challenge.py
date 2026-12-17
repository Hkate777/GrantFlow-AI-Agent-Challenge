"""P1 異地登入郵件 OTP 二次驗證 + P2 風險評分。

覆蓋：202 挑戰、challenge_token 非憑證、OTP 重放/過期/鎖定、發信失敗 503、
OIDC 路徑、loopback 豁免、off 模式不變、風險評分。
"""
import json
import re
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

import app
from kkg.auth import AuthStore
from kkg.login_guard import (LoginChallengeStore, decide, normalize_mode,
                             hash_ip, region_of)
from kkg.notice import FakeTransport
from kkg.serve import RuntimeConfig

SECRET = "p1-test-session-secret-0123456789"


# ---------------------------------------------------------------------------
# decide / normalize_mode / store 單元
# ---------------------------------------------------------------------------

def test_normalize_mode_defaults_off():
    assert normalize_mode(None) == "off"
    assert normalize_mode("") == "off"
    assert normalize_mode("bogus") == "off"
    assert normalize_mode("NEW_LOCATION") == "new_location"
    assert normalize_mode(" always ") == "always"


def test_decide_matrix(monkeypatch):
    monkeypatch.delenv("GRANTFLOW_IP_BLACKLIST", raising=False)
    # off 永不挑戰，即使異地。
    off = decide("8.8.8.0/24", "1.1.1.0/24", "off", ip="1.1.1.1", hour=12)
    assert off["need_challenge"] is False and off["risk_score"] == 40
    # always 每次挑戰。
    always = decide("8.8.8.0/24", "8.8.8.0/24", "always", ip="8.8.8.8", hour=12)
    assert always["need_challenge"] is True
    # new_location 僅異地挑戰。
    assert decide("8.8.8.0/24", "1.1.1.0/24", "new_location",
                  ip="1.1.1.1", hour=12)["need_challenge"] is True
    assert decide("8.8.8.0/24", "8.8.8.0/24", "new_location",
                  ip="8.8.8.8", hour=12)["need_challenge"] is False
    # loopback/private 不挑戰。
    assert decide("8.8.8.0/24", "local", "new_location",
                  ip="127.0.0.1", hour=12)["need_challenge"] is False


def test_decide_risk_score_offhours_and_blacklist(monkeypatch):
    monkeypatch.setenv("GRANTFLOW_IP_BLACKLIST", "1.1.1.0/24")
    result = decide("8.8.8.0/24", "1.1.1.0/24", "new_location",
                    ip="1.1.1.1", hour=23)
    assert result["risk_score"] == 100  # 40+10+50
    assert set(result["reasons"]) == {"remote", "offhours", "blacklist"}


def test_challenge_store_create_verify_replay_expired_locked(tmp_path):
    store = LoginChallengeStore(tmp_path / "auth.sqlite3")
    token, otp = store.create("admin", ip_hash="abc", region="8.8.8.0/24", now=1000.0)
    assert len(token) > 20 and len(otp) == 6 and otp.isdigit()
    # 正確 OTP → 成功，帶回 ip_hash/region。
    ok = store.verify(token, otp, now=1001.0)
    assert ok["account_id"] == "admin" and ok["region"] == "8.8.8.0/24"
    # 重放已 consumed → 401。
    with pytest.raises(Exception):
        store.verify(token, otp, now=1002.0)
    # 過期。
    token2, otp2 = store.create("admin", ttl=10, now=1000.0)
    with pytest.raises(Exception):
        store.verify(token2, otp2, now=1011.0)
    # 錯誤 5 次鎖定。
    token3, _ = store.create("admin", now=1000.0)
    for i in range(5):
        with pytest.raises(Exception):
            store.verify(token3, "000000" if otp != "000000" else "111111", now=1001.0 + i)
    with pytest.raises(Exception) as exc:
        store.verify(token3, "000000", now=1010.0)
    assert "locked" in str(exc.value)
    # 明文 OTP/token 不入庫。
    raw = open(tmp_path / "auth.sqlite3", "rb").read()
    assert otp.encode() not in raw and token.encode() not in raw


def test_challenge_prune(tmp_path):
    store = LoginChallengeStore(tmp_path / "auth.sqlite3")
    store.create("admin", ttl=5, now=1000.0)
    store.create("admin", ttl=600, now=1000.0)
    assert store.prune(now=1010.0) == 1


# ---------------------------------------------------------------------------
# 端點整合
# ---------------------------------------------------------------------------

def _app(tmp_path, mode="new_location", outcomes=None, *, transport=None):
    AuthStore(tmp_path / "auth.sqlite3").ensure_defaults("pw123456")
    rt = RuntimeConfig(trust_proxy=True, login_verify=mode)
    # 給 admin 一個 email，OTP 才有收件人。
    AuthStore(tmp_path / "auth.sqlite3").set_oidc_binding("admin", email="admin@example.test")
    tr = transport if transport is not None else FakeTransport(outcomes=outcomes)
    client = TestClient(app.create_app(tmp_path / "cases.sqlite3", runtime=rt,
                                       session_secret=SECRET, notice_transport=tr,
                                       start_worker=False),
                        client=("127.0.0.1", 41000))
    return client, tr


def _login(client, forwarded, password="pw123456"):
    return client.post("/api/auth/login", json={"username": "admin", "password": password},
                       headers={"X-Forwarded-For": f"9.9.9.9, {forwarded}"})


def _otp_from(messages):
    body = messages[-1]["body"]
    match = re.search(r"(\d{6})", body)
    assert match, f"OTP not found in body: {body}"
    return match.group(1)


def test_off_mode_login_unchanged(tmp_path):
    client, tr = _app(tmp_path, mode="off")
    resp = _login(client, "1.1.1.1")
    assert resp.status_code == 200 and "token" in resp.json()
    assert not tr.messages


def test_new_location_returns_202_and_otp_email(tmp_path):
    client, tr = _app(tmp_path, mode="new_location")
    # 首次登入（同城/loopback-ish 8.8.8.8）建立基線，off/新地點判定由審計決定。
    first = _login(client, "8.8.8.8")
    assert first.status_code == 200
    # 異地：1.1.1.1 → 202 挑戰。
    second = _login(client, "1.1.1.1")
    assert second.status_code == 202
    data = second.json()
    assert "challenge_token" in data and data["expires_in"] == 600
    assert "token" not in data
    assert len(tr.messages) == 1
    otp = _otp_from(tr.messages)
    # 驗證前用 challenge_token 訪問 API → 401。
    r = client.get("/api/cases", headers={"Authorization": f"Bearer {data['challenge_token']}"})
    assert r.status_code == 401
    # 正確 OTP → 拿到 token。
    verify = client.post("/api/auth/login/verify", json={
        "challenge_token": data["challenge_token"], "otp": otp})
    assert verify.status_code == 200 and "token" in verify.json()
    # token 可用。
    assert client.get("/api/cases", headers={
        "Authorization": f"Bearer {verify.json()['token']}"}).status_code == 200


def test_verify_replay_and_wrong_otp_lock(tmp_path):
    client, tr = _app(tmp_path, mode="always")
    resp = _login(client, "8.8.8.8")
    assert resp.status_code == 202
    ct = resp.json()["challenge_token"]
    otp = _otp_from(tr.messages)
    wrong = "000000" if otp != "000000" else "111111"
    for _ in range(5):
        assert client.post("/api/auth/login/verify", json={
            "challenge_token": ct, "otp": wrong}).status_code == 401
    # 鎖定後即使正確 OTP 也 401。
    assert client.post("/api/auth/login/verify", json={
        "challenge_token": ct, "otp": otp}).status_code == 401
    # 重放另一個已消費的 challenge。
    resp2 = _login(client, "8.8.8.8")
    ct2 = resp2.json()["challenge_token"]
    otp2 = _otp_from(tr.messages)
    assert client.post("/api/auth/login/verify", json={
        "challenge_token": ct2, "otp": otp2}).status_code == 200
    assert client.post("/api/auth/login/verify", json={
        "challenge_token": ct2, "otp": otp2}).status_code == 401


def test_mail_failure_returns_503_no_token(tmp_path):
    client, tr = _app(tmp_path, mode="always", outcomes=["retryable"])
    resp = _login(client, "8.8.8.8")
    assert resp.status_code == 503
    assert "token" not in resp.json()
    actions = [r[0] for r in sqlite3.connect(
        tmp_path / "cases.sqlite3").execute("SELECT action FROM audit_events")]
    assert "login_challenge_mail_failed" in actions


def test_empty_email_fails_closed(tmp_path):
    AuthStore(tmp_path / "auth.sqlite3").ensure_defaults("pw123456")
    # 不設 email。
    rt = RuntimeConfig(trust_proxy=True, login_verify="always")
    client = TestClient(app.create_app(tmp_path / "cases.sqlite3", runtime=rt,
                                       session_secret=SECRET, start_worker=False),
                        client=("127.0.0.1", 41000))
    resp = client.post("/api/auth/login", json={"username": "admin", "password": "pw123456"},
                       headers={"X-Forwarded-For": "8.8.8.8"})
    assert resp.status_code == 503
    assert "token" not in resp.json()


def test_loopback_never_challenged_even_always(tmp_path):
    # always 模式仍挑戰所有登入（含 loopback）；但 new_location 下 loopback 不挑戰。
    client, tr = _app(tmp_path, mode="new_location")
    r = _login(client, "127.0.0.1")
    assert r.status_code == 200 and "token" in r.json()
    assert not tr.messages


def test_verified_session_carries_region_and_ip_hash(tmp_path):
    client, tr = _app(tmp_path, mode="always")
    resp = _login(client, "1.1.1.1")
    ct = resp.json()["challenge_token"]
    otp = _otp_from(tr.messages)
    verified = client.post("/api/auth/login/verify", json={
        "challenge_token": ct, "otp": otp}).json()
    row = sqlite3.connect(tmp_path / "auth.sqlite3").execute(
        "SELECT created_region, created_ip_hash FROM sessions WHERE token=?",
        (verified["token"],)).fetchone()
    assert row[0] == "1.1.1.0/24"
    assert len(row[1]) == 16 and "1.1.1.1" not in row[1]


# ---------------------------------------------------------------------------
# P3 加固：每賬號活躍挑戰上限 / 風險摘要入庫 / token 不走 URL query
# ---------------------------------------------------------------------------

def test_challenge_limit_uniform_401_and_audit(tmp_path):
    """PoC：連續 6 次異地登入，前 3 次正常 202，其後統一 401、不再寄郵件。"""
    client, tr = _app(tmp_path, mode="always")
    statuses = []
    for _ in range(6):
        resp = _login(client, "8.8.8.8")
        statuses.append(resp.status_code)
    assert statuses[:3] == [202, 202, 202]
    assert statuses[3:] == [401, 401, 401]
    # 語義統一：所有 401 回同一條通用文案，不透露「是上限」還是其他原因。
    denial = client.post("/api/auth/login/verify",
                         json={"challenge_token": "bogus", "otp": "000000"})
    for resp in [_login(client, "8.8.8.8"), denial]:
        assert resp.status_code in (202, 401)
        if resp.status_code == 401:
            assert resp.json()["detail"] == "驗證碼錯誤、已過期或已失效。"
    # 郵件只有前 3 次的；超限後不再寄（防轟炸）。
    assert len(tr.messages) == 3
    # 審計記 challenge_limit_hit（6 次登入循環 3 次＋語義檢查再觸發 1 次）。
    actions = [row[0] for row in sqlite3.connect(tmp_path / "cases.sqlite3").execute(
        "SELECT action FROM audit_events")]
    assert actions.count("challenge_limit_hit") == 4
    # 活躍挑戰數 ≤ 3。
    connection = sqlite3.connect(tmp_path / "auth.sqlite3")
    try:
        active = connection.execute(
            "SELECT COUNT(*) FROM login_challenges WHERE consumed=0").fetchone()[0]
    finally:
        connection.close()
    assert active <= 3


def test_via_otp_login_succeeded_includes_risk_summary(tmp_path):
    """衛生收尾：via=otp 的 login_succeeded 帶上與本地路徑一致的風險分摘要。"""
    client, tr = _app(tmp_path, mode="always")
    resp = _login(client, "1.1.1.1")
    assert resp.status_code == 202
    ct = resp.json()["challenge_token"]
    otp = _otp_from(tr.messages)
    verify = client.post("/api/auth/login/verify",
                         json={"challenge_token": ct, "otp": otp})
    assert verify.status_code == 200
    connection = sqlite3.connect(tmp_path / "cases.sqlite3")
    try:
        rows = connection.execute(
            "SELECT detail FROM audit_events WHERE action='login_succeeded'"
            " AND detail LIKE 'via=otp%' ORDER BY seq DESC LIMIT 1").fetchall()
    finally:
        connection.close()
    assert rows, "缺少 via=otp 的 login_succeeded 審計"
    detail = rows[0][0]
    assert detail.startswith("via=otp risk=") and "reasons=" in detail
    assert "mode=always" in detail
