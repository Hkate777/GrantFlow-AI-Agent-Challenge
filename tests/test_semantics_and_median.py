"""P4 回歸：補件清空評分後重置指派狀態；anomaly_scan 標準中位數口徑。

兩項皆為語義／統計口徑修正，不改端點契約與评分算法本身。
"""
import base64
import json

from fastapi.testclient import TestClient

import app
from conftest import ROLE_AUTH
from kkg.extract import anomaly_scan  # noqa: E402
from kkg.models import Application  # noqa: E402
from test_assignments import _assign, _client, _criteria, _declare_and_score, _metadata, _files  # noqa: E402,F401


def _headers(user, password="demo"):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _one_recused(client, case):
    """讓 reviewer2 申報利益衝突迴避（status=recused），reviewer1 保持已提交。"""
    detail = client.get(f"/api/cases/{case['id']}").json()
    resp = client.post(f"/api/cases/{case['id']}/conflict", json={
        "revision": detail["revision"], "has_conflict": True, "note": "迴避測試"},
        headers=_headers("reviewer2_demo"))
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_amend_resets_submitted_assignments_but_keeps_recused(tmp_path):
    """補件清空評分：非 recused 指派重置為 declared，recused 不變，審計含重評提示。"""
    client = _client(tmp_path / "cases.sqlite3")
    result = client.post("/api/cases", data={"metadata": json.dumps(_metadata("AMEND-1"))},
                         files=_files())
    assert result.status_code == 201, result.text
    case = result.json()
    _assign(client, case, "reviewer_demo")
    _assign(client, case, "reviewer2_demo")

    # reviewer1 申報無衝突並提交評分 → status=submitted, scores 有 1 行。
    first = _declare_and_score(client, case, ROLE_AUTH["reviewer"])
    assert first.status_code == 200, first.text
    detail = client.get(f"/api/cases/{case['id']}").json()
    assert [row["status"] for row in detail["assignments"]] == ["submitted", "assigned"]
    assert len(detail["scores"]) == 1

    # reviewer2 申報利益衝突 → status=recused。
    _one_recused(client, case)

    # 經辦補件：metadata 需保留原 app_id/program，附件給一份有效檔。
    route = f"/api/cases/{case['id']}"
    current = client.get(route).json()
    amended = client.put(route + "/materials", data={
        "revision": current["revision"], "actor": "Officer",
        "metadata": json.dumps(_metadata("AMEND-1"))},
        files=[("files", ("supplement.txt", b"Extra clarifying material.", "text/plain"))])
    assert amended.status_code == 200, amended.text
    after = amended.json()

    assert after["scores"] == []
    statuses = {row["reviewer_id"]: row["status"] for row in after["assignments"]}
    assert statuses["reviewer_demo"] == "declared"    # 原 submitted → 重置
    assert statuses["reviewer2_demo"] == "recused"    # 迴避保持不變

    materials_events = [e for e in after["audit"] if e["action"] == "materials_updated"]
    assert materials_events and "評分已清空，需重新提交" in materials_events[-1]["detail"]


def _application(app_id, budget):
    return Application(app_id, "demo", "社區閲讀計劃", "社區團隊",
                       email="team@example.org", team=["陳小姐"],
                       fields={"budget": budget}, docs=[])


def test_anomaly_scan_even_sample_uses_standard_median():
    """偶數樣本：舊版取上中位（median=10）不判離羣，標準中位數（median=5）應判 50 離羣。"""
    apps = [_application(f"APP-{i}", amount) for i, amount in enumerate((0, 0, 10, 50))]
    findings = anomaly_scan(apps)
    assert [f.application_ids for f in findings] == [["APP-3"]]
    # 中位數顯示值為標準中位數 5（舊版會顯示 10）。
    assert "5" in findings[0].message


def test_anomaly_scan_odd_sample_unchanged():
    """奇數樣本中位數口徑不變，離羣判定穩定。"""
    apps = [_application(f"APP-{i}", amount) for i, amount in enumerate((0, 0, 10, 50, 60))]
    findings = anomaly_scan(apps)
    # 奇數：median=10，dev=[10,10,0,40,50] 中位=10，mad=10，5*mad=50，無 |x-10|>50 → 無離羣。
    assert findings == []
