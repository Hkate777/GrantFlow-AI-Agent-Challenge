"""P0-10 跨頁狀態一致回歸：批次發現按計劃全集計算。

缺陷（修復前）：`/api/cases?limit=&offset=` 只對「當前頁」的個案做跨案查重，
於是同一宗個案在某一頁顯示「待簽發」、在詳情或另一頁卻顯示「待人工覆核」。
本檔固定驗收標準：任一頁、詳情與評審包對同一案的狀態與阻塞項必須相同。
"""
import base64
import json

from fastapi.testclient import TestClient

import app
from conftest import ROLE_AUTH


def _headers(user, password="demo"):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _client(path):
    client = TestClient(app.create_app(path), client=("127.0.0.1", 41000))
    client.headers.update(_headers("demo"))
    return client


def _metadata(app_id):
    """三宗申請共用同一個聯絡電郵 → 觸發跨申請查重（duplicate）。"""
    return {"app_id": app_id, "program_id": "HK-ACC-2027", "title": f"Project {app_id}",
            "applicant": f"Team {app_id}", "email": "shared@example.test", "team": ["Team lead"],
            "fields": {"org_type": "university", "contact": "Team lead",
                       "email": "shared@example.test", "budget": 120000, "duration_m": 6}}


def _files():
    return [("files", ("proposal.txt", b"requested_budget: 120000 HKD", "text/plain")),
            ("files", ("budget.csv", b"item,amount\nMaterials,120000\n", "text/csv")),
            ("files", ("cv.txt", b"Team lead biography.", "text/plain"))]


def _criteria(client):
    program = next(item for item in client.get("/api/programs").json()
                   if item["program_id"] == "HK-ACC-2027")
    return {item["name"]: item["max_score"] for item in program["criteria"]}


def _assign_two_reviewers(client, case):
    for reviewer_id in ("reviewer_demo", "reviewer2_demo"):
        detail = client.get(f"/api/cases/{case['id']}").json()
        response = client.post(f"/api/cases/{case['id']}/assignments", json={
            "revision": detail["revision"], "reviewer_id": reviewer_id})
        assert response.status_code == 200, response.text


def _score_two_reviewers(client, case):
    """經批量評分通道補齊兩名評審的有效評分（本機演示模式）。"""
    detail = client.get(f"/api/cases/{case['id']}").json()
    response = client.put(f"/api/cases/{case['id']}/scores", json={
        "revision": detail["revision"],
        "scores": [{"reviewer": f"Reviewer {letter}", "criteria": _criteria(client), "comment": "ok."}
                   for letter in ("A", "B")]}, headers=ROLE_AUTH["reviewer"])
    assert response.status_code == 200, response.text
    return response.json()


def _prepare_three_duplicates(tmp_path):
    """三宗同電郵個案、各兩位評審滿分：單獨看是「待簽發」，跨案看應為「待人工覆核」。"""
    client = _client(tmp_path / "cases.sqlite3")
    cases = []
    for index in range(3):
        case = client.post("/api/cases", data={"metadata": json.dumps(_metadata(f"DUP-{index}"))},
                           files=_files()).json()
        _assign_two_reviewers(client, case)
        _score_two_reviewers(client, case)
        cases.append(case)
    return client, cases


def test_list_status_matches_detail_across_page_boundary(tmp_path):
    client, cases = _prepare_three_duplicates(tmp_path)
    ids = [case["id"] for case in cases]
    detail = {case_id: client.get(f"/api/cases/{case_id}").json()["assessment"] for case_id in ids}
    # 前提：三宗個案互相查重 → 詳情一律帶 needs_review 且含 duplicate 發現。
    for assessment in detail.values():
        assert "needs_review" in assessment["holds"], assessment["holds"]
    for case in cases:
        findings = client.get(f"/api/cases/{case['id']}").json()["findings"]
        assert any(row["finding_type"] == "duplicate" for row in findings)

    first = client.get("/api/cases", params={"limit": 2, "offset": 0}).json()
    second = client.get("/api/cases", params={"limit": 2, "offset": 2}).json()
    assert first["total"] == 3 and second["total"] == 3
    listed = {item["id"]: item for item in first["items"] + second["items"]}
    assert set(listed) == set(ids)
    mismatched = {case_id: (item["status"], detail[case_id]["status"])
                  for case_id, item in listed.items() if item["status"] != detail[case_id]["status"]}
    assert not mismatched, f"列表與詳情狀態不一致：{mismatched}"
    # 阻塞項集合同樣一致：列表項現在回傳 holds，可與詳情逐項比對（不只 holds[0]）。
    for case_id, item in listed.items():
        assert set(item["holds"]) == set(detail[case_id]["holds"]), case_id


def test_full_list_matches_detail(tmp_path):
    client, cases = _prepare_three_duplicates(tmp_path)
    full = client.get("/api/cases").json()                      # 舊形狀：純陣列
    for item in full:
        assert item["status"] == client.get(f"/api/cases/{item['id']}").json()["assessment"]["status"]


def test_reviewer_list_consistency_after_assignment(tmp_path):
    """評審視圖也走同一份批次發現：列表狀態＝詳情狀態（且仍為盲評投影）。"""
    client, cases = _prepare_three_duplicates(tmp_path)
    reviewer = _headers("reviewer_demo")
    for case in cases:
        listed = client.get("/api/cases", headers=reviewer).json()
        mine = [item for item in listed if item["id"] == case["id"]]
        if not mine:
            continue                                            # 本輪未指派則不可見（P0-03）
        detail = client.get(f"/api/cases/{case['id']}", headers=reviewer).json()
        assert mine[0]["status"] == detail["assessment"]["status"]
        assert "weighted_total" not in mine[0]
