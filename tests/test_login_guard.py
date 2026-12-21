"""P0 登入 IP 留痕：IP 只存哈希、地點粗判、兩套會話冪等補欄、審計不寫明文。"""
import hashlib
import sqlite3

import pytest

from kkg import login_guard as lg


SALT = "test-salt-0123456789"


# ---------- hash_ip / mask_ip：原文不落盤 ----------

def test_hash_ip_is_salted_prefix_and_stable():
    a = lg.hash_ip("203.0.113.42", SALT)
    b = lg.hash_ip("203.0.113.42", SALT)
    assert a == b
    assert len(a) == 16
    assert a == hashlib.sha256((SALT + "203.0.113.42").encode()).hexdigest()[:16]
    assert "203.0.113.42" not in a
    assert lg.hash_ip("203.0.113.43", SALT) != a
    assert lg.hash_ip("203.0.113.42", "other-salt") != a


def test_mask_ip_keeps_only_network_prefix():
    assert lg.mask_ip("203.0.113.42") == "203.0.113.0/24"
    assert lg.mask_ip("2001:db8:abcd:1234::1") == "2001:db8:abcd::/48"
    assert "42" not in lg.mask_ip("203.0.113.42")


# ---------- region_of：粗判降級 + region_source ----------

@pytest.mark.parametrize("ip, region", [
    ("127.0.0.1", "local"),
    ("::1", "local"),
    ("10.0.0.5", "private"),
    ("192.168.1.9", "private"),
    ("172.16.0.1", "private"),
])
def test_region_of_coarse_known(ip, region):
    result = lg.region_of(ip)
    assert result["region"] == region
    assert result["source"] == "coarse"


def test_region_of_public_prefix_and_source_coarse():
    result = lg.region_of("8.8.8.8")
    assert result["region"] == "8.8.8.0/24"
    assert result["source"] == "coarse"


# ---------- is_remote：本機豁免，但粗糙私網基線跳公網須挑戰（修 fail-open）----------

@pytest.mark.parametrize("prev, cur, expected", [
    ("203.0.113.0/24", "198.51.100.0/24", True),
    ("203.0.113.0/24", "203.0.113.0/24", False),
    # 上次正是本機（回環）：本機開發豁免，即使這次公網也不挑戰。
    ("local", "203.0.113.0/24", False),
    # 首次登入（無基線）：建立基線，無「已知地點切換」可比，不挑戰。
    ("", "203.0.113.0/24", False),
    # 粗判基線（私網／未知）而當前為明確公網：舊基線不可靠，須挑戰——
    # 修復反向代理未開 trust_proxy 時基線記成 private 令 OTP 永不觸發的 fail-open。
    ("private", "203.0.113.0/24", True),
    ("unknown", "203.0.113.0/24", True),
    # 當前地點不明（即使上次是公網）：不挑戰，避免誤報。
    ("203.0.113.0/24", "unknown", False),
    ("203.0.113.0/24", "private", False),
    ("203.0.113.0/24", "local", False),
])
def test_is_remote_conservative(prev, cur, expected):
    assert lg.is_remote(prev, cur) is expected


# ---------- 兩套會話表幂等補欄，不重建不丟會話 ----------

def test_web_sessions_upgrade_adds_ip_columns_without_losing_rows(tmp_path):
    from kkg.session import WebSessionStore
    db = tmp_path / "auth.sqlite3"
    # 先建立舊結構（無 IP 欄）並寫入一列既有會話。
    con = sqlite3.connect(db)
    con.execute("""CREATE TABLE web_sessions (
        token_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL, created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL, last_seen TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0,
        csrf_secret TEXT NOT NULL DEFAULT '', idle_expires_at TEXT)""")
    con.execute("INSERT INTO web_sessions VALUES ('oldhash','u1','2026-01-01T00:00:00+00:00',"
                "'2027-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00',0,'csrf',NULL)")
    con.commit()
    con.close()

    store = WebSessionStore(db)  # 建構時幂等升級
    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(web_sessions)")}
    assert "created_ip_hash" in cols and "created_region" in cols
    # 既有會話還在，且新欄有預設值（不為 NULL）。
    row = sqlite3.connect(db).execute(
        "SELECT account_id, created_ip_hash, created_region FROM web_sessions").fetchone()
    assert row[0] == "u1"
    assert row[1] == "" and row[2] == ""
    # 再建構一次不應報錯（幂等）。
    WebSessionStore(db)


def test_auth_sessions_upgrade_adds_ip_columns_without_losing_rows(tmp_path):
    from kkg.auth import AuthStore
    db = tmp_path / "auth.sqlite3"
    con = sqlite3.connect(db)
    con.execute("""CREATE TABLE sessions (
        token TEXT PRIMARY KEY, account_id TEXT NOT NULL, created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)""")
    con.execute("INSERT INTO sessions VALUES ('oldtoken','u1','2026-01-01T00:00:00+00:00',"
                "'2027-01-01T00:00:00+00:00',0)")
    con.commit()
    con.close()

    store = AuthStore(db)  # 建構時即幂等升級
    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(sessions)")}
    assert "created_ip_hash" in cols and "created_region" in cols
    row = sqlite3.connect(db).execute(
        "SELECT account_id, created_ip_hash, created_region FROM sessions").fetchone()
    assert row[0] == "u1" and row[1] == "" and row[2] == ""


def test_create_session_writes_ip_hash_not_plaintext(tmp_path):
    from kkg.auth import AuthStore
    store = AuthStore(tmp_path / "auth.sqlite3")
    store.ensure_defaults("pw123456")
    identity = store.verify_login("admin", "pw123456")
    token = store.create_session(identity, ip_hash=lg.hash_ip("203.0.113.42", SALT),
                                 region="203.0.113.0/24")
    row = sqlite3.connect(tmp_path / "auth.sqlite3").execute(
        "SELECT created_ip_hash, created_region FROM sessions WHERE token=?", (token,)).fetchone()
    assert row[0] == lg.hash_ip("203.0.113.42", SALT)
    assert row[1] == "203.0.113.0/24"
    assert "203.0.113.42" not in row[0]


def test_web_session_create_accepts_ip_fields(tmp_path):
    from kkg.session import WebSessionStore
    store = WebSessionStore(tmp_path / "auth.sqlite3")
    session = store.create("u1", ip_hash=lg.hash_ip("203.0.113.42", SALT),
                           region="203.0.113.0/24")
    resolved = store.resolve(session["token"], include_secrets=True)
    assert resolved["created_ip_hash"] == lg.hash_ip("203.0.113.42", SALT)
    assert resolved["created_region"] == "203.0.113.0/24"
    # 投影約定：即使 include_secrets=True 也不該回傳明文 IP（本就沒存）。
    assert "ip" not in resolved
