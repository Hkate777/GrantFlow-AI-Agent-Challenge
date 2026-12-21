"""P2/P3 回歸：里程碑撥款非負、禁 NaN/inf，以及單筆不超核准額度。

PoC：核准 50 萬錄入 -50 萬與 +80 萬兩筆，合計 30 萬可通過舊的合計校驗，
但單筆 80 萬遠超核准。本檔覆蓋 API 422、舊資料路徑 ValueError、單筆攔截與正常分期。
"""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app
from conftest import ROLE_AUTH
from kkg.models import Milestone  # noqa: E402
from kkg.workspace import Workspace  # noqa: E402
from test_tracking_fixes import _approved_case, _client, _metadata, _project  # noqa: E402


def _raw_put(client, url, project, headers):
    """以原始 JSON 位元組送 body，讓服務端 json.loads 接收 NaN/Infinity 字面量。

    TestClient 的 httpx 在客戶端序列化即拒絕非有限浮點（allow_nan=False），
    故必須繞過 json= 參數，自行 dumps(allow_nan=True) 後以 content= 傳送。
    """
    body = json.dumps(project, allow_nan=True).encode("utf-8")
    merged = {**headers, "Content-Type": "application/json"}
    return client.put(url, content=body, headers=merged)


def test_negative_milestone_releases_422(tmp_path: Path):
    """API 層：負的 funding_release 由 Field(ge=0) 提前回 422。"""
    client = _client(tmp_path / "cases.sqlite3")
    case, _ = _approved_case(client, tmp_path)
    revision = client.get(f"/api/cases/{case['id']}").json()["revision"]
    project = _project(revision, milestones=[
        {"name": "負撥款", "due": "2027-01-15", "status": "pending", "funding_release": -500000},
    ], payments=[])
    response = client.put(f"/api/cases/{case['id']}/project", json=project,
                          headers=ROLE_AUTH["finance"])
    assert response.status_code == 422


@pytest.mark.parametrize("field,value", [
    ("funding_release", float("nan")),
    ("funding_release", float("inf")),
    ("funding_release", float("-inf")),
])
def test_nonfinite_funding_release_releases_422(tmp_path: Path, field, value):
    """NaN/inf 的撥款須被 allow_inf_nan=False 攔截，不得穿透成端點 500。"""
    client = _client(tmp_path / "cases.sqlite3")
    case, _ = _approved_case(client, tmp_path)
    revision = client.get(f"/api/cases/{case['id']}").json()["revision"]
    milestone = {"name": "異常撥款", "due": "2027-01-15", "status": "pending"}
    milestone[field] = value
    project = _project(revision, milestones=[milestone], payments=[])
    response = _raw_put(client, f"/api/cases/{case['id']}/project", project, ROLE_AUTH["finance"])
    assert response.status_code == 422


@pytest.mark.parametrize("field,value", [
    ("amount", -1.0),
    ("amount", float("nan")),
    ("paid_amount", float("inf")),
])
def test_nonfinite_payment_amounts_release_422(tmp_path: Path, field, value):
    """付款金額與實付金額同步禁負與禁非有限值。"""
    client = _client(tmp_path / "cases.sqlite3")
    case, _ = _approved_case(client, tmp_path)
    revision = client.get(f"/api/cases/{case['id']}").json()["revision"]
    payment = {"name": "首期", "due": "2027-01-20", "amount": 60000,
               "paid_amount": 0, "paid_at": ""}
    payment[field] = value
    project = _project(revision, payments=[payment])
    response = _raw_put(client, f"/api/cases/{case['id']}/project", project, ROLE_AUTH["finance"])
    assert response.status_code == 422


def test_legacy_negative_milestone_raises_value_error():
    """舊資料路徑：直接構造 Milestone 時 __post_init__ 拒絕負數與非有限值。"""
    for value in (-1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="有限的非負"):
            Milestone("舊資料", "2027-01-15", "pending", value)


def test_offsetting_negative_positive_is_rejected(tmp_path: Path, monkeypatch):
    """PoC：合計未超核准但單筆超額 → workspace 單筆校驗拒絕，錯誤含超核准提示。

    直接使用已簽發個案的工作台，並以規避 __post_init__ 的舊資料物件注入 _project，
    模擬「負值已存在於舊資料、 bypass API 層 ge=0」的路徑，驗證第二道防線。
    """
    client = _client(tmp_path / "cases.sqlite3")
    case, _ = _approved_case(client, tmp_path)
    workspace: Workspace = client.app.state.workspace
    detail = workspace.get(case["id"], viewer=None, grants=None)[0]
    approved = _metadata()["fields"]["budget"]

    # 以 __new__ 規避 Milestone.__post_init__，偽造舊資料的負值里程碑。
    negative = Milestone.__new__(Milestone)
    negative.name, negative.due, negative.status, negative.funding_release = (
        "抵扣", "2027-01-15", "pending", float(-approved))
    spike = Milestone.__new__(Milestone)
    spike.name, spike.due, spike.status, spike.funding_release = (
        "暴衝", "2027-06-30", "pending", float(approved + 10))

    def _legacy_project(data):
        return ([negative, spike], [], [])

    monkeypatch.setattr("kkg.workspace._project", _legacy_project)
    with pytest.raises(ValueError, match="超出核准額度"):
        workspace.track(case["id"], detail["revision"], "財務經辦", _project(detail["revision"]))


def test_normal_installments_still_accepted(tmp_path: Path):
    """正常分期（合計與單筆皆未超核准）照舊通過，無回歸。"""
    client = _client(tmp_path / "cases.sqlite3")
    case, _ = _approved_case(client, tmp_path)
    revision = client.get(f"/api/cases/{case['id']}").json()["revision"]
    project = _project(revision, payments=[
        {"name": "首期", "due": "2027-01-20", "amount": 60000, "paid_amount": 0, "paid_at": ""},
        {"name": "尾期", "due": "2027-06-20", "amount": 60000, "paid_amount": 0, "paid_at": ""},
    ])
    response = client.put(f"/api/cases/{case['id']}/project", json=project,
                          headers=ROLE_AUTH["finance"])
    assert response.status_code == 200, response.text
