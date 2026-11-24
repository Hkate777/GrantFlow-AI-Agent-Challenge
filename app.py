"""GrantFlow local operator workstation."""
from __future__ import annotations

import argparse
import io
import ipaddress
import json
import os
import sqlite3
import sys
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictFloat
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.staticfiles import StaticFiles

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "src"))

from kkg import __version__
from kkg.auth import AccountDisabled, AuthError, AuthStore, Forbidden, Identity
from kkg.delivery import DeliveryWorker, MissingNotification, ensure_schema
from kkg.guard import review_output, scan_prompt_injection
from kkg.llm import MockLLM, get_llm
from kkg.models import Finding, FindingType, Milestone, ReviewScore, Severity, identity_key
from kkg.notice import env_number, select_transport
from kkg.output_gate import gate_bundle, gate_directory, gate_text
from kkg.pipeline import Pipeline, load_applications
from kkg.privacy import scan_sensitive
from kkg.program import Program
from kkg.region import Region
from kkg import script as script_std
from kkg.serve import (IPReputation, RateLimiter, RuntimeConfig,
                       apply_security_headers, client_ip, security_event)
from kkg.storage import CaseStore, MissingCase, WorkspaceConflict
from kkg.submission import (MAX_FILES, MAX_FILE_BYTES, MAX_METADATA_BYTES, MAX_UPLOAD_BYTES,
                            message_id_of, read_message, read_metadata)
from kkg.summarize import reviewer_pack
from kkg.track import Disbursement, PeriodicReport, management_report
from kkg.workspace import Workspace, mask_foreign_app_ids


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Revision(Input):
    revision: int = Field(ge=1, strict=True)


class ScoreRow(Input):
    reviewer: str = Field(max_length=120)
    reviewer_id: str | None = Field(default=None, max_length=120)
    criteria: dict[str, Any]
    comment: str = Field(default="", max_length=4000)


class ScoresInput(Revision):
    scores: list[ScoreRow] = Field(max_length=100)
    actor: str = "本機操作員"


class OwnScoreInput(Revision):
    """P1-04：評審本人單行評分——評委名以服務端身份為準，不接受前端指定。"""
    criteria: dict[str, Any]
    comment: str = Field(default="", max_length=4000)


class AssignInput(Revision):
    reviewer_id: str = Field(max_length=120)


class ConflictInput(Revision):
    has_conflict: bool
    note: str = Field(default="", max_length=2000)


class ResolutionInput(Revision):
    actor: str
    reason: str


class DecisionInput(ResolutionInput):
    outcome: Literal["approved", "declined"]


class ScriptAuditInput(Input):
    text: str = Field(max_length=200_000)
    region: str = Field(max_length=8)


class SecurityScanInput(Input):
    text: str = Field(max_length=200_000)
    source: str = Field(default="", max_length=200)
    use_llm: bool = False  # 語義端點可選啟用 LLM 專門模型；Mock 如實降級


class LoginInput(Input):
    username: str = Field(max_length=120)
    password: str = Field(max_length=200)


class DisableInput(Input):
    username: str = Field(max_length=120)
    restore: bool = False


class BatchNoticeInput(Input):
    """批次預覽／派發的個案清單：上限 50 筆，避免單次請求無限膨脹。"""

    case_ids: list[str] = Field(min_length=1, max_length=50)


class NoticeReasonInput(Input):
    """取消與退信都要填原因：稽核與事後追查靠這一欄。"""

    reason: str = Field(min_length=1, max_length=2000)


class MilestoneRow(Input):
    name: str = Field(max_length=200)
    due: str
    status: Literal["pending", "done"] = "pending"


class ReportRow(Input):
    name: str = Field(max_length=200)
    due: str
    submitted_at: str = ""


class PaymentRow(Input):
    name: str = Field(max_length=200)
    due: str
    amount: StrictFloat
    paid_amount: StrictFloat = 0
    paid_at: str = ""


class ProjectInput(Revision):
    actor: str
    milestones: list[MilestoneRow] = Field(max_length=200)
    periodic_reports: list[ReportRow] = Field(max_length=200)
    disbursements: list[PaymentRow] = Field(max_length=200)


def _programs(directory: Path) -> dict[str, Program]:
    programs = {}
    for config in sorted(directory.glob("*.yaml")):
        program = Program.load(config)
        if program.program_id in programs:
            raise ValueError(f"計劃編號重複：{program.program_id}")
        programs[program.program_id] = program
    if not programs:
        raise ValueError("找不到任何計劃設定。")
    return programs


def _loopback(request: Request) -> bool:
    try:
        return request.client is not None and ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        return False


async def _uploaded_file(upload, limit: int) -> bytes:
    if not isinstance(upload, UploadFile) or not upload.filename:
        raise ValueError("請選擇檔案。")
    blob = await upload.read(limit + 1)
    if len(blob) > limit:
        raise ValueError(f"檔案過大：{upload.filename}")
    return blob


async def _intake_form(request: Request) -> tuple[dict, list[tuple[str, bytes]], dict]:
    async with request.form(max_files=MAX_FILES, max_fields=MAX_FILES + 3, max_part_size=MAX_METADATA_BYTES) as form:
        raw = form.get("metadata")
        if not isinstance(raw, str):
            raise ValueError("缺少申請表單。")
        metadata = read_metadata(raw)
        files = []
        for upload in form.getlist("files"):
            payload = await _uploaded_file(upload, MAX_FILE_BYTES)
            files.append((upload.filename, payload))
        options = {"actor": form.get("actor", ""), "revision": form.get("revision"),
                   "removed": form.getlist("removed_files")}
    return metadata, files, options


def _demo_scores() -> dict[str, list[ReviewScore]]:
    data = BASE / "data/demo/reviews/reviews_demo.json"
    reviews: dict[str, list[ReviewScore]] = {}
    for row in json.loads(data.read_text(encoding="utf-8")):
        reviews.setdefault(row["app_id"], []).append(ReviewScore(
            reviewer=row["reviewer"], criteria=row["criteria"], comment=row.get("comment", "")))
    return reviews


def _auth_guard(request: Request) -> Identity:
    """全局認證閘：放行首頁/靜態/登入端點，其餘要求已認證身份（P0-06）。"""
    if request.url.path in {"/", "/healthz", "/readyz", "/api/auth/login"} or request.url.path.startswith("/static"):
        return Identity("anonymous", "匿名", "anonymous")
    auth_store: AuthStore = request.app.state.auth
    try:
        identity = auth_store.identity_from_header(request.headers.get("authorization"))
    except AccountDisabled as exc:
        raise HTTPException(403, str(exc)) from exc
    except AuthError as exc:
        raise HTTPException(401, str(exc),
                            headers={"WWW-Authenticate": 'Basic realm="GrantFlow", charset="UTF-8"'}) from exc
    request.state.identity = identity
    return identity


def _require_identity(request: Request) -> Identity:
    """寫操作與導出強制已認證身份；操作者以服務端身分為準（前端自填 actor 不作授權/審計）。"""
    identity = getattr(request.state, "identity", None) or _auth_guard(request)
    if identity.account_id == "anonymous":
        raise HTTPException(401, "請先登入。",
                            headers={"WWW-Authenticate": 'Basic realm="GrantFlow", charset="UTF-8"'})
    return identity


def _require_role(*roles: str):
    """P0-07 角色守衛工廠：admin 可執行一切，其餘角色須在允許清單內。"""
    def dependency(identity: Identity = Depends(_require_identity)) -> Identity:
        if identity.role != "admin" and identity.role not in roles:
            raise Forbidden("此操作需要角色：" + "、".join(roles) +
                            f"（當前角色：{identity.role}）。")
        return identity
    return dependency


# P0-07 角色矩陣（職責分離）：經辦=收件/補件/複議/指派評審；評委=評分；主管=簽發；財務=台帳。
ROLE_SUBMIT = ("operator",)
ROLE_MATERIALS = ("operator",)
ROLE_SCORES = ("reviewer",)
ROLE_RESOLVE = ("operator",)
ROLE_ASSIGN = ("operator",)   # P1-04：評審指派（經辦）
ROLE_SIGN = ("approver",)
ROLE_PROJECT = ("finance",)
# 通知含申請人聯絡方式與結果內容：評委與財務一律不可見（admin 由 _require_role 放行）。
ROLE_NOTICE = ("operator", "approver")

RECEIPT_NOTE = ("本回執只確認系統已收到申請，不代表受理、通過或資助承諾；正式結果由授權人簽發。"
                "截止判定按下載時的計劃設定計算；收件時刻與時區以本回執所示為準。")


def _blind(detail: dict, identity: Identity) -> dict:
    """P1-04 盲評投影：評審角色在簽發前只見自己的評分與狀態
    （他人評分、加權總分、分歧標記均不可見；簽發後個案全量可見）。

    P0-03：不論是否已簽發，評審見到的跨個案批次發現一律遮蔽其他申請編號
    （與 workspace.traceability 共用同一套遮罩，避免詳情／評審包／可追溯不一致）。
    """
    if identity.role != "reviewer":
        return detail
    masked = mask_foreign_app_ids(detail.get("findings") or [], detail.get("app_id") or "")
    if detail.get("decision"):
        return {**detail, "findings": masked}
    mine = [row for row in detail["scores"] if row.get("reviewer_id") == identity.account_id]
    assessment = {key: detail["assessment"][key] for key in ("status", "holds", "todos")
                  if key in detail["assessment"]}
    return {**detail, "findings": masked, "scores": mine, "assessment": assessment}


def _require_case_access(detail: dict, identity: Identity) -> None:
    """P0-03 個案級授權：評審角色只可查閱「已指派且未迴避」的個案。

    經辦、主管、財務與 admin 屬機構內部職責，讀取範圍不變；評審多為外部或
    兼任人員，以個案指派作為最小授權範圍——詳情、評審包、可追溯物料與管理
    報告一律同受此限。升級前的舊個案沒有 assignments 鍵，等同未指派。
    """
    if identity.role != "reviewer":
        return
    rows = detail.get("assignments") or []
    if not any(row.get("reviewer_id") == identity.account_id and row.get("status") != "recused"
               for row in rows):
        raise Forbidden("此個案未指派給你，或你已申報迴避，無法查閱。")


def _notice_audit_callback(workspace: Workspace):
    """背景 worker 的寄送結果回寫個案審計：actor 固定「系統（通知）」並附通知編號。

    只寫審計、不遞增業務版本；回呼本身的例外由 delivery 的 `_emit` 吞掉，單一通知
    的稽核失敗不會拖累同輪其他通知。抽成模組層函式而非內嵌 lambda，是為了讓回呼
    契約（actor 與 detail 格式）可被直接測試。
    """
    def record(case_id: str, action: str, detail: str, notice_id: str) -> None:
        workspace.append_audit(case_id, action, "系統（通知）", f"{detail}（{notice_id}）")
    return record


def create_app(database: str | Path | None = None, configs: Path | None = None,
               runtime: RuntimeConfig | None = None,
               start_worker: bool | None = None) -> FastAPI:
    database = database or os.environ.get("GRANTFLOW_DB") or BASE / "output/grantflow.sqlite3"
    runtime = runtime or RuntimeConfig.from_env()
    auth_store = AuthStore(Path(database).parent / "auth.sqlite3")
    created = auth_store.ensure_defaults(os.environ.get("GRANTFLOW_BOOTSTRAP_PASSWORD"),
                                         demo=not runtime.remote_access)
    if runtime.remote_access:
        # 即使沿用了本機演示資料庫，遠端部署也一律停用弱口令角色賬號。
        for demo_account in ("demo", "reviewer_demo", "approver_demo", "finance_demo"):
            auth_store.set_disabled(demo_account, disabled=True)
    if "admin" in created:
        print(f"[auth] 初始管理員：admin / {created['admin']}（請立即記錄並更換口令）")
        if "demo" in created:
            print("[auth] 本機演示賬號已建立（口令 demo）；遠端部署會自動停用。")
    notices_dir = (configs or BASE / "configs") / "notices"
    workspace = Workspace(CaseStore(database), _programs(configs or BASE / "configs"),
                          notices=notices_dir)
    # 通知佇列資料表在啟動時一次建好（寫入交易）。讀取路徑只查 sqlite_master、不再執行
    # DDL：並行讀取各自把 deferred 交易升級成寫入時，SQLite 會立刻回 database is locked，
    # 令首次進入佇列頁拿到 500（busy timeout 救不了讀取升級）。
    with workspace.store.transaction(write=True) as connection:
        ensure_schema(connection)

    # 通知傳送端只解析一次：lifespan 的 worker 與端點共用同一實例。
    outbox_dir = Path(os.environ.get("GRANTFLOW_OUTBOX_DIR")
                      or (Path(database).parent / "outbox"))
    transport, transport_notes = select_transport(
        dict(os.environ), remote_access=runtime.remote_access, outbox_dir=outbox_dir)
    # 回落或停用的原因不再默默丟棄：啟動時逐行提示，避免「以為已寄出」。
    for note in transport_notes:
        print(f"[notice] {note}")
    # start_worker 明確傳參優先（E2E 與測試靠它），否則讀環境變數，未設視為啟用。
    worker_enabled = ((os.environ.get("GRANTFLOW_WORKER", "1") != "0")
                      if start_worker is None else start_worker)
    # 寄送數值設定只在 worker 啟用時解析：停用 worker 的部署（含單元測試）不該
    # 因為打錯的 GRANTFLOW_NOTICE_* 而連 import app 都失敗。非法值一律回預設，
    # 超範圍值夾緊（間隔下限 0.1 秒、嘗試次數下限 1、退避不為負、逾時下限 1 秒）。
    worker_interval = 2.0
    worker_limits: dict[str, int] = {}
    if worker_enabled:
        environment = dict(os.environ)
        worker_interval, _ = env_number(environment, "GRANTFLOW_WORKER_INTERVAL", 2.0,
                                        kind=float, minimum=0.1)
        worker_limits = {
            "max_attempts": env_number(environment, "GRANTFLOW_NOTICE_MAX_ATTEMPTS", 5,
                                       kind=int, minimum=1)[0],
            "backoff_base": env_number(environment, "GRANTFLOW_NOTICE_BACKOFF_BASE", 30,
                                       kind=int, minimum=0)[0],
            "backoff_cap": env_number(environment, "GRANTFLOW_NOTICE_BACKOFF_CAP", 3600,
                                      kind=int, minimum=0)[0],
            "send_timeout": env_number(environment, "GRANTFLOW_NOTICE_SEND_TIMEOUT", 120,
                                       kind=int, minimum=1)[0],
        }

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        """啟動背景派發 worker、關閉時停止；停用時不建立也不掛 state。"""
        worker = None
        if worker_enabled:
            worker = DeliveryWorker(
                database, transport, interval=worker_interval,
                # 寄送結果回寫個案審計（不遞增業務版本）。
                on_event=_notice_audit_callback(workspace),
                from_address=os.environ.get("GRANTFLOW_NOTICE_FROM", ""),
                **worker_limits)
            worker.start()
            _app.state.delivery_worker = worker
        try:
            yield
        finally:
            if worker is not None:
                worker.stop()

    def _reviewer_account(reviewer_id: str) -> dict:
        """P1-04：指派前對 auth 校驗——賬號須存在、為 reviewer 角色且啓用中。"""
        found = [row for row in auth_store.list_accounts()
                 if row["id"] == (reviewer_id or "").strip().casefold()]
        if not found or found[0]["role"] != "reviewer" or found[0]["disabled"]:
            raise ValueError("找不到可指派的評審賬號（須為啓用中的 reviewer 賬號）。")
        return found[0]

    api = FastAPI(title="GrantFlow", version=__version__, docs_url=None, redoc_url=None,
                  lifespan=lifespan,
                  dependencies=[Depends(_auth_guard)])
    api.add_middleware(TrustedHostMiddleware, allowed_hosts=list(runtime.allowed_hosts))
    api.state.auth = auth_store  # P0-06：guard 與 auth 端點共用身份存儲
    api.state.workspace = workspace  # 通知端點（Task 6）與 lifespan 掛勾共用同一個工作台
    api.state.runtime = runtime
    limiter = RateLimiter(runtime.rate_per_minute)
    reputation = IPReputation(runtime.auth_fail_limit, runtime.ban_minutes)
    log_directory = Path(database).parent

    def _guard_response(message: str, status: int, retry: int = 0) -> JSONResponse:
        reply = JSONResponse({"detail": message}, status_code=status)
        if retry:
            reply.headers["Retry-After"] = str(retry)
        apply_security_headers(reply, runtime)
        return reply

    @api.middleware("http")
    async def network_guard(request: Request, call_next):
        path = request.url.path
        address = client_ip(request, trust_proxy=runtime.trust_proxy)
        # 健康檢查供負載均衡器使用：不帶業務資料、不做認證，也不受失敗封鎖影響。
        if path in {"/healthz", "/readyz"}:
            response = await call_next(request)
            apply_security_headers(response, runtime)
            return response
        if not runtime.network_allowed(address) or (not runtime.remote_access and not _loopback(request)):
            security_event(log_directory, "denied-network", address, path)
            return _guard_response("工作台不接受此來源的連線。", 403)
        banned, retry = reputation.banned(address)
        if banned:
            security_event(log_directory, "address-banned", address, path)
            return _guard_response("連線已被暫時封鎖，請稍後重試。", 429, retry)
        allowed, retry = limiter.allow(address)
        if not allowed:
            security_event(log_directory, "rate-limited", address, path)
            return _guard_response("請求過於頻繁，請稍後重試。", 429, retry)
        origin = request.headers.get("origin")
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin is not None:
            scheme = (request.headers.get("x-forwarded-proto", request.url.scheme)
                      if runtime.trust_proxy else request.url.scheme)
            host = (request.headers.get("x-forwarded-host") if runtime.trust_proxy else None) \
                or request.headers.get("host", request.url.netloc)
            local_origin = f"{scheme}://{host}"
            if origin != local_origin and origin not in runtime.public_origins:
                security_event(log_directory, "origin-rejected", address, path, origin[:200])
                return _guard_response("請在工作台內操作。", 403)
        length = request.headers.get("content-length")
        if length and (not length.isdecimal() or len(length) > 10 or int(length) > MAX_UPLOAD_BYTES + 256 * 1024):
            security_event(log_directory, "oversized-request", address, path)
            return _guard_response("請求大小超出上限。", 413)
        response = await call_next(request)
        if response.status_code in {401, 403}:
            reputation.record_failure(address)
            security_event(log_directory, "auth-failure", address, path, f"status={response.status_code}")
        elif response.status_code < 400:
            reputation.record_success(address)
        elif response.status_code in {413, 429}:
            security_event(log_directory, "throttled", address, path, f"status={response.status_code}")
        apply_security_headers(response, runtime)
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @api.exception_handler(ValueError)
    async def invalid_input(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @api.exception_handler(WorkspaceConflict)
    async def state_conflict(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @api.exception_handler(MissingCase)
    async def case_missing(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @api.exception_handler(MissingNotification)
    async def notification_missing(_request, exc):
        # 未知通知編號是「找不到」而非輸入錯誤：不可落到 ValueError 的 422。
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @api.exception_handler(Forbidden)
    async def role_denied(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @api.get("/healthz")
    def healthz():
        """存活探測：證明進程在線，供容器協調器與反向代理使用。"""
        return {"status": "ok", "version": __version__}

    @api.get("/readyz")
    def readyz():
        """就緒探測：確認個案資料庫可讀寫，否則回 503 讓流量暫停進入。"""
        try:
            with workspace.store.transaction() as connection:
                connection.execute("SELECT 1").fetchone()
        except sqlite3.Error as exc:
            return JSONResponse({"status": "unavailable", "detail": str(exc)}, status_code=503)
        return {"status": "ready"}

    @api.get("/", response_class=FileResponse)
    def index():
        return FileResponse(BASE / "web/index.html")

    @api.get("/api/programs")
    def programs():
        return [{**asdict(program), "rule_version": program.rule_version} for program in workspace.programs.values()]

    @api.get("/api/cases")
    def cases(limit: int | None = None, offset: int = 0,
              identity: Identity = Depends(_require_identity)):
        # 不帶分頁參數 → 舊形狀（純陣列，相容既有前端）；帶 limit → 分頁對象。
        # P0-03：評審角色只回傳本人被指派且未迴避的個案（total 同步縮小）。
        result = workspace.list(limit=limit, offset=offset,
                                reviewer_id=identity.account_id if identity.role == "reviewer" else None)
        if identity.role == "reviewer":
            # P1-04 盲評：簽發前列表隱去加權總分；簽發後（approved/declined）解除，
            # 與個案詳情、評審包的解盲時點一致。
            released = {"approved", "declined"}
            items = [item if item.get("status") in released else
                     {key: value for key, value in item.items() if key != "weighted_total"}
                     for item in result["items"]]
            result = {**result, "items": items}
        return result["items"] if limit is None else result

    @api.get("/api/cases/{case_id}")
    def case(case_id: str, identity: Identity = Depends(_require_identity)):
        detail = workspace.get(case_id)[0]
        _require_case_access(detail, identity)
        return _blind(detail, identity)

    @api.post("/api/demo")
    def seed(identity: Identity = Depends(_require_role(*ROLE_SUBMIT))):
        return {"added": workspace.seed(load_applications(BASE / "data/demo/applications"), _demo_scores())}

    @api.post("/api/cases", status_code=201)
    async def submit(request: Request, identity: Identity = Depends(_require_role(*ROLE_SUBMIT))):
        metadata, files, _ = await _intake_form(request)
        return await run_in_threadpool(workspace.submit, metadata, files, "web",
                                       actor=identity.display_name)

    @api.post("/api/mail", status_code=201)
    async def mail(request: Request, identity: Identity = Depends(_require_role(*ROLE_SUBMIT))):
        async with request.form(max_files=1, max_fields=0) as form:
            upload = form.get("message")
            raw = await _uploaded_file(upload, MAX_UPLOAD_BYTES)
            if not upload.filename.casefold().endswith(".eml"):
                raise ValueError("請選擇 .eml 郵件檔。")
        metadata, files = await run_in_threadpool(read_message, raw)
        message_id = await run_in_threadpool(message_id_of, raw)
        return await run_in_threadpool(workspace.submit, metadata, files, "email",
                                       actor=identity.display_name, message_id=message_id)

    @api.put("/api/cases/{case_id}/materials")
    async def amend(case_id: str, request: Request,
                    identity: Identity = Depends(_require_role(*ROLE_MATERIALS))):
        metadata, files, options = await _intake_form(request)
        raw_revision = options["revision"]
        if not isinstance(raw_revision, str) or not raw_revision.isdecimal() or len(raw_revision) > 12:
            raise ValueError("缺少有效的個案版本。")
        return await run_in_threadpool(workspace.amend, case_id, int(raw_revision),
                                       identity.display_name, metadata, files, options["removed"])

    @api.put("/api/cases/{case_id}/scores")
    def score(case_id: str, data: ScoresInput, identity: Identity = Depends(_require_role(*ROLE_SCORES))):
        # 遠端部署：評審身份必須綁定服務端登入帳號，忽略前端自填姓名/ID，
        # 同一帳號不得重複提交多份評分。本機演示模式保留舊行為以便重現示範。
        # P1-04：本端點為批量通道（本機演示/管理員更正用）；評審工作流請走下方 POST 身份綁定端點。
        remote = api.state.runtime.remote_access
        if remote and identity.role != "admin":
            # 遠端模式的評審不可用批量覆寫通道：否則可整批覆寫他人評分，繞過
            # 「已指派／已申報／未迴避」三閘。一律改走身份綁定的單行 upsert。
            if len(data.scores) != 1:
                raise ValueError("遠端模式每次只可提交本人一份評分。")
            row = data.scores[0]
            return _blind(workspace.score_own(case_id, data.revision, identity.account_id,
                                              identity.display_name, row.criteria, row.comment),
                          identity)
        rows: list[ReviewScore] = []
        for row in data.scores:
            payload = row.model_dump()
            payload["reviewer"] = identity.display_name if remote else row.reviewer
            payload["reviewer_id"] = (identity.account_id if remote else
                                      (row.reviewer_id or identity_key(row.reviewer)))
            rows.append(ReviewScore(**payload))
        detail = workspace.score(case_id, data.revision, rows, identity.display_name)
        # 本機演示模式保留批量通道（既有測試與示範依賴），但回應仍走盲評投影，
        # 避免評審藉回應看到他人評分與加權總分（寫入通道的讀取外洩）。
        return _blind(detail, identity)

    @api.post("/api/cases/{case_id}/scores")
    def score_own(case_id: str, data: OwnScoreInput,
                  identity: Identity = Depends(_require_role(*ROLE_SCORES))):
        # P1-04：評審本人獨立提交——服務端強制評委名/賬號綁定，按 reviewer_id upsert；
        # 須先獲指派並完成利益申報，申報衝突迴避者拒收。
        return _blind(workspace.score_own(case_id, data.revision, identity.account_id,
                                          identity.display_name, data.criteria, data.comment), identity)

    @api.post("/api/cases/{case_id}/assignments")
    def assign(case_id: str, data: AssignInput, identity: Identity = Depends(_require_role(*ROLE_ASSIGN))):
        account = _reviewer_account(data.reviewer_id)
        return workspace.assign(case_id, data.revision, identity.display_name,
                                account["id"], account["display_name"])

    @api.post("/api/cases/{case_id}/conflict")
    def declare_conflict(case_id: str, data: ConflictInput,
                         identity: Identity = Depends(_require_role(*ROLE_SCORES))):
        return _blind(workspace.declare(case_id, data.revision, identity.account_id,
                                        identity.display_name, data.has_conflict, data.note), identity)

    @api.get("/api/reviewers")
    def reviewers(identity: Identity = Depends(_require_role(*ROLE_ASSIGN))):
        """可指派的評審賬號（僅回傳賬號與顯示名；經辦指派面板用）。"""
        return [{"reviewer_id": row["id"], "display_name": row["display_name"]}
                for row in auth_store.list_accounts()
                if row["role"] == "reviewer" and not row["disabled"]]

    @api.post("/api/cases/{case_id}/resolution")
    def resolve(case_id: str, data: ResolutionInput, identity: Identity = Depends(_require_role(*ROLE_RESOLVE))):
        return workspace.resolve(case_id, data.revision, identity.display_name, data.reason)

    @api.post("/api/cases/{case_id}/decision")
    def sign(case_id: str, data: DecisionInput, identity: Identity = Depends(_require_role(*ROLE_SIGN))):
        return workspace.sign(case_id, data.revision, identity.display_name, data.reason, data.outcome)

    @api.put("/api/cases/{case_id}/project")
    def project(case_id: str, data: ProjectInput, identity: Identity = Depends(_require_role(*ROLE_PROJECT))):
        return workspace.track(case_id, data.revision, identity.display_name,
                               data.model_dump(exclude={"revision", "actor"}))

    @api.get("/api/cases/{case_id}/pack")
    def pack(case_id: str, identity: Identity = Depends(_require_identity)):
        detail, app = workspace.get(case_id)
        _require_case_access(detail, identity)  # P0-03：未指派／已迴避者不可取得評審包
        detail = _blind(detail, identity)  # P1-04：評審導出的評審包同樣盲評
        # 計劃定義優先序：簽發時快照（版本鎖定）→ 收件時快照 → 當前配置。
        # 避免同名計劃改版後出現「舊結果配新維度」的歷史包。
        decision = detail["decision"] or {}
        snapshot = decision.get("program_snapshot")
        if snapshot is None:
            with workspace.store.transaction() as connection:
                snapshot = workspace.store.snapshot(connection, case_id)
        if snapshot is not None:
            program = Program.from_snapshot(snapshot)
        else:
            program = workspace.program(app.program)
        findings = [Finding(**{**row, "finding_type": FindingType(row["finding_type"]),
                               "severity": Severity(row["severity"])}) for row in detail["findings"]]
        # 對外物料強制經輸出閘門：先去識別化，再對每個檔案套用 ensure_safe_output。
        bundle = gate_bundle(app, detail["extracted"], findings,
                             notice=detail["assessment"].get("notice") or "")
        with TemporaryDirectory(prefix="grantflow-pack-") as output:
            folder = reviewer_pack(bundle["application"], program, bundle["extracted"],
                                   bundle["findings"], output)
            gate_hits = gate_directory(folder, bundle["redactor"])
            review_json, json_hits = gate_text(json.dumps(detail["assessment"], ensure_ascii=False, indent=2),
                                               bundle["redactor"])
            findings_json, finding_hits = gate_text(json.dumps([asdict(f) for f in bundle["findings"]],
                                                               ensure_ascii=False, indent=2),
                                                    bundle["redactor"])
            buffer = io.BytesIO()
            with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
                for path in sorted(folder.glob("*.md")):
                    archive.write(path, path.name)
                archive.writestr("review.json", review_json)
                archive.writestr("findings.json", findings_json)
                if bundle["notice"]:
                    archive.writestr("result.md", bundle["notice"])
                if gate_hits or json_hits or finding_hits or bundle["gate_hits"]:
                    archive.writestr("gate_report.json", json.dumps(
                        {"files": gate_hits, "review": json_hits, "findings": finding_hits,
                         "notice": bundle["gate_hits"]}, ensure_ascii=False, indent=2))
        return Response(buffer.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": 'attachment; filename="reviewer-pack.zip"'})

    @api.get("/api/cases/{case_id}/traceability")
    def traceability(case_id: str, identity: Identity = Depends(_require_identity)):
        """即時可追溯物料：依據卡、合規分級、確定性評分與 Trace 評測。

        與 CLI `[7/7]` 共用同一套規則式生成邏輯；輸出已去識別化。這是能力
        可達性端點——Web 操作員無需跑命令列即可查閱五項可追溯模組的結果。
        """
        _require_case_access(workspace.get(case_id)[0], identity)  # P0-03：個案級授權
        # P1-04：評審角色在簽發前只以本人評分行作確定性評分樣本，避免繞過盲評。
        return workspace.traceability(
            case_id, reviewer_id=identity.account_id if identity.role == "reviewer" else None)

    @api.get("/api/cases/{case_id}/report", response_class=PlainTextResponse)
    def report(case_id: str, identity: Identity = Depends(_require_identity)):
        detail, app = workspace.get(case_id)
        _require_case_access(detail, identity)  # P0-03：評審不可越權讀取管理報告
        if detail["assessment"]["status"] != "approved":
            raise HTTPException(409, "請先簽發通過結果。")
        current = detail["project"]
        milestones = [Milestone(**{key: item[key] for key in ("name", "due", "status", "funding_release")})
                      for item in current["milestones"]]
        reports = [PeriodicReport(item["name"], item["due"], item["submitted_at"])
                   for item in current["periodic_reports"]]
        payments = [Disbursement(item["name"], item["due"], item["amount"], item["paid_amount"], item["paid_at"])
                    for item in current["disbursements"]]
        report_text = management_report(app.app_id, app.title, milestones, reports, disbursements=payments)
        safe_report, _ = gate_text(report_text)
        return safe_report

    @api.get("/api/cases/{case_id}/receipt")
    def receipt(case_id: str, format: Literal["json", "text"] = "json",
                identity: Identity = Depends(_require_identity)):
        """收件回執（P0-05）：確認系統已收到申請，並按計劃時區核對截止狀態。

        回執不代表受理、通過或資助承諾；正式結果仍由授權人簽發。升級前的舊個案
        沒有 `intake` 記錄，回執由既有收件欄位推導並標示 legacy。
        """
        detail, _app = workspace.get(case_id)
        _require_case_access(detail, identity)  # P0-03：個案級授權
        intake, deadline = detail["intake"], detail["deadline"]
        payload = {
            "receipt_id": intake["receipt_id"], "app_id": detail["app_id"],
            "program_id": detail["program_id"], "title": detail["title"],
            "applicant": detail["applicant"], "channel": intake["channel"],
            "received_at": intake["received_at"], "timezone": intake["timezone"],
            "digest": intake.get("digest", ""), "message_id": intake.get("message_id", ""),
            "deadline": deadline, "legacy": bool(intake.get("legacy")),
            "decision_outcome": (detail["decision"] or {}).get("outcome", ""),
            "note": RECEIPT_NOTE,
        }
        if format == "text":
            labels = {"on_time": "截止前收到", "late": "已過截止日",
                      "no_deadline": "計劃未設定截止日", "unknown": "無法判定收件日期"}
            # 只對申請人自由填寫的欄位去識別化；回執編號等結構化欄位原樣輸出
            # （整份再過閘門會把 8 位日期誤判成電話而破壞回執編號）。
            safe_title, _ = gate_text(str(detail["title"]))
            safe_applicant, _ = gate_text(str(detail["applicant"]))
            lines = [
                f"# 收件回執 · {intake['receipt_id']}",
                "",
                f"- 申請編號：{detail['app_id']}",
                f"- 資助計劃：{detail['program_id']}",
                f"- 項目名稱：{safe_title}",
                f"- 申請機構／人：{safe_applicant}",
                f"- 收件渠道：{intake['channel']}",
                f"- 服務端收件時間：{intake['received_at']}",
                f"- 計劃時區：{intake['timezone'] or '（未設定）'}",
                f"- 截止日期：{deadline['due'] or '（未設定）'}",
                f"- 截止判定：{labels.get(deadline['state'], deadline['state'])}",
            ]
            if intake.get("legacy"):
                lines.append("- 回執來源：由既有個案資料推導（升級前個案）")
            lines += ["", RECEIPT_NOTE]
            return PlainTextResponse("\n".join(lines), headers={
                "Content-Disposition": f'attachment; filename="{intake["receipt_id"]}.txt"'})
        return payload

    # ---------- P1-07／P1-08：通知派發端點（規格 §8） ----------
    # 預覽一律回 200 並帶 blockers（畫面要能解釋「為何現在不能寄」）；只有派發在
    # blockers 非空時以 WorkspaceConflict 回 409。狀態守衛由 workspace 決定，端點
    # 只轉述，不在這裡重新推導——同一套規則不可有第二份實作。
    @api.get("/api/notifications")
    def notifications(state: str | None = None, program_id: str | None = None,
                      limit: int = 50, offset: int = 0,
                      identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        """通知佇列：狀態、計劃與分頁篩選（只讀）。"""
        states = [state] if state else None
        limit, offset = max(0, min(limit, 500)), max(0, offset)
        if not program_id:
            return workspace.notices(states=states, limit=limit, offset=offset)
        # 通知列本身不帶計劃別：先以個案清單投影出計劃歸屬再篩選，分頁自行處理
        # （單一工作台的佇列量級足夠）。篩選參數不可靜默忽略。
        case_ids = {row["id"] for row in workspace.list()["items"]
                    if row.get("program_id") == program_id}
        rows = [row for row in workspace.notices(states=states)["items"]
                if row["case_id"] in case_ids]
        return {"items": rows[offset:offset + limit], "total": len(rows),
                "limit": limit, "offset": offset}

    @api.get("/api/notifications/pending")
    def pending_notifications(limit: int = 200, offset: int = 0,
                              identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        """已簽發但沒有有效通知的個案（派生清單，不落庫）。"""
        # 分頁上鎖：負數在 SQL 是「無上限」，等於一次拉出整個佇列。
        return workspace.pending_notices(limit=max(0, min(limit, 500)), offset=max(0, offset))

    @api.get("/api/cases/{case_id}/notice-preview")
    def notice_preview(case_id: str,
                       identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        """預覽通知草稿（收件人、主旨、正文）與阻斷原因。"""
        return workspace.notice_preview(case_id)

    @api.post("/api/cases/{case_id}/notifications", status_code=201)
    def notice_dispatch(case_id: str,
                        identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        """確認派發（冪等）：新建回 201、已存在回 200；未簽發或收件人無效回 409。"""
        result = workspace.notice_dispatch(case_id, identity.display_name)
        return JSONResponse(result, status_code=201 if result["created"] else 200)

    @api.post("/api/notifications/preview")
    def notice_preview_batch(data: BatchNoticeInput,
                             identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        """批次預覽：逐案回報 ok／blocked，單案失敗不影響其他案。"""
        results = []
        for case_id in data.case_ids:
            try:
                results.append({"case_id": case_id, "status": "ok",
                                **workspace.notice_preview(case_id)})
            except (WorkspaceConflict, ValueError, MissingCase) as exc:
                results.append({"case_id": case_id, "status": "blocked",
                                "blockers": [str(exc)]})
        return {"results": results}

    @api.post("/api/notifications/dispatch")
    def notice_dispatch_batch(data: BatchNoticeInput,
                              identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        """批次確認：逐案回報 created／duplicate／blocked。"""
        results = []
        for case_id in data.case_ids:
            try:
                outcome = workspace.notice_dispatch(case_id, identity.display_name)
                results.append({"case_id": case_id,
                                "status": "created" if outcome["created"] else "duplicate",
                                "notification": outcome["notification"]})
            except (WorkspaceConflict, ValueError, MissingCase) as exc:
                results.append({"case_id": case_id, "status": "blocked",
                                "blockers": [str(exc)]})
        return {"results": results}

    @api.get("/api/notifications/{notification_id}")
    def notification_detail(notification_id: str,
                            identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        """單一通知詳情：attempts 是次數，逐次結果在 attempt_rows。"""
        return workspace.notice_detail(notification_id)

    @api.post("/api/notifications/{notification_id}/retry")
    def notification_retry(notification_id: str,
                           identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        """人工重送：死信、已取消或已退信的通知可重排。"""
        return workspace.notice_retry(notification_id, identity.display_name)

    @api.post("/api/notifications/{notification_id}/cancel")
    def notification_cancel(notification_id: str, data: NoticeReasonInput,
                            identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        """取消尚未寄出的通知（須附原因，寫入稽核）。"""
        return workspace.notice_cancel(notification_id, identity.display_name, data.reason)

    @api.post("/api/notifications/{notification_id}/bounce")
    def notification_bounce(notification_id: str, data: NoticeReasonInput,
                            identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        """人工登記退信（已寄出或死信者，須附備註）。"""
        return workspace.notice_bounce(notification_id, identity.display_name, data.reason)

    @api.get("/api/cases/{case_id}/notifications")
    def case_notifications(case_id: str,
                           identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        """逐案通知記錄（個案詳情頁的通知分頁）。"""
        return workspace.notices(case_id=case_id)

    # Keep the existing read-only demo API available to earlier integrations.
    regions = Region.load_all(BASE / "configs" / "regions")

    @api.get("/api/program")
    def demo_program():
        program = workspace.program("HK-ACC-2027")
        return {key: value for key, value in asdict(program).items() if key in {"program_id", "name", "deadline", "criteria"}}

    @api.get("/api/regions")
    def demo_regions() -> list[dict]:
        return [{"code": region.code, "name": region.name} for region in regions.values()]

    @api.post("/api/script/audit")
    def script_audit(payload: ScriptAuditInput, identity: Identity = Depends(_require_identity)):
        """字形審計：精確定位不符合地區標準的字形並給出逐字修正建議。"""
        region = regions.get(payload.region.upper())
        if region is None:
            raise HTTPException(404, f"不支援的地區：{payload.region}")
        report = script_std.audit_text(payload.text, region.code)
        return report.as_dict()

    @api.get("/api/script/regions")
    def script_regions(identity: Identity = Depends(_require_identity)):
        """列出可做字形標準化的地區及其目標字形標籤。"""
        return [{"code": code, "target": script_std.target_label(code)}
                for code in script_std.supported_regions()]

    @api.post("/api/security/scan")
    def security_scan(payload: SecurityScanInput, identity: Identity = Depends(_require_identity)):
        """提示注入偵測 + 輸出敏感值掃描：只回傳類型/位置/已去識別化摘錄。"""
        signals = scan_prompt_injection(payload.text, locator=payload.source)
        hits = scan_sensitive(payload.text)
        return {
            "signals": [s.__dict__ for s in signals],
            "sensitive_hits": hits,
            "safe": not signals and not hits,
            "operator": identity.display_name,
        }

    @api.post("/api/security/scan-semantic")
    def security_scan_semantic(payload: SecurityScanInput,
                               identity: Identity = Depends(_require_identity)):
        """語義注入偵測：小型詞彙語義分類器 + 可選 LLM 專門模型雙軌。

        回傳分數、相近樣本與能力邊界聲明；只作人工覆核提示，不自動攔截或放行。
        可選 ``use_llm`` 時才呼叫模型（需真實模型；MockLLM 如實回 unavailable）。
        """
        from kkg.semantic_guard import (CAPABILITY_STATEMENT, llm_semantic_scan,
                                        scan_semantic)
        lexical = scan_semantic(payload.text).as_dict()
        llm_result = None
        if getattr(payload, "use_llm", False):
            llm = get_llm("auto")
            llm_result = llm_semantic_scan(payload.text, llm).as_dict()
        return {
            "lexical": lexical,
            "llm": llm_result,
            "capability_statement": CAPABILITY_STATEMENT,
            "operator": identity.display_name,
        }

    @api.post("/api/security/review-output")
    def security_review_output(payload: SecurityScanInput,
                               identity: Identity = Depends(_require_identity)):
        """模型輸出安全審查：偵測提示洩漏/執行痕跡/明文憑據，回傳審查結論。"""
        verdict = review_output(payload.text)
        return {"ok": verdict.ok, "reasons": verdict.reasons,
                "summary": verdict.summary, "operator": identity.display_name}

    @api.get("/api/security/vault/status")
    def vault_status(identity: Identity = Depends(_require_identity)):
        """密鑰環狀態：是否存在、已存憑據名稱與遮蔽值；絶不回傳明文。"""
        from kkg.secrets import SecretVault, VaultError
        try:
            vault = SecretVault()
            if not vault.exists():
                return {"exists": False, "keys": [], "note": "尚未建立密鑰環"}
            return {"exists": True, "keys": vault.listing()}
        except VaultError as exc:
            return {"exists": False, "keys": [], "note": str(exc)}

    @api.get("/api/run")
    def demo_run(region: str = "HK"):
        active_region = regions.get(region.upper(), regions.get("HK"))
        program = workspace.program("HK-ACC-2027")
        pipe = Pipeline(program, llm=get_llm("auto"), region=active_region)
        apps = load_applications(BASE / "data/demo/applications")
        results = [{"app_id": app.app_id, "title": app.title, "applicant": app.applicant,
                    "findings": [{"type": finding.finding_type.value, "severity": finding.severity.value,
                                  "message": finding.message, "needs_human": finding.needs_human}
                                 for finding in pipe.intake(app)[1]]}
                   for app in apps]
        return {"applications": results,
                "batch_findings": [{"severity": finding.severity.value, "message": finding.message}
                                   for finding in pipe.batch_checks(apps)],
                "audit": json.loads(pipe.audit_json())}

    # ---------- P0-06：身份端點 ----------
    @api.get("/api/auth/me")
    def me(identity: Identity = Depends(_require_identity)):
        return {"account_id": identity.account_id, "display_name": identity.display_name, "role": identity.role}

    @api.post("/api/auth/login")
    def login(data: LoginInput):
        try:
            identity = auth_store.verify_login(data.username, data.password)
        except AuthError as exc:
            raise HTTPException(401, str(exc),
                                headers={"WWW-Authenticate": 'Basic realm="GrantFlow", charset="UTF-8"'}) from exc
        token = auth_store.create_session(identity)
        return {"token": token, "account_id": identity.account_id,
                "display_name": identity.display_name, "role": identity.role}

    @api.get("/api/auth/accounts")
    def auth_accounts(identity: Identity = Depends(_require_identity)):
        if identity.role != "admin":
            raise Forbidden("僅管理員可查看賬戶清單。")
        return auth_store.list_accounts()

    @api.post("/api/auth/disable")
    def auth_disable(data: DisableInput, identity: Identity = Depends(_require_identity)):
        if identity.role != "admin":
            raise Forbidden("僅管理員可停用賬戶。")
        if data.username.casefold() == identity.account_id:
            raise ValueError("不可停用當前登入的管理員賬號。")
        found = auth_store.set_disabled(data.username, disabled=not data.restore)
        if not found:
            raise MissingCase("找不到該賬號。")
        return {"username": data.username.casefold(), "disabled": not data.restore}

    api.mount("/static", StaticFiles(directory=BASE / "web", check_dir=False), name="static")
    return api


app = create_app()


if __name__ == "__main__":
    import uvicorn

    runtime: RuntimeConfig = app.state.runtime
    parser = argparse.ArgumentParser(description="啓動 GrantFlow 工作台")
    parser.add_argument("--host", default=runtime.host, help="監聽地址；容器部署用 0.0.0.0")
    parser.add_argument("--port", type=int, default=runtime.port)
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port,
                proxy_headers=runtime.trust_proxy, timeout_keep_alive=5)
