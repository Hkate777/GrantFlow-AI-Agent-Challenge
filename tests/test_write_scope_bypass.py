"""個案級授權寫穿回歸：讀取的可見性閘門必須同時約束所有寫端點。

此前 ``workspace._edit()`` 直接 ``store.get(case_id)`` 不帶 viewer/grants，
寫端點亦未接 ``_scope_args()``，令「已指派但白名單不給看」的評委雖然讀個案
得 404，卻仍能申報衝突與提交評分。本檔以真實 HTTP 端到端重現並堵塞該路徑，
同時確認正常路徑（可見且獲指派）未被過度收緊。
"""
import base64
import json

from fastapi.testclient import TestClient

import app
from conftest import make_admin
from kkg.serve import RuntimeConfig
from test_assignments import _criteria, _files, _metadata


def _headers(user, password="demo") -> dict:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _client(tmp_path) -> TestClient:
    runtime = RuntimeConfig(host="127.0.0.1", allowed_hosts=("testserver",), case_scope=True)
    client = TestClient(app.create_app(str(tmp_path / "cases.sqlite3"), runtime=runtime),
                        client=("127.0.0.1", 41000))
    client.headers.update(_headers("demo"))
    return client


def _submit(client: TestClient, app_id: str) -> dict:
    response = client.post("/api/cases", data={"metadata": json.dumps(_metadata(app_id))},
                           files=_files())
    assert response.status_code == 201, response.text
    return response.json()


def _grant(client: TestClient, admin: dict, grants: dict) -> None:
    response = client.put("/api/access/grants", json={"grants": grants}, headers=admin)
    assert response.status_code == 200, response.text
    assert response.json()["enabled"] is True


def test_assigned_but_unlisted_reviewer_cannot_write_hidden_case(tmp_path):
    """PoC：白名單只給評委看 A；經辦把 B 指派給評委；讀 B 被擋，寫 B 亦須被擋。"""
    client = _client(tmp_path)
    c1 = _submit(client, "WSCOPE-A")
    c2 = _submit(client, "WSCOPE-B")
    admin = make_admin(client)
    # 經辦可見 A、B；reviewer_demo 只可見 A。兩張表彼此獨立。
    _grant(client, admin, {"demo": [c1["id"], c2["id"]], "reviewer_demo": [c1["id"]]})
    # 經辦把 B 指派給 reviewer_demo，製造「已指派但白名單不給看」的現實狀態。
    assigned = client.post(f"/api/cases/{c2['id']}/assignments",
                           json={"reviewer_id": "reviewer_demo", "revision": c2["revision"]})
    assert assigned.status_code == 200, assigned.text
    revision = assigned.json()["revision"]

    # 讀 B → 404（原本已擋住）。
    assert client.get(f"/api/cases/{c2['id']}", headers=_headers("reviewer_demo")).status_code == 404
    # 寫 B → 從前 200 寫穿，現在必須與讀路徑一致回 404。
    conflict = client.post(f"/api/cases/{c2['id']}/conflict",
                           json={"revision": revision, "has_conflict": False},
                           headers=_headers("reviewer_demo"))
    assert conflict.status_code == 404, conflict.text
    score = client.post(f"/api/cases/{c2['id']}/scores",
                        json={"revision": revision, "criteria": _criteria(client, c2)},
                        headers=_headers("reviewer_demo"))
    assert score.status_code == 404, score.text
    # 由管理員讀回確認未被寫穿：評分仍空、指派仍停留在 assigned。
    after = client.get(f"/api/cases/{c2['id']}", headers=admin).json()
    assert after["scores"] == []
    assert after["assignments"][0]["status"] == "assigned"


def test_every_write_endpoint_honours_case_visibility(tmp_path):
    """空白單（除管理員外無人可見）時，全部寫端點一律回 404。"""
    client = _client(tmp_path)
    case = _submit(client, "WSCOPE-ALL")
    admin = make_admin(client)
    _grant(client, admin, {})
    detail = client.get(f"/api/cases/{case['id']}", headers=admin).json()
    revision = detail["revision"]
    crit = _criteria(client, case)
    base = f"/api/cases/{case['id']}"

    # (方法, 後綴, JSON body, 身份)：身份角色正確但個案不可見。
    checks = [
        ("put", "/scores", {"revision": revision,
                            "scores": [{"reviewer": "X", "criteria": crit}]},
         _headers("reviewer_demo")),
        ("post", "/scores", {"revision": revision, "criteria": crit},
         _headers("reviewer_demo")),
        ("post", "/assignments", {"revision": revision, "reviewer_id": "reviewer_demo"},
         _headers("demo")),
        ("post", "/conflict", {"revision": revision, "has_conflict": False},
         _headers("reviewer_demo")),
        ("post", "/resolution", {"revision": revision, "actor": "經辦", "reason": "r"},
         _headers("demo")),
        ("post", "/decision", {"revision": revision, "actor": "主管", "reason": "r",
                               "outcome": "approved"}, _headers("approver_demo")),
        ("put", "/project", {"revision": revision, "actor": "財務", "milestones": [],
                             "periodic_reports": [], "disbursements": []},
         _headers("finance_demo")),
    ]
    for method, suffix, body, headers in checks:
        response = getattr(client, method)(base + suffix, json=body, headers=headers)
        assert response.status_code == 404, f"{method.upper()} {suffix}: {response.text}"

    # amend 用 multipart，單獨驗證。
    amended = client.put(
        base + "/materials",
        data={"metadata": json.dumps(_metadata("WSCOPE-ALL")), "revision": str(revision)},
        files=[("files", ("p.txt", b"x", "text/plain"))],
        headers=_headers("demo"))
    assert amended.status_code == 404, amended.text

    # 全部寫都被擋：版本與內容不變。
    after = client.get(base, headers=admin).json()
    assert after["revision"] == revision
    assert after["scores"] == []
    assert after["assignments"] == []


def test_receipt_endpoint_honours_case_visibility(tmp_path):
    """收件回執含申請人 PII，讀取可見性閘門必須同樣約束它（json 與 text 兩種格式）。

    此前 receipt 端點直接 ``workspace.get(case_id)`` 漏傳 viewer/grants，在空白單下
    operator/approver/finance 仍可取得完整回執，與相鄰的 report/pack/traceability
    端點行為不一致，構成 PII 洩漏。
    """
    client = _client(tmp_path)
    case = _submit(client, "WSCOPE-RECEIPT")
    admin = make_admin(client)
    _grant(client, admin, {})  # 空白單：除管理員外無人可見任何個案
    base = f"/api/cases/{case['id']}/receipt"

    # 對照組：管理員可見，回執正常回 200。
    assert client.get(base, headers=admin).status_code == 200
    assert client.get(base + "?format=text", headers=admin).status_code == 200

    # 角色正確但個案不可見：幾種格式都須與其他讀端點一致回 404，不得洩漏 PII。
    for user in ("demo", "approver_demo", "finance_demo"):
        for suffix in ("", "?format=text"):
            response = client.get(base + suffix, headers=_headers(user))
            assert response.status_code == 404, f"{user}{suffix}: {response.text}"
            assert "applicant" not in response.text


def test_visible_and_assigned_reviewer_can_still_write(tmp_path):
    """白名單放行且獲指派：評審的正常申報與評分路徑不受影響。"""
    client = _client(tmp_path)
    case = _submit(client, "WSCOPE-OK")
    admin = make_admin(client)
    _grant(client, admin, {"demo": [case["id"]], "reviewer_demo": [case["id"]]})
    assigned = client.post(f"/api/cases/{case['id']}/assignments",
                           json={"reviewer_id": "reviewer_demo", "revision": case["revision"]})
    assert assigned.status_code == 200, assigned.text
    conflict = client.post(f"/api/cases/{case['id']}/conflict",
                           json={"revision": assigned.json()["revision"], "has_conflict": False},
                           headers=_headers("reviewer_demo"))
    assert conflict.status_code == 200, conflict.text
    score = client.post(f"/api/cases/{case['id']}/scores",
                        json={"revision": conflict.json()["revision"],
                              "criteria": _criteria(client, case)},
                        headers=_headers("reviewer_demo"))
    assert score.status_code == 200, score.text


def test_visible_but_unassigned_reviewer_still_cannot_write(tmp_path):
    """白名單放行但未獲指派：可讀而不可寫，既有「須被指派」閘門保留。"""
    client = _client(tmp_path)
    case = _submit(client, "WSCOPE-UNASSIGNED")
    admin = make_admin(client)
    _grant(client, admin, {"reviewer_demo": [case["id"]]})
    # 兩線語義統一（2026-12-04 合併裁定）：P0-03 指派閘恆開——白名單只決定
    # 可見性，未獲指派者連讀取也 403（最小授權），寫側申報仍 422。
    assert client.get(f"/api/cases/{case['id']}",
                      headers=_headers("reviewer_demo")).status_code == 403
    # 未獲指派 → 申報仍被既有工作流擋住（422），不是放行。
    conflict = client.post(f"/api/cases/{case['id']}/conflict",
                           json={"revision": case["revision"], "has_conflict": False},
                           headers=_headers("reviewer_demo"))
    assert conflict.status_code == 422, conflict.text


def test_notice_endpoints_honour_case_visibility(tmp_path):
    """通知體系的讀寫端點必須與個案詳情共用個案級白名單閘門。

    企業信任線的通知端點（12-02）只做計劃級授權，與 11-23 的個案白名單
    未交叉接線：空白單下經辦仍可讀通知草稿（含申請人電郵）與派發通知，
    與個案詳情 404 的行為不一致。此測試逐端點堵住該缺口。
    """
    client = _client(tmp_path)
    case = _submit(client, "WSCOPE-NOTICE")
    admin = make_admin(client)
    _grant(client, admin, {})  # 空白單
    cid = case["id"]

    # 對照：管理員可見，通知草稿正常回 200。
    assert client.get(f"/api/cases/{cid}/notice-preview", headers=admin).status_code == 200

    # 按 case_id 的讀寫端點：全部 404，且不得帶出個案 ID／申請人電郵。
    single = [
        ("get", f"/api/cases/{cid}/notice-preview", None),
        ("get", f"/api/cases/{cid}/notifications", None),
        ("post", f"/api/cases/{cid}/notifications", {}),
    ]
    for method, path, body in single:
        response = getattr(client, method)(path, json=body) if body is not None \
            else getattr(client, method)(path)
        assert response.status_code == 404, f"{method.upper()} {path}: {response.text}"
        assert cid not in response.text and "example.test" not in response.text

    # 批量端點：任一案不可見即整批 404（與單案一致，不以 blocked 原因洩漏）。
    for path in ("/api/notifications/preview", "/api/notifications/dispatch"):
        response = client.post(path, json={"case_ids": [cid]})
        assert response.status_code == 404, f"{path}: {response.text}"
        assert cid not in response.text

    # 列表端點：可回 200 但不得列入不可見個案（通知正文含收件人 PII）。
    for path in ("/api/notifications", "/api/notifications/pending"):
        response = client.get(path)
        assert response.status_code == 200, response.text
        assert cid not in response.text


def test_notice_batch_endpoints_do_not_leak_case_existence(tmp_path):
    """批次通知端點的防枚舉語義：不存在與不可見必須同一種回應（審評 P1-1）。

    此前批次授權循環把 MissingCase 放行成逐案 blocked（HTTP 200），而
    CaseNotVisible 令整批 404——兩種回應可區分，持有 operator/approver 角色者
    可藉此探測任意 case_id 是否存在，破壞全項目「不存在與不可見同碼 404」的
    防枚舉原則。修復後兩者一律整批 404，文案與單案端點一致；單案通知端點
    亦把個案閘門提到計劃閘門之前，評委／財務對不可見個案不再以 403 區分。
    """
    client = _client(tmp_path)
    case = _submit(client, "WSCOPE-BATCH")
    admin = make_admin(client)
    _grant(client, admin, {})  # 空白單：除管理員外無人可見
    missing_id = "no-such-case"

    for user in ("demo", "reviewer_demo"):
        headers = _headers(user)
        for path in ("/api/notifications/preview", "/api/notifications/dispatch"):
            invisible = client.post(path, json={"case_ids": [case["id"]]}, headers=headers)
            not_found = client.post(path, json={"case_ids": [missing_id]}, headers=headers)
            # 兩種情形必須不可區分：同一狀態碼、同一回應主體。
            assert invisible.status_code == 404, (user, path, invisible.text)
            assert not_found.status_code == 404, (user, path, not_found.text)
            assert invisible.text == not_found.text, (user, path)
        # 單案通知端點同規則：不可見個案一律 404，不以 403 區分存在性。
        assert client.get(f"/api/cases/{case['id']}/notice-preview",
                          headers=headers).status_code == 404

    # 對照：角色不符但個案可見仍是 403——角色閘未被吞掉，只統一「不存在 vs 不可見」。
    visible = _submit(client, "WSCOPE-BATCH-V")
    _grant(client, admin, {"reviewer_demo": [visible["id"]]})
    response = client.post("/api/notifications/preview",
                           json={"case_ids": [visible["id"]]},
                           headers=_headers("reviewer_demo"))
    assert response.status_code == 403, response.text
