"""Task 4：Web 會話存儲層的契約（Cookie 屬性與 HTTP 接線屬 Task 5）。

這裡只驗證 ``WebSessionStore`` 與 ``AuthStore.identity_for_account``：

- 原始 token 只回傳一次，庫中只存 SHA-256；
- 絕對過期、閒置過期、滑動續期、撤銷、按賬號撤銷、清理；
- CSRF 比較的語意（實作以 ``hmac.compare_digest`` 保證常數時間）；
- 組合守衛 ``identity_from_session``：有效會話＋啟用賬號才算通過；
- 停用賬號不能解出身份，撤銷後 token 立即失效；
- 舊表結構可冪等升級。
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from kkg.auth import AuthStore, Identity
from kkg.session import (WebSessionStore, identity_from_session,
                         revoke_account_sessions)

BASE = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "auth.sqlite3"


@pytest.fixture
def store(db_path):
    return WebSessionStore(db_path)


def test_create_and_resolve_valid_session(store):
    created = store.create("demo", now=BASE)
    # 32 字節 urlsafe → 43 字元（無 padding），只含 base64url 字元。
    assert len(created["token"]) == 43
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", created["token"])
    assert len(created["csrf"]) == 43
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", created["csrf"])
    assert created["token"] != created["csrf"]
    assert datetime.fromisoformat(created["expires_at"]) == BASE + timedelta(hours=12)

    row = store.resolve(created["token"], now=BASE)
    assert row is not None
    assert row["account_id"] == "demo"
    # 預設投影不含可被誤用的敏感欄位。
    assert "token_hash" not in row and "csrf_secret" not in row
    assert row["revoked"] == 0
    assert datetime.fromisoformat(row["created_at"]) == BASE
    assert datetime.fromisoformat(row["last_seen"]) == BASE
    # 預設 idle 8h：建立當下閒置期限應為 8 小時後。
    assert datetime.fromisoformat(row["idle_expires_at"]) == BASE + timedelta(hours=8)

    secrets = store.resolve(created["token"], now=BASE, include_secrets=True)
    assert secrets["csrf_secret"] == created["csrf"]
    assert secrets["token_hash"] == hashlib.sha256(
        created["token"].encode("utf-8")).hexdigest()


@pytest.mark.parametrize("token", ["", "not-a-token", "x" * 43, None])
def test_unknown_or_malformed_token_is_not_resolved(store, token):
    assert store.resolve(token, now=BASE) is None


def test_revoked_token_is_not_resolved(store):
    created = store.create("demo", now=BASE)
    assert store.revoke(created["token"]) is True
    assert store.resolve(created["token"], now=BASE) is None
    # 重複撤銷與未知 token 都是 False，不洩漏 token 是否存在。
    assert store.revoke(created["token"]) is False
    assert store.revoke("unknown-token") is False


def test_absolute_expiry_wins_even_with_long_idle(store):
    created = store.create("demo", ttl_hours=1, idle_hours=24, now=BASE)
    assert store.resolve(created["token"], now=BASE + timedelta(minutes=59),
                         touch=False) is not None
    assert store.resolve(created["token"], now=BASE + timedelta(hours=1),
                         touch=False) is None


def test_idle_expiry_invalidates_session(store):
    created = store.create("demo", ttl_hours=24, idle_hours=2, now=BASE)
    assert store.resolve(created["token"], now=BASE + timedelta(hours=1),
                         touch=False) is not None
    # 未觸碰時閒置 2 小時即失效，即使絕對期限（24h）未到。
    assert store.resolve(created["token"], now=BASE + timedelta(hours=2),
                         touch=False) is None


def test_touch_extends_idle_but_not_absolute_expiry(store):
    created = store.create("demo", ttl_hours=12, idle_hours=8, now=BASE)
    before = store.resolve(created["token"], now=BASE, touch=False)
    original_idle = datetime.fromisoformat(before["idle_expires_at"])

    # 7 小時後活動一次：閒置期限順延，絕對期限不變。
    assert store.resolve(created["token"], now=BASE + timedelta(hours=7)) is not None
    touched = store.resolve(created["token"], now=BASE + timedelta(hours=7), touch=False)
    assert datetime.fromisoformat(touched["last_seen"]) == BASE + timedelta(hours=7)
    assert datetime.fromisoformat(touched["idle_expires_at"]) > original_idle
    assert touched["expires_at"] == before["expires_at"]

    # 若只看絕對期限，11 小時仍在有效期內；12 小時整即失效。
    assert store.resolve(created["token"], now=BASE + timedelta(hours=11)) is not None
    assert store.resolve(created["token"], now=BASE + timedelta(hours=12)) is None


def test_resolve_without_touch_keeps_last_seen(store):
    created = store.create("demo", now=BASE)
    original = store.resolve(created["token"], now=BASE, touch=False)
    store.resolve(created["token"], now=BASE + timedelta(hours=1), touch=False)
    after = store.resolve(created["token"], now=BASE + timedelta(hours=1), touch=False)
    assert after["last_seen"] == original["last_seen"]


def test_revoke_account_revokes_every_session_of_that_account(store):
    first = store.create("demo", now=BASE)
    second = store.create("demo", now=BASE)
    other = store.create("reviewer", now=BASE)

    assert store.revoke_account("DEMO") == 2
    assert store.resolve(first["token"], now=BASE) is None
    assert store.resolve(second["token"], now=BASE) is None
    assert store.resolve(other["token"], now=BASE) is not None
    assert store.revoke_account("demo") == 0
    assert store.revoke_account("") == 0


def test_purge_expired_removes_absolute_idle_and_revoked(store, db_path):
    absolute = store.create("a", ttl_hours=1, idle_hours=24, now=BASE)
    idle = store.create("b", ttl_hours=24, idle_hours=1, now=BASE)
    revoked = store.create("c", now=BASE)
    assert store.revoke(revoked["token"]) is True
    valid = store.create("d", ttl_hours=24, idle_hours=24, now=BASE)

    later = BASE + timedelta(hours=2)
    assert store.purge_expired(now=later) == 3
    assert store.resolve(valid["token"], now=later) is not None
    assert store.purge_expired(now=later) == 0
    # 已過期／已撤銷的行確實被刪除，只留下仍有效的一行。
    with sqlite3.connect(db_path) as connection:
        (count,) = connection.execute("SELECT COUNT(*) FROM web_sessions").fetchone()
    assert count == 1
    assert store.resolve(absolute["token"], now=later) is None
    assert store.resolve(idle["token"], now=later) is None


def test_database_stores_token_hash_not_raw_token(store, db_path):
    created = store.create("demo", now=BASE)
    with sqlite3.connect(db_path) as connection:
        row = connection.execute(
            "SELECT token_hash, csrf_secret FROM web_sessions").fetchone()
    assert row[0] == hashlib.sha256(created["token"].encode("utf-8")).hexdigest()
    assert row[0] != created["token"]
    # 原始 token 不得以任何形式落在庫檔裡（只存哈希）。
    assert created["token"].encode("utf-8") not in db_path.read_bytes()
    # CSRF secret 供雙提交比對，規格要求入庫（非口令材料）。
    assert row[1] == created["csrf"]


@pytest.mark.parametrize(("expected", "provided", "matched"), [
    ("abc123", "abc123", True),
    ("abc123", "abc124", False),
    ("", "", False),
    ("abc123", "", False),
    (None, "abc123", False),
    ("abc123", None, False),
    ("abc", "abcdef", False),
    ("秘密值", "秘密值", True),
])
def test_csrf_matches_compares_values_safely(store, expected, provided, matched):
    # 只驗比較語意；常數時間由實作使用 hmac.compare_digest 保證，黑箱測試無法量測。
    assert store.csrf_matches(expected, provided) is matched


def test_identity_for_account_returns_enabled_account_only(db_path):
    auth = AuthStore(db_path)
    identity = auth.create_account("Worker", "工作人員", "secret1", role="operator")
    assert isinstance(identity, Identity)

    # 賬號識別大小寫不敏感（AuthStore 存 casefold 後的值）。
    assert auth.identity_for_account("WORKER") == identity
    auth.set_disabled("worker")
    assert auth.identity_for_account("worker") is None
    auth.set_disabled("worker", disabled=False)
    assert auth.identity_for_account("worker") == identity
    assert auth.identity_for_account("missing") is None
    assert auth.identity_for_account("") is None
    assert auth.identity_for_account(None) is None


def _identity_fixture(tmp_path):
    """同一 auth.sqlite3 上的 AuthStore + WebSessionStore。"""
    path = tmp_path / "auth.sqlite3"
    auth = AuthStore(path)
    identity = auth.create_account("Worker", "工作人員", "secret1", role="operator")
    return auth, identity, WebSessionStore(path)


def test_identity_from_session_requires_active_account(tmp_path):
    auth, identity, sessions = _identity_fixture(tmp_path)
    token = sessions.create(identity.account_id, now=BASE)["token"]

    assert identity_from_session(token, sessions, auth, now=BASE) == identity
    assert identity_from_session("unknown-token", sessions, auth, now=BASE) is None

    # 停用後：會話本身仍可解析，但組合守衛必須拒絕（即時生效）。
    auth.set_disabled("worker")
    assert sessions.resolve(token, now=BASE) is not None
    assert identity_from_session(token, sessions, auth, now=BASE) is None

    # 停用／改角色路徑呼叫撤銷 helper 後，token 直接失效。
    assert revoke_account_sessions("worker", sessions) == 1
    assert sessions.resolve(token, now=BASE) is None


def test_identity_from_session_rejects_revoked_and_expired(tmp_path):
    auth, identity, sessions = _identity_fixture(tmp_path)

    revoked = sessions.create(identity.account_id, now=BASE)
    assert sessions.revoke(revoked["token"]) is True
    assert identity_from_session(revoked["token"], sessions, auth, now=BASE) is None

    expired = sessions.create(identity.account_id, ttl_hours=1, idle_hours=24,
                              now=BASE)
    assert identity_from_session(expired["token"], sessions, auth,
                                 now=BASE + timedelta(hours=2)) is None


def test_schema_upgrade_is_idempotent(tmp_path):
    path = tmp_path / "auth.sqlite3"
    token_hash = hashlib.sha256(b"legacy-token").hexdigest()
    # 模擬缺少 csrf_secret/last_seen/idle_expires_at 的舊 web_sessions 表。
    with sqlite3.connect(path) as connection:
        connection.execute("""
            CREATE TABLE web_sessions (
                token_hash TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0
            )""")
        connection.execute(
            "INSERT INTO web_sessions VALUES (?,?,?,?,0)",
            (token_hash, "demo", BASE.isoformat(),
             (BASE + timedelta(hours=12)).isoformat()))

    store = WebSessionStore(path)
    WebSessionStore(path)   # 重開仍冪等，不因欄位已存在而報錯

    with sqlite3.connect(path) as connection:
        columns = {row[1] for row in connection.execute(
            "PRAGMA table_info(web_sessions)")}
    assert {"csrf_secret", "last_seen", "idle_expires_at"} <= columns

    # 舊行仍可解析：缺欄位回填為 created_at／絕對期限。
    legacy = store.resolve("legacy-token", now=BASE, touch=False,
                           include_secrets=True)
    assert legacy is not None
    assert legacy["csrf_secret"] == ""
    assert legacy["last_seen"] == BASE.isoformat()
    assert legacy["idle_expires_at"] == legacy["expires_at"]

    # 升級後新會話照常建立與解析。
    created = store.create("demo", now=BASE)
    assert store.resolve(created["token"], now=BASE) is not None


def test_create_with_custom_csrf_and_iso_now(store):
    created = store.create("demo", csrf_secret="fixed-csrf",
                           now=BASE.isoformat())
    assert created["csrf"] == "fixed-csrf"
    assert datetime.fromisoformat(created["expires_at"]) == BASE + timedelta(hours=12)
    row = store.resolve(created["token"], now=BASE, touch=False,
                        include_secrets=True)
    assert row["csrf_secret"] == "fixed-csrf"


def test_create_rejects_invalid_parameters_without_writing(store):
    for kwargs in ({"ttl_hours": 0}, {"idle_hours": -1},
                   {"ttl_hours": "12"}, {"idle_hours": True},
                   {"csrf_secret": ""}, {"now": datetime(2026, 12, 2, 9, 0)},
                   {"now": "not-a-time"}):
        with pytest.raises(ValueError):
            store.create("demo", **kwargs)
    with pytest.raises(ValueError):
        store.create("   ")
    with sqlite3.connect(store.path) as connection:
        (count,) = connection.execute("SELECT COUNT(*) FROM web_sessions").fetchone()
    assert count == 0     # 全部拒絕，沒有留下半套會話


def test_idle_expiry_never_exceeds_absolute_expiry(store):
    created = store.create("demo", ttl_hours=1, idle_hours=8, now=BASE)
    row = store.resolve(created["token"], now=BASE, touch=False)
    assert row["idle_expires_at"] == row["expires_at"]


def test_touch_method_extends_idle(store):
    created = store.create("demo", ttl_hours=12, idle_hours=2, now=BASE)
    touched = store.touch(created["token"], now=BASE + timedelta(hours=1))
    assert touched is not None
    assert datetime.fromisoformat(touched["idle_expires_at"]) == \
        BASE + timedelta(hours=3)
    assert store.touch("unknown-token") is None


def test_corrupt_stored_timestamp_fails_closed(store):
    created = store.create("demo", now=BASE)
    token_hash = hashlib.sha256(created["token"].encode("utf-8")).hexdigest()
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "UPDATE web_sessions SET expires_at='not-a-time' WHERE token_hash=?",
            (token_hash,))
    assert store.resolve(created["token"], now=BASE) is None
    assert store.purge_expired(now=BASE) == 1
