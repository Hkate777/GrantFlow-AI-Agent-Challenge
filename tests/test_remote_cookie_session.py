"""遠端模式口令登入的 Cookie 會話相容：代理覆寫 Authorization 時仍可維持登入態。"""
import pytest
from fastapi.testclient import TestClient

import app


def test_remote_login_issues_cookie_session(tmp_path, monkeypatch):
    monkeypatch.setenv("GRANTFLOW_HOST", "0.0.0.0")
    monkeypatch.setenv("GRANTFLOW_ALLOW_LOCAL_LOGIN", "1")
    monkeypatch.setenv("GRANTFLOW_BOOTSTRAP_PASSWORD", "test-pass-123")
    client = TestClient(app.create_app(tmp_path / "cases.sqlite3"),
                        client=("127.0.0.1", 41000))
    response = client.post("/api/auth/login",
                           json={"username": "admin", "password": "test-pass-123"})
    assert response.status_code == 200
    assert response.json()["token"]

    cookies = {name: value for name, value in response.cookies.items()}
    assert app.SESSION_COOKIE in cookies
    assert app.CSRF_COOKIE in cookies

    # 模擬代理覆寫 Authorization、且不帶自訂頭：僅靠 Cookie 會話仍可讀取工作台。
    browser = TestClient(client.app, client=("127.0.0.1", 41001))
    browser.cookies.set(app.SESSION_COOKIE, cookies[app.SESSION_COOKIE])
    headers = {"Authorization": "Bearer gateway-injected"}
    assert browser.get("/api/auth/me", headers=headers).status_code == 200
    assert browser.get("/api/cases", headers=headers).status_code == 200


def test_remote_cookie_write_requires_csrf(tmp_path, monkeypatch):
    monkeypatch.setenv("GRANTFLOW_HOST", "0.0.0.0")
    monkeypatch.setenv("GRANTFLOW_ALLOW_LOCAL_LOGIN", "1")
    monkeypatch.setenv("GRANTFLOW_BOOTSTRAP_PASSWORD", "test-pass-123")
    client = TestClient(app.create_app(tmp_path / "cases.sqlite3"),
                        client=("127.0.0.1", 41000))
    response = client.post("/api/auth/login",
                           json={"username": "admin", "password": "test-pass-123"})
    cookies = dict(response.cookies)
    browser = TestClient(client.app, client=("127.0.0.1", 41001))
    browser.cookies.set(app.SESSION_COOKIE, cookies[app.SESSION_COOKIE])
    browser.cookies.set(app.CSRF_COOKIE, cookies[app.CSRF_COOKIE])
    headers = {"Authorization": "Bearer gateway-injected"}
    denied = browser.post("/api/demo", headers=headers, json={})
    assert denied.status_code == 403
    assert "CSRF" in denied.json()["detail"]
    allowed = browser.post("/api/demo", headers={
        **headers, "X-CSRF-Token": cookies[app.CSRF_COOKIE]}, json={})
    assert allowed.status_code != 403 or "CSRF" not in allowed.text


def test_local_login_keeps_bearer_only_contract(tmp_path, monkeypatch):
    monkeypatch.delenv("GRANTFLOW_ALLOW_LOCAL_LOGIN", raising=False)
    client = TestClient(app.create_app(tmp_path / "cases.sqlite3"),
                        client=("127.0.0.1", 41000))
    response = client.post("/api/auth/login",
                           json={"username": "demo", "password": "demo"})
    assert response.status_code == 200
    assert response.json()["token"]
    assert app.SESSION_COOKIE not in response.cookies


def test_remote_cookie_logout_revokes_session(tmp_path, monkeypatch):
    monkeypatch.setenv("GRANTFLOW_HOST", "0.0.0.0")
    monkeypatch.setenv("GRANTFLOW_ALLOW_LOCAL_LOGIN", "1")
    monkeypatch.setenv("GRANTFLOW_BOOTSTRAP_PASSWORD", "test-pass-123")
    client = TestClient(app.create_app(tmp_path / "cases.sqlite3"),
                        client=("127.0.0.1", 41000))
    response = client.post("/api/auth/login",
                           json={"username": "admin", "password": "test-pass-123"})
    cookies = dict(response.cookies)
    browser = TestClient(client.app, client=("127.0.0.1", 41001))
    browser.cookies.set(app.SESSION_COOKIE, cookies[app.SESSION_COOKIE])
    browser.cookies.set(app.CSRF_COOKIE, cookies[app.CSRF_COOKIE])
    headers = {"Authorization": "Bearer gateway-injected",
               "X-CSRF-Token": cookies[app.CSRF_COOKIE]}
    assert browser.post("/auth/logout", headers=headers).status_code == 204
    # RBAC 會話仍以 Cookie 為準：撤銷後不得再以舊 Cookie 進入需授權介面。
    assert client.app.state.sessions.resolve(cookies[app.SESSION_COOKIE]) is None
