"""P0-06 回歸：機構登入、服務端操作者、賬戶停用即時生效、導出需認證。"""
import base64
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app


def _client(path, auth=("demo", "demo")):
    client = TestClient(app.create_app(path), client=("127.0.0.1", 41000))
    if auth:
        token = base64.b64encode(":".join(auth).encode()).decode()
        client.headers["Authorization"] = f"Basic {token}"
    return client


def _metadata(app_id="AUTH-1"):
    return {"app_id": app_id, "program_id": "HK-ACC-2027", "title": "Fixture project",
            "applicant": "Fixture team", "email": "test@example.test", "team": ["Team lead"],
            "fields": {"org_type": "university", "contact": "Team lead", "email": "test@example.test",
                       "budget": 120000, "duration_m": 6}}


def _files():
    return [("files", ("proposal.txt", b"requested_budget: 120000 HKD", "text/plain")),
            ("files", ("budget.csv", b"item,amount\nMaterials,120000\n", "text/csv")),
            ("files", ("cv.txt", b"Team lead biography.", "text/plain"))]


def _basic(user, password):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def test_api_requires_credentials_without_any_header(tmp_path):
    client = _client(tmp_path / "cases.sqlite3", auth=None)
    assert client.get("/api/cases").status_code == 401
    assert client.get("/api/cases").headers["www-authenticate"].startswith("Basic")
    # 登錄頁與靜態資源公開，供瀏覽器進入登入流程。
    assert client.get("/").status_code == 200


def test_wrong_password_rejected_correct_account_accepted(tmp_path):
    database = tmp_path / "cases.sqlite3"
    bad = _client(database, auth=("demo", "wrong-password"))
    assert bad.get("/api/cases").status_code == 401
    ok = _client(database)
    assert ok.get("/api/cases").status_code == 200


def test_login_endpoint_returns_bearer_session(tmp_path):
    client = _client(tmp_path / "cases.sqlite3", auth=None)
    response = client.post("/api/auth/login",
                           json={"username": "demo", "password": "demo"})
    assert response.status_code == 200
    token = response.json()["token"]

    bearer = {"Authorization": f"Bearer {token}"}
    me = client.get("/api/auth/me", headers=bearer)
    assert me.status_code == 200
    assert me.json()["account_id"] == "demo"

    # Bearer 會話可用於業務 API，亦受停用/撤銷約束（下一測試）。
    assert client.get("/api/cases", headers=bearer).status_code == 200


def test_disabled_account_is_rejected_immediately(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    login = client.post("/api/auth/login", json={"username": "demo", "password": "demo"})
    assert login.status_code == 200
    bearer = {"Authorization": f"Bearer {login.json()['token']}"}
    assert client.get("/api/auth/me", headers=bearer).json()["account_id"] == "demo"

    # 停用 demo 賬號（經 AuthStore 直接管，等價管理員操作）——Bearer 與 Basic 均即時失效。
    auth_store = client.app.state.auth
    auth_store.set_disabled("demo", disabled=True)

    assert client.get("/api/auth/me", headers=bearer).status_code == 401
    basic = _client(tmp_path / "cases.sqlite3", auth=("demo", "demo"))
    assert basic.get("/api/cases").status_code == 403   # 停用 → 403（非 401）

    # 恢復後可再次訪問。
    auth_store.set_disabled("demo", disabled=False)
    assert basic.get("/api/cases").status_code == 200


def test_audit_events_bind_server_identity_not_client_actor(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    response = client.post("/api/cases", data={"metadata": json.dumps(_metadata())},
                           files=[("files", ("proposal.txt", b"requested_budget: 120000 HKD",
                                             "text/plain")),
                                  ("files", ("budget.csv", b"item,amount\nMaterials,120000\n",
                                             "text/csv")),
                                  ("files", ("cv.txt", b"Team lead biography.", "text/plain"))])
    case = response.json()
    criteria = {item["name"]: item["max_score"] for item in
                next(program["criteria"] for program in client.get("/api/programs").json()
                     if program["program_id"] == case["program_id"])}
    from conftest import ROLE_AUTH
    # 批量評分通道要求本案指派（admin 例外）：先由經辦（demo）指派該評審，
    # 評分事件才會綁定「評審員（演示）」的服務端身份。
    assigned = client.post(f"/api/cases/{case['id']}/assignments", json={
        "revision": case["revision"], "reviewer_id": "reviewer_demo"})
    assert assigned.status_code == 200, assigned.text
    scored = client.put(f"/api/cases/{case['id']}/scores", json={
        "revision": assigned.json()["revision"],
        "scores": [{"reviewer": "Reviewer A", "criteria": criteria, "comment": "ok."}],
        "actor": "前端偽造身份",   # P0-06：此值必須被忽略
    }, headers=ROLE_AUTH["reviewer"]).json()
    # 事件的操作者是服務端身份（demo 賬號的顯示名），而非請求體自填值。
    # P0-07：評分事件綁定 reviewer 服務端身份（評分=評審職責）。
    assert scored["audit"][-1]["actor"] == "評審員（演示）"
    assert scored["audit"][-1]["actor"] != "前端偽造身份"
    # me 端點確認服務端身份。
    assert client.get("/api/auth/me").json()["account_id"] == "demo"


def test_downloads_require_authentication(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    response = client.post("/api/cases", data={"metadata": json.dumps(_metadata())},
                           files=[("files", ("proposal.txt", b"requested_budget: 120000 HKD",
                                             "text/plain")),
                                  ("files", ("budget.csv", b"item,amount\nMaterials,120000\n",
                                             "text/csv")),
                                  ("files", ("cv.txt", b"Team lead biography.", "text/plain"))])
    case = response.json()
    anonymous = TestClient(app.create_app(tmp_path / "cases.sqlite3"),
                           client=("127.0.0.1", 41000))
    assert anonymous.get(f"/api/cases/{case['id']}/pack").status_code == 401
    assert anonymous.get(f"/api/cases/{case['id']}/report").status_code == 401
    assert client.get(f"/api/cases/{case['id']}/pack").status_code == 200


def test_non_admin_cannot_disable_accounts(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    response = client.post("/api/auth/disable", json={"username": "admin"})
    assert response.status_code == 403


def test_logout_revokes_bearer_session_immediately(tmp_path):
    """登出兑現：撤銷後同一 token 即時失效，無法再取用業務 API。"""
    client = _client(tmp_path / "cases.sqlite3", auth=None)
    login = client.post("/api/auth/login", json={"username": "demo", "password": "demo"})
    token = login.json()["token"]
    bearer = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/auth/me", headers=bearer).status_code == 200

    logout = client.post("/api/auth/logout", headers=bearer)
    assert logout.status_code == 200
    assert logout.json()["session_revoked"] is True
    assert logout.json()["auth_method"] == "bearer"

    # 撤銷後同一 token 立即 401；其他會話不受影響。
    assert client.get("/api/auth/me", headers=bearer).status_code == 401
    assert client.get("/api/cases", headers=bearer).status_code == 401
    other = client.post("/api/auth/login", json={"username": "demo", "password": "demo"}).json()["token"]
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {other}"}).status_code == 200


def test_logout_with_basic_reports_no_server_session(tmp_path):
    """Basic 無服務端會話可撤，如實回報，避免虛假的「已安全登出」。"""
    client = _client(tmp_path / "cases.sqlite3")
    logout = client.post("/api/auth/logout")
    assert logout.status_code == 200
    assert logout.json()["session_revoked"] is False
    assert logout.json()["auth_method"] == "basic"


def test_me_reports_auth_method(tmp_path):
    client = _client(tmp_path / "cases.sqlite3", auth=None)
    basic = _client(tmp_path / "cases.sqlite3")
    assert basic.get("/api/auth/me").json()["auth_method"] == "basic"
    token = client.post("/api/auth/login",
                        json={"username": "demo", "password": "demo"}).json()["token"]
    bearer_me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).json()
    assert bearer_me["auth_method"] == "bearer"
    assert "expires_in_hours" in client.post(
        "/api/auth/login", json={"username": "demo", "password": "demo"}).json()
