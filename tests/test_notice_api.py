"""P1-07/P1-08 通知 Workspace 與 API 層測試：預覽、派發、佇列、重送、取消與退信。

上半部是 Workspace 層案例（Task 5）；下半部是 HTTP 端點、角色矩陣與 lifespan
worker 的案例（Task 6）。單元測試一律不啟背景 worker：``_client`` 明確傳
``start_worker=False``，conftest 亦預設 ``GRANTFLOW_WORKER=0``。
"""
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app
from conftest import make_admin
from kkg import delivery
from kkg.notice import build_draft
from kkg.workspace import WorkspaceConflict

BASE = Path(__file__).resolve().parents[1]


def _headers(user, password="demo"):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _client(path, configs=None):
    # 單元測試絕不起背景 worker：明確覆寫環境設定（conftest 亦設 GRANTFLOW_WORKER=0）。
    client = TestClient(app.create_app(path, configs=configs, start_worker=False),
                        client=("127.0.0.1", 41000))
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


def _sign_case(client, app_id="NOTICE-1", email="applicant@example.test"):
    case = client.post("/api/cases", data={"metadata": json.dumps(_metadata(app_id, email))},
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


# ---------- Task 6：HTTP 端點、角色矩陣與 lifespan worker ----------

def test_notice_api_permission_matrix(tmp_path):
    """通知端點的角色矩陣：匿名 401，評委／財務 403，經辦／主管／admin 可讀。"""
    path = tmp_path / "cases.sqlite3"
    client = _client(path)
    # 電郵與下一案的預設值不同：同電郵會被批次查重判為疑似重複，令簽發變成 409。
    case = client.post("/api/cases",
                       data={"metadata": json.dumps(_metadata("N-PERM", "perm@example.test"))},
                       files=_files()).json()
    unsigned = client.get(f"/api/cases/{case['id']}/notice-preview")
    assert unsigned.status_code == 200 and unsigned.json()["blockers"]
    signed = _sign_case(client)
    signed_preview = client.get(f"/api/cases/{signed['id']}/notice-preview")
    assert signed_preview.status_code == 200 and signed_preview.json()["blockers"] == []

    # 匿名：另開 app 實例，避免失敗次數累積觸發地址封鎖（門檻 10 次）。
    anonymous = _client(path)
    anonymous.headers.pop("Authorization")
    assert anonymous.get(f"/api/cases/{signed['id']}/notice-preview").status_code == 401
    assert anonymous.get("/api/notifications").status_code == 401
    assert anonymous.post("/api/notifications/dispatch",
                          json={"case_ids": [signed["id"]]}).status_code == 401

    for role, expected in (("reviewer_demo", 403), ("finance_demo", 403),
                           ("approver_demo", 200), ("demo", 200)):
        preview = client.get(f"/api/cases/{signed['id']}/notice-preview",
                             headers=_headers(role))
        assert preview.status_code == expected, (role, preview.text)
        assert client.get("/api/notifications", headers=_headers(role)).status_code == expected
        assert client.get("/api/notifications/pending",
                          headers=_headers(role)).status_code == expected
    # admin 一律放行（_require_role 內建）
    assert client.get(f"/api/cases/{signed['id']}/notice-preview",
                      headers=make_admin(client)).status_code == 200
    # 寫入端點同樣受角色閘限制：評委／財務不得派發。
    for role in ("reviewer_demo", "finance_demo"):
        assert client.post(f"/api/cases/{signed['id']}/notifications",
                           headers=_headers(role)).status_code == 403


def test_notice_dispatch_duplicate_and_batch(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    draft = client.post("/api/cases",
                        data={"metadata": json.dumps(_metadata("N-DRAFT", "draft@example.test"))},
                        files=_files()).json()
    # 未簽發不可派發（409）；預覽則仍回 200 並列出阻斷原因。
    blocked = client.post(f"/api/cases/{draft['id']}/notifications")
    assert blocked.status_code == 409, blocked.text
    signed = _sign_case(client, "N-BATCH", "batch@example.test")
    first = client.post(f"/api/cases/{signed['id']}/notifications")
    assert first.status_code == 201 and first.json()["created"] is True
    again = client.post(f"/api/cases/{signed['id']}/notifications")
    assert again.status_code == 200 and again.json()["created"] is False
    assert again.json()["notification"]["id"] == first.json()["notification"]["id"]

    # 防枚舉（審評 P1-1）：批次裡混入不存在的個案整批 404，與「存在但不可見」
    # 同碼，不得以逐案 blocked 的原因區分兩者。
    assert client.post("/api/notifications/preview",
                       json={"case_ids": ["missing-case"]}).status_code == 404
    assert client.post("/api/notifications/preview",
                       json={"case_ids": [signed["id"], "missing-case"]}).status_code == 404
    assert client.post("/api/notifications/dispatch",
                       json={"case_ids": ["missing-case"]}).status_code == 404

    preview = client.post("/api/notifications/preview", json={
        "case_ids": [signed["id"], draft["id"]]})
    assert preview.status_code == 200
    preview_rows = preview.json()["results"]
    # 預覽的 status 只表示「這案預覽得出來」：阻斷原因一律放 blockers（未簽發也回
    # 200），只有派發才用 created／duplicate／blocked 表達取捨結果。
    assert [row["status"] for row in preview_rows] == ["ok", "ok"]
    assert preview_rows[0]["blockers"] == [] and preview_rows[0]["draft"]["subject"]
    assert preview_rows[1]["blockers"]

    batch = client.post("/api/notifications/dispatch", json={
        "case_ids": [signed["id"], draft["id"]]})
    assert batch.status_code == 200
    rows = batch.json()["results"]
    assert [row["status"] for row in rows] == ["duplicate", "blocked"]
    assert rows[0]["notification"]["id"] == first.json()["notification"]["id"]
    assert all(row["blockers"] for row in rows[1:])

    # 批次派發也要能回報 created：另一個已簽發且尚未派發的個案。
    fresh = _sign_case(client, "N-FRESH", "fresh@example.test")
    created = client.post("/api/notifications/dispatch", json={"case_ids": [fresh["id"]]})
    assert created.status_code == 200
    assert [row["status"] for row in created.json()["results"]] == ["created"]
    # 輸入驗證：空清單與超長批次在進端點前擋下（422）。
    assert client.post("/api/notifications/dispatch",
                       json={"case_ids": []}).status_code == 422
    assert client.post("/api/notifications/dispatch",
                       json={"case_ids": ["x"] * 51}).status_code == 422


def test_notice_api_queue_filters_and_state_guards(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    signed = _sign_case(client)
    notice_id = client.post(f"/api/cases/{signed['id']}/notifications").json()["notification"]["id"]

    listed = client.get(f"/api/cases/{signed['id']}/notifications").json()
    assert (listed["total"], listed["items"][0]["id"]) == (1, notice_id)
    assert client.get("/api/notifications?state=queued").json()["total"] == 1
    assert client.get("/api/notifications?state=sent").json()["total"] == 0
    assert client.get("/api/notifications?limit=1").json()["items"][0]["id"] == notice_id
    # 計劃篩選：通知列本身不帶計劃別，須以個案投影比對，不可靜默忽略。
    assert client.get("/api/notifications?program_id=HK-ACC-2027").json()["total"] == 1
    assert client.get("/api/notifications?program_id=HK-CAMPUS-2027").json()["total"] == 0

    detail = client.get(f"/api/notifications/{notice_id}").json()
    assert (detail["state"], detail["attempts"], detail["attempt_rows"]) == ("queued", 0, [])

    cancelled = client.post(f"/api/notifications/{notice_id}/cancel", json={"reason": "重複派發"})
    assert cancelled.status_code == 200 and cancelled.json()["state"] == "cancelled"
    assert client.get("/api/notifications/pending").json()["total"] == 1
    # 狀態守衛由 workspace 決定，端點只轉述：重複取消與未寄出退信都回 409。
    assert client.post(f"/api/notifications/{notice_id}/cancel",
                       json={"reason": "再取消一次"}).status_code == 409
    assert client.post(f"/api/notifications/{notice_id}/bounce",
                       json={"reason": "未寄出"}).status_code == 409
    requeued = client.post(f"/api/notifications/{notice_id}/retry")
    assert requeued.status_code == 200 and requeued.json()["state"] == "queued"
    assert client.get("/api/notifications/pending").json()["total"] == 0
    assert client.post(f"/api/notifications/{notice_id}/retry").status_code == 409


def test_notice_api_unknown_ids_are_404(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    # 未知通知編號屬「找不到」而非輸入錯誤（MissingNotification 不是 ValueError）。
    assert client.get("/api/notifications/not-a-notification").status_code == 404
    for action in ("retry", "cancel", "bounce"):
        body = None if action == "retry" else {"reason": "原因"}
        response = client.post(f"/api/notifications/not-a-notification/{action}", json=body)
        assert response.status_code == 404, (action, response.text)
    # 輸入驗證仍是 422：缺原因、缺 case_ids。
    assert client.post("/api/notifications/not-a-notification/cancel",
                       json={"reason": ""}).status_code == 422
    assert client.post("/api/notifications/preview", json={}).status_code == 422
    # 不存在的個案：預覽與派發都屬「找不到」。
    assert client.get("/api/cases/no-such-case/notice-preview").status_code == 404
    assert client.post("/api/cases/no-such-case/notifications").status_code == 404


def test_app_creates_notice_schema_before_any_request(tmp_path):
    """啟動即在寫入交易內建表：讀取路徑不再執行 DDL，並行 GET 才不會 database is locked。"""
    database = tmp_path / "startup.sqlite3"
    app.create_app(database, start_worker=False)          # 刻意完全不發任何請求
    with sqlite3.connect(database) as connection:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"notifications", "notification_attempts"} <= tables


def test_notice_worker_disabled_by_default(tmp_path):
    """conftest 預設 GRANTFLOW_WORKER=0：單元測試不得起背景 worker。"""
    api = app.create_app(tmp_path / "cases.sqlite3")
    with TestClient(api, client=("127.0.0.1", 41002)) as client:
        client.headers.update(_headers("demo"))
        assert client.get("/healthz").status_code == 200
        assert getattr(api.state, "delivery_worker", None) is None
        assert "grantflow-notice-worker" not in [row.name for row in threading.enumerate()]
    assert "grantflow-notice-worker" not in [row.name for row in threading.enumerate()]


def test_notice_worker_audit_callback_writes_case_audit(tmp_path):
    """worker 回呼契約：actor 固定「系統（通知）」、detail 附通知編號、不遞增版本。"""
    client = _client(tmp_path / "cases.sqlite3")
    signed = _sign_case(client)
    workspace = client.app.state.workspace
    # 直接呼叫 lifespan 掛給 worker 的同一個回呼（不必等背景執行緒的輪詢）。
    app._notice_audit_callback(workspace)(
        signed["id"], "notice_sent", "通知已寄出（file）", "notice-1")
    detail = client.get(f"/api/cases/{signed['id']}").json()
    last = detail["audit"][-1]
    assert (last["action"], last["actor"]) == ("notice_sent", "系統（通知）")
    assert last["detail"].endswith("（notice-1）")
    assert detail["revision"] == signed["revision"]   # 稽核不遞增業務版本


def test_notice_worker_lifespan_starts_and_stops(tmp_path, monkeypatch, capsys):
    """start_worker=True 明確覆寫環境設定：lifespan 起停 worker，transport 提示不丟棄。"""
    monkeypatch.setenv("GRANTFLOW_WORKER_INTERVAL", "30")   # 測試期間不真的跑一輪
    api = app.create_app(tmp_path / "cases.sqlite3", start_worker=True)
    assert "[notice]" in capsys.readouterr().out
    with TestClient(api, client=("127.0.0.1", 41003)) as client:
        client.headers.update(_headers("demo"))
        assert client.get("/healthz").status_code == 200
        worker = api.state.delivery_worker
        assert worker is not None and worker.is_alive()
    worker.join(10)
    assert not worker.is_alive()


def _worker_module():
    """以檔案路徑載入 ``scripts/notice_worker.py``（scripts 不是套件）。"""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "notice_worker", BASE / "scripts" / "notice_worker.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_worker_script_imports_and_dry_runs(tmp_path, monkeypatch):
    """獨立 worker 腳本可 import 並對空資料庫乾跑；--transport file 不依環境挑選。

    外殼若已設 ``GRANTFLOW_NOTICE_TRANSPORT=smtp`` 與 ``GRANTFLOW_OUTBOUND=1``，一次冒煙
    就可能真的寄信給申請人：故把 select_transport 換成「一叫即失敗」，證明 --transport
    file 完全不查環境（Task 8 的 E2E 亦按同一原則固定 file）。
    """
    module = _worker_module()

    def _boom(*_args, **_kwargs):
        raise AssertionError("--transport file 不得依環境挑選 transport")

    monkeypatch.setenv("GRANTFLOW_NOTICE_TRANSPORT", "smtp")
    monkeypatch.setenv("GRANTFLOW_OUTBOUND", "1")
    monkeypatch.setenv("GRANTFLOW_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("GRANTFLOW_NOTICE_FROM", "grants@example.test")
    monkeypatch.setattr(module, "select_transport", _boom)

    database = tmp_path / "cases.sqlite3"
    outbox = tmp_path / "outbox"
    code = module.main(["--db", str(database), "--once", "--transport", "file",
                        "--outbox", str(outbox)])
    assert code == 0
    assert database.exists()                      # 乾跑也要建表，佇列頁才查得到
    assert not list(outbox.glob("*.eml"))         # 空佇列不應寫出任何郵件


def test_worker_script_writes_case_audit_and_outbox(tmp_path):
    """腳本送出的結果必須回寫個案審計：獨立 worker 沒有 app.py 掛的同一個回呼。

    漏了回呼時佇列會變 `sent`、outbox 也有 `.eml`，但個案頁永遠看不到「通知已寄出」，
    等於把「寄送結果寫審計」的承諾吃掉一半。
    """
    database = tmp_path / "cases.sqlite3"
    client = _client(database)
    signed = _sign_case(client)
    notice_id = client.post(
        f"/api/cases/{signed['id']}/notifications").json()["notification"]["id"]

    outbox = tmp_path / "outbox"
    code = _worker_module().main(["--db", str(database), "--once", "--transport", "file",
                                  "--outbox", str(outbox)])
    assert code == 0
    assert [path.name for path in outbox.glob("*.eml")] == [f"{notice_id}.eml"]

    audit = client.get(f"/api/cases/{signed['id']}").json()["audit"]
    sent = [row for row in audit if row["action"] == "notice_sent"]
    assert len(sent) == 1
    assert (sent[0]["actor"], sent[0]["detail"].endswith(f"（{notice_id}）")) == (
        "系統（通知）", True)


def test_worker_script_once_returns_one_when_notice_dead(tmp_path, capsys):
    """--once 有通知判死時回 1（排程要能告警），且判死同樣留下 audit、不寫 .eml。"""
    database = tmp_path / "cases.sqlite3"
    client = _client(database)
    signed = _sign_case(client)
    notice_id = client.post(
        f"/api/cases/{signed['id']}/notifications").json()["notification"]["id"]
    # 弄壞收件人資料：transport 判 permanent → 同一輪即判死，檔案型 outbox 寫不出任何信。
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE notifications SET recipients_json='不是 JSON' WHERE id=?",
                           (notice_id,))

    outbox = tmp_path / "outbox"
    code = _worker_module().main(["--db", str(database), "--once", "--transport", "file",
                                  "--outbox", str(outbox)])
    assert code == 1
    assert "判死" in capsys.readouterr().out
    assert not list(outbox.glob("*.eml"))

    audit = client.get(f"/api/cases/{signed['id']}").json()["audit"]
    dead = [row for row in audit if row["action"] == "notice_dead"]
    assert len(dead) == 1 and dead[0]["actor"] == "系統（通知）"


# ---------- 最終整支審查整改：取消後重派、確認時輸出閘門、數值設定與真實 worker ----------

def test_cancelled_notice_is_requeued_on_redispatch(tmp_path):
    """取消後重派必須復活同一條佇列列（規格 §5）：回 created=true 且不再是待派發。

    修正前：取消後同鍵重派只回既有（cancelled）記錄，批次派發回報 duplicate，
    但 pending_notices 仍把個案列為待派發——操作員會反覆確認一個永遠不動的佇列。
    """
    client = _client(tmp_path / "cases.sqlite3")
    signed = _sign_case(client)
    workspace = client.app.state.workspace
    first = workspace.notice_dispatch(signed["id"], "經辦")
    assert first["created"] is True
    notice_id = first["notification"]["id"]

    assert client.post(f"/api/notifications/{notice_id}/cancel",
                       json={"reason": "派錯了"}).json()["state"] == "cancelled"
    assert workspace.pending_notices()["total"] == 1      # 取消＝未派發

    again = workspace.notice_dispatch(signed["id"], "經辦")
    assert again["created"] is True
    assert (again["notification"]["id"], again["notification"]["state"]) == \
        (notice_id, "queued")
    assert workspace.pending_notices()["total"] == 0
    assert workspace.notices(case_id=signed["id"])["total"] == 1   # 復活原列，不新增

    # 已是有效通知（queued）時再派發：維持 created=false，不重複通知也不重複稽核。
    duplicate = workspace.notice_dispatch(signed["id"], "經辦")
    assert duplicate["created"] is False and duplicate["notification"]["state"] == "queued"
    actions = [row["action"] for row in
               client.get(f"/api/cases/{signed['id']}").json()["audit"]]
    assert (actions.count("notice_queued"), actions.count("notice_cancelled")) == (2, 1)

    # 批次派發對「取消後重派」同樣回報 created，不是 duplicate。
    assert client.post(f"/api/notifications/{notice_id}/cancel",
                       json={"reason": "再取消一次"}).status_code == 200
    batch = client.post("/api/notifications/dispatch", json={"case_ids": [signed["id"]]})
    assert batch.status_code == 200
    rows = batch.json()["results"]
    assert [row["status"] for row in rows] == ["created"]
    assert rows[0]["notification"]["state"] == "queued"


def test_dispatch_gates_confirm_time_body_and_audits_hits(tmp_path):
    """預覽與派發共用同一個輸出閘門（規格 §6）：預覽即實際寄出的文字，命中另列。

    簽發時只檢查 decision.notice；頁腳是派發時才拼接的外部文字。台賬外金額只
    標記不竄改，頁腳電郵則由去識別化取代——兩者都必須反映在預覽與落庫的正文。
    """
    configs = _configs_with_notice(tmp_path)
    (configs / "notices" / "HK-ACC-2027.yaml").write_text(
        'footer: "查詢：secretariat@example.test；本計劃另設上限 HK$999,999。"\n',
        encoding="utf-8")
    client = _client(tmp_path / "cases.sqlite3", configs=configs)
    signed = _sign_case(client)
    workspace = client.app.state.workspace

    preview = workspace.notice_preview(signed["id"])
    preview_body = preview["draft"]["body"]
    assert "999,999" in preview_body                 # 台賬外數字只標記，不竄改原文
    assert "secretariat@example.test" not in preview_body
    assert "[EMAIL_" in preview_body                 # 預覽即去識別化後的寄出文字
    assert preview["gate_hits"]["email"] == 1
    assert preview["gate_hits"]["數字幻覺"] >= 1

    notification = workspace.notice_dispatch(signed["id"], "經辦")["notification"]
    body = notification["body"]
    assert body == preview_body                      # 預覽與實際寄出逐字相同
    assert notification["body_hash"] == hashlib.sha256(body.encode("utf-8")).hexdigest()
    # 冪等鍵綁定的是「確認前的草稿正文」，不是閘門後正文：兩者分工不同。
    detail, config = workspace._case_detail(signed["id"])
    draft = build_draft(detail, config)
    assert notification["idempotency_key"] == draft.idempotency_key
    assert draft.body != body

    queued = [row for row in
              client.get(f"/api/cases/{signed['id']}").json()["audit"]
              if row["action"] == "notice_queued"]
    assert len(queued) == 1
    assert "輸出閘門命中" in queued[0]["detail"] and "數字幻覺" in queued[0]["detail"]


def test_duplicate_dispatch_does_not_touch_case_row(tmp_path):
    """純重複確認不得寫個案：無新審計、不遞增版本（否則每次確認都白佔寫鎖）。"""
    client = _client(tmp_path / "cases.sqlite3")
    signed = _sign_case(client)
    workspace = client.app.state.workspace
    first = workspace.notice_dispatch(signed["id"], "經辦")
    before = client.get(f"/api/cases/{signed['id']}").json()

    duplicate = workspace.notice_dispatch(signed["id"], "經辦")
    assert duplicate["created"] is False
    assert duplicate["notification"]["id"] == first["notification"]["id"]

    after = client.get(f"/api/cases/{signed['id']}").json()
    assert len(after["audit"]) == len(before["audit"])
    assert (after["revision"], after["audit"]) == (signed["revision"], before["audit"])


def test_disabled_worker_ignores_unparsable_numeric_env(tmp_path):
    """GRANTFLOW_WORKER=0 時數值設定不得令 import app 失敗（修正前 import 即爆）。

    於子行程真正重跑 `python -c "import app"` 才有意義：in-process 的 ``app`` 已
    在 conftest 設定環境前 import 完畢，重現不到「import 時就解析數值」的缺陷。
    """
    env = {**os.environ,
           "GRANTFLOW_DB": str(tmp_path / "cases.sqlite3"),
           "GRANTFLOW_WORKER": "0",
           "GRANTFLOW_WORKER_INTERVAL": "abc",
           "GRANTFLOW_NOTICE_MAX_ATTEMPTS": "many",
           "GRANTFLOW_NOTICE_BACKOFF_BASE": "-5",
           "GRANTFLOW_NOTICE_BACKOFF_CAP": "inf",
           "GRANTFLOW_NOTICE_SEND_TIMEOUT": "0",
           "GRANTFLOW_NOTICE_TRANSPORT": "file",
           "PYTHONIOENCODING": "utf-8"}
    env.pop("GRANTFLOW_OUTBOUND", None)
    script = (
        "from fastapi.testclient import TestClient\n"
        "import app\n"
        "with TestClient(app.app, client=('127.0.0.1', 41010)) as client:\n"
        "    assert client.get('/healthz').status_code == 200\n"
        "print('served')\n")
    done = subprocess.run([sys.executable, "-c", script], cwd=BASE, env=env,
                          capture_output=True, encoding="utf-8", errors="replace",
                          timeout=120)
    # 子行程會印出中文啟動訊息：用 locale（Windows 常為 gbk）解 UTF-8 會令
    # stdout 變 None（reader 執行緒解碼失敗），故上面明示 UTF-8 並容錯。
    assert done.returncode == 0, done.stderr or ""
    assert "served" in (done.stdout or "")


def test_notice_worker_limits_clamp_bad_numeric_env(tmp_path, monkeypatch):
    """啟用 worker 時的數值設定：非法值回預設、超範圍夾緊，且不影響啟動。"""
    monkeypatch.setenv("GRANTFLOW_WORKER_INTERVAL", "30")
    monkeypatch.setenv("GRANTFLOW_NOTICE_MAX_ATTEMPTS", "0")
    monkeypatch.setenv("GRANTFLOW_NOTICE_BACKOFF_BASE", "-5")
    monkeypatch.setenv("GRANTFLOW_NOTICE_BACKOFF_CAP", "not-a-number")
    monkeypatch.setenv("GRANTFLOW_NOTICE_SEND_TIMEOUT", "0")
    api = app.create_app(tmp_path / "cases.sqlite3", start_worker=True)
    with TestClient(api, client=("127.0.0.1", 41011)) as client:
        assert client.get("/healthz").status_code == 200
        worker = api.state.delivery_worker
        assert worker is not None and worker.interval == 30
        assert worker.limits == {"max_attempts": 1, "backoff_base": 0,
                                 "backoff_cap": 3600, "send_timeout": 1}
    worker.join(10)
    assert not worker.is_alive()


def test_worker_delivers_queued_notice_to_file_outbox(tmp_path, monkeypatch):
    """真實背景 worker（生產路徑）：0.1 秒一輪把 queued 通知寫成 .eml 並回寫審計。"""
    database = tmp_path / "cases.sqlite3"
    outbox = tmp_path / "outbox"
    monkeypatch.setenv("GRANTFLOW_NOTICE_TRANSPORT", "file")
    monkeypatch.delenv("GRANTFLOW_OUTBOUND", raising=False)
    monkeypatch.setenv("GRANTFLOW_OUTBOX_DIR", str(outbox))
    monkeypatch.setenv("GRANTFLOW_WORKER_INTERVAL", "0.1")
    client = _client(database)
    signed = _sign_case(client)
    notice_id = client.post(
        f"/api/cases/{signed['id']}/notifications").json()["notification"]["id"]

    api = app.create_app(database, start_worker=True)
    with TestClient(api, client=("127.0.0.1", 41012)) as live:
        live.headers.update(_headers("demo"))
        deadline = time.monotonic() + 15
        state = ""
        while time.monotonic() < deadline:
            state = live.get(f"/api/notifications/{notice_id}").json().get("state", "")
            if state == "sent":
                break
            time.sleep(0.2)
        assert state == "sent", f"通知未在期限內寄出（state={state!r}）"
        # 審計在狀態提交後才寫：再看一次個案稽核，最多等同樣的期限。
        audit: list[dict] = []
        while time.monotonic() < deadline:
            audit = live.get(f"/api/cases/{signed['id']}").json()["audit"]
            if any(row["action"] == "notice_sent" for row in audit):
                break
            time.sleep(0.2)
        worker = api.state.delivery_worker
    worker.join(10)
    assert not worker.is_alive()
    assert (outbox / f"{notice_id}.eml").is_file()
    sent = [row for row in audit if row["action"] == "notice_sent"]
    assert len(sent) == 1 and sent[0]["actor"] == "系統（通知）"
