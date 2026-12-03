"""P0-03 個案級授權回歸：評審只可查閱／導出「已指派且未迴避」的個案。

兩線語義統一後的裁定（2026-12-04 合併）：**指派閘跟隨 ``case_scope`` 開關**——
開啟時本檔的全部硬閘生效（列表按指派過濾、詳情/評審包/可追溯/管理報告 403）；
關閉時評審仍可讀，但一律經真盲評投影（``kkg.blind``，身份代號化），申請人身份
不因開關關閉而泄露；寫側三閘（指派/申報/未迴避）另由嚴格身份模式單獨把關。
本檔的硬閘測試一律以 ``case_scope=True`` 場景表達；經辦、主管、財務與 admin
屬機構內部職責，讀取範圍不變。
"""
import base64
import io
import json
import zipfile

from fastapi.testclient import TestClient

import app
from conftest import ROLE_AUTH


def _headers(user, password="demo"):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _client(path, *, case_scope=True):
    from kkg.serve import RuntimeConfig
    runtime = RuntimeConfig(host="127.0.0.1", allowed_hosts=("testserver",),
                            case_scope=case_scope)
    client = TestClient(app.create_app(path, runtime=runtime), client=("127.0.0.1", 41000))
    client.headers.update(_headers("demo"))   # 經辦 demo/operator
    return client


def _metadata(app_id, email="scope@example.test"):
    return {"app_id": app_id, "program_id": "HK-ACC-2027", "title": f"Fixture {app_id}",
            "applicant": f"Fixture team {app_id}", "email": email, "team": ["Team lead"],
            "fields": {"org_type": "university", "contact": "Team lead", "email": email,
                       "budget": 120000, "duration_m": 6}}


def _files():
    return [("files", ("proposal.txt", b"requested_budget: 120000 HKD", "text/plain")),
            ("files", ("budget.csv", b"item,amount\nMaterials,120000\n", "text/csv")),
            ("files", ("cv.txt", b"Team lead biography.", "text/plain"))]


def _submit(client, app_id, email="scope@example.test"):
    response = client.post("/api/cases", data={"metadata": json.dumps(_metadata(app_id, email))},
                           files=_files())
    assert response.status_code == 201, response.text
    return response.json()


def _assign(client, case, reviewer_id):
    detail = client.get(f"/api/cases/{case['id']}").json()
    response = client.post(f"/api/cases/{case['id']}/assignments", json={
        "revision": detail["revision"], "reviewer_id": reviewer_id})
    assert response.status_code == 200, response.text
    return response.json()


def test_reviewer_list_only_contains_assigned_cases(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    assigned = _submit(client, "SCOPE-1", "scope1@example.test")
    unassigned = _submit(client, "SCOPE-2", "scope2@example.test")
    _assign(client, assigned, "reviewer_demo")

    reviewer = _headers("reviewer_demo")
    listed = client.get("/api/cases", headers=reviewer).json()
    assert [item["id"] for item in listed] == [assigned["id"]]      # 只見到自己獲指派的個案
    assert listed[0]["id"] != unassigned["id"]
    page = client.get("/api/cases", params={"limit": 10, "offset": 0}, headers=reviewer).json()
    assert page["total"] == 1 and len(page["items"]) == 1
    # 經辦視圖不變：兩宗都在。
    assert {item["id"] for item in client.get("/api/cases").json()} == {assigned["id"], unassigned["id"]}


def test_unassigned_reviewer_cannot_read_case_or_exports(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    case = _submit(client, "SCOPE-3")
    reviewer = _headers("reviewer_demo")

    assert client.get(f"/api/cases/{case['id']}", headers=reviewer).status_code == 403
    assert client.get(f"/api/cases/{case['id']}/pack", headers=reviewer).status_code == 403
    assert client.get(f"/api/cases/{case['id']}/traceability", headers=reviewer).status_code == 403
    # 範圍檢查先於狀態檢查：未簽發個案對未指派評審仍是 403（而非 409）。
    assert client.get(f"/api/cases/{case['id']}/report", headers=reviewer).status_code == 403
    # 主管與經辦不受個案指派限制（機構內部職責）。
    assert client.get(f"/api/cases/{case['id']}", headers=ROLE_AUTH["approver"]).status_code == 200
    assert client.get(f"/api/cases/{case['id']}", headers=ROLE_AUTH["finance"]).status_code == 200


def test_assigned_reviewer_keeps_blind_pack_access(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    case = _submit(client, "SCOPE-4")
    _assign(client, case, "reviewer_demo")
    reviewer = _headers("reviewer_demo")
    detail = client.get(f"/api/cases/{case['id']}", headers=reviewer).json()
    assert detail["id"] == case["id"]
    assert "weighted_total" not in detail["assessment"]      # 盲評投影不變
    pack = client.get(f"/api/cases/{case['id']}/pack", headers=reviewer)
    assert pack.status_code == 200
    with zipfile.ZipFile(io.BytesIO(pack.content)) as archive:
        review = json.loads(archive.read("review.json").decode("utf-8"))
    assert "weighted_total" not in review


def test_recused_reviewer_loses_case_access(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    case = _submit(client, "SCOPE-5")
    _assign(client, case, "reviewer_demo")
    reviewer = _headers("reviewer_demo")
    detail = client.get(f"/api/cases/{case['id']}", headers=reviewer).json()
    recused = client.post(f"/api/cases/{case['id']}/conflict", json={
        "revision": detail["revision"], "has_conflict": True, "note": "同一機構"}, headers=reviewer)
    assert recused.status_code == 200, recused.text

    # 已迴避 = 不再有權查閱該個案或取得評審包，且不再出現在列表中。
    assert client.get(f"/api/cases/{case['id']}", headers=reviewer).status_code == 403
    assert client.get(f"/api/cases/{case['id']}/pack", headers=reviewer).status_code == 403
    assert client.get("/api/cases", headers=reviewer).json() == []
    # 經辦仍可查閱（迴避記錄留在指派面板）。
    assert client.get(f"/api/cases/{case['id']}").json()["assignments"][0]["status"] == "recused"


def test_reviewer_sees_full_scores_after_signoff(tmp_path):
    """簽發後解除盲評：列表與詳情都回傳加權總分與全部評分（與 P1-04 一致）。"""
    client = _client(tmp_path / "cases.sqlite3")
    case = _submit(client, "SCOPE-7", "signed@example.test")
    for reviewer_id in ("reviewer_demo", "reviewer2_demo"):
        _assign(client, case, reviewer_id)
    criteria = {item["name"]: item["max_score"] for item in
                next(program["criteria"] for program in client.get("/api/programs").json()
                     if program["program_id"] == case["program_id"])}
    detail = client.get(f"/api/cases/{case['id']}").json()
    scored = client.put(f"/api/cases/{case['id']}/scores", json={
        "revision": detail["revision"],
        "scores": [{"reviewer": f"Reviewer {letter}", "criteria": criteria, "comment": "ok."}
                   for letter in ("A", "B")]}, headers=ROLE_AUTH["reviewer"])
    assert scored.status_code == 200, scored.text

    sign = client.post(f"/api/cases/{case['id']}/decision", json={
        "revision": scored.json()["revision"], "outcome": "approved",
        "actor": "主管", "reason": "兩位評審一致"}, headers=ROLE_AUTH["approver"])
    assert sign.status_code == 200, sign.text

    reviewer = _headers("reviewer_demo")
    listed = client.get("/api/cases", headers=reviewer).json()
    mine = next(item for item in listed if item["id"] == case["id"])
    assert "weighted_total" in mine and mine["weighted_total"] is not None
    released = client.get(f"/api/cases/{case['id']}", headers=reviewer).json()
    assert len(released["scores"]) == 2
    assert released["assessment"]["weighted_total"] is not None


def test_remote_reviewer_cannot_bulk_overwrite_scores(tmp_path, monkeypatch):
    """遠端模式：批量 PUT 不再是評審的覆寫通道，三閘（指派/申報/未迴避）不可繞過。"""
    from kkg.serve import RuntimeConfig

    monkeypatch.setenv("GRANTFLOW_BOOTSTRAP_PASSWORD", "admin-pass-123")
    # 非迴環的 admin Basic 屬應急通道：遠端預設關閉，測試明確開啟。
    monkeypatch.setenv("GRANTFLOW_ALLOW_LOCAL_ADMIN", "1")
    runtime = RuntimeConfig(host="0.0.0.0", allowed_hosts=("testserver",))
    client = TestClient(app.create_app(tmp_path / "cases.sqlite3", runtime=runtime),
                        client=("198.51.100.7", 41000))
    client.headers.update(_headers("admin", "admin-pass-123"))
    client.app.state.auth.create_account("rev1", "評審一", "rev-pass-1", role="reviewer")
    # 企業信任階段（Task 6）：計劃級授權以 plan_members 為準，啟動後新建的賬號
    # 須先被授予計劃成員角色，才能對該計劃的個案動作。
    client.app.state.auth.grant_plan_member("HK-ACC-2027", "rev1", "reviewer", "admin")

    case = _submit(client, "REMOTE-1", "remote@example.test")
    criteria = {item["name"]: item["max_score"] for item in
                next(program["criteria"] for program in client.get("/api/programs").json()
                     if program["program_id"] == case["program_id"])}
    assigned = client.post(f"/api/cases/{case['id']}/assignments", json={
        "revision": case["revision"], "reviewer_id": "rev1"})
    assert assigned.status_code == 200, assigned.text
    reviewer = _headers("rev1", "rev-pass-1")
    revision = assigned.json()["revision"]

    bulk = client.put(f"/api/cases/{case['id']}/scores", json={
        "revision": revision,
        "scores": [{"reviewer": f"Reviewer {letter}", "criteria": criteria}
                   for letter in ("A", "B")]}, headers=reviewer)
    assert bulk.status_code == 422, bulk.text           # 不可批量覆寫
    before = client.put(f"/api/cases/{case['id']}/scores", json={
        "revision": revision, "scores": [{"reviewer": "甲", "criteria": criteria}]}, headers=reviewer)
    assert before.status_code == 422, before.text       # 未申報 → 拒收
    declared = client.post(f"/api/cases/{case['id']}/conflict", json={
        "revision": revision, "has_conflict": False}, headers=reviewer)
    assert declared.status_code == 200, declared.text
    submitted = client.put(f"/api/cases/{case['id']}/scores", json={
        "revision": declared.json()["revision"],
        "scores": [{"reviewer": "乙", "criteria": criteria}]}, headers=reviewer)
    assert submitted.status_code == 200, submitted.text
    stored = client.get(f"/api/cases/{case['id']}").json()["scores"]
    assert len(stored) == 1
    assert stored[0]["reviewer_id"] == "rev1"           # 姓名被服務端身份覆寫
    assert stored[0]["reviewer"] == "評審一"


def test_traceability_does_not_leak_other_reviewers_scores(tmp_path):
    """盲評：評審的「可追溯」確定性評分只採本人評分行，不外洩他人逐維度分數。"""
    client = _client(tmp_path / "cases.sqlite3")
    case = _submit(client, "SCOPE-8", "trace@example.test")
    maxima = {item["name"]: item["max_score"] for item in
              next(program["criteria"] for program in client.get("/api/programs").json()
                   if program["program_id"] == case["program_id"])}
    submitted_scores = {
        "reviewer_demo": {name: max_score - 3 for name, max_score in maxima.items()},
        "reviewer2_demo": {name: max_score - 7 for name, max_score in maxima.items()},
    }
    for reviewer_id, criteria in submitted_scores.items():
        _assign(client, case, reviewer_id)
        headers = _headers(reviewer_id)
        detail = client.get(f"/api/cases/{case['id']}", headers=headers).json()
        declared = client.post(f"/api/cases/{case['id']}/conflict", json={
            "revision": detail["revision"], "has_conflict": False}, headers=headers)
        assert declared.status_code == 200, declared.text
        scored = client.post(f"/api/cases/{case['id']}/scores", json={
            "revision": declared.json()["revision"], "criteria": criteria}, headers=headers)
        assert scored.status_code == 200, scored.text

    trace = client.get(f"/api/cases/{case['id']}/traceability", headers=_headers("reviewer2_demo")).json()
    assert trace["score_source"] == "本人評分（簽發前盲評）"
    # 兩線語義統一後的裁定：簽發前評審的確定性評分整體 withheld（連本人樣本
    # 也不給——它由全部暫存評分聚合而成，展示即外洩他人分數的聚合結果）。
    assert trace["deterministic_score"].get("withheld") is True
    # 經辦視圖不變：仍以現有暫存評分的首位作確定性評分樣本。
    operator = client.get(f"/api/cases/{case['id']}/traceability").json()
    assert operator["score_source"] == "目前暫存評分（示範）"
    assert {step["name"]: step["score"]
            for step in operator["deterministic_score"]["steps"]} == submitted_scores["reviewer_demo"]


def test_local_bulk_score_response_is_blinded(tmp_path):
    """本機演示模式保留批量通道，但回應不可洩漏他人評分（寫入通道的讀取外洩）。"""
    client = _client(tmp_path / "cases.sqlite3")
    case = _submit(client, "SCOPE-9", "bulk@example.test")
    criteria = {item["name"]: item["max_score"] for item in
                next(program["criteria"] for program in client.get("/api/programs").json()
                     if program["program_id"] == case["program_id"])}
    # 批量通道同樣要求本案指派（admin 例外）：先由經辦指派該評審。
    _assign(client, case, "reviewer_demo")
    revision = client.get(f"/api/cases/{case['id']}").json()["revision"]
    put = client.put(f"/api/cases/{case['id']}/scores", json={
        "revision": revision,
        "scores": [{"reviewer": "Reviewer A", "criteria": criteria, "comment": "ok."}]},
        headers=ROLE_AUTH["reviewer"])
    assert put.status_code == 200, put.text
    body = put.json()
    assert "weighted_total" not in body["assessment"]     # 回應經盲評投影
    assert body["scores"] == []                            # 該行不屬於登入者，不可見
    # 寫入本身仍生效（既有演示行為），經辦視圖看得到。
    assert len(client.get(f"/api/cases/{case['id']}").json()["scores"]) == 1


def test_reviewer_cannot_see_other_case_ids_in_duplicate_findings(tmp_path):
    """跨個案查重的其他申請編號不得外流給只被指派單一案的評審（詳情與評審包）。"""
    client = _client(tmp_path / "cases.sqlite3")
    first = _submit(client, "SCOPE-10A", "shared-scope@example.test")
    second = _submit(client, "SCOPE-10B", "shared-scope@example.test")
    _assign(client, first, "reviewer_demo")
    reviewer = _headers("reviewer_demo")

    detail = client.get(f"/api/cases/{first['id']}", headers=reviewer).json()
    duplicates = [row for row in detail["findings"] if row["finding_type"] == "duplicate"]
    assert duplicates, "前提：兩宗同電郵申請應觸發查重"
    text = json.dumps(duplicates, ensure_ascii=False)
    assert second["app_id"] not in text                   # 另一個個案編號被遮蔽
    assert "另一宗申請" in text

    pack = client.get(f"/api/cases/{first['id']}/pack", headers=reviewer)
    assert pack.status_code == 200
    with zipfile.ZipFile(io.BytesIO(pack.content)) as archive:
        findings_json = archive.read("findings.json").decode("utf-8")
    assert second["app_id"] not in findings_json
    assert "另一宗申請" in findings_json

    # 可追溯物料的依據卡（claim/narrative）同樣不得帶出另一個個案編號。
    trace = client.get(f"/api/cases/{first['id']}/traceability", headers=reviewer).json()
    trace_text = json.dumps(trace, ensure_ascii=False)
    assert second["app_id"] not in trace_text
    assert "另一宗申請" in trace_text
    operator_trace = json.dumps(client.get(f"/api/cases/{first['id']}/traceability").json(),
                                ensure_ascii=False)
    assert second["app_id"] in operator_trace

    # 經辦仍見完整的跨個案清單（機構內部查核需要）。
    operator = json.dumps(client.get(f"/api/cases/{first['id']}").json()["findings"], ensure_ascii=False)
    assert second["app_id"] in operator


def test_traceability_masks_foreign_case_ids_after_signoff(tmp_path):
    """簽發只解除分數盲評：評審的可追溯依據卡仍不得帶出其他個案編號。"""
    client = _client(tmp_path / "cases.sqlite3")
    first = _submit(client, "SCOPE-11A", "shared-signed@example.test")
    second = _submit(client, "SCOPE-11B", "shared-signed@example.test")
    for reviewer_id in ("reviewer_demo", "reviewer2_demo"):
        _assign(client, first, reviewer_id)
    criteria = {item["name"]: item["max_score"] for item in
                next(program["criteria"] for program in client.get("/api/programs").json()
                     if program["program_id"] == first["program_id"])}
    detail = client.get(f"/api/cases/{first['id']}").json()
    scored = client.put(f"/api/cases/{first['id']}/scores", json={
        "revision": detail["revision"],
        "scores": [{"reviewer": f"Reviewer {letter}", "criteria": criteria, "comment": "ok."}
                   for letter in ("A", "B")]}, headers=ROLE_AUTH["reviewer"])
    assert scored.status_code == 200, scored.text
    resolved = client.post(f"/api/cases/{first['id']}/resolution", json={
        "revision": scored.json()["revision"], "actor": "經辦", "reason": "已覆核重複申請關聯"})
    assert resolved.status_code == 200, resolved.text
    signed = client.post(f"/api/cases/{first['id']}/decision", json={
        "revision": resolved.json()["revision"], "outcome": "approved",
        "actor": "主管", "reason": "覆核後通過"}, headers=ROLE_AUTH["approver"])
    assert signed.status_code == 200, signed.text

    trace = client.get(f"/api/cases/{first['id']}/traceability", headers=_headers("reviewer_demo")).json()
    trace_text = json.dumps(trace, ensure_ascii=False)
    assert second["app_id"] not in trace_text        # 簽發後仍不見他案編號
    assert "另一宗申請" in trace_text
    assert len(client.get(f"/api/cases/{first['id']}", headers=_headers("reviewer_demo")).json()["scores"]) == 2


def test_legacy_case_without_assignments_is_not_visible_to_reviewer(tmp_path):
    """升級前的舊個案沒有 assignments 鍵：等同未指派，評審不可讀取。"""
    from kkg.storage import CaseStore

    database = tmp_path / "cases.sqlite3"
    client = _client(database)
    case = _submit(client, "SCOPE-6", "legacy@example.test")
    store = CaseStore(database)
    with store.transaction(write=True) as connection:
        legacy = store.get(connection, case["id"])
        legacy.pop("assignments", None)
        store.update(connection, legacy)

    reviewer = _headers("reviewer_demo")
    assert client.get("/api/cases", headers=reviewer).json() == []
    assert client.get(f"/api/cases/{case['id']}", headers=reviewer).status_code == 403
    # 經辦讀取不受影響（歷史個案仍可查閱與導出）。
    assert client.get(f"/api/cases/{case['id']}").status_code == 200


# ---------------------------------------------------------------------------
# 個案級可見性單元與 case_scope 開關（隊友線）：上方測試以工作台端到端視角
# 覆蓋指派可見性與盲評旁路；本組以 can_view_case 純函數與 RuntimeConfig
# 開關視角覆蓋授權表白名單、404 防枚舉與 /api/access/grants 端點權限。
# ---------------------------------------------------------------------------


import base64
import json

from fastapi.testclient import TestClient

import app as app_module
from kkg.access import can_view_case, normalize_grants
from kkg.auth import Identity
from kkg.serve import RuntimeConfig


def _kkg__headers(user: str, password: str = "demo") -> dict:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _reviewer(id_: str = "rev_a", role: str = "reviewer") -> Identity:
    return Identity(id_, id_, role)


def _case(case_id: str, assignments=None) -> dict:
    return {"id": case_id, "assignments": assignments or []}


# ---------- 純函數：can_view_case ----------

def test_admin_always_sees_all():
    assert can_view_case(_case("c1"), Identity("boss", "boss", "admin")) is True
    assert can_view_case(_case("c1"), Identity("boss", "boss", "admin"), {}) is True


def test_assignment_mode_reviewer_only_own_cases():
    case = _case("c1", [{"reviewer_id": "rev_a"}, {"reviewer_id": "rev_b"}])
    assert can_view_case(case, _reviewer("rev_a")) is True
    assert can_view_case(case, _reviewer("rev_b")) is True
    assert can_view_case(case, _reviewer("rev_c")) is False


def test_assignment_mode_other_roles_full_and_legacy_cases():
    case = _case("c1", [{"reviewer_id": "rev_a"}])
    assert can_view_case(case, Identity("op", "op", "operator")) is True
    assert can_view_case(case, Identity("fin", "fin", "finance")) is True
    # 舊個案沒有 assignments：維持舊行為，所有角色可見。
    assert can_view_case(_case("legacy"), _reviewer("rev_c")) is True


def test_grant_mode_whitelist_overrides_assignment():
    case = _case("c1", [{"reviewer_id": "rev_a"}])
    grants = {"rev_a": {"c1"}, "op": set()}
    # rev_a 在白名單且列出 c1 → 可見；即使被指派也一樣。
    assert can_view_case(case, _reviewer("rev_a"), grants) is True
    # rev_b 未在白名單 → 不可見，即使被指派。
    assert can_view_case(case, _reviewer("rev_b"), grants) is False
    # operator 在白名單但沒列 c1 → 不可見。
    assert can_view_case(case, Identity("op", "op", "operator"), grants) is False
    # 管理員不受白名單約束。
    assert can_view_case(case, Identity("boss", "boss", "admin"), grants) is True


def test_normalize_grants_accepts_both_shapes_and_ignores_junk():
    raw = {"Rev_A": ["c1", "c2"], "op": {"cases": ["c2"]}, "bad": "not-a-list", "": ["c3"]}
    normalized = normalize_grants(raw)
    assert normalized == {"rev_a": {"c1", "c2"}, "op": {"c2"}}
    assert normalize_grants(None) == {}


# ---------- API 接線 ----------

def _case_payload(app_id: str) -> dict:
    return {"app_id": app_id, "program_id": "HK-ACC-2027", "title": "T", "applicant": "A",
            "email": "a@b.test", "team": [],
            "fields": {"org_type": "university", "budget": 120000, "duration_m": 6}}


def _kkg__client(tmp_path, *, case_scope: bool):
    runtime = RuntimeConfig(host="127.0.0.1", allowed_hosts=("testserver",), case_scope=case_scope)
    return TestClient(app_module.create_app(str(tmp_path / "cases.sqlite3"), runtime=runtime),
                      client=("127.0.0.1", 41000))


def _kkg__submit(client, app_id: str = "SCOPE-1") -> dict:
    response = client.post("/api/cases", data={"metadata": json.dumps(_case_payload(app_id))},
                           files=[("files", ("p.txt", b"x", "text/plain"))],
                           headers=_kkg__headers("demo"))
    assert response.status_code == 201, response.text
    return response.json()


def test_scope_disabled_keeps_legacy_full_visibility(tmp_path):
    """開關關閉時個案級白名單不啟用（無 grants 過濾），但 P0-03 指派閘恆開：
    評審未獲指派仍不可讀（2026-12-04 合併裁定，取最小授權語義）。"""
    client = _kkg__client(tmp_path, case_scope=False)
    case = _kkg__submit(client)
    assert client.get(f"/api/cases/{case['id']}", headers=_kkg__headers("reviewer_demo")).status_code == 403
    assert client.get("/api/cases", headers=_kkg__headers("reviewer_demo")).json() == []


def test_scope_enabled_assignment_mode_hides_other_reviewers_case(tmp_path):
    """啟用指派模式：未獲指派的評委看不到個案（列表與詳情皆然）。"""
    client = _kkg__client(tmp_path, case_scope=True)
    case = _kkg__submit(client)
    # 指派 reviewer_demo。
    assigned = client.post(f"/api/cases/{case['id']}/assignments",
                           json={"reviewer_id": "reviewer_demo", "revision": case["revision"]},
                           headers=_kkg__headers("demo"))
    assert assigned.status_code == 200, assigned.text
    # reviewer_demo 被指派 → 可讀；reviewer2_demo 未被指派 → 404，列表為空。
    assert client.get(f"/api/cases/{case['id']}", headers=_kkg__headers("reviewer_demo")).status_code == 200
    unseen = client.get(f"/api/cases/{case['id']}", headers=_kkg__headers("reviewer2_demo"))
    assert unseen.status_code == 404
    assert client.get("/api/cases", headers=_kkg__headers("reviewer2_demo")).json() == []


def test_scope_enabled_grant_mode_limits_operator(tmp_path):
    """授權表模式可限制 operator 只看指定個案（真正的資料級授權）。"""
    client = _kkg__client(tmp_path, case_scope=True)
    c1 = _kkg__submit(client, "SCOPE-A")
    c2 = _kkg__submit(client, "SCOPE-B")
    admin = _kkg__headers("test-admin", "test-pass")
    client.app.state.auth.create_account("test-admin", "測試管理員", "test-pass", role="admin")
    # 只授權 demo 看 c1。
    resp = client.put("/api/access/grants", json={"grants": {"demo": [c1["id"]]}}, headers=admin)
    assert resp.status_code == 200, resp.text
    assert resp.json()["enabled"] is True
    assert client.get(f"/api/cases/{c1['id']}", headers=_kkg__headers("demo")).status_code == 200
    assert client.get(f"/api/cases/{c2['id']}", headers=_kkg__headers("demo")).status_code == 404
    listed = client.get("/api/cases", headers=_kkg__headers("demo")).json()
    assert [item["id"] for item in listed] == [c1["id"]]
    # 管理員不受限。
    assert client.get(f"/api/cases/{c2['id']}", headers=admin).status_code == 200


def test_grants_endpoint_requires_admin(tmp_path):
    client = _kkg__client(tmp_path, case_scope=True)
    assert client.get("/api/access/grants", headers=_kkg__headers("demo")).status_code == 403
    assert client.put("/api/access/grants", json={"grants": {}}, headers=_kkg__headers("demo")).status_code == 403


def test_auth_me_reports_case_scope_without_leaking_case_counts(tmp_path):
    """前端據此在零可見個案時給出授權排查提示；只回開關，不回個案存在性。"""
    off = _kkg__client(tmp_path / "off", case_scope=False)
    body = off.get("/api/auth/me", headers=_kkg__headers("demo")).json()
    assert body["case_scope"] is False
    on = _kkg__client(tmp_path / "on", case_scope=True)
    body = on.get("/api/auth/me", headers=_kkg__headers("demo")).json()
    assert body["case_scope"] is True
    assert body["role"] == "operator"
    assert "visible_cases" not in body and "total" not in body
