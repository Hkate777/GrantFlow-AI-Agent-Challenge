"""P1-07/P1-08 通知 Workspace 層測試：預覽、派發、佇列、重送、取消與退信。

本檔目前只放 Workspace 層案例（Task 5）；HTTP 端點、角色矩陣與 lifespan worker
的測試由 Task 6 追加，屆時 ``_client`` 會一併改用 ``start_worker=False``。
"""
import base64
import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app
from kkg import delivery
from kkg.workspace import WorkspaceConflict

BASE = Path(__file__).resolve().parents[1]


def _headers(user, password="demo"):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _client(path, configs=None):
    # Task 6 才加入 create_app(start_worker=...)：本任務維持既有簽名，不預先傳參。
    client = TestClient(app.create_app(path, configs=configs), client=("127.0.0.1", 41000))
    client.headers.update(_headers("demo"))
    return client


def _metadata(app_id="NOTICE-1", email="applicant@example.test"):
    # 申請人、項目名稱與電郵隨 fixture 變動：同一資料庫內的多個個案才不會被批次
    # 查重判為「疑似重複申請」（那會產生 needs_review，令簽發變成 409）。
    return {"app_id": app_id, "program_id": "HK-ACC-2027", "title": f"通知測試 {app_id}",
            "applicant": f"測試團隊 {app_id}", "email": email,
            "team": ["Lead"], "fields": {"org_type": "university", "contact": "Lead",
            "email": email, "budget": 120000, "duration_m": 6}}


def _files():
    return [("files", ("proposal.txt", b"requested_budget: 120000 HKD", "text/plain")),
            ("files", ("budget.csv", b"item,amount\nMaterials,120000\n", "text/csv")),
            ("files", ("cv.txt", b"Lead bio.", "text/plain"))]


def _sign_case(client):
    case = client.post("/api/cases", data={"metadata": json.dumps(_metadata())},
                       files=_files()).json()
    for reviewer in ("reviewer_demo", "reviewer2_demo"):
        detail = client.get(f"/api/cases/{case['id']}").json()
        assigned = client.post(f"/api/cases/{case['id']}/assignments", json={
            "revision": detail["revision"], "reviewer_id": reviewer})
        assert assigned.status_code == 200, assigned.text
    detail = client.get(f"/api/cases/{case['id']}").json()
    criteria = {item["name"]: item["max_score"] for item in
                next(p["criteria"] for p in client.get("/api/programs").json()
                     if p["program_id"] == case["program_id"])}
    scored = client.put(f"/api/cases/{case['id']}/scores", json={
        "revision": detail["revision"],
        "scores": [{"reviewer": f"Reviewer {x}", "criteria": criteria} for x in "AB"]},
        headers=_headers("reviewer_demo"))
    assert scored.status_code == 200, scored.text
    signed = client.post(f"/api/cases/{case['id']}/decision", json={
        "revision": scored.json()["revision"], "outcome": "approved",
        "actor": "主管", "reason": "通過"}, headers=_headers("approver_demo"))
    assert signed.status_code == 200, signed.text
    return signed.json()


def _configs_with_notice(tmp_path):
    """以 repo 的示範計劃為底，加一份帶 cc 與主旨前綴的通知配置。"""
    directory = tmp_path / "configs"
    directory.mkdir()
    shutil.copy(BASE / "configs" / "program_demo.yaml", directory / "program_demo.yaml")
    notices = directory / "notices"
    notices.mkdir()
    (notices / "HK-ACC-2027.yaml").write_text(
        'subject_prefix: "[示範] "\n'
        "cc:\n"
        "  - secretary@example.test\n"
        'footer: "本通知由示範配置發出。"\n', encoding="utf-8")
    return directory


def test_workspace_preview_and_dispatch(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    case = client.post("/api/cases",
                       data={"metadata": json.dumps(_metadata("N-UNSIGNED",
                                                              "unsigned@example.test"))},
                       files=_files()).json()
    workspace = client.app.state.workspace
    draft = workspace.notice_preview(case["id"])
    assert draft["blockers"]
    with pytest.raises(WorkspaceConflict):
        workspace.notice_dispatch(case["id"], "經辦")
    signed = _sign_case(client)
    draft = workspace.notice_preview(signed["id"])
    assert draft["blockers"] == []
    assert "applicant@example.test" in [row["address"] for row in draft["draft"]["recipients"]]
    first = workspace.notice_dispatch(signed["id"], "經辦")
    assert first["created"] is True
    second = workspace.notice_dispatch(signed["id"], "經辦")
    assert second["created"] is False
    assert second["notification"]["id"] == first["notification"]["id"]
    detail = client.get(f"/api/cases/{signed['id']}").json()
    assert detail["revision"] == signed["revision"]      # 派發不遞增業務版本
    # 冪等重派不得重複稽核：兩次 notice_dispatch 只留一筆 notice_queued。
    assert [row["action"] for row in detail["audit"]].count("notice_queued") == 1


def test_notice_preview_uses_program_notice_config(tmp_path):
    """app 需把 (configs 或 BASE)/notices 傳進 Workspace，主旨與 cc 才吃得到配置。"""
    configs = _configs_with_notice(tmp_path)
    client = _client(tmp_path / "cases.sqlite3", configs=configs)
    signed = _sign_case(client)
    workspace = client.app.state.workspace
    assert workspace.notice_dir == configs / "notices"
    preview = workspace.notice_preview(signed["id"])
    assert preview["blockers"] == []
    assert preview["draft"]["subject"].startswith("[示範] ")
    assert "secretary@example.test" in [row["address"] for row in preview["draft"]["recipients"]]
    assert "本通知由示範配置發出。" in preview["draft"]["body"]
    assert "香港" in preview["draft"]["subject"]   # 主旨用計劃名稱，不是 program_id


def test_notice_unknown_id_raises_missing_notification(tmp_path):
    """未知通知編號屬「找不到」而非輸入錯誤：API 層（Task 6）據此回 404。"""
    assert issubclass(delivery.MissingNotification, LookupError)
    workspace = _client(tmp_path / "cases.sqlite3").app.state.workspace
    with pytest.raises(delivery.MissingNotification):
        workspace.notice_detail("not-a-notification")
    with pytest.raises(delivery.MissingNotification):
        workspace.notice_retry("not-a-notification", "經辦")
    with pytest.raises(delivery.MissingNotification):
        workspace.notice_cancel("not-a-notification", "經辦", "原因")
    with pytest.raises(delivery.MissingNotification):
        workspace.notice_bounce("not-a-notification", "經辦", "備註")


def test_notice_queue_states_and_audit(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    signed = _sign_case(client)
    workspace = client.app.state.workspace
    notification = workspace.notice_dispatch(signed["id"], "經辦")["notification"]
    notice_id = notification["id"]

    queued = workspace.notices(case_id=signed["id"])
    assert (queued["total"], queued["items"][0]["id"], queued["items"][0]["state"]) == \
        (1, notice_id, "queued")
    assert workspace.notices(states=["sent"])["total"] == 0
    assert workspace.notices(states=["queued"])["total"] == 1
    fresh = workspace.notice_detail(notice_id)
    assert (fresh["attempts"], fresh["attempt_rows"]) == (0, [])   # attempts 是次數，不是清單
    assert isinstance(fresh["attempts"], int)
    assert workspace.pending_notices()["total"] == 0      # 已有有效通知，不在待派發清單

    cancelled = workspace.notice_cancel(notice_id, "經辦", "重複派發")
    assert cancelled["state"] == "cancelled" and cancelled["cancelled_reason"] == "重複派發"
    with pytest.raises(WorkspaceConflict):
        workspace.notice_cancel(notice_id, "經辦", "再取消一次")
    pending = workspace.pending_notices()
    assert (pending["total"], pending["items"][0]["case_id"]) == (1, signed["id"])

    requeued = workspace.notice_retry(notice_id, "經辦")
    assert (requeued["state"], requeued["attempts"]) == ("queued", 0)
    with pytest.raises(WorkspaceConflict):
        workspace.notice_retry(notice_id, "經辦")
    assert workspace.pending_notices()["total"] == 0

    with pytest.raises(WorkspaceConflict):
        workspace.notice_bounce(notice_id, "經辦", "信箱不存在")

    # 已寄出 → 退信：嘗試紀錄留痕，退信後仍算「有效通知」不落回待派發清單。
    with workspace.store.transaction(write=True) as connection:
        assert delivery.claim_notification(connection, notice_id, "2026-11-24T00:00:00+00:00")
        delivery.record_attempt(connection, notice_id, attempt_no=1, transport="fake",
                                started_at="2026-11-24T00:00:00+00:00",
                                finished_at="2026-11-24T00:00:01+00:00",
                                outcome="sent", detail="fake:sent")
        assert delivery.mark_sent(connection, notice_id, sent_at="2026-11-24T00:00:01+00:00",
                                  attempts=1)
    bounced = workspace.notice_bounce(notice_id, "經辦", "收件人不存在")
    assert bounced["state"] == "bounced" and bounced["last_error"] == "收件人不存在"
    assert workspace.pending_notices()["total"] == 0
    sent_detail = workspace.notice_detail(notice_id)
    assert sent_detail["attempts"] == 1
    assert [(row["transport"], row["outcome"]) for row in sent_detail["attempt_rows"]] == \
        [("fake", "sent")]

    # 退信可復原（更正收件人後重寄）：bounced → queued，計數與錯誤一併重設。
    recovered = workspace.notice_retry(notice_id, "經辦")
    assert (recovered["state"], recovered["attempts"], recovered["last_error"]) == \
        ("queued", 0, None)
    with pytest.raises(WorkspaceConflict):
        workspace.notice_bounce(notice_id, "經辦", "重複登記退信")

    # 死信 → 退信：第二條路徑，嘗試紀錄依 attempt_no 排序累積。
    with workspace.store.transaction(write=True) as connection:
        assert delivery.claim_notification(connection, notice_id, "2026-11-24T00:00:02+00:00")
        delivery.record_attempt(connection, notice_id, attempt_no=1, transport="fake",
                                started_at="2026-11-24T00:00:02+00:00",
                                finished_at="2026-11-24T00:00:03+00:00",
                                outcome="permanent", detail="信箱不存在")
        assert delivery.mark_dead(connection, notice_id, attempts=1, error="信箱不存在")
    dead_bounced = workspace.notice_bounce(notice_id, "經辦", "信箱不存在")
    assert dead_bounced["state"] == "bounced" and dead_bounced["last_error"] == "信箱不存在"
    with pytest.raises(WorkspaceConflict):
        workspace.notice_bounce(notice_id, "經辦", "重複登記退信")
    final = workspace.notice_detail(notice_id)
    assert final["attempts"] == 1                       # 資料表計數欄，非清單長度
    # 兩次嘗試的 attempt_no 都是 1（重送會重設計數），故以排序後比對，不依賴列序。
    assert sorted((row["outcome"], row["detail"]) for row in final["attempt_rows"]) == \
        [("permanent", "信箱不存在"), ("sent", "fake:sent")]
    assert set(final["attempt_rows"][0]) == {"id", "notification_id", "attempt_no", "transport",
                                             "started_at", "finished_at", "outcome", "detail",
                                             "remote_ref"}

    workspace.append_audit(signed["id"], "notice_note", "經辦", "人工備註")
    detail = client.get(f"/api/cases/{signed['id']}").json()
    actions = [row["action"] for row in detail["audit"]]
    assert detail["revision"] == signed["revision"]       # 佇列操作與稽核都不遞增版本
    assert actions[-1] == "notice_note"
    # notice_queued：首次派發、取消後重送、退信後重送各一次。
    assert (actions.count("notice_queued"), actions.count("notice_cancelled"),
            actions.count("notice_bounced")) == (3, 1, 2)
