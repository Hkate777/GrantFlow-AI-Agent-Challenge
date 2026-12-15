"""P0 登入 IP 留痕（應用層）：審計 detail 記哈希不記明文、異地事件、loopback 豁免。"""
import sqlite3

from fastapi.testclient import TestClient

import app
from kkg.serve import RuntimeConfig


def _client(db, forwarded=None):
    """用 trust_proxy + X-Forwarded-For 模擬客戶端 IP（連線本身仍來自 loopback，
    才能通過本機模式的 network_guard）。"""
    rt = RuntimeConfig(trust_proxy=True)
    client = TestClient(app.create_app(db, runtime=rt), client=("127.0.0.1", 41000))
    headers = {"X-Forwarded-For": f"9.9.9.9, {forwarded}"} if forwarded else {}
    return client, headers


def _audit(db):
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(
        "SELECT action, detail, subject FROM audit_events ORDER BY seq")]
    con.close()
    return rows


def _login(client, headers, password="pw123456"):
    return client.post("/api/auth/login", json={"username": "admin", "password": password},
                       headers=headers)


def test_login_audit_has_ip_hash_and_region_no_plaintext(tmp_path):
    from kkg.auth import AuthStore
    db = tmp_path / "cases.sqlite3"
    AuthStore(tmp_path / "auth.sqlite3").ensure_defaults("pw123456")
    client, headers = _client(db, forwarded="8.8.8.8")
    resp = _login(client, headers)
    assert resp.status_code == 200
    events = _audit(db)
    success = [e for e in events if e["action"] == "login_succeeded"]
    assert len(success) == 1
    detail = success[0]["detail"]
    assert "ip=" in detail and "region=8.8.8.0/24" in detail
    assert "8.8.8.8" not in detail  # 明文 IP 不入審計
    raw = open(db, "rb").read()
    assert b"8.8.8.8" not in raw


def test_region_change_writes_login_new_location(tmp_path):
    from kkg.auth import AuthStore
    AuthStore(tmp_path / "auth.sqlite3").ensure_defaults("pw123456")
    db = tmp_path / "cases.sqlite3"
    c1, h1 = _client(db, forwarded="8.8.8.8")
    assert _login(c1, h1).status_code == 200
    c2, h2 = _client(db, forwarded="1.1.1.1")
    assert _login(c2, h2).status_code == 200
    moved = [e for e in _audit(db) if e["action"] == "login_new_location"]
    assert len(moved) == 1
    detail = moved[0]["detail"]
    assert "from_region=8.8.8.0/24" in detail and "to_region=1.1.1.0/24" in detail
    assert "8.8.8.8" not in detail and "1.1.1.1" not in detail


def test_loopback_login_does_not_emit_new_location(tmp_path):
    from kkg.auth import AuthStore
    AuthStore(tmp_path / "auth.sqlite3").ensure_defaults("pw123456")
    db = tmp_path / "cases.sqlite3"
    c1, h1 = _client(db, forwarded="8.8.8.8")
    _login(c1, h1)
    c2, h2 = _client(db, forwarded="127.0.0.1")
    _login(c2, h2)
    assert not [e for e in _audit(db) if e["action"] == "login_new_location"]


def test_same_region_login_no_new_location(tmp_path):
    from kkg.auth import AuthStore
    AuthStore(tmp_path / "auth.sqlite3").ensure_defaults("pw123456")
    db = tmp_path / "cases.sqlite3"
    for _ in range(2):
        c, h = _client(db, forwarded="8.8.8.8")
        _login(c, h)
    assert not [e for e in _audit(db) if e["action"] == "login_new_location"]


def test_region_lookup_uses_previous_successful_login(tmp_path):
    """異地判定取「上一次成功登入的地點」，失敗登入不應污染基線。"""
    from kkg.auth import AuthStore
    AuthStore(tmp_path / "auth.sqlite3").ensure_defaults("pw123456")
    db = tmp_path / "cases.sqlite3"
    c1, h1 = _client(db, forwarded="8.8.8.8")
    _login(c1, h1)
    # 一次失敗登入（異地 1.1.1.1，口令錯）。
    c2, h2 = _client(db, forwarded="1.1.1.1")
    assert _login(c2, h2, password="wrong").status_code == 401
    # 再一次成功登入，仍從 8.8.8.8——不應觸發異地。
    c3, h3 = _client(db, forwarded="8.8.8.8")
    _login(c3, h3)
    assert not [e for e in _audit(db) if e["action"] == "login_new_location"]
