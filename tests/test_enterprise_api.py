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
import sqlite3
import time
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

import app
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

def _make_app(tmp_path, *, oidc_client=None, runtime=None, database=None):
    return app.create_app(database or (tmp_path / "cases.sqlite3"),
                          runtime=runtime, oidc_client=oidc_client,
                          session_secret=SESSION_SECRET, start_worker=False)


def _client(tmp_path, *, peer=LOOPBACK, **kwargs) -> TestClient:
    return TestClient(_make_app(tmp_path, **kwargs), client=peer)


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
    assert "本地帳號" in page.text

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
    assert "login_denied" in _actions(tmp_path / "cases.sqlite3")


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
    assert "身分提供者" in response.json()["detail"]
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
    assert me.json()["plan_roles"] == {}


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


def test_local_password_login_forbidden_in_remote_enterprise_mode(
        tmp_path, oidc, monkeypatch):
    monkeypatch.setenv("GRANTFLOW_BOOTSTRAP_PASSWORD", "admin-pass-123")
    runtime = RuntimeConfig(host="0.0.0.0", allowed_hosts=("testserver",))
    client = _client(tmp_path, oidc_client=oidc, runtime=runtime,
                     peer=REMOTE_PEER, database=tmp_path / "remote.sqlite3")
    response = client.post("/api/auth/login",
                           json={"username": "admin", "password": "admin-pass-123"})
    assert response.status_code == 403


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

