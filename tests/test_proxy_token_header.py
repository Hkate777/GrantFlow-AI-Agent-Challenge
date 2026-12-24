"""反向代理相容：X-GrantFlow-Token 標頭攜帶 Bearer 令牌（不改端點契約與權限語義）。

場景：HTTPS 閘道為自身的訪問控制注入/覆寫 Authorization 頭，令前端以
Authorization: Bearer 提交的會話令牌被頂掉。前端另以 X-GrantFlow-Token
攜帶同一令牌，後端在 Cookie 之後、Basic 之前優先採用，仍須完整會話校驗。
"""
from pathlib import Path

from fastapi.testclient import TestClient

import app


def _client(database: Path) -> TestClient:
    return TestClient(app.create_app(database), client=("127.0.0.1", 41000))


def _login_token(client: TestClient) -> str:
    response = client.post("/api/auth/login",
                           json={"username": "demo", "password": "demo"})
    assert response.status_code == 200
    return response.json()["token"]


def test_grantflow_token_header_authenticates_without_authorization(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    token = _login_token(client)
    response = client.get("/api/auth/me", headers={"X-GrantFlow-Token": token})
    assert response.status_code == 200
    assert response.json()["account_id"] == "demo"
    assert client.get("/api/cases", headers={"X-GrantFlow-Token": token}).status_code == 200


def test_grantflow_token_header_overrides_injected_authorization(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    token = _login_token(client)
    # 模擬閘道注入的無效 Authorization：自訂頭優先，不再被頂掉。
    headers = {"Authorization": "Bearer gateway-injected-token",
               "X-GrantFlow-Token": token}
    assert client.get("/api/auth/me", headers=headers).status_code == 200
    assert client.get("/api/cases", headers=headers).status_code == 200


def test_invalid_grantflow_token_header_fails_closed(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    token = _login_token(client)
    # 自訂頭無效時直接 401，不回退到被覆寫的 Authorization（fail closed）。
    headers = {"Authorization": f"Bearer {token}",
               "X-GrantFlow-Token": "bad-token"}
    assert client.get("/api/auth/me", headers=headers).status_code == 401


def test_disabled_account_via_grantflow_token_header_is_rejected(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    token = _login_token(client)
    headers = {"X-GrantFlow-Token": token}
    assert client.get("/api/auth/me", headers=headers).status_code == 200

    # 自訂頭不得繞過賬號停用即時生效（與 Authorization 完全相同校驗）。
    client.app.state.auth.set_disabled("demo", disabled=True)
    assert client.get("/api/auth/me", headers=headers).status_code in (401, 403)
    client.app.state.auth.set_disabled("demo", disabled=False)
    fresh = _login_token(client)
    assert client.get("/api/auth/me",
                      headers={"X-GrantFlow-Token": fresh}).status_code == 200


def test_frontend_sends_grantflow_token_header():
    source = (Path(__file__).resolve().parents[1] / "web" / "app.js").read_text(encoding="utf-8")
    assert 'headers["X-GrantFlow-Token"] = token' in source
    # 審計導出的獨立 fetch 也須攜帶，避免代理環境下 401。
    assert source.count('headers["X-GrantFlow-Token"] = token') >= 2
