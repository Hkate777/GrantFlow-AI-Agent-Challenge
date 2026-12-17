"""Task 5：OIDC 登入、Cookie 會話、CSRF 與認證 guard 的 API 測試。

假 IdP 以 ``httpx.MockTransport`` 注入 ``OIDCClient``：discovery／JWKS／token
全部在進程內回應，ID Token 用測試自己生成的 RSA 密鑰簽名（``cryptography``），
因此整條 302 → callback → Cookie → ``/api/auth/me`` 流程不碰真實網絡。

本檔固定規格 §4、§10 的幾條界線：

- state／nonce／PKCE 一次性與簽名 Cookie（含過期、篡改、重放）；
- 未預配與停用賬號一律拒絕，且不留會話；
- Cookie 認證的寫入請求須帶 CSRF，Basic／Bearer 豁免；
- 停用帳號即時撤銷 Web 會話；登出撤銷會話並留審計；
- 錯誤回應可讀但不洩漏 token／客戶端密鑰／IdP 正文。
"""
from __future__ import annotations

import base64
import json
import shutil
import sqlite3
import time
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

import app
from kkg.notice import FakeTransport
from kkg.oidc import OIDCClient, OIDCConfig
from kkg.serve import RuntimeConfig

ISSUER = "http://127.0.0.1:9"          # 迴環 http 是本機假 IdP 的允許例外
CLIENT_ID = "grantflow-web"
REDIRECT_URI = ISSUER + "/auth/oidc/callback"
SESSION_SECRET = "task5-test-session-secret-0123456789"
LOOPBACK = ("127.0.0.1", 41000)
REMOTE_PEER = ("198.51.100.7", 41000)


# ---------------------------------------------------------------------------
# 假 IdP 與 JWT 簽名
# ---------------------------------------------------------------------------

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64_int(value: int) -> str:
    return _b64(value.to_bytes((value.bit_length() + 7) // 8 or 1, "big"))


def _jwk(key: rsa.RSAPrivateKey, kid: str = "rsa-1") -> dict:
    numbers = key.public_key().public_numbers()
    return {"kty": "RSA", "kid": kid, "use": "sig", "alg": "RS256",
            "n": _b64_int(numbers.n), "e": _b64_int(numbers.e)}


def _sign(claims: dict, key: rsa.RSAPrivateKey, kid: str = "rsa-1") -> str:
    header = {"alg": "RS256", "typ": "JWT", "kid": kid}
    header_b64 = _b64(json.dumps(header, separators=(",", ":")).encode())
    claims_b64 = _b64(json.dumps(claims, separators=(",", ":"),
                                 ensure_ascii=False).encode())
    signing_input = f"{header_b64}.{claims_b64}".encode("ascii")
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header_b64}.{claims_b64}.{_b64(signature)}"


def _config() -> OIDCConfig:
    return OIDCConfig(issuer=ISSUER, client_id=CLIENT_ID,
                      client_secret="client-secret-for-tests",
                      redirect_uri=REDIRECT_URI)


class FakeIdP:
    """進程內 IdP：discovery／JWKS／token；可切換錯誤狀態觀察上層映射。"""

    def __init__(self, key: rsa.RSAPrivateKey):
        self.key = key
        self.metadata = {"issuer": ISSUER,
                         "authorization_endpoint": ISSUER + "/authorize",
                         "token_endpoint": ISSUER + "/token",
                         "jwks_uri": ISSUER + "/jwks"}
        self.jwks_document = {"keys": [_jwk(key)]}
        self.discovery_hits = 0
        self.jwks_hits = 0
        self.token_requests: list[httpx.Request] = []
        self.id_token: str | None = None
        self.token_status = 200
        self.token_raw: str | None = None
        self.down = False
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("idp-unreachable")
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            self.discovery_hits += 1
            return httpx.Response(200, json=self.metadata)
        if path == "/jwks":
            self.jwks_hits += 1
            return httpx.Response(200, json=self.jwks_document)
        if path == "/token":
            self.token_requests.append(request)
            if self.token_raw is not None:
                return httpx.Response(self.token_status, text=self.token_raw)
            return httpx.Response(200, json={
                "access_token": "at-not-for-tests", "token_type": "Bearer",
                "id_token": self.id_token})
        return httpx.Response(404)


@pytest.fixture(scope="module")
def rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def idp(rsa_key) -> FakeIdP:
    return FakeIdP(rsa_key)


@pytest.fixture
def oidc(idp):
    http = httpx.Client(transport=idp.transport)
    client = OIDCClient(_config(), http=http)
    yield client
    http.close()


# ---------------------------------------------------------------------------
# App／Client 與流程輔助
# ---------------------------------------------------------------------------

def _make_app(tmp_path, *, oidc_client=None, runtime=None, database=None,
              configs=None, notice_transport=None):
    return app.create_app(database or (tmp_path / "cases.sqlite3"),
                          runtime=runtime, oidc_client=oidc_client,
                          configs=configs, session_secret=SESSION_SECRET,
                          notice_transport=notice_transport, start_worker=False)


def _client(tmp_path, *, peer=LOOPBACK, base_url="http://testserver",
            **kwargs) -> TestClient:
    return TestClient(_make_app(tmp_path, **kwargs), client=peer, base_url=base_url)


def _provision_oidc_with_email(client: TestClient, username: str = "alice",
                               email: str = "alice@example.org") -> None:
    """建立可供 OIDC 挑戰寄送 OTP 的賬號（有電郵、綁定 OIDC）。"""
    store = client.app.state.auth
    if not any(a["id"] == username for a in store.list_accounts()):
        store.create_account(username, "愛麗絲", "pw-1234", role="operator")
    store.set_oidc_binding(username, email=email)


def _basic(user: str, password: str) -> dict:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _cookie_header(response, name: str) -> str:
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(name + "="):
            return header
    return ""


def _cookie_value(response, name: str) -> str:
    header = _cookie_header(response, name)
    if not header:
        return ""
    return header.split(";", 1)[0].split("=", 1)[1]


def _auth_query(response) -> tuple[str, dict]:
    location = response.headers["location"]
    return location, dict(parse_qsl(urlsplit(location).query))


def _set_token(idp: FakeIdP, nonce: str, *, subject: str = "user-1",
               email: str | None = "alice@example.org",
               email_verified: bool = True, **overrides) -> None:
    claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": subject,
              "exp": int(time.time()) + 300, "iat": int(time.time()) - 10,
              "nonce": nonce, "email": email, "email_verified": email_verified}
    claims.update(overrides)
    idp.id_token = _sign(claims, idp.key)


def _start_login(client: TestClient):
    return client.get("/auth/oidc/login", follow_redirects=False)


def _login(client: TestClient, idp: FakeIdP, *,
           callback_headers: dict | None = None, **claims):
    start = _start_login(client)
    assert start.status_code == 302, start.text
    _location, query = _auth_query(start)
    _set_token(idp, query["nonce"], **claims)
    callback = client.get("/auth/oidc/callback",
                          params={"code": "auth-code", "state": query["state"]},
                          headers=callback_headers or {}, follow_redirects=False)
    return start, query, callback


def _provision(client: TestClient, username: str = "alice",
               display: str = "愛麗絲", email: str = "alice@example.org",
               role: str = "operator") -> None:
    store = client.app.state.auth
    store.create_account(username, display, "pw-1234", role=role)
    store.set_oidc_binding(username, email=email)


def _audit_events(database) -> list[dict]:
    with sqlite3.connect(database) as connection:
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                "SELECT action, actor_id, actor_name, subject, detail, request_id"
                " FROM audit_events ORDER BY seq").fetchall()
        except sqlite3.OperationalError:
            return []
    return [dict(row) for row in rows]


def _actions(database) -> list[str]:
    return [event["action"] for event in _audit_events(database)]


# ---------------------------------------------------------------------------
# 登入頁
# ---------------------------------------------------------------------------

def test_login_page_links_oidc_and_escapes_error(tmp_path, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    page = client.get("/login")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert page.headers["cache-control"] == "no-store"
    assert "/auth/oidc/login" in page.text
    assert "機構單一登入" in page.text

    bad = client.get("/login", params={"error": "<script>alert(1)</script>"})
    assert bad.status_code == 200
    assert "<script>alert" not in bad.text
    assert "&lt;script&gt;" in bad.text


def test_login_page_without_oidc_explains_local_accounts(tmp_path):
    client = _client(tmp_path)
    page = client.get("/login")
    assert page.status_code == 200
    assert "/auth/oidc/login" not in page.text
    assert "本地賬號" in page.text

    # 未配置時 OIDC 端點不存在（不可用半套流程誤導使用者）。
    assert client.get("/auth/oidc/login", follow_redirects=False).status_code == 404


# ---------------------------------------------------------------------------
# OIDC 授權碼流程
# ---------------------------------------------------------------------------

def test_oidc_login_redirects_with_state_nonce_pkce_and_signed_cookie(tmp_path, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    start = _start_login(client)
    assert start.status_code == 302
    location, query = _auth_query(start)
    assert location.startswith(ISSUER + "/authorize?")
    assert query["response_type"] == "code"
    assert query["client_id"] == CLIENT_ID
    assert query["redirect_uri"] == REDIRECT_URI
    assert len(query["state"]) >= 32
    assert len(query["nonce"]) >= 32
    assert query["code_challenge"]
    assert query["code_challenge_method"] == "S256"
    assert "code_verifier" not in query          # verifier 不得出現在 URL

    header = _cookie_header(start, app.OIDC_STATE_COOKIE).lower()
    assert header
    assert "httponly" in header
    assert "samesite=lax" in header
    assert "max-age=600" in header
    assert "secure" not in header                # 本機 http 不加 Secure


def test_full_oidc_login_sets_cookies_and_identity(tmp_path, idp, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    _provision(client)
    client.app.state.auth.grant_plan_member(
        "HK-ACC-2027", "alice", "reviewer", granted_by="admin")

    _start, query, callback = _login(client, idp,
                                      callback_headers={"X-Request-ID": "req-abc_1"})
    assert callback.status_code == 302
    assert callback.headers["location"] == "/"
    session_header = _cookie_header(callback, app.SESSION_COOKIE).lower()
    csrf_header = _cookie_header(callback, app.CSRF_COOKIE).lower()
    assert "httponly" in session_header
    assert "samesite=lax" in session_header
    assert "max-age=43200" in session_header      # 預設絕對期限 12h
    assert "secure" not in session_header
    assert "httponly" not in csrf_header          # CSRF 值必須可被前端讀取
    state_header = _cookie_header(callback, app.OIDC_STATE_COOKIE).lower()
    assert state_header and "max-age=0" in state_header

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    body = me.json()
    assert body["account_id"] == "alice"
    assert body["display_name"] == "愛麗絲"
    assert body["role"] == "operator"
    assert body["auth_kind"] == "cookie"
    assert body["plan_roles"] == {"HK-ACC-2027": "reviewer"}

    store = client.app.state.auth
    assert store.find_by_oidc(subject="user-1")["id"] == "alice"

    events = _audit_events(tmp_path / "cases.sqlite3")
    succeeded = [event for event in events if event["action"] == "login_succeeded"]
    assert succeeded and succeeded[-1]["actor_id"] == "alice"
    assert succeeded[-1]["request_id"] == "req-abc_1"


def test_callback_without_state_cookie_is_rejected(tmp_path, idp, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    response = client.get("/auth/oidc/callback",
                          params={"code": "auth-code", "state": "any"},
                          follow_redirects=False)
    assert response.status_code == 401
    # 沒有 state Cookie 的請求不寫 login_denied：公開端點不可被用來灌審計。
    assert "login_denied" not in _actions(tmp_path / "cases.sqlite3")


def test_callback_state_mismatch_is_rejected(tmp_path, idp, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    _provision(client)
    start = _start_login(client)
    _location, query = _auth_query(start)
    _set_token(idp, query["nonce"])
    response = client.get("/auth/oidc/callback",
                          params={"code": "auth-code", "state": "not-the-same"},
                          follow_redirects=False)
    assert response.status_code == 401
    assert not idp.token_requests            # state 不符時不應前往 token 端點
    assert "login_denied" in _actions(tmp_path / "cases.sqlite3")
    assert client.get("/api/auth/me").status_code == 401


def test_callback_replayed_state_is_rejected(tmp_path, idp, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    _provision(client)
    start = _start_login(client)
    _location, query = _auth_query(start)
    state_cookie = _cookie_value(start, app.OIDC_STATE_COOKIE)
    _set_token(idp, query["nonce"])
    first = client.get("/auth/oidc/callback",
                       params={"code": "auth-code", "state": query["state"]},
                       follow_redirects=False)
    assert first.status_code == 302
    assert "login_succeeded" in _actions(tmp_path / "cases.sqlite3")

    client.cookies.set(app.OIDC_STATE_COOKIE, state_cookie)
    replay = client.get("/auth/oidc/callback",
                        params={"code": "auth-code", "state": query["state"]},
                        follow_redirects=False)
    assert replay.status_code == 401
    events = _audit_events(tmp_path / "cases.sqlite3")
    assert events[-1]["detail"].startswith("reason=state_replay")


def test_callback_expired_or_tampered_state_is_rejected(tmp_path, idp, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    secret = client.app.state.session_secret
    expired = {"state": "expired-state", "nonce": "nonce-x",
               "verifier": "v" * 48, "exp": int(time.time()) - 5}
    cookie = app._sign_oidc_state(secret, expired)
    client.cookies.set(app.OIDC_STATE_COOKIE, cookie)
    response = client.get("/auth/oidc/callback",
                          params={"code": "auth-code", "state": "expired-state"},
                          follow_redirects=False)
    assert response.status_code == 401

    client.cookies.set(app.OIDC_STATE_COOKIE, cookie[:-3] + "aaa")
    response = client.get("/auth/oidc/callback",
                          params={"code": "auth-code", "state": "expired-state"},
                          follow_redirects=False)
    assert response.status_code == 401
    assert "login_denied" in _actions(tmp_path / "cases.sqlite3")


def test_unprovisioned_account_is_rejected(tmp_path, idp, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    _start, _query, callback = _login(
        client, idp, subject="stranger", email="stranger@example.org")
    assert callback.status_code == 302
    assert callback.headers["location"] == "/login?error=not_provisioned"
    assert "login_denied" in _actions(tmp_path / "cases.sqlite3")
    assert client.get("/api/auth/me").status_code == 401


def test_unverified_email_is_not_used_for_binding(tmp_path, idp, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    _provision(client)
    _start, _query, callback = _login(
        client, idp, subject="unknown-subject", email="alice@example.org",
        email_verified=False)
    assert callback.headers["location"] == "/login?error=not_provisioned"
    assert "login_denied" in _actions(tmp_path / "cases.sqlite3")


def test_disabled_account_is_rejected(tmp_path, idp, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    _provision(client)
    client.app.state.auth.set_disabled("alice", disabled=True)
    _start, _query, callback = _login(client, idp)
    assert callback.headers["location"] == "/login?error=not_provisioned"
    assert "login_denied" in _actions(tmp_path / "cases.sqlite3")


def test_unreachable_idp_returns_503_without_leaking_body(tmp_path, rsa_key):
    failing = FakeIdP(rsa_key)
    failing.down = True
    http = httpx.Client(transport=failing.transport)
    client = _client(tmp_path, oidc_client=OIDCClient(_config(), http=http))
    try:
        response = client.get("/auth/oidc/login", follow_redirects=False)
    finally:
        http.close()
    assert response.status_code == 503
    assert "身份提供者" in response.json()["detail"]
    assert "idp-unreachable" not in response.text


def test_token_endpoint_error_is_401_and_hides_idp_body(tmp_path, idp, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    _provision(client)
    start = _start_login(client)
    _location, query = _auth_query(start)
    idp.token_status = 400
    idp.token_raw = "internal-detail=super-secret-value"
    response = client.get("/auth/oidc/callback",
                          params={"code": "auth-code", "state": query["state"]},
                          follow_redirects=False)
    assert response.status_code == 401
    assert "super-secret-value" not in response.text
    assert "login_denied" in _actions(tmp_path / "cases.sqlite3")


def test_callback_nonce_mismatch_is_rejected(tmp_path, idp, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    _provision(client)
    start = _start_login(client)
    _location, query = _auth_query(start)
    _set_token(idp, "wrong-nonce")
    response = client.get("/auth/oidc/callback",
                          params={"code": "auth-code", "state": query["state"]},
                          follow_redirects=False)
    assert response.status_code == 401
    events = _audit_events(tmp_path / "cases.sqlite3")
    assert events[-1]["detail"].startswith("reason=token_exchange")


def test_callback_missing_code_is_rejected_and_audited(tmp_path, idp, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    start = _start_login(client)
    _location, query = _auth_query(start)
    response = client.get("/auth/oidc/callback",
                          params={"state": query["state"]},
                          follow_redirects=False)
    assert response.status_code == 401
    events = _audit_events(tmp_path / "cases.sqlite3")
    assert events[-1]["detail"].startswith("reason=code_missing")


def test_callback_html_failure_redirects_to_login(tmp_path, idp, oidc):
    client = _client(tmp_path, oidc_client=oidc)
    response = client.get("/auth/oidc/callback",
                          params={"code": "auth-code", "state": "any"},
                          headers={"Accept": "text/html"}, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/login?error=invalid_state"
    # 沒有 state Cookie：不寫 login_denied。
    assert "login_denied" not in _actions(tmp_path / "cases.sqlite3")


# ---------------------------------------------------------------------------
# CSRF、登出與認證方式
# ---------------------------------------------------------------------------

def _cookie_client(tmp_path, idp, oidc) -> TestClient:
    client = _client(tmp_path, oidc_client=oidc)
    _provision(client)
    _start, _query, callback = _login(client, idp)
    assert callback.status_code == 302
    return client


def test_cookie_post_without_csrf_is_forbidden_and_audited(tmp_path, idp, oidc):
    client = _cookie_client(tmp_path, idp, oidc)
    denied = client.post("/auth/logout")
    assert denied.status_code == 403
    assert "csrf_denied" in _actions(tmp_path / "cases.sqlite3")

    csrf = client.cookies.get(app.CSRF_COOKIE)
    allowed = client.post("/auth/logout", headers={"X-CSRF-Token": csrf})
    assert allowed.status_code == 204
    assert client.get("/api/auth/me").status_code == 401


def test_basic_and_bearer_are_exempt_from_csrf(tmp_path):
    from conftest import ROLE_AUTH

    basic_client = _client(tmp_path)
    basic_client.headers.update(ROLE_AUTH["operator"])
    assert basic_client.post("/api/demo").status_code == 200

    bearer_client = _client(tmp_path)
    login = bearer_client.post("/api/auth/login",
                               json={"username": "demo", "password": "demo"})
    assert login.status_code == 200
    bearer = {"Authorization": f"Bearer {login.json()['token']}"}
    assert bearer_client.post("/api/demo", headers=bearer).status_code == 200


def test_logout_revokes_session_and_audits(tmp_path, idp, oidc):
    client = _cookie_client(tmp_path, idp, oidc)
    token = client.cookies.get(app.SESSION_COOKIE)
    assert client.app.state.sessions.resolve(token) is not None

    csrf = client.cookies.get(app.CSRF_COOKIE)
    response = client.post("/auth/logout", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 204
    assert client.app.state.sessions.resolve(token) is None
    assert client.get("/api/auth/me").status_code == 401
    assert "logout" in _actions(tmp_path / "cases.sqlite3")


def test_me_reports_bearer_auth_kind(tmp_path):
    client = _client(tmp_path)
    token = client.post("/api/auth/login",
                        json={"username": "demo", "password": "demo"}).json()["token"]
    me = client.get("/api/auth/me",
                    headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["auth_kind"] == "bearer"
    # 企業信任階段（Task 6）啟動時會按全局角色回填計劃成員，故既有演示帳號
    # 在每個已配置計劃都有一個成員角色（不再是空字典）。
    plan_roles = me.json()["plan_roles"]
    assert plan_roles == {"HK-ACC-2027": "operator", "HK-CAMPUS-2027": "operator"}


def test_disable_revokes_web_session_and_denies_non_admin(tmp_path, idp, oidc):
    from conftest import make_admin

    client = _client(tmp_path, oidc_client=oidc)
    _provision(client, username="bob", display="小明", email="bob@example.org")
    start = _start_login(client)
    _location, query = _auth_query(start)
    _set_token(idp, query["nonce"], subject="bob-sub", email="bob@example.org")
    callback = client.get("/auth/oidc/callback",
                          params={"code": "auth-code", "state": query["state"]},
                          follow_redirects=False)
    assert callback.status_code == 302
    web_token = client.cookies.get(app.SESSION_COOKIE)

    # 非管理員嘗試停用他人：403 + access_denied，不得改動任何帳號。
    csrf = client.cookies.get(app.CSRF_COOKIE)
    assert client.get("/api/auth/accounts").status_code == 403
    forbidden = client.post("/api/auth/disable", json={"username": "alice"},
                            headers={"X-CSRF-Token": csrf})
    assert forbidden.status_code == 403
    assert "access_denied" in _actions(tmp_path / "cases.sqlite3")

    admin = TestClient(client.app, client=LOOPBACK)
    admin.headers.update(make_admin(admin))
    disabled = admin.post("/api/auth/disable", json={"username": "bob"})
    assert disabled.status_code == 200
    assert client.app.state.sessions.resolve(web_token) is None
    assert client.get("/api/auth/me").status_code == 401


# ---------------------------------------------------------------------------
# 本地登入、admin 應急登入與 guard 邊界
# ---------------------------------------------------------------------------

def test_local_password_login_allowed_locally(tmp_path):
    client = _client(tmp_path, database=tmp_path / "local.sqlite3")
    response = client.post("/api/auth/login",
                           json={"username": "demo", "password": "demo"})
    assert response.status_code == 200
    assert response.json()["account_id"] == "demo"


def test_remote_local_login_requires_explicit_legacy_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("GRANTFLOW_BOOTSTRAP_PASSWORD", "admin-pass-123")
    monkeypatch.delenv("GRANTFLOW_ALLOW_LOCAL_LOGIN", raising=False)
    runtime = RuntimeConfig(host="0.0.0.0", allowed_hosts=("testserver",))
    client = _client(tmp_path, runtime=runtime, peer=REMOTE_PEER,
                     database=tmp_path / "remote-login.sqlite3")
    body = {"username": "admin", "password": "admin-pass-123"}
    assert client.post("/api/auth/login", json=body).status_code == 403

    monkeypatch.setenv("GRANTFLOW_ALLOW_LOCAL_LOGIN", "1")
    assert client.post("/api/auth/login", json=body).status_code == 200


def test_remote_invalid_oidc_config_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("GRANTFLOW_OIDC_ISSUER", "https://idp.example")
    runtime = RuntimeConfig(host="0.0.0.0", allowed_hosts=("testserver",))
    # 只設定 issuer：代表部署意圖使用 SSO，遠端必須拒絕啟動而非退回本機登入。
    with pytest.raises(RuntimeError):
        app.create_app(tmp_path / "fail-incomplete.sqlite3", runtime=runtime,
                       session_secret=SESSION_SECRET, start_worker=False)

    monkeypatch.setenv("GRANTFLOW_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GRANTFLOW_OIDC_REDIRECT_URI", REDIRECT_URI)
    monkeypatch.setenv("GRANTFLOW_OIDC_ISSUER", "http://idp.example")  # 非迴環 http
    with pytest.raises(RuntimeError):
        app.create_app(tmp_path / "fail-invalid.sqlite3", runtime=runtime,
                       session_secret=SESSION_SECRET, start_worker=False)

    # 本機模式仍是警示＋停用，不影響開發。
    monkeypatch.delenv("GRANTFLOW_OIDC_ISSUER")
    local = app.create_app(tmp_path / "fail-local.sqlite3",
                           session_secret=SESSION_SECRET, start_worker=False)
    assert local.state.oidc is None


def test_proxied_admin_basic_uses_effective_client_ip(tmp_path, monkeypatch):
    monkeypatch.setenv("GRANTFLOW_BOOTSTRAP_PASSWORD", "admin-pass-123")
    monkeypatch.delenv("GRANTFLOW_ALLOW_LOCAL_ADMIN", raising=False)
    runtime = RuntimeConfig(host="0.0.0.0", allowed_hosts=("testserver",),
                            trust_proxy=True)
    client = _client(tmp_path, runtime=runtime, peer=LOOPBACK,
                     database=tmp_path / "proxied.sqlite3")
    basic = _basic("admin", "admin-pass-123")
    # 直連迴環：沒有轉發標頭時有效 IP 仍是 127.0.0.1，屬合法應急通道。
    assert client.get("/api/cases", headers=basic).status_code == 200

    proxied = {**basic, "X-Forwarded-For": "198.51.100.7"}
    assert client.get("/api/cases", headers=proxied).status_code == 403
    monkeypatch.setenv("GRANTFLOW_ALLOW_LOCAL_ADMIN", "1")
    assert client.get("/api/cases", headers=proxied).status_code == 200


def test_remote_login_marks_session_and_csrf_cookies_secure(tmp_path, idp, oidc):
    runtime = RuntimeConfig(host="0.0.0.0", allowed_hosts=("testserver",))
    client = _client(tmp_path, oidc_client=oidc, runtime=runtime, peer=REMOTE_PEER,
                     base_url="https://testserver",
                     database=tmp_path / "remote-session.sqlite3")
    _provision(client)
    start, _query, callback = _login(client, idp)
    assert callback.status_code == 302
    assert "secure" in _cookie_header(start, app.OIDC_STATE_COOKIE).lower()
    assert "secure" in _cookie_header(callback, app.SESSION_COOKIE).lower()
    assert "secure" in _cookie_header(callback, app.CSRF_COOKIE).lower()


def test_local_login_is_audited(tmp_path):
    client = _client(tmp_path, database=tmp_path / "login-audit.sqlite3")
    client.post("/api/auth/login", json={"username": "demo", "password": "demo"})
    client.post("/api/auth/login", json={"username": "demo", "password": "wrong"})
    events = _audit_events(tmp_path / "login-audit.sqlite3")
    succeeded = [event for event in events if event["action"] == "login_succeeded"]
    denied = [event for event in events if event["action"] == "login_denied"]
    assert len(succeeded) == 1 and succeeded[0]["actor_id"] == "demo"
    assert len(denied) == 1
    # P0 登入 IP 留痕：detail 在原有摘要後追加 ip=<hash> region=<tag>（無明文 IP）。
    assert denied[0]["detail"].startswith("reason=invalid_credentials via=local")
    assert " ip=" in denied[0]["detail"] and "127.0.0.1" not in denied[0]["detail"]


def test_bearer_logout_does_not_claim_revocation(tmp_path):
    client = _client(tmp_path, database=tmp_path / "logout-bearer.sqlite3")
    token = client.post("/api/auth/login",
                        json={"username": "demo", "password": "demo"}).json()["token"]
    response = client.post("/auth/logout",
                           headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    body = response.json()
    assert body["revoked"] is False
    assert "客戶端丟棄" in body["detail"]



def test_admin_basic_off_loopback_needs_explicit_flag(tmp_path, oidc, monkeypatch):
    monkeypatch.setenv("GRANTFLOW_BOOTSTRAP_PASSWORD", "admin-pass-123")
    monkeypatch.delenv("GRANTFLOW_ALLOW_LOCAL_ADMIN", raising=False)
    runtime = RuntimeConfig(host="0.0.0.0", allowed_hosts=("testserver",))
    client = _client(tmp_path, oidc_client=oidc, runtime=runtime,
                     peer=REMOTE_PEER, database=tmp_path / "enterprise.sqlite3")
    client.headers.update(_basic("admin", "admin-pass-123"))
    assert client.get("/api/cases").status_code == 403
    assert "access_denied" in _actions(tmp_path / "enterprise.sqlite3")

    monkeypatch.setenv("GRANTFLOW_ALLOW_LOCAL_ADMIN", "1")
    assert client.get("/api/cases").status_code == 200


def test_public_paths_and_protected_defaults(tmp_path):
    client = _client(tmp_path, database=tmp_path / "guard.sqlite3")
    for path in ("/", "/healthz", "/readyz", "/login"):
        assert client.get(path).status_code == 200, path
    response = client.get("/api/cases")
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Basic")

    # API 契約不因瀏覽器 Accept 而改變（只有非 /api 的導覽才轉登入頁）。
    browser = client.get("/api/cases", headers={"Accept": "text/html"})
    assert browser.status_code == 401
    assert browser.json()["detail"]


def test_oidc_client_is_built_from_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("GRANTFLOW_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("GRANTFLOW_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GRANTFLOW_OIDC_REDIRECT_URI", REDIRECT_URI)
    monkeypatch.setenv("GRANTFLOW_OIDC_SCOPES", "openid email")
    monkeypatch.setenv("GRANTFLOW_OIDC_ALLOW_HS256", "1")
    api = app.create_app(tmp_path / "env.sqlite3", session_secret=SESSION_SECRET,
                         start_worker=False)
    assert isinstance(api.state.oidc, OIDCClient)
    assert api.state.oidc.config.client_id == CLIENT_ID
    assert api.state.oidc.config.scopes == "openid email"
    assert api.state.oidc.config.allow_hs256 is True

    # 缺少任一必填項即視為未配置（不帶著半套配置進入流程）。
    monkeypatch.delenv("GRANTFLOW_OIDC_CLIENT_ID")
    incomplete = app.create_app(tmp_path / "env-incomplete.sqlite3",
                                session_secret=SESSION_SECRET, start_worker=False)
    assert incomplete.state.oidc is None

    # 非本機迴環的 http issuer 是設定錯誤：停用機構登入而不是帶著不安全端點啟動。
    monkeypatch.setenv("GRANTFLOW_OIDC_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GRANTFLOW_OIDC_ISSUER", "http://idp.example")
    invalid = app.create_app(tmp_path / "env-invalid.sqlite3",
                             session_secret=SESSION_SECRET, start_worker=False)
    assert invalid.state.oidc is None


def test_browser_navigation_without_session_redirects_to_login(tmp_path):
    client = _client(tmp_path, database=tmp_path / "browser.sqlite3")

    @client.app.get("/dashboard")
    def dashboard():          # 模擬 Task 7 會新增的受保護 HTML 頁
        return {"ok": True}

    response = client.get("/dashboard", headers={"Accept": "text/html"},
                          follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/login"


def test_remote_mode_marks_auth_cookies_secure(tmp_path, oidc):
    runtime = RuntimeConfig(host="0.0.0.0", allowed_hosts=("testserver",))
    client = _client(tmp_path, oidc_client=oidc, runtime=runtime,
                     peer=REMOTE_PEER, database=tmp_path / "remote-secure.sqlite3")
    start = client.get("/auth/oidc/login", follow_redirects=False)
    assert start.status_code == 302
    assert "secure" in _cookie_header(start, app.OIDC_STATE_COOKIE).lower()


def test_short_session_secret_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        app.create_app(tmp_path / "weak.sqlite3", session_secret="too-short",
                       start_worker=False)


def test_remote_short_env_session_secret_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("GRANTFLOW_SESSION_SECRET", "short-env-secret")
    with pytest.raises(ValueError):
        app.create_app(tmp_path / "weak-env.sqlite3",
                       runtime=RuntimeConfig(host="0.0.0.0",
                                             allowed_hosts=("testserver",)),
                       start_worker=False)


def test_audit_failure_revokes_new_session_and_returns_503(tmp_path, idp, oidc,
                                                           monkeypatch):
    client = _client(tmp_path, oidc_client=oidc)
    _provision(client)

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("audit unavailable")

    monkeypatch.setattr(app.audit_std, "append", broken)
    _start, _query, callback = _login(client, idp)
    assert callback.status_code == 503
    assert not _cookie_header(callback, app.SESSION_COOKIE)

    with sqlite3.connect(tmp_path / "auth.sqlite3") as connection:
        active = connection.execute(
            "SELECT COUNT(*) FROM web_sessions WHERE revoked=0").fetchone()[0]
    assert active == 0



# ---------------------------------------------------------------------------
# Task 6：計劃過濾、按計劃授權、成員管理與審計雙寫
# ---------------------------------------------------------------------------

PLAN_A = "HK-ACC-2027"
PLAN_B = "HK-CAMPUS-2027"
ENTERPRISE_PASSWORD = "pw-1234"


def _enterprise(tmp_path):
    """兩個計劃、五個計劃成員與 admin／audit 各一的企業測試環境。

    帳號都建立於 ``create_app`` 之後，因此**不會**被啟動時的回填自動授予成員，
    計劃角色必須明示授予——這正是計劃級授權要驗的邊界。
    """
    # 矩陣測試會連續踩 403；放寬失敗封鎖門檻，避免測試被限流成 429。
    runtime = RuntimeConfig(auth_fail_limit=1000)
    client = _client(tmp_path, runtime=runtime)
    store = client.app.state.auth
    for username, display, role, plan, plan_role in (
            ("op-a", "經辦甲", "operator", PLAN_A, "operator"),
            ("op-b", "經辦乙", "operator", PLAN_B, "operator"),
            ("rev-a", "評審甲", "reviewer", PLAN_A, "reviewer"),
            ("appr-a", "主管甲", "approver", PLAN_A, "approver"),
            ("fin-a", "財務甲", "finance", PLAN_A, "finance")):
        store.create_account(username, display, ENTERPRISE_PASSWORD, role=role)
        store.grant_plan_member(plan, username, plan_role, granted_by="admin")
    store.create_account("auditor", "審計員", ENTERPRISE_PASSWORD, role="audit")
    store.create_account("ent-admin", "企業管理員", ENTERPRISE_PASSWORD, role="admin")
    return client


def _as(user: str) -> dict:
    return _basic(user, ENTERPRISE_PASSWORD)


def _metadata(app_id: str, program_id: str = PLAN_A) -> dict:
    return {"app_id": app_id, "program_id": program_id, "title": f"Fixture {app_id}",
            "applicant": f"Team {app_id}",
            "email": f"{app_id.casefold()}@example.test", "team": ["Lead"],
            "fields": {"org_type": "university", "contact": "Lead",
                       "email": f"{app_id.casefold()}@example.test",
                       "budget": 120000, "duration_m": 6}}


def _files():
    return [("files", ("proposal.txt", b"requested_budget: 120000 HKD", "text/plain")),
            ("files", ("budget.csv", b"item,amount\nMaterials,120000\n", "text/csv")),
            ("files", ("cv.txt", b"Lead biography.", "text/plain"))]


def _submit(client, *, user: str = "op-a", app_id: str, program_id: str = PLAN_A,
            request_id: str = "") -> dict:
    headers = _as(user)
    if request_id:
        headers = {**headers, "X-Request-ID": request_id}
    response = client.post("/api/cases",
                           data={"metadata": json.dumps(_metadata(app_id, program_id))},
                           files=_files(), headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _amend(client, case: dict, *, user: str = "op-a", app_id: str | None = None,
           program_id: str = PLAN_A):
    return client.put(f"/api/cases/{case['id']}/materials",
                      data={"metadata": json.dumps(
                                _metadata(app_id or case["app_id"], program_id)),
                            "revision": str(case["revision"])},
                      files=_files(), headers=_as(user))


def test_programs_and_cases_are_filtered_by_plan_membership(tmp_path):
    client = _enterprise(tmp_path)
    case_a = _submit(client, user="op-a", app_id="ENT-1")
    case_b = _submit(client, user="op-b", app_id="ENT-2", program_id=PLAN_B)

    assert [row["program_id"] for row in
            client.get("/api/programs", headers=_as("op-a")).json()] == [PLAN_A]
    assert [row["program_id"] for row in
            client.get("/api/programs", headers=_as("op-b")).json()] == [PLAN_B]
    assert {row["program_id"] for row in
            client.get("/api/programs", headers=_as("ent-admin")).json()} == {PLAN_A, PLAN_B}
    assert {row["program_id"] for row in
            client.get("/api/programs", headers=_as("auditor")).json()} == {PLAN_A, PLAN_B}

    assert [row["id"] for row in
            client.get("/api/cases", headers=_as("op-a")).json()] == [case_a["id"]]
    page = client.get("/api/cases", params={"limit": 10}, headers=_as("op-b")).json()
    assert [row["id"] for row in page["items"]] == [case_b["id"]] and page["total"] == 1
    # admin／audit 不受計劃過濾（已移除計劃的歷史個案仍可查閱）。
    assert len(client.get("/api/cases", headers=_as("ent-admin")).json()) == 2


def test_cross_plan_reads_are_forbidden_and_audited(tmp_path):
    client = _enterprise(tmp_path)
    case_a = _submit(client, user="op-a", app_id="READ-1")
    case_b = _submit(client, user="op-b", app_id="READ-2", program_id=PLAN_B)

    assert client.get(f"/api/cases/{case_a['id']}", headers=_as("op-a")).status_code == 200
    for suffix in ("", "/pack", "/traceability", "/report", "/receipt"):
        denied = client.get(f"/api/cases/{case_b['id']}{suffix}", headers=_as("op-a"))
        assert denied.status_code == 403, (suffix, denied.text)

    events = [event for event in _audit_events(tmp_path / "cases.sqlite3")
              if event["action"] == "access_denied"]
    assert len(events) == 5
    assert all(event["subject"] == PLAN_B for event in events)
    assert all("plan=HK-CAMPUS-2027" in event["detail"] for event in events)
    assert all("method=GET" in event["detail"] for event in events)
    assert all(event["actor_id"] == "op-a" for event in events)
    # 越權審計只記帳號／計劃／路徑／方法，不含申請內容。
    assert all("Fixture" not in event["detail"] for event in events)


def test_cross_plan_writes_are_forbidden_for_every_role(tmp_path):
    client = _enterprise(tmp_path)
    case_a = _submit(client, user="op-a", app_id="WRITE-A")
    case_b = _submit(client, user="op-b", app_id="WRITE-B", program_id=PLAN_B)
    case_id, revision = case_b["id"], case_b["revision"]

    denials = (
        ("op-a", "put", f"/api/cases/{case_id}/materials", None),
        ("op-a", "post", f"/api/cases/{case_id}/resolution",
         {"revision": revision, "actor": "x", "reason": "y"}),
        ("op-a", "post", f"/api/cases/{case_id}/assignments",
         {"revision": revision, "reviewer_id": "rev-a"}),
        ("appr-a", "post", f"/api/cases/{case_id}/decision",
         {"revision": revision, "actor": "x", "reason": "y", "outcome": "approved"}),
        ("fin-a", "put", f"/api/cases/{case_id}/project",
         {"revision": revision, "actor": "x", "milestones": [],
          "periodic_reports": [], "disbursements": []}),
        ("rev-a", "post", f"/api/cases/{case_id}/scores",
         {"revision": revision, "criteria": {}}),
        ("rev-a", "put", f"/api/cases/{case_id}/scores",
         {"revision": revision, "scores": [{"reviewer": "X", "criteria": {}}]}),
        ("op-a", "post", f"/api/cases/{case_id}/notifications", None),
    )
    for user, method, path, payload in denials:
        response = client.request(method, path, json=payload, headers=_as(user))
        assert response.status_code == 403, (user, method, path, response.text)

    # 讀取側的受限端點（通知預覽）與批次派發同樣受計劃閘限制。
    assert client.get(f"/api/cases/{case_id}/notice-preview",
                      headers=_as("op-a")).status_code == 403
    for path in ("/api/notifications/preview", "/api/notifications/dispatch"):
        response = client.post(path, json={"case_ids": [case_id]}, headers=_as("op-a"))
        assert response.status_code == 403, (path, response.text)

    # 郵件收件：計劃取自郵件內的申請表單，跨計劃同樣 403（同計劃則可收件）。
    mail = EmailMessage()
    mail["Subject"] = "Fixture mail"
    mail.set_content("Application attached.")
    mail.add_attachment(json.dumps(_metadata("MAIL-B", PLAN_B)).encode(),
                        maintype="application", subtype="json", filename="application.json")
    mail.add_attachment(b"requested_budget: 120000 HKD", maintype="text",
                        subtype="plain", filename="proposal.txt")
    attachment = {"message": ("application.eml", mail.as_bytes(), "message/rfc822")}
    assert client.post("/api/mail", files=attachment,
                       headers=_as("op-a")).status_code == 403
    assert client.post("/api/mail", files=attachment,
                       headers=_as("op-b")).status_code == 201

    # 反向控制：同一個請求換成該計劃的成員，授權通過並實際寫入（200）。
    allowed = client.post(f"/api/cases/{case_id}/resolution",
                          json={"revision": revision, "actor": "x", "reason": "y"},
                          headers=_as("op-b"))
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["resolution"]["actor"] == "經辦乙"
    # 同一組帳號對自己計劃的個案仍可讀（拒絕是跨計劃，不是全面封鎖）。
    assert client.get(f"/api/cases/{case_a['id']}",
                      headers=_as("op-a")).status_code == 200

    denied_actions = [event for event in _audit_events(tmp_path / "cases.sqlite3")
                      if event["action"] == "access_denied"]
    assert len(denied_actions) >= len(denials)
    assert any(event["subject"] == PLAN_B for event in denied_actions)


def test_admin_and_auditor_plan_boundaries(tmp_path):
    client = _enterprise(tmp_path)
    case_a = _submit(client, user="op-a", app_id="BOUND-1")
    case_b = _submit(client, user="op-b", app_id="BOUND-2", program_id=PLAN_B)

    assert client.get(f"/api/cases/{case_b['id']}",
                      headers=_as("ent-admin")).status_code == 200
    assert client.get(f"/api/cases/{case_b['id']}",
                      headers=_as("auditor")).status_code == 200
    assert client.post("/api/audit/seal", headers=_as("ent-admin")).status_code == 200
    assert client.get("/api/audit/verify", headers=_as("auditor")).status_code == 200
    assert client.get("/api/audit/export", headers=_as("auditor")).status_code == 200

    # audit 是跨計劃只讀：寫入、成員管理與封存一律拒絕。
    assert client.post("/api/audit/seal", headers=_as("auditor")).status_code == 403
    assert client.post(f"/api/cases/{case_a['id']}/decision", json={
        "revision": case_a["revision"], "actor": "x", "reason": "y",
        "outcome": "approved"}, headers=_as("auditor")).status_code == 403
    assert client.post(f"/api/plans/{PLAN_A}/members",
                       json={"account_id": "op-b", "role": "operator"},
                       headers=_as("auditor")).status_code == 403
    # 非 admin／audit 不可查閱審計記錄。
    assert client.get("/api/audit/verify", headers=_as("op-a")).status_code == 403
    assert client.get("/api/audit/export", headers=_as("op-a")).status_code == 403
    assert "access_denied" in _actions(tmp_path / "cases.sqlite3")


def test_reviewer_needs_assignment_and_plan_membership(tmp_path):
    client = _enterprise(tmp_path)
    case_a = _submit(client, user="op-a", app_id="REV-1")
    case_b = _submit(client, user="op-b", app_id="REV-2", program_id=PLAN_B)

    assert client.get(f"/api/cases/{case_a['id']}",
                      headers=_as("rev-a")).status_code == 403
    assert client.get("/api/cases", headers=_as("rev-a")).json() == []

    detail = client.get(f"/api/cases/{case_a['id']}", headers=_as("op-a")).json()
    assigned = client.post(f"/api/cases/{case_a['id']}/assignments",
                           json={"revision": detail["revision"], "reviewer_id": "rev-a"},
                           headers=_as("op-a"))
    assert assigned.status_code == 200, assigned.text
    assert client.get(f"/api/cases/{case_a['id']}",
                      headers=_as("rev-a")).status_code == 200
    assert [row["id"] for row in
            client.get("/api/cases", headers=_as("rev-a")).json()] == [case_a["id"]]

    # 指派不能繞過計劃成員：rev-a 不是 B 的成員，被指派後仍不可讀。
    detail_b = client.get(f"/api/cases/{case_b['id']}", headers=_as("op-b")).json()
    assert client.post(f"/api/cases/{case_b['id']}/assignments",
                       json={"revision": detail_b["revision"], "reviewer_id": "rev-a"},
                       headers=_as("op-b")).status_code == 200
    assert client.get(f"/api/cases/{case_b['id']}",
                      headers=_as("rev-a")).status_code == 403


def test_plan_member_api_grants_and_revokes(tmp_path):
    client = _enterprise(tmp_path)
    case_a = _submit(client, user="op-a", app_id="MEMBER-1")
    database = tmp_path / "cases.sqlite3"

    visible = client.get("/api/plans", headers=_as("op-a")).json()
    assert [row["program_id"] for row in visible] == [PLAN_A]
    assert visible[0]["name"]

    members = client.get(f"/api/plans/{PLAN_A}/members", headers=_as("ent-admin"))
    assert members.status_code == 200
    # 啟動回填也把既有演示賬號加入（本機模式），故只斷言本測試的成員都在。
    assert {"op-a", "rev-a", "appr-a", "fin-a"} <= {
        row["account_id"] for row in members.json()["members"]}
    assert client.get(f"/api/plans/{PLAN_A}/members",
                      headers=_as("op-a")).status_code == 403
    assert client.get("/api/plans/NOPE-9999/members",
                      headers=_as("ent-admin")).status_code == 404

    granted = client.post(f"/api/plans/{PLAN_A}/members",
                          json={"account_id": "op-b", "role": "operator"},
                          headers=_as("ent-admin"))
    assert granted.status_code == 201, granted.text
    assert granted.json()["member"]["role"] == "operator"
    assert client.get(f"/api/cases/{case_a['id']}",
                      headers=_as("op-b")).status_code == 200

    revoked = client.delete(f"/api/plans/{PLAN_A}/members/op-b", headers=_as("ent-admin"))
    assert revoked.status_code == 200 and revoked.json()["revoked"] is True
    assert client.get(f"/api/cases/{case_a['id']}",
                      headers=_as("op-b")).status_code == 403

    assert client.post(f"/api/plans/{PLAN_A}/members",
                       json={"account_id": "op-b", "role": "admin"},
                       headers=_as("ent-admin")).status_code == 422
    assert client.delete(f"/api/plans/{PLAN_A}/members/ghost",
                         headers=_as("ent-admin")).status_code == 404

    events = _audit_events(database)
    granted_events = [event for event in events if event["action"] == "plan_member_granted"]
    assert granted_events and granted_events[-1]["subject"] == PLAN_A
    assert "op-b" in granted_events[-1]["detail"]
    assert [event for event in events if event["action"] == "plan_member_revoked"]


def test_audit_verify_detects_tampering_and_seal_proves_prefix(tmp_path):
    client = _enterprise(tmp_path)
    _submit(client, user="op-a", app_id="AUDIT-1")
    database = tmp_path / "cases.sqlite3"

    first = client.get("/api/audit/verify", headers=_as("ent-admin")).json()
    assert first["ok"] is True and first["first_bad"] is None and first["count"] >= 1

    sealed = client.post("/api/audit/seal", headers=_as("ent-admin"))
    assert sealed.status_code == 200, sealed.text
    assert sealed.json()["count"] == sealed.json()["seq"] >= 1

    checked = client.get("/api/audit/verify", headers=_as("ent-admin")).json()
    assert checked["ok"] is True and checked["seals_checked"] == 1

    # 改寫任一欄位必被發現：整行（含 seq 與前序哈希）都參與哈希。
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE audit_events SET detail='tampered' WHERE seq=1")
    tampered = client.get("/api/audit/verify", headers=_as("ent-admin")).json()
    assert tampered["ok"] is False and tampered["first_bad"] == 1

    actions = _actions(database)
    assert "audit_verified" in actions and "audit_sealed" in actions


def test_audit_export_is_jsonl_and_bounded(tmp_path):
    client = _enterprise(tmp_path)
    _submit(client, user="op-a", app_id="EXPORT-1")
    client.post("/api/audit/seal", headers=_as("ent-admin"))

    page = client.get("/api/audit/export", params={"limit": 2}, headers=_as("auditor"))
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("application/x-ndjson")
    assert "attachment" in page.headers["content-disposition"]
    lines = [json.loads(line) for line in page.text.splitlines() if line]
    assert len(lines) == 2
    assert {"seq", "at", "actor_id", "action", "subject", "detail",
            "request_id", "prev_hash", "hash"} <= set(lines[0])
    assert lines[0]["seq"] < lines[1]["seq"]

    after = int(lines[-1]["seq"])
    tail = [json.loads(line) for line in
            client.get("/api/audit/export", params={"after_seq": after},
                       headers=_as("auditor")).text.splitlines() if line]
    assert all(row["seq"] > after for row in tail)

    # limit 兩端都被夾住：下限 1、上限 10000（導出事件如實記下夾住後的值）。
    lower = client.get("/api/audit/export", params={"limit": 0}, headers=_as("auditor"))
    assert lower.status_code == 200
    assert len(lower.text.splitlines()) == 1          # 0 → 1，不是「無上限」
    assert [event for event in _audit_events(tmp_path / "cases.sqlite3")
            if event["action"] == "audit_exported"][-1]["detail"].endswith("limit=1")
    capped = client.get("/api/audit/export", params={"limit": 999_999},
                        headers=_as("auditor"))
    assert capped.status_code == 200
    assert len(capped.text.splitlines()) <= 10_000
    assert [event for event in _audit_events(tmp_path / "cases.sqlite3")
            if event["action"] == "audit_exported"][-1]["detail"].endswith("limit=10000")
    assert "audit_exported" in _actions(tmp_path / "cases.sqlite3")


def test_case_writes_dual_write_into_audit_chain(tmp_path):
    client = _enterprise(tmp_path)
    case = _submit(client, user="op-a", app_id="DUAL-1", request_id="req-dual-1")
    amended = _amend(client, case)
    assert amended.status_code == 200, amended.text

    database = tmp_path / "cases.sqlite3"
    events = _audit_events(database)
    received = [event for event in events if event["action"] == "received"]
    assert received and received[-1]["subject"] == case["id"]
    assert received[-1]["actor_id"] == "op-a"
    assert received[-1]["request_id"] == "req-dual-1"
    updated = [event for event in events if event["action"] == "materials_updated"]
    assert updated and updated[-1]["subject"] == case["id"]
    assert updated[-1]["actor_name"] == "經辦甲"

    # 個案投影與權威記錄並存：兩者記錄同一批事件，鏈仍然自洽。
    detail = client.get(f"/api/cases/{case['id']}", headers=_as("op-a")).json()
    assert [row["action"] for row in detail["audit"]][:2] == [
        "received", "materials_updated"]
    assert client.get("/api/audit/verify", headers=_as("ent-admin")).json()["ok"] is True


def test_audit_failure_rolls_back_case_write_and_returns_503(tmp_path, monkeypatch):
    client = _enterprise(tmp_path)
    case = _submit(client, user="op-a", app_id="ROLLBACK-1")
    database = tmp_path / "cases.sqlite3"
    before = len(_audit_events(database))

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("audit unavailable")

    monkeypatch.setattr(app.audit_std, "append", broken)
    failed = _amend(client, case)
    assert failed.status_code == 503, failed.text
    assert "審計" in failed.json()["detail"] or "audit" in failed.json()["detail"].casefold()
    monkeypatch.undo()

    unchanged = client.get(f"/api/cases/{case['id']}", headers=_as("op-a")).json()
    assert unchanged["revision"] == case["revision"]
    assert [row["action"] for row in unchanged["audit"]] == ["received"]
    assert len(_audit_events(database)) == before

    # 新建個案同樣回滾：收件與審計同生共死，不留「有業務無審計」的個案。
    monkeypatch.setattr(app.audit_std, "append", broken)
    rejected = client.post("/api/cases",
                           data={"metadata": json.dumps(_metadata("ROLLBACK-2"))},
                           files=_files(), headers=_as("op-a"))
    assert rejected.status_code == 503, rejected.text
    monkeypatch.undo()
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 1
    assert [row["id"] for row in
            client.get("/api/cases", headers=_as("op-a")).json()] == [case["id"]]


def test_membership_backfill_runs_once_and_revocations_stick(tmp_path):
    """啟動回填是**一次性遷移**：撤銷的成員不得在下一次啟動被重新授予。"""
    client = _enterprise(tmp_path)
    demo = _basic("demo", "demo")
    store = client.app.state.auth
    # 新庫：demo 由啟動回填取得 A 計劃的經辦成員。
    assert store.plan_role(PLAN_A, "demo") == "operator"
    created = client.post("/api/cases",
                          data={"metadata": json.dumps(_metadata("SEED-1"))},
                          files=_files(), headers=demo)
    assert created.status_code == 201, created.text
    case_id = created.json()["id"]
    assert client.get(f"/api/cases/{case_id}", headers=demo).status_code == 200

    revoked = client.delete(f"/api/plans/{PLAN_A}/members/demo", headers=_as("ent-admin"))
    assert revoked.status_code == 200, revoked.text
    assert client.get(f"/api/cases/{case_id}", headers=demo).status_code == 403

    # 重啟同一資料庫：回填不得補回（否則撤銷只是暫時的，屬 fail-open）。
    reopened = _client(tmp_path, runtime=RuntimeConfig(auth_fail_limit=1000))
    assert reopened.app.state.auth.plan_role(PLAN_A, "demo") is None
    assert reopened.get(f"/api/cases/{case_id}", headers=demo).status_code == 403

    # 全新資料庫仍會回填一次，讓演示／既有安裝可用。
    fresh = _client(tmp_path / "fresh", runtime=RuntimeConfig(auth_fail_limit=1000))
    assert fresh.app.state.auth.plan_role(PLAN_A, "demo") == "operator"


def test_auditor_can_read_role_limited_notification_views(tmp_path):
    """audit 的跨計劃只讀覆蓋通知記錄／預覽；reviewer 仍看不到（角色受限）。"""
    client = _enterprise(tmp_path)
    case_a = _submit(client, user="op-a", app_id="NOTICE-READ-1")
    for path in (f"/api/cases/{case_a['id']}/notifications",
                 f"/api/cases/{case_a['id']}/notice-preview"):
        assert client.get(path, headers=_as("auditor")).status_code == 200, path
        assert client.get(path, headers=_as("rev-a")).status_code == 403, path


def test_reviewer_not_assigned_denial_is_audited(tmp_path):
    """評審未指派個案的 403 也入審計鏈（帳號、個案、計劃、方法、路徑）。"""
    client = _enterprise(tmp_path)
    case_a = _submit(client, user="op-a", app_id="DENY-1")
    assert client.get(f"/api/cases/{case_a['id']}",
                      headers=_as("rev-a")).status_code == 403

    events = [event for event in _audit_events(tmp_path / "cases.sqlite3")
              if event["action"] == "access_denied"
              and "reason=case_not_assigned" in event["detail"]]
    assert events, "未指派個案的拒絕必須留下 access_denied"
    assert events[-1]["subject"] == case_a["id"]
    assert events[-1]["actor_id"] == "rev-a"
    assert "plan=HK-ACC-2027" in events[-1]["detail"]
    assert "method=GET" in events[-1]["detail"]
    assert f"/api/cases/{case_a['id']}" in events[-1]["detail"]


def test_retired_plan_notification_reads_for_admin_and_members(tmp_path):
    """計劃配置移除後：admin 與持久形成員仍可讀通知記錄／預覽，非成員不行。"""
    repo = Path(__file__).resolve().parents[1] / "configs"
    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "program_demo.yaml").write_text(
        (repo / "program_demo.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    runtime = RuntimeConfig(auth_fail_limit=1000)
    client = _client(tmp_path, runtime=runtime, configs=configs)
    store = client.app.state.auth
    store.create_account("ent-admin", "企業管理員", ENTERPRISE_PASSWORD, role="admin")
    store.create_account("op-b", "經辦乙", ENTERPRISE_PASSWORD, role="operator")
    store.grant_plan_member(PLAN_B, "op-b", "operator", "admin")

    demo = _basic("demo", "demo")
    created = client.post("/api/cases",
                          data={"metadata": json.dumps(_metadata("RETIRE-1"))},
                          files=_files(), headers=demo)
    assert created.status_code == 201, created.text
    case_id = created.json()["id"]
    assert client.get(f"/api/cases/{case_id}/notifications",
                      headers=demo).status_code == 200

    # 移除 A 的配置（只留 B）後重啟：歷史個案仍可查閱，但不能再寫。
    (configs / "program_demo.yaml").unlink()
    (configs / "campus_pilot.yaml").write_text(
        (repo / "campus_pilot.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    reopened = _client(tmp_path, runtime=runtime, configs=configs)
    admin = _as("ent-admin")
    assert reopened.get(f"/api/cases/{case_id}", headers=admin).status_code == 200
    assert reopened.get(f"/api/cases/{case_id}/notifications",
                        headers=admin).status_code == 200
    assert reopened.get(f"/api/cases/{case_id}/notice-preview",
                        headers=admin).status_code == 200
    # demo 的成員記錄仍在（計劃移除不刪成員），故讀取照舊；只有 B 成員的 op-b 不可讀。
    assert reopened.get(f"/api/cases/{case_id}/notifications",
                        headers=demo).status_code == 200
    assert reopened.get(f"/api/cases/{case_id}/notifications",
                        headers=_as("op-b")).status_code == 403


# ---------------------------------------------------------------------------
# P1：OIDC 異地登入挑戰（email_verified 不替代地點挑戰）
# ---------------------------------------------------------------------------

def test_oidc_new_location_triggers_challenge(tmp_path, oidc, idp):
    """OIDC 回調同樣過 decide()：已知公網地點切換時，先發 OTP、不建 Cookie 會話。"""
    import re
    transport = FakeTransport()
    runtime = RuntimeConfig(trust_proxy=True, login_verify="new_location")
    client = _client(tmp_path, oidc_client=oidc, runtime=runtime,
                     notice_transport=transport)

    def oidc_callback(forwarded: str):
        start = _start_login(client)
        _location, query = _auth_query(start)
        _set_token(idp, query["nonce"], subject="user-1",
                   email="alice@example.org", email_verified=True)
        # 首次註冊 Binding。
        _provision_oidc_with_email(client)
        return client.get(
            "/auth/oidc/callback",
            params={"code": "auth-code", "state": query["state"]},
            headers={"X-Forwarded-For": forwarded},
            follow_redirects=False)

    # 第一次（8.8.8.8）建立異地判定基線 → 正常 302 到首頁、設 Cookie。
    first = oidc_callback("8.8.8.8")
    assert first.status_code == 302, first.text
    assert first.headers["location"] == "/"

    # 第二次換地點（1.1.1.1）→ 302 到 /login#challenge=...，不建新會話。
    # P3 加固：token 走 URL fragment，絕不出現在 query（避免進伺服器存取日誌）。
    second = oidc_callback("1.1.1.1")
    assert second.status_code == 302, second.text
    location = second.headers["location"]
    assert location.startswith("/login#challenge="), location
    assert "challenge=" not in location.split("#", 1)[0]
    challenge_token = location.split("#challenge=", 1)[1]
    assert challenge_token and "token" not in location.split("#challenge=")[0]

    # 已寄 OTP 郵件、已寫挑戰審計、未建立 Cookie 會話。
    assert len(transport.messages) == 1
    actions = _actions(tmp_path / "cases.sqlite3")
    assert "login_challenge_issued" in actions
    assert "login_succeeded" in actions  # 只有第一次基線登入

    # 正確 OTP 後拿到 Bearer token（ verify 端點簽 create_session）。
    body = transport.messages[-1]["body"]
    match = re.search(r"(\d{6})", body)
    assert match, body
    verify = client.post("/api/auth/login/verify", json={
        "challenge_token": challenge_token, "otp": match.group(1)})
    assert verify.status_code == 200 and "token" in verify.json(), verify.text


def test_challenge_token_never_in_url_query(tmp_path, oidc, idp):
    """P3 加固：挑戰 token 只走 URL fragment，任何響應的 query 都不出現 token。

    ``challenge_token`` 不是最終憑證且 OTP 有 5 次嘗試上限，但仍不該進反向代理
    ／伺服器存取日誌——query 會被記錄，fragment 不會。此測試跑完整 OIDC 異地
    流程，逐一檢查每個 3xx 響應的 Location。
    """
    transport = FakeTransport()
    runtime = RuntimeConfig(trust_proxy=True, login_verify="new_location")
    client = _client(tmp_path, oidc_client=oidc, runtime=runtime,
                     notice_transport=transport)

    # 基線登入（8.8.8.8）：正常 302 到首頁，Location 無任何 token。
    start = _start_login(client)
    _location, query = _auth_query(start)
    _set_token(idp, query["nonce"], subject="user-1",
               email="alice@example.org", email_verified=True)
    _provision_oidc_with_email(client)
    first = client.get("/auth/oidc/callback",
                       params={"code": "auth-code", "state": query["state"]},
                       headers={"X-Forwarded-For": "8.8.8.8"},
                       follow_redirects=False)
    assert first.status_code == 302
    assert "challenge=" not in first.headers["location"]

    # 換地點（1.1.1.1）觸發挑戰：Location 只允許 fragment 攜帶 token。
    start = _start_login(client)
    _location, query = _auth_query(start)
    _set_token(idp, query["nonce"], subject="user-1")
    second = client.get("/auth/oidc/callback",
                        params={"code": "auth-code", "state": query["state"]},
                        headers={"X-Forwarded-For": "1.1.1.1"},
                        follow_redirects=False)
    assert second.status_code == 302
    location = second.headers["location"]
    assert location.startswith("/login#challenge="), location
    token_in_fragment = location.split("#challenge=", 1)[1]
    # 核心斷言：query 部分（# 之前）絕不含 challenge token 或 challenge 參數。
    query_part = location.split("#", 1)[0]
    assert "challenge" not in query_part and "?" not in query_part

    # 202 JSON 路徑（本地口令）同樣不在 URL 帶 token——token 只在回應正文，
    # 前端存於記憶體；verify／resend 響應也不含 Location。
    verify = client.post("/api/auth/login/verify", json={
        "challenge_token": token_in_fragment, "otp": "000000"})
    assert verify.status_code == 401 and "location" not in verify.headers
