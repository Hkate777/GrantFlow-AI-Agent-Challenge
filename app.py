"""GrantFlow local operator workstation."""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import io
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from html import escape as html_escape
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import (FileResponse, JSONResponse, PlainTextResponse,
                               RedirectResponse, Response)
from pydantic import BaseModel, ConfigDict, Field, StrictFloat
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.staticfiles import StaticFiles

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "src"))

from kkg import __version__
from kkg import audit as audit_std
from kkg.access import AccessControl, CaseNotVisible, grant_key, normalize_grants
from kkg.auth import (PLAN_ROLES, AccountDisabled, AuthError, AuthStore, Forbidden,
                      Identity)
from kkg.delivery import DeliveryWorker, MissingNotification, ensure_schema
from kkg.guard import review_output, scan_prompt_injection
from kkg.llm import MockLLM, get_llm
from kkg.login_guard import (DEFAULT_TTL_SECONDS, ChallengeError, LoginChallengeStore,
                             decide as _decide, hash_ip as _hash_ip,
                             is_remote as _is_remote, normalize_mode as _normalize_mode,
                             region_of as _region_of)
from kkg.notice import EMAIL as _EMAIL_RE
from kkg.models import Finding, FindingType, Milestone, ReviewScore, Severity, identity_key
from kkg.notice import env_number, select_transport
from kkg.oidc import OIDCClient, OIDCConfig, OIDCError, new_state, pkce_pair
from kkg.output_gate import gate_bundle, gate_directory, gate_text
from kkg.pipeline import Pipeline, load_applications
from kkg.privacy import scan_sensitive
from kkg.program import Program
from kkg.region import Region
from kkg import script as script_std
from kkg.serve import (IPReputation, RateLimiter, RuntimeConfig,
                       apply_security_headers, client_ip, security_event)
from kkg.session import (DEFAULT_IDLE_HOURS, DEFAULT_TTL_HOURS, WebSessionStore,
                         identity_from_session)
from kkg.storage import CaseStore, MissingCase, WorkspaceConflict
from kkg.submission import (MAX_FILES, MAX_FILE_BYTES, MAX_METADATA_BYTES, MAX_UPLOAD_BYTES,
                            message_id_of, read_message, read_metadata)
from kkg.summarize import reviewer_pack
from kkg.track import Disbursement, PeriodicReport, management_report
from kkg.workspace import AuditWriteFailed, Workspace, mask_foreign_app_ids, set_audit_context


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


class LoginVerifyInput(Input):
    """異地挑戰的 OTP 校驗入參；challenge_token 不是憑證，僅一次性換取會話。"""
    challenge_token: str = Field(min_length=1, max_length=200)
    otp: str = Field(min_length=1, max_length=32)


class ResendInput(Input):
    """重發驗證碼入參；僅攜帶 challenge_token（不是憑證）。"""
    challenge_token: str = Field(min_length=1, max_length=200)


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
    funding_release: StrictFloat = Field(default=0, ge=0, allow_inf_nan=False)  # 里程碑關聯撥款，供台賬合計校驗；非負且禁 NaN/inf


class ReportRow(Input):
    name: str = Field(max_length=200)
    due: str
    submitted_at: str = ""


class PaymentRow(Input):
    name: str = Field(max_length=200)
    due: str
    amount: StrictFloat = Field(ge=0, allow_inf_nan=False)
    paid_amount: StrictFloat = Field(default=0, ge=0, allow_inf_nan=False)
    paid_at: str = ""


class ProjectInput(Revision):
    actor: str
    milestones: list[MilestoneRow] = Field(max_length=200)
    periodic_reports: list[ReportRow] = Field(max_length=200)
    disbursements: list[PaymentRow] = Field(max_length=200)


class MemberInput(Input):
    """計劃成員授予：賬號＋計劃角色（admin／audit 是全局例外，不入成員表）。"""

    account_id: str = Field(min_length=1, max_length=120)
    role: str = Field(min_length=1, max_length=32)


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


# ---------- 認證／會話常量（規格 §4.2、§10） ----------
SESSION_COOKIE = "grantflow_session"
CSRF_COOKIE = "grantflow_csrf"
OIDC_STATE_COOKIE = "grantflow_oidc_state"
OIDC_STATE_TTL_SECONDS = 600
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_MIN_SESSION_SECRET = 32
_WWW_AUTHENTICATE = {"WWW-Authenticate": 'Basic realm="GrantFlow", charset="UTF-8"'}
# 挑戰相關拒絕的統一文案：verify 失敗與「每賬號活躍挑戰數達上限」共用，
# 不透露差異原因（P3 防枚舉加固；原因細節只寫審計）。
_CHALLENGE_DENIED_MESSAGE = "驗證碼錯誤、已過期或已失效。"


def _auth_challenge(request: Request) -> dict[str, str]:
    """Avoid a native Basic prompt for clients using the login form."""
    if request.headers.get("x-grantflow-auth") == "bearer":
        return {"WWW-Authenticate": 'Bearer realm="GrantFlow"'}
    return _WWW_AUTHENTICATE

_REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_ANONYMOUS = Identity("anonymous", "匿名", "anonymous")


class LoginRequired(Exception):
    """瀏覽器缺少會話：由例外處理器轉 302 ``/login``（API 仍回 401 JSON）。"""


def _public_path(path: str, runtime: RuntimeConfig) -> bool:
    """無需身份的公開路徑（規格 §4.2）。

    遠端模式一律關閉本地口令登入端點，只有明確設定
    ``GRANTFLOW_ALLOW_LOCAL_LOGIN=1``（尚未遷移到 OIDC 的舊部署）才保留；本機
    模式不受影響。
    """
    if path in {"/", "/login", "/healthz", "/readyz"}:
        return True
    if path.startswith("/static"):
        return True
    if path in {"/auth/oidc/login", "/auth/oidc/callback"}:
        return True
    # P1：挑戰驗證端點必須匿名可達（此時尚未發正式 token）。暴力猜測由
    # 6 位 OTP、高熵 challenge_token 與 5 次鎖定三道閘門攔截，不靠會話保護。
    if path in {"/api/auth/login/verify", "/api/auth/login/resend"}:
        return True
    return path == "/api/auth/login" and (not runtime.remote_access
                                          or _allow_local_login())


def _wants_html(request: Request) -> bool:
    """瀏覽器導覽（GET/HEAD 且 Accept 偏好 HTML）：401 應轉登入頁而非 JSON。

    ``/api/`` 路徑一律回 401 JSON：程式化客戶端可能誤帶瀏覽器 Accept，API 契約
    不因 Accept 而改變（規格 §10）。
    """
    if request.method not in {"GET", "HEAD"} or request.url.path.startswith("/api/"):
        return False
    return "text/html" in request.headers.get("accept", "").casefold()


def _request_id(request: Request) -> str:
    """只接受短且字元集受限的 ``X-Request-ID``，其他一律視為缺值。"""
    value = (request.headers.get("x-request-id") or "").strip()
    return value if _REQUEST_ID_PATTERN.fullmatch(value) else ""


def _allow_local_admin() -> bool:
    return os.environ.get("GRANTFLOW_ALLOW_LOCAL_ADMIN", "").strip().casefold() in {
        "1", "true", "yes", "on"}


def _allow_local_login() -> bool:
    """遠端模式是否明確允許本地口令登入（退役前的兼容開關）。"""
    return os.environ.get("GRANTFLOW_ALLOW_LOCAL_LOGIN", "").strip().casefold() in {
        "1", "true", "yes", "on"}


def _effective_loopback(request: Request, runtime: RuntimeConfig) -> bool:
    """以**有效客戶端 IP** 判斷迴環（信任代理時讀 X-Forwarded-For 最右值）。

    admin Basic 應急登入必須用這個判斷而非 ``request.client.host``：反向代理
    後面所有請求的對端都是代理本身，只看 TCP 對端會把遠端來源誤判成本機。
    """
    try:
        return ipaddress.ip_address(
            client_ip(request, trust_proxy=runtime.trust_proxy)).is_loopback
    except ValueError:
        return False


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str) -> bytes | None:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError):
        return None


def _sign_oidc_state(secret: str, payload: dict) -> str:
    """為 OIDC 一次性狀態簽名（HMAC-SHA256，base64url，不含 padding）。"""
    body = _b64url(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = hmac.new(secret.encode("utf-8"), body.encode("utf-8"),
                         hashlib.sha256).digest()
    return f"{body}.{_b64url(signature)}"


def _open_oidc_state(secret: str, value: object) -> dict | None:
    """驗簽並解析狀態 Cookie；任何格式、簽名或欄位問題一律回 ``None``。"""
    if not isinstance(value, str):
        return None
    parts = value.split(".")
    if len(parts) != 2:
        return None
    body, signature = parts
    if not body or not signature:
        return None
    expected = hmac.new(secret.encode("utf-8"), body.encode("utf-8"),
                        hashlib.sha256).digest()
    provided = _b64url_decode(signature)
    if provided is None or not hmac.compare_digest(expected, provided):
        return None
    raw = _b64url_decode(body)
    if raw is None:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    for key in ("state", "nonce", "verifier"):
        if not isinstance(payload.get(key), str) or not payload[key]:
            return None
    expires_at = payload.get("exp")
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return None
    return payload


def _resolve_session_secret(explicit: str | None, runtime: RuntimeConfig) -> str:
    """簽名 Cookie 的密鑰：注入優先，其次環境變數，最後本機隨機產生。

    遠端部署**可以**在缺少環境變數時退回隨機進程密鑰（否則既有本機/遠端測試與
    單一 worker 的部署會直接起不來），但會明確警示：多 worker 或重啟後既有登入
    會失效。環境變數有值但過短則視為設定錯誤（遠端直接拒絕啟動）。
    """
    if explicit is not None:
        if not isinstance(explicit, str) or len(explicit) < _MIN_SESSION_SECRET:
            raise ValueError(
                f"session_secret 至少需 {_MIN_SESSION_SECRET} 個字元。")
        return explicit
    configured = (os.environ.get("GRANTFLOW_SESSION_SECRET") or "").strip()
    if configured:
        if len(configured) >= _MIN_SESSION_SECRET:
            return configured
        if runtime.remote_access:
            raise ValueError(
                f"GRANTFLOW_SESSION_SECRET 至少需 {_MIN_SESSION_SECRET} 個字元。")
        print("[auth] GRANTFLOW_SESSION_SECRET 過短，本機模式改用隨機進程密鑰。")
    print("[auth] 未設定 GRANTFLOW_SESSION_SECRET，已產生隨機進程密鑰；"
          "重啟後既有登入會失效（多 worker 部署請明確設定）。")
    return secrets.token_urlsafe(48)


_OIDC_ENV_NAMES = ("GRANTFLOW_OIDC_ISSUER", "GRANTFLOW_OIDC_CLIENT_ID",
                   "GRANTFLOW_OIDC_REDIRECT_URI", "GRANTFLOW_OIDC_CLIENT_SECRET",
                   "GRANTFLOW_OIDC_SCOPES", "GRANTFLOW_OIDC_ALLOW_HS256")


def _oidc_client_from_env(runtime: RuntimeConfig) -> OIDCClient | None:
    """由環境變數建立 OIDC 客戶端；遠端部署的錯誤配置一律 fail closed。

    只要有任何一個 ``GRANTFLOW_OIDC_*`` 被設定，就代表部署**意圖**使用 SSO：
    此時配置不完整或無效必須拒絕啟動（遠端），否則一個錯字會讓遠端悄悄退回
    本地口令登入與非本機 admin Basic，等於把企業模式降級成本機模式。本機模式
    仍只警示並停用 SSO，方便開發。

    例外訊息只描述欄位與規則，不含 issuer／密鑰等任何值。
    """
    values = {name: (os.environ.get(name) or "").strip() for name in _OIDC_ENV_NAMES}
    if not any(values.values()):
        return None
    issuer = values["GRANTFLOW_OIDC_ISSUER"]
    client_id = values["GRANTFLOW_OIDC_CLIENT_ID"]
    redirect_uri = values["GRANTFLOW_OIDC_REDIRECT_URI"]
    if not (issuer and client_id and redirect_uri):
        message = ("GRANTFLOW_OIDC_* 設定不完整：需 ISSUER／CLIENT_ID／REDIRECT_URI "
                   "三者齊備。")
        if runtime.remote_access:
            raise RuntimeError(message + "遠端部署拒絕以半套 SSO 配置啟動。")
        print(f"[auth] {message}已視為未配置（本機模式）。")
        return None
    try:
        config = OIDCConfig(
            issuer=issuer,
            client_id=client_id,
            client_secret=values["GRANTFLOW_OIDC_CLIENT_SECRET"],
            redirect_uri=redirect_uri,
            scopes=values["GRANTFLOW_OIDC_SCOPES"] or "openid profile email",
            allow_hs256=values["GRANTFLOW_OIDC_ALLOW_HS256"].casefold()
            in {"1", "true", "yes", "on"},
        )
    except ValueError as exc:
        message = ("GRANTFLOW_OIDC_* 設定無效：issuer 必須是 https（或本機迴環 http），"
                   "且必填欄位不可為空。")
        if runtime.remote_access:
            raise RuntimeError(message + "遠端部署拒絕啟動。") from exc
        print(f"[auth] {message}已停用機構登入（本機模式）。")
        return None
    return OIDCClient(config)


def _oidc_failure(exc: OIDCError) -> tuple[int, str]:
    """把協議例外映射成固定訊息：可達性問題 503，驗證問題 401。"""
    text = str(exc)
    if "無法連線" in text or "HTTP 5" in text:
        return 503, "身份提供者暫時無法連線，請稍後再試。"
    return 401, "登入驗證失敗，請重新登入。"


_LOGIN_ERRORS = {
    "not_provisioned": "此機構賬號尚未開通，請聯絡系統管理員。",
    "invalid_state": "登入流程已逾時或狀態不符，請重新登入。",
    "idp_unavailable": "身份提供者暫時無法連線，請稍後再試。",
    "denied": "登入未完成（機構未授權或已取消）。",
    "login_failed": "登入驗證失敗，請重新登入。",
}


def _login_page(oidc_configured: bool, error: str | None) -> str:
    """最小登入頁：無外部資源、無內嵌腳本，錯誤訊息一律轉義（規格 §4.2）。"""
    if oidc_configured:
        action = '<p><a href="/auth/oidc/login">使用機構賬號登入</a></p>'
        note = "<p>本工作台由機構單一登入（OIDC）管理。</p>"
    else:
        action = ""
        note = ("<p>尚未配置機構單一登入（OIDC）。本機模式請以本地賬號登入："
                "API 客戶端使用 HTTP Basic，或於 <code>/api/auth/login</code> 取得工作階段。</p>")
    banner = ""
    if error:
        code = html_escape(error[:64], quote=True)
        message = _LOGIN_ERRORS.get(error, "登入未完成，請重新嘗試。")
        banner = f'<p role="alert">{html_escape(message)}（代碼：{code}）</p>'
    return (
        "<!doctype html>\n"
        '<html lang="zh-Hant">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>登入 · GrantFlow</title>\n</head>\n<body>\n<main>\n"
        "<h1>GrantFlow 工作台</h1>\n"
        f"{note}\n{action}\n{banner}\n"
        "</main>\n</body>\n</html>\n"
    )


def _audit_auth_event(request: Request, action: str, *, actor_id: str = "",
                      actor_name: str = "", subject: str = "", detail: str = "",
                      ip_hash: str = "", region: str = "") -> bool:
    """在個案庫的寫事務內追加認證審計（規格 §6、§10）。

    成功路徑必須檢查回傳值：審計寫入失敗時整個操作不可被當成成功（登入流程會
    撤銷剛建立的會話並回 503）。拒絕事件（csrf_denied／access_denied）仍以拒絕
    為主，不因審計不可用而放行或改寫狀態碼。

    ``ip_hash``／``region`` 是**已脫敏**的摘要與地點標籤（見 ``_login_ip_context``）；
    本函式與審計表都不碰明文 IP，呼叫方須在傳入前把明文丟棄。
    """
    if ip_hash or region:
        summary = f" ip={ip_hash}" + (f" region={region}" if region else "")
        detail = f"{detail}{summary}" if detail else summary.strip()
    try:
        with request.app.state.workspace.store.transaction(write=True) as connection:
            audit_std.append(connection, actor_id=actor_id, actor_name=actor_name,
                             action=action, subject=subject, detail=detail,
                             request_id=_request_id(request))
        return True
    except (sqlite3.Error, ValueError) as exc:
        # 只記錄例外類型：SQL 訊息可能含表名或參數，不進日誌/回應。
        print(f"[auth] 審計寫入失敗（{action}）：{type(exc).__name__}")
        return False


def _login_ip_context(request: Request) -> tuple[str, str]:
    """把請求的客戶端 IP 即時轉成 (ip_hash, region)；明文只在函式返回前存在。

    salt 用部署的 ``session_secret``：同一部署摘要穩定可比對，不同部署不可交叉；
    loopback／無法判定一律 region=local／unknown，由 ``is_remote`` 判斷不誤報。
    """
    runtime: RuntimeConfig = request.app.state.runtime
    address = client_ip(request, trust_proxy=runtime.trust_proxy)
    salt = request.app.state.session_secret
    ip_hash = _hash_ip(address, salt)
    return ip_hash, _region_of(address)["region"]


_REGION_RE = re.compile(r"region=([^\s]+)")


def _last_success_region(request: Request, account_id: str) -> str:
    """取該賬號最近一次 ``login_succeeded`` 的地點標籤，作為異地判定基線。

    失敗登入不寫 login_succeeded，因此不會污染基線。讀取失敗（新庫／審計不可用）
    一律回空字串——``is_remote`` 對空值回 False，安全降級為「不挑戰」。
    """
    try:
        with request.app.state.workspace.store.transaction(write=False) as connection:
            rows = connection.execute(
                "SELECT detail FROM audit_events WHERE action='login_succeeded'"
                " AND subject=? ORDER BY seq DESC LIMIT 1", (account_id,)).fetchall()
    except (sqlite3.Error, ValueError):
        return ""
    if not rows:
        return ""
    # CaseStore 連線的 row_factory 是 tuple（非 sqlite3.Row），detail 在第 0 欄。
    detail = rows[0][0] or ""
    match = _REGION_RE.search(detail)
    return match.group(1) if match else ""


def _record_location_change(request: Request, account_id: str, display: str,
                            ip_hash: str, region: str, previous: str) -> None:
    """若地點由已知公網標籤變成另一已知標籤，追加 ``login_new_location`` 審計。

    此事件只告警、不阻斷登入；detail 只記 hash 與地點標籤，絕不記明文 IP。
    """
    if not _is_remote(previous, region):
        return
    _audit_auth_event(
        request, "login_new_location", actor_id=account_id, actor_name=display,
        subject=account_id,
        detail=f"from_region={previous} to_region={region} from_ip_hash={ip_hash}")


def _send_otp_mail(transport, email: str, otp: str, region: str, *, notice_id: str,
                   from_address: str) -> str | None:
    """寄送一次性驗證碼；成功回 ``None``，失敗回原因代號（供審計，不含 OTP／明文 IP）。

    收件地址強制過 ``notice.EMAIL`` 正則——畸形地址在寄送前就 fail-closed。
    郵件內文只有驗證碼、有效期與地點標籤，絕不含口令、challenge token 或完整 IP。
    """
    if not email or not _EMAIL_RE.match(email):
        return "invalid_recipient"
    body = (f"你的 GrantFlow 登入驗證碼為 {otp}。\n"
            f"有效期 {DEFAULT_TTL_SECONDS // 60} 分鐘；登入地點標籤：{region or 'unknown'}。\n"
            "如非本人操作，請忽略此郵件並聯絡系統管理員。")
    notification = {
        "id": notice_id,
        "recipients_json": json.dumps([{"kind": "applicant", "address": email}]),
        "subject": "GrantFlow 登入驗證碼",
        "body": body,
    }
    try:
        result = transport.send(notification, from_address)
    except Exception:
        # 發信實作的任何例外都視為失敗（fail-closed），只回類型不回訊息。
        return "transport_error"
    return None if result.outcome == "sent" else f"transport_{result.outcome}"


def _cookie_identity(request: Request) -> Identity | None:
    """Cookie 會話身份；未知/撤銷/過期/停用一律 ``None``（交由後續認證方式）。"""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    state = request.app.state
    try:
        return identity_from_session(token, state.sessions, state.auth)
    except (sqlite3.Error, ValueError):
        return None


def _auth_guard(request: Request) -> Identity:
    """全局認證閘（P0-06；規格 §4.2 優先序：Cookie → Bearer → Basic）。

    - 公開路徑直接放行（匿名身份），其餘一律要求已認證身份；
    - Cookie 會話優先，失敗才看 Authorization（Bearer 會話 → Basic 憑據）；
    - 反向代理可能注入／覆寫 Authorization，故同源前端可另以 ``X-GrantFlow-Token``
      攜帶同一個 Bearer 令牌；此頭優先於 Authorization，仍須完整會話校驗，
      且無效時直接 401、不回退，避免放寬任何權限；
    - Cookie 認證的寫入請求必須帶 ``X-CSRF-Token`` 且與 ``grantflow_csrf``
      常數時間相等（OIDC 回調為 GET，天然豁免）；Basic/Bearer 豁免；
    - 遠端模式的本地口令登入預設關閉（``GRANTFLOW_ALLOW_LOCAL_LOGIN=1`` 才開）；
    - admin Basic 應急登入只允許**有效客戶端 IP** 為迴環，非迴環須明確設定
      ``GRANTFLOW_ALLOW_LOCAL_ADMIN=1``（規格 §8：admin 應急、既有 API 客戶端保留）。
    """
    path = request.url.path
    runtime: RuntimeConfig = request.app.state.runtime
    if path == "/api/auth/login" and runtime.remote_access and not _allow_local_login():
        raise HTTPException(403, "遠端部署僅支援機構單一登入（OIDC）。")
    if _public_path(path, runtime):
        request.state.identity = _ANONYMOUS
        request.state.auth_kind = "anonymous"
        return _ANONYMOUS

    identity = _cookie_identity(request)
    kind = "cookie" if identity is not None else ""
    if identity is None:
        # 反向代理（HTTPS 閘道）可能為自身訪問控制覆寫 Authorization；
        # 自訂頭攜帶同一個 Bearer 令牌時優先採用，仍走完整 identity_from_header。
        proxy_token = request.headers.get("x-grantflow-token")
        authorization = (f"Bearer {proxy_token}" if proxy_token
                         else request.headers.get("authorization"))
        try:
            identity = request.app.state.auth.identity_from_header(authorization)
        except AccountDisabled as exc:
            raise HTTPException(403, str(exc)) from exc
        except AuthError as exc:
            if _wants_html(request):
                raise LoginRequired() from exc
            raise HTTPException(401, str(exc), headers=_auth_challenge(request)) from exc
        kind = ("bearer" if authorization and authorization.lower().startswith("bearer ")
                else "basic")

    if (kind == "basic" and identity.role == "admin"
            and not _effective_loopback(request, runtime)
            and not _allow_local_admin()):
        _audit_auth_event(request, "access_denied", actor_id=identity.account_id,
                          actor_name=identity.display_name, subject=identity.account_id,
                          detail=f"reason=admin_basic_off_loopback path={path}")
        raise HTTPException(403, "管理員應急登入僅限本機；"
                                "非本機請改用機構單一登入或設定 "
                                "GRANTFLOW_ALLOW_LOCAL_ADMIN=1。")

    if kind == "cookie" and request.method not in SAFE_METHODS:
        expected = request.cookies.get(CSRF_COOKIE)
        provided = request.headers.get("x-csrf-token")
        if not WebSessionStore.csrf_matches(expected, provided):
            _audit_auth_event(request, "csrf_denied", actor_id=identity.account_id,
                              actor_name=identity.display_name,
                              subject=identity.account_id,
                              detail=f"method={request.method} path={path}")
            raise HTTPException(403, "CSRF 驗證失敗，請重新整理頁面後再試。")

    request.state.identity = identity
    request.state.auth_kind = kind
    return identity


def _require_identity(request: Request) -> Identity:
    """寫操作與導出強制已認證身份；操作者以服務端身分為準（前端自填 actor 不作授權/審計）。"""
    identity = getattr(request.state, "identity", None) or _auth_guard(request)
    if identity.account_id == "anonymous":
        raise HTTPException(401, "請先登入。", headers=_auth_challenge(request))
    return identity


async def _guard_with_context(request: Request) -> Identity:
    """全局認證閘＋審計上下文（規格 §6 雙寫的請求側）。

    ``_auth_guard`` 含同步 SQLite 與口令校驗，故放進 threadpool 執行；回到事件
    迴圈後才設定 ``ContextVar``——在 threadpool 副本裡設定不會傳回請求上下文，
    端點（同樣在 threadpool 執行）就收不到操作者身份。
    """
    identity = await run_in_threadpool(_auth_guard, request)
    set_audit_context(identity.account_id, _request_id(request))
    return identity



def _metadata_program(metadata: object) -> str:
    """申請表單的計劃編號（``program_id`` 為主、``program`` 為舊別名）。

    收件端點要先知道「這份申請屬於哪個計劃」才能做計劃級授權；無法判定時回空字串，
    交由既有的表單驗證回 422（不以 403 替代輸入錯誤）。
    """
    if not isinstance(metadata, dict):
        return ""
    value = metadata.get("program_id") or metadata.get("program") or ""
    return value.strip() if isinstance(value, str) else ""


def _require_plan(identity: Identity, program_id: str, *roles: str,
                  request: Request, read: bool = False,
                  allow_audit: bool = False) -> str:
    """計劃級授權（規格 §5.2）：權限不足即 403，並先寫 ``access_denied`` 審計。

    ``read=True`` 是讀取檢查（計劃成員／audit／admin 皆可），用於詳情、導出、
    可追溯與管理報告；寫入檢查（預設）只放行命中 ``roles`` 的計劃成員，admin
    全權、audit 一律拒絕。``allow_audit`` 給「角色受限的只讀端點」用（例如通知
    預覽與逐案通知記錄：reviewer／finance 不可見，但 audit 的跨計劃只讀仍成立）。

    審計只記帳號、計劃、所需角色、方法與路徑，不含請求正文（規格 §10）；
    ``Forbidden`` 由 app 的例外處理器轉 403。回傳有效角色供呼叫方參考。
    """
    access = request.app.state.access
    if identity.role == "audit" and (read or allow_audit):
        # audit 是跨計劃只讀：不經成員角色，但只限讀取與只讀清單入口。
        return "audit"
    if program_id not in access.programs:
        # 計劃設定已被移除（歷史個案）：讀取仍按**持久形成員記錄**或 admin 放行，
        # 與既有「已移除計劃的歷史個案仍可查閱與導出」一致；寫入一律拒絕——
        # 沒有當前規則可作為授權依據。``allow_audit`` 的只讀端點同樣適用。
        if (read or allow_audit) and (
                identity.role == "admin"
                or access.store.plan_role(program_id, identity.account_id) in PLAN_ROLES):
            return identity.role
    try:
        return access.require(identity, program_id, *roles, read=read)
    except Forbidden as exc:
        need = "只讀" if read else ("、".join(roles) or "計劃成員")
        _audit_auth_event(
            request, "access_denied", actor_id=identity.account_id,
            actor_name=identity.display_name, subject=program_id or "",
            detail=(f"reason=plan_role need={need} plan={program_id or '-'} "
                    f"global_role={identity.role} path={request.url.path} "
                    f"method={request.method}"))
        # 保留 AccessControl 的具體訊息（計劃與當前角色），並讓既有「需要角色」
        # 契約（角色矩陣測試與前端提示）繼續成立。
        raise Forbidden(f"此操作需要角色：{need}。（{exc}）") from exc


def _require_some_plan(identity: Identity, *roles: str, request: Request,
                       allow_audit: bool = False) -> list[str]:
    """跨計劃入口閘：要求在至少一個可見計劃具備指定角色，回傳可操作的計劃清單。

    用於通知佇列、評審名單這類「先看得到才有下一步」的入口：一次算出可操作
    的計劃，後續按同一清單過濾，避免逐列再查一次成員表。``allow_audit`` 只給
    純讀取清單（通知佇列／詳情）使用——audit 是跨計劃只讀，寫入入口仍拒絕。
    """
    access = request.app.state.access
    if identity.role == "admin":
        return list(access.programs)
    if identity.role == "audit" and allow_audit:
        return list(access.programs)
    plans = [program_id for program_id in access.visible_plans(identity)
             if access.can(identity, program_id, *roles)]
    if plans:
        return plans
    need = "、".join(roles) or "計劃成員"
    _audit_auth_event(request, "access_denied", actor_id=identity.account_id,
                      actor_name=identity.display_name, subject="",
                      detail=(f"reason=no_plan_role need={need} "
                              f"global_role={identity.role} path={request.url.path} "
                              f"method={request.method}"))
    raise Forbidden(f"此操作需要角色：{need}（至少一個計劃）。")


def _require_admin(request: Request, identity: Identity, *, action: str) -> None:
    """管理操作閘（計劃成員管理、封存）：只放行 admin，拒絕寫 ``access_denied``。"""
    if identity.role == "admin":
        return
    _audit_auth_event(request, "access_denied", actor_id=identity.account_id,
                      actor_name=identity.display_name, subject=identity.account_id,
                      detail=(f"reason={action}_requires_admin path={request.url.path} "
                              f"method={request.method}"))
    raise Forbidden("僅管理員可執行此操作。")


def _require_audit_reader(request: Request, identity: Identity, *, action: str) -> None:
    """審計讀取閘（verify／export）：admin 與全局 audit 可讀，其餘拒絕並記帳。"""
    if identity.role in ("admin", "audit"):
        return
    _audit_auth_event(request, "access_denied", actor_id=identity.account_id,
                      actor_name=identity.display_name, subject=identity.account_id,
                      detail=(f"reason={action}_requires_auditor path={request.url.path} "
                              f"method={request.method}"))
    raise Forbidden("僅管理員或審計員可查閱審計記錄。")


# 計劃角色矩陣（規格 §5.2、職責分離）：經辦=收件/補件/複議/指派評審；評委=評分；主管=簽發；
# 財務=台帳。Task 6 起這些角色改以「該計劃的成員角色」判定（admin 全權、audit 只讀），
# 全局角色不再單獨授權。
ROLE_SUBMIT = ("operator",)
ROLE_MATERIALS = ("operator",)
ROLE_SCORES = ("reviewer",)
ROLE_RESOLVE = ("operator",)
ROLE_ASSIGN = ("operator",)   # P1-04：評審指派（經辦）
ROLE_SIGN = ("approver",)
ROLE_PROJECT = ("finance",)
# 通知含申請人聯絡方式與結果內容：評委與財務一律不可見（admin 全權、audit 只讀）。
ROLE_NOTICE = ("operator", "approver")

RECEIPT_NOTE = ("本回執只確認系統已收到申請，不代表受理、通過或資助承諾；正式結果由授權人簽發。"
                "截止判定按下載時的計劃設定計算；收件時刻與時區以本回執所示為準。")


def _blind(detail: dict, identity: Identity) -> dict:
    """真盲評投影（``kkg.blind``）＋ 跨案批次發現遮蔽（P0-03）的功能並集。

    身份（機構/電郵/團隊/聯絡人/檔名）代號化、他人評分與彙總移除、簽發後回傳
    全量（``blind_projection``）；在此之上不論是否已簽發，評審見到的跨個案批次
    發現一律遮蔽其他申請編號（與 workspace.traceability 共用同一套遮罩）。
    """
    from kkg.blind import blind_projection
    from kkg.workspace import mask_foreign_app_ids
    projected = blind_projection(detail, identity)
    if getattr(identity, "role", None) != "reviewer":
        return projected
    masked = mask_foreign_app_ids(projected.get("findings") or [], detail.get("app_id") or "")
    return {**projected, "findings": masked}


def _require_case_access(detail: dict, identity: Identity,
                         request: Request | None = None) -> None:
    """P0-03 個案級授權：評審角色只可查閱「已指派且未迴避」的個案。

    經辦、主管、財務與 admin 屬機構內部職責，讀取範圍不變；評審多為外部或
    兼任人員，以個案指派作為最小授權範圍——詳情、評審包、可追溯物料、管理
    報告與評分通道一律同受此限。升級前的舊個案沒有 assignments 鍵，等同未指派。
    拒絕時一併寫 ``access_denied``（帳號、個案、計劃、方法、路徑），方便事後
    追查「誰試圖存取未指派的個案」。
    """
    if identity.role != "reviewer":
        return
    rows = detail.get("assignments") or []
    if any(row.get("reviewer_id") == identity.account_id and row.get("status") != "recused"
           for row in rows):
        return
    if request is not None:
        _audit_auth_event(
            request, "access_denied", actor_id=identity.account_id,
            actor_name=identity.display_name, subject=str(detail.get("id", "")),
            detail=(f"reason=case_not_assigned plan={detail.get('program_id') or '-'} "
                    f"path={request.url.path} method={request.method}"))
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


def _blind_app(app, detail: dict, identity: Identity):
    """評審包導出的盲評視圖：與詳情投影共用身份詞表，避免導出時泄露身份。"""
    from kkg.blind import blind_application
    return blind_application(app, detail, identity)


def create_app(database: str | Path | None = None, configs: Path | None = None,
               runtime: RuntimeConfig | None = None,
               start_worker: bool | None = None,
               oidc_client: OIDCClient | None = None,
               session_secret: str | None = None,
               notice_transport=None) -> FastAPI:
    database = database or os.environ.get("GRANTFLOW_DB") or BASE / "output/grantflow.sqlite3"
    runtime = runtime or RuntimeConfig.from_env()
    auth_store = AuthStore(Path(database).parent / "auth.sqlite3")
    # 簽名 Cookie 密鑰與會話存儲在啟動時一次決定：注入優先，其次環境變數，
    # 本機模式才允許隨機進程密鑰（含明確警示）。
    resolved_secret = _resolve_session_secret(session_secret, runtime)
    sessions = WebSessionStore(Path(database).parent / "auth.sqlite3")
    # P1：郵件 OTP 挑戰與登入會話同一個 auth 庫；token/OTP 只存哈希，明文不下盤。
    challenge_store = LoginChallengeStore(Path(database).parent / "auth.sqlite3")
    # P3 衛生：每次啟動順手清一次過期挑戰（含哈希在內的資料不無限累積）。
    # 失敗不阻止啟動：清理是最佳努力，正式維運另用 cli.py cleanup 並觀察輸出。
    try:
        challenge_store.prune()
    except sqlite3.Error as exc:
        print(f"[auth] 啟動清理過期挑戰失敗（{type(exc).__name__}），略過；"
              "可改用 cli.py cleanup 重試。")
    oidc = oidc_client if oidc_client is not None else _oidc_client_from_env(runtime)
    auth_environment = dict(os.environ)
    session_ttl, _ = env_number(auth_environment, "GRANTFLOW_SESSION_ABSOLUTE_HOURS",
                                DEFAULT_TTL_HOURS, kind=float, minimum=0.1)
    session_idle, _ = env_number(auth_environment, "GRANTFLOW_SESSION_IDLE_HOURS",
                                 DEFAULT_IDLE_HOURS, kind=float, minimum=0.1)
    created = auth_store.ensure_defaults(os.environ.get("GRANTFLOW_BOOTSTRAP_PASSWORD"),
                                         demo=not runtime.strict_identity)
    if runtime.strict_identity:
        # 即使沿用了本機演示資料庫，遠端部署也一律停用弱口令角色賬號。
        for demo_account in ("demo", "reviewer_demo", "reviewer2_demo", "approver_demo", "finance_demo"):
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

    # 計劃級授權（規格 §5）：以成員表＋全局角色判定每個計劃的有效角色；
    # 授權用計劃快照因此必須在 workspace 建好之後建立。
    access = AccessControl(auth_store, workspace.programs)
    # 成員回填是**一次性遷移**（once=True）：新庫按全局角色建立成員，之後啟動不再
    # 補回缺失的 (計劃, 賬號)。否則 `DELETE /api/plans/{id}/members/{account}` 撤銷
    # 的成員會在下次啟動被重新授予（fail-open）。成員表非空的既有安裝一律跳過，
    # 遷移 CLI 需要重跑時明確傳 force=True。
    auth_store.ensure_plan_members(list(workspace.programs), once=True)

    # 通知傳送端只解析一次：lifespan 的 worker 與端點共用同一實例。
    outbox_dir = Path(os.environ.get("GRANTFLOW_OUTBOX_DIR")
                      or (Path(database).parent / "outbox"))
    if notice_transport is not None:
        # 測試／特殊部署注入：OTP 郵件與通知後台共用同一 transport 實例。
        transport, transport_notes = notice_transport, []
    else:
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

    # P0-02/03 骨架：個案級授權表持久化在 DB 同目錄的 case_grants.json。
    # 檔案不存在 = 未設定任何授權；case_scope 開關決定是否啟用過濾。
    grants_path = Path(database).parent / "case_grants.json"

    def _load_grants() -> dict[str, set[str]] | None:
        # 檔案不存在 = 未設定白名單 → 回 None 走指派模式；檔案存在（哪怕是空表）
        # 才回空 dict 進入白名單模式。兩者語義不同，不能混為一談。
        try:
            raw = grants_path.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            return normalize_grants(json.loads(raw))
        except ValueError:
            return None

    def _save_grants(data: dict) -> dict[str, set[str]]:
        normalized = normalize_grants(data)
        grants_path.parent.mkdir(parents=True, exist_ok=True)
        grants_path.write_text(
            json.dumps({key: sorted(value) for key, value in normalized.items()},
                       ensure_ascii=False, indent=2),
            encoding="utf-8")
        return normalized

    def _scope_args(identity: Identity) -> tuple[object | None, dict | None]:
        """回傳 (viewer, grants)；case_scope 未啟用時皆 None（舊行為）。"""
        if not runtime.case_scope:
            return None, None
        return identity, _load_grants()

    def _visible_case_ids(identity: Identity) -> set[str] | None:
        """個案級白名單下當前身份可見的個案 ID 集合；個案級授權未啟用回 None。

        管理員不受白名單約束，回 None（不過濾）。其餘角色由 ``CaseStore.list``
        的 ``viewer``／``grants`` 過濾得出，與詳情／寫入閘門同一套 ``can_view_case``
        判定，避免通知清單與個案詳情可見範圍不一致。
        """
        if not runtime.case_scope or identity.role == "admin":
            return None
        viewer, grants = _scope_args(identity)
        with workspace.store.transaction() as connection:
            return {case["id"] for case in workspace.store.list(
                connection, viewer=viewer, grants=grants)}

    def _require_case_visible(case_id: str, identity: Identity) -> dict:
        """個案級白名單閘：個案存在但不可見時拋 ``CaseNotVisible`` → 404；可見則回傳詳情。

        與 receipt／詳情端點共用 ``workspace.get`` 的 ``viewer``／``grants`` 判定，
        供通知等端點補上個案級可見性（計劃級 ``_require_plan`` 只授權計劃，不代表
        可見該計劃內每一個案）。回傳詳情供呼叫端直接取 ``program_id`` 做計劃級
        檢查，省去 ``case_program`` 的重複查詢與同一份 payload 的重複解析
        （審評 P2-3）。防枚舉：個案不存在（``MissingCase``）與不可見同樣回 404，
        呼叫端應先過本閘再查角色，令兩者對任何角色都不可區分（審評 P1-1）。
        """
        viewer, grants = _scope_args(identity)
        detail, _app = workspace.get(case_id, viewer=viewer, grants=grants)
        return detail

    def _reviewer_account(reviewer_id: str) -> dict:
        """P1-04：指派前對 auth 校驗——賬號須存在、為 reviewer 角色且啓用中。"""
        found = [row for row in auth_store.list_accounts()
                 if row["id"] == (reviewer_id or "").strip().casefold()]
        if not found or found[0]["role"] != "reviewer" or found[0]["disabled"]:
            raise ValueError("找不到可指派的評審賬號（須為啓用中的 reviewer 賬號）。")
        return found[0]

    def _case_plan_guard(*roles: str, read: bool = False):
        """個案計劃的授權依賴：解出個案所屬計劃後做計劃級角色檢查。

        以 FastAPI 依賴（而非端點內呼叫）執行，是為了讓**授權先於正文驗證**：
        越權請求即使正文不完整也回 403，不會以 422 洩露端點契約。同時讓
        「每個個案寫入端點都經 access.require」在函式簽名上一目了然。
        """
        def dependency(request: Request, case_id: str,
                       identity: Identity = Depends(_require_identity)) -> Identity:
            _require_plan(identity, workspace.case_program(case_id), *roles,
                          request=request, read=read)
            return identity
        return dependency

    api = FastAPI(title="GrantFlow", version=__version__, docs_url=None, redoc_url=None,
                  lifespan=lifespan,
                  dependencies=[Depends(_guard_with_context)])
    api.add_middleware(TrustedHostMiddleware, allowed_hosts=list(runtime.allowed_hosts))
    api.state.auth = auth_store  # P0-06：guard 與 auth 端點共用身份存儲
    api.state.workspace = workspace  # 通知端點（Task 6）與 lifespan 掛勾共用同一個工作台
    api.state.access = access        # Task 6：計劃成員與每計劃角色判定（規格 §5）
    api.state.runtime = runtime
    api.state.oidc = oidc                    # Task 5：機構單一登入客戶端（未配置為 None）
    api.state.sessions = sessions            # Task 4 的 Web 會話存儲
    api.state.session_secret = resolved_secret
    # P1：OTP 挑戰儲存與發信 transport 供兩個登入端點共用（測試可注入 transport）。
    api.state.challenges = challenge_store
    api.state.notice_transport = transport
    # HTTPS 或遠端模式一律標記 Secure（規格 §4.2）；本機 demo 的 http 不標記。
    secure_cookies = runtime.remote_access or runtime.https_only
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

    @api.exception_handler(CaseNotVisible)
    async def case_not_visible(_request, exc):
        # 個案存在但無權查看：與不存在同樣回 404，避免枚舉（不帶出異常內容）。
        return JSONResponse({"detail": "找不到申請個案。"}, status_code=404)

    @api.exception_handler(Forbidden)
    async def role_denied(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @api.exception_handler(AuditWriteFailed)
    async def audit_unavailable(_request, exc):
        """審計鏈寫不進去 → 整個業務交易已回滾，回 503（規格 §6.1、§10）。

        不可回 200／201：那會留下「有業務無審計」的狀態；也不回 4xx：這是
        系統可用性問題而非用戶輸入錯誤，客戶端應重試。
        """
        return JSONResponse({"detail": str(exc)}, status_code=503)


    @api.exception_handler(LoginRequired)
    async def browser_login_required(_request, _exc):
        """瀏覽器導覽缺會話 → 302 /login（API 客戶端仍收到 401 JSON）。"""
        response = RedirectResponse("/login", status_code=302)
        response.headers["Cache-Control"] = "no-store"
        return response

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

    # ---------- Task 5：登入頁、OIDC 授權碼流程與登出（規格 §4、§10） ----------

    # 一次性 state 的上游防線：簽名 Cookie 已被清除時，這份進程內登記仍能擋下
    # 「把同一枚 Cookie 重送」的重放。多進程部署時各 worker 各自登記，屬已知限制。
    consumed_states: dict[str, float] = {}
    consumed_states_lock = threading.Lock()

    def _consume_oidc_state(value: str) -> bool:
        """登記並檢查 state 是否已用過；過期項目順手清理。"""
        moment = time.time()
        with consumed_states_lock:
            for used in [key for key, expires in consumed_states.items()
                         if expires <= moment]:
                consumed_states.pop(used, None)
            if value in consumed_states:
                return False
            consumed_states[value] = moment + OIDC_STATE_TTL_SECONDS
        return True

    def _json_status(status: int, message: str) -> JSONResponse:
        return JSONResponse({"detail": message}, status_code=status,
                            headers={"Cache-Control": "no-store"})

    def _clear_oidc_state(response):
        response.delete_cookie(OIDC_STATE_COOKIE, path="/")
        return response

    def _callback_error(request: Request, status: int, message: str,
                        error_code: str):
        """回調失敗：瀏覽器（Accept: text/html）導回 ``/login?error=...``。

        API 客戶端仍取得原本的 JSON 狀態碼（規格 §10：401/503 可讀訊息）。
        """
        if _wants_html(request):
            return RedirectResponse(f"/login?error={error_code}", status_code=302)
        return _json_status(status, message)

    @api.get("/login")
    def login_page(error: str | None = None):
        """最小登入頁：機構登入連結或本地帳號說明；錯誤以轉義文字呈現。"""
        return Response(_login_page(oidc is not None, error),
                        media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"})

    @api.get("/auth/oidc/login")
    def oidc_login():
        """生成 state／nonce／PKCE，寫入簽名 Cookie 後 302 到授權端點。"""
        if oidc is None:
            return _json_status(404, "尚未配置機構單一登入（OIDC）。")
        state_value = new_state()
        nonce = new_state()
        verifier, _challenge = pkce_pair()
        try:
            target = oidc.authorization_url(state_value, nonce, verifier)
        except OIDCError as exc:
            return _json_status(*_oidc_failure(exc))
        payload = {"state": state_value, "nonce": nonce, "verifier": verifier,
                   "exp": int(time.time()) + OIDC_STATE_TTL_SECONDS}
        response = RedirectResponse(target, status_code=302)
        response.set_cookie(OIDC_STATE_COOKIE, _sign_oidc_state(resolved_secret, payload),
                            max_age=OIDC_STATE_TTL_SECONDS, httponly=True,
                            samesite="lax", secure=secure_cookies, path="/")
        response.headers["Cache-Control"] = "no-store"
        return response

    @api.get("/auth/oidc/callback")
    def oidc_callback(request: Request, code: str | None = None,
                      state: str | None = None, error: str | None = None):
        """校驗一次性 state／nonce，換 token、關聯預配賬號並建立 Web 會話。"""
        if oidc is None:
            return _json_status(404, "尚未配置機構單一登入（OIDC）。")
        raw_state = request.cookies.get(OIDC_STATE_COOKIE)
        payload = _open_oidc_state(resolved_secret, raw_state) if raw_state else None
        reason = ""
        if error:
            reason = "idp_error"
        elif payload is None:
            reason = "state_missing"
        elif not isinstance(state, str) or not hmac.compare_digest(
                payload["state"].encode("utf-8"), state.encode("utf-8")):
            reason = "state_mismatch"
        elif payload["exp"] <= time.time():
            reason = "state_expired"
        elif not isinstance(code, str) or not code.strip():
            reason = "code_missing"
        if reason:
            # 只有真的帶著 state Cookie 的請求才記 login_denied：否則任何人對
            # 公開回調端點亂打都能無限寫審計（與「審計不灌水」的邊界）。
            if raw_state:
                _audit_auth_event(request, "login_denied",
                                  detail=f"reason={reason} via=oidc")
            if reason == "idp_error":
                response = RedirectResponse("/login?error=denied", status_code=302)
            else:
                response = _callback_error(request, 401,
                                           "登入流程已失效或不符，請重新登入。",
                                           "invalid_state")
            return _clear_oidc_state(response)
        if not _consume_oidc_state(payload["state"]):
            _audit_auth_event(request, "login_denied", detail="reason=state_replay via=oidc")
            return _clear_oidc_state(
                _callback_error(request, 401, "登入流程已失效或不符，請重新登入。",
                                "invalid_state"))

        try:
            claims = oidc.exchange(code.strip(), payload["verifier"],
                                   nonce=payload["nonce"], state=state)
        except OIDCError as exc:
            _audit_auth_event(request, "login_denied",
                              detail="reason=token_exchange via=oidc")
            status, message = _oidc_failure(exc)
            return _clear_oidc_state(
                _callback_error(request, status, message,
                                "idp_unavailable" if status == 503 else "login_failed"))

        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.strip():
            _audit_auth_event(request, "login_denied", detail="reason=missing_sub via=oidc")
            return _clear_oidc_state(
                _callback_error(request, 401, "登入驗證失敗，請重新登入。",
                                "login_failed"))
        subject = subject.strip()
        # 電郵只在 IdP 宣告已驗證時才用於首次關聯；未驗證電郵不得成為接管路徑。
        email = claims.get("email") if claims.get("email_verified") is True else None
        if not isinstance(email, str) or not email.strip():
            email = None
        account = auth_store.find_by_oidc(subject, email)
        if account is None:
            _audit_auth_event(request, "login_denied",
                              detail="reason=not_provisioned via=oidc")
            return _clear_oidc_state(
                RedirectResponse("/login?error=not_provisioned", status_code=302))
        if not (account.get("oidc_subject") or "").strip():
            try:
                auth_store.set_oidc_binding(account["id"], oidc_subject=subject, email=email)
            except ValueError:
                _audit_auth_event(request, "login_denied",
                                  detail="reason=binding_conflict via=oidc")
                return _clear_oidc_state(
                    _callback_error(request, 409,
                                    "此機構賬號已綁定其他身份，請聯絡系統管理員。",
                                    "login_failed"))

        ip_hash, region = _login_ip_context(request)
        previous = _last_success_region(request, account["id"])
        ip_plain = client_ip(request, trust_proxy=runtime.trust_proxy)
        decision = _decide(previous, region, runtime.login_verify, ip=ip_plain,
                    tz=runtime.login_timezone)
        if decision["need_challenge"]:
            # P1：OIDC 的 email_verified 只證明郵件歸屬，不替代地點挑戰。
            # 挑戰時不建 Cookie 會話，改導向登入頁的 OTP 對話框。
            challenge_email = auth_store.account_email(account["id"]) or (
                email if isinstance(email, str) else "")
            note = (f"via=oidc risk={decision['risk_score']}"
                    f" reasons={','.join(decision['reasons']) or 'none'}")
            try:
                token, otp = challenge_store.create(account["id"], ip_hash=ip_hash,
                                                    region=region, risk_note=note)
            except ChallengeError as exc:
                if str(exc) != "limit":
                    raise
                # P3 加固：每賬號活躍挑戰數達上限時拒絕。回應與既有登入失敗
                # 同一語義（401＋通用文案），不透露「是上限」還是其他原因。
                _audit_auth_event(request, "challenge_limit_hit",
                                  actor_id=account["id"],
                                  actor_name=account.get("display_name") or account["id"],
                                  subject=account["id"], detail=f"{note} ip_hash={ip_hash}",
                                  ip_hash=ip_hash, region=region)
                return _clear_oidc_state(_callback_error(
                    request, 401, "登入驗證失敗，請重新登入。", "login_failed"))
            failure = _send_otp_mail(
                transport, challenge_email, otp, region,
                notice_id=f"otp-{secrets.token_hex(8)}",
                from_address=os.environ.get("GRANTFLOW_NOTICE_FROM", ""))
            if failure is not None:
                challenge_store.void(token)
                _audit_auth_event(request, "login_challenge_mail_failed",
                                  actor_id=account["id"], subject=account["id"],
                                  detail=f"reason={failure} {note}",
                                  ip_hash=ip_hash, region=region)
                return _clear_oidc_state(_json_status(503, "驗證碼郵件寄送失敗，請稍後再試。"))
            if not _audit_auth_event(request, "login_challenge_issued",
                                     actor_id=account["id"], subject=account["id"],
                                     detail=note, ip_hash=ip_hash, region=region):
                challenge_store.void(token)
                return _clear_oidc_state(_json_status(503, "登入記錄失敗，請稍後再試。"))
            # P3 加固：challenge token 不走 URL query（會進反向代理／伺服器存取
            # 日誌），改走 URL fragment——fragment 不會被瀏覽器送到伺服器，
            # 存取日誌與 Referer 都看不到；前端從 location.hash 讀取。
            response = RedirectResponse(
                f"/login#challenge={token}", status_code=302)
            response.headers["Cache-Control"] = "no-store"
            return _clear_oidc_state(response)
        session = sessions.create(account["id"], ttl_hours=session_ttl,
                                  idle_hours=session_idle,
                                  ip_hash=ip_hash, region=region)
        if not _audit_auth_event(request, "login_succeeded", actor_id=account["id"],
                                 actor_name=account.get("display_name") or account["id"],
                                 subject=account["id"], detail="via=oidc",
                                 ip_hash=ip_hash, region=region):
            # 審計不可用時不可留下無留痕的登入會話（Task 4 的交易補償契約）。
            sessions.revoke(session["token"])
            return _clear_oidc_state(_json_status(503, "登入記錄失敗，請稍後再試。"))
        _record_location_change(request, account["id"],
                                account.get("display_name") or account["id"],
                                ip_hash, region, previous)

        response = RedirectResponse("/", status_code=302)
        max_age = int(session_ttl * 3600)
        response.set_cookie(SESSION_COOKIE, session["token"], max_age=max_age,
                            httponly=True, samesite="lax", secure=secure_cookies, path="/")
        response.set_cookie(CSRF_COOKIE, session["csrf"], max_age=max_age,
                            httponly=False, samesite="lax", secure=secure_cookies, path="/")
        response.headers["Cache-Control"] = "no-store"
        return _clear_oidc_state(response)

    @api.post("/auth/logout")
    def logout(request: Request, identity: Identity = Depends(_require_identity)):
        """撤銷 Web 會話、清除 Cookie 並寫入審計（Cookie 回 204，其餘回 200 JSON）。"""
        kind = getattr(request.state, "auth_kind", "")
        revoked = False
        if kind == "cookie":
            token = request.cookies.get(SESSION_COOKIE)
            if token:
                revoked = sessions.revoke(token)
        audit_ok = _audit_auth_event(request, "logout", actor_id=identity.account_id,
                                     actor_name=identity.display_name,
                                     subject=identity.account_id,
                                     detail=f"kind={kind} revoked={int(revoked)}")
        if not audit_ok:
            response = _json_status(503, "登出記錄失敗，請稍後再試。")
        elif kind == "cookie":
            response = Response(status_code=204)
        else:
            # Bearer／Basic 沒有可撤銷的伺服器端會話（本階段不保留 token 撤銷表）：
            # 不要回一個假裝已撤銷的旗標，改為明示客戶端必須自行丟棄 token。
            response = JSONResponse({
                "detail": "已登出。Bearer token 請於客戶端丟棄；"
                          "伺服器端不保存此 token 的撤銷狀態。",
                "revoked": False,
            })
        if kind == "cookie":
            response.delete_cookie(SESSION_COOKIE, path="/")
            response.delete_cookie(CSRF_COOKIE, path="/")
        response.headers["Cache-Control"] = "no-store"
        return response

    @api.get("/api/programs")
    def programs(identity: Identity = Depends(_require_identity)):
        """只回傳可訪問計劃（admin／audit 全部，其餘為成員計劃；規格 §5.2）。

        前端計劃下拉與計劃過濾一律以此為界：看不到的計劃不應出現在任何選擇器。
        """
        visible = set(access.visible_plans(identity))
        return [{**asdict(program), "rule_version": program.rule_version}
                for program_id, program in workspace.programs.items()
                if program_id in visible]

    @api.get("/api/cases")
    def cases(limit: int | None = None, offset: int = 0,
              identity: Identity = Depends(_require_identity)):
        # 不帶分頁參數 → 舊形狀（純陣列，相容既有前端）；帶 limit → 分頁對象。
        # 過濾三件套：計劃級（plan_ids，規格 §5.2）＋ 個案指派（P0-03，評審只見
        # 已指派未迴避）＋ 個案級白名單（case_scope 開啟時的 viewer/grants）。
        plan_ids = (None if identity.role in ("admin", "audit")
                    else access.visible_plans(identity))
        viewer, grants = _scope_args(identity)
        result = workspace.list(
            limit=limit, offset=offset, plan_ids=plan_ids,
            reviewer_id=identity.account_id if identity.role == "reviewer" else None,
            viewer=viewer, grants=grants)
        if identity.role == "reviewer":
            # 真盲評：列表對評審代號化申請人、遮蔽標題身份詞並隱去加權總分；
            # 簽發後（approved/declined）解盲——與個案詳情、評審包的解盲時點一致。
            from kkg.blind import blind_list_item
            released = {"approved", "declined"}
            result = {**result,
                      "items": [item if item.get("status") in released
                                else blind_list_item(item, identity)
                                for item in result["items"]]}
        return result["items"] if limit is None else result

    @api.get("/api/cases/{case_id}")
    def case(request: Request, case_id: str,
             identity: Identity = Depends(_case_plan_guard(read=True))):
        viewer, grants = _scope_args(identity)
        # 帶 viewer 取個案：白名單/指派模式不可見時先回 404（CaseNotVisible），
        # 之後的指派閘（403）只對「可見但未指派」生效——兩個拒絕原因不混淆。
        detail = workspace.get(case_id, viewer=viewer, grants=grants)[0]
        # P0-03 指派閘（讀）恆開：評審只可查閱已指派且未迴避的個案；經辦/主管/
        # 財務/admin 屬機構內部職責不受此限。未指派者即使可見也不泄露內容。
        _require_case_access(detail, identity, request)
        return _blind(detail, identity)

    @api.post("/api/demo")
    def seed(request: Request, identity: Identity = Depends(_require_identity)):
        """寫入演示個案（只在本機演示環境使用）：需在至少一個計劃具備經辦角色。"""
        _require_some_plan(identity, *ROLE_SUBMIT, request=request)
        return {"added": workspace.seed(load_applications(BASE / "data/demo/applications"),
                                        _demo_scores())}

    @api.post("/api/cases", status_code=201)
    async def submit(request: Request, identity: Identity = Depends(_require_identity)):
        metadata, files, _ = await _intake_form(request)
        # 計劃級授權：收件屬於「metadata 指定計劃」的經辦職責（規格 §5.2）。
        # 無法判定計劃時不在此攔截，交由表單驗證回 422（不以 403 掩蓋輸入錯誤）。
        program_id = _metadata_program(metadata)
        if program_id:
            await run_in_threadpool(_require_plan, identity, program_id, *ROLE_SUBMIT,
                                    request=request)
        return await run_in_threadpool(workspace.submit, metadata, files, "web",
                                       actor=identity.display_name)

    @api.post("/api/mail", status_code=201)
    async def mail(request: Request, identity: Identity = Depends(_require_identity)):
        async with request.form(max_files=1, max_fields=0) as form:
            upload = form.get("message")
            raw = await _uploaded_file(upload, MAX_UPLOAD_BYTES)
            if not upload.filename.casefold().endswith(".eml"):
                raise ValueError("請選擇 .eml 郵件檔。")
        metadata, files = await run_in_threadpool(read_message, raw)
        message_id = await run_in_threadpool(message_id_of, raw)
        # 郵件收件與網頁收件同一條計劃級授權：計劃取自郵件內的申請表單。
        program_id = _metadata_program(metadata)
        if program_id:
            await run_in_threadpool(_require_plan, identity, program_id, *ROLE_SUBMIT,
                                    request=request)
        return await run_in_threadpool(workspace.submit, metadata, files, "email",
                                       actor=identity.display_name, message_id=message_id)

    @api.put("/api/cases/{case_id}/materials")
    async def amend(case_id: str, request: Request,
                    identity: Identity = Depends(_case_plan_guard(*ROLE_MATERIALS))):
        metadata, files, options = await _intake_form(request)
        raw_revision = options["revision"]
        if not isinstance(raw_revision, str) or not raw_revision.isdecimal() or len(raw_revision) > 12:
            raise ValueError("缺少有效的個案版本。")
        viewer, grants = _scope_args(identity)
        return await run_in_threadpool(workspace.amend, case_id, int(raw_revision),
                                       identity.display_name, metadata, files, options["removed"],
                                       viewer=viewer, grants=grants)

    @api.put("/api/cases/{case_id}/scores")
    def score(case_id: str, data: ScoresInput, request: Request,
              identity: Identity = Depends(_case_plan_guard(*ROLE_SCORES, "operator"))):
        # 計劃級授權由依賴完成（授權先於正文驗證；評審＝工作流、operator/admin＝更正）。
        # 指派閘（寫）恆開：評審寫任何評分都須先被指派且未迴避；帶 viewer 取個案
        # 令白名單不可見時先回 404（與讀路徑一致），可見但未指派才回 403。
        viewer0, grants0 = _scope_args(identity)
        _require_case_access(workspace.get(case_id, viewer=viewer0, grants=grants0)[0],
                             identity, request)
        # 繞過防護：嚴格身份模式下評審不可用批量覆寫通道——否則可整批覆寫他人
        # 評分，繞過「已指派／已申報／未迴避」三閘；已指派者改走身份綁定的單行
        # upsert（未指派已被上方指派閘以 403 拒絕）。
        remote = api.state.runtime.strict_identity
        if remote and identity.role == "reviewer":
            if len(data.scores) != 1:
                raise ValueError("嚴格身份模式每次只可提交本人一份評分。")
            row = data.scores[0]
            viewer, grants = _scope_args(identity)
            return _blind(workspace.score_own(case_id, data.revision, identity.account_id,
                                              identity.display_name, row.criteria, row.comment,
                                              viewer=viewer, grants=grants), identity)
        if remote and identity.role not in ("operator", "admin"):
            raise Forbidden("批量評分通道在嚴格身份模式僅供經辦或管理員更正使用。")
        # 嚴格模式：評審身份必須綁定服務端登入帳號，忽略前端自填姓名/ID；
        # 本機演示模式保留舊行為以便重現示範。
        rows: list[ReviewScore] = []
        for row in data.scores:
            payload = row.model_dump()
            payload["reviewer"] = identity.display_name if remote else row.reviewer
            payload["reviewer_id"] = (identity.account_id if remote else
                                      (row.reviewer_id or identity_key(row.reviewer)))
            rows.append(ReviewScore(**payload))
        viewer, grants = _scope_args(identity)
        detail = workspace.score(case_id, data.revision, rows, identity.display_name,
                                 viewer=viewer, grants=grants)
        # 本機演示模式保留批量通道（既有測試與示範依賴），但回應仍走盲評投影，
        # 避免評審藉回應看到他人評分與加權總分（寫入通道的讀取外洩）。
        return _blind(detail, identity)

    @api.post("/api/cases/{case_id}/scores")
    def score_own(case_id: str, data: OwnScoreInput,
                  identity: Identity = Depends(_case_plan_guard(*ROLE_SCORES))):
        # P1-04：評審本人獨立提交——服務端強制評委名/賬號綁定，按 reviewer_id upsert；
        # 須先獲指派並完成利益申報，申報衝突迴避者拒收。
        viewer, grants = _scope_args(identity)
        return _blind(workspace.score_own(case_id, data.revision, identity.account_id,
                                          identity.display_name, data.criteria, data.comment,
                                          viewer=viewer, grants=grants), identity)

    @api.post("/api/cases/{case_id}/assignments")
    def assign(case_id: str, data: AssignInput,
               identity: Identity = Depends(_case_plan_guard(*ROLE_ASSIGN))):
        # 指派是該個案計劃的經辦職責；被指派的評審仍須是該計劃成員才讀得到個案
        # （計劃閘與個案指派閘是兩道獨立的閘，指派本身不會授予計劃訪問權）。
        account = _reviewer_account(data.reviewer_id)
        viewer, grants = _scope_args(identity)
        return workspace.assign(case_id, data.revision, identity.display_name,
                                account["id"], account["display_name"],
                                viewer=viewer, grants=grants)

    @api.post("/api/cases/{case_id}/conflict")
    def declare_conflict(case_id: str, data: ConflictInput,
                         identity: Identity = Depends(_case_plan_guard(*ROLE_SCORES))):
        viewer, grants = _scope_args(identity)
        return _blind(workspace.declare(case_id, data.revision, identity.account_id,
                                        identity.display_name, data.has_conflict, data.note,
                                        viewer=viewer, grants=grants), identity)

    @api.get("/api/reviewers")
    def reviewers(request: Request, identity: Identity = Depends(_require_identity)):
        """可指派的評審賬號（僅回傳賬號與顯示名；經辦指派面板用）。

        入口閘：呼叫方須在至少一個可見計劃具備經辦或主管角色（admin 全權、
        audit 只讀放行）。名單本身不按計劃收窄——指派端點會再對目標個案的計劃
        做一次角色檢查，故不會因名單較寬而可跨計劃指派。
        """
        _require_some_plan(identity, "operator", "approver", request=request, allow_audit=True)
        return [{"reviewer_id": row["id"], "display_name": row["display_name"]}
                for row in auth_store.list_accounts()
                if row["role"] == "reviewer" and not row["disabled"]]

    @api.post("/api/cases/{case_id}/resolution")
    def resolve(case_id: str, data: ResolutionInput, request: Request,
                identity: Identity = Depends(_case_plan_guard(*ROLE_RESOLVE))):
        viewer, grants = _scope_args(identity)
        return workspace.resolve(case_id, data.revision, identity.display_name, data.reason,
                                 viewer=viewer, grants=grants)

    @api.post("/api/cases/{case_id}/decision")
    def sign(case_id: str, data: DecisionInput, request: Request,
             identity: Identity = Depends(_case_plan_guard(*ROLE_SIGN))):
        viewer, grants = _scope_args(identity)
        return workspace.sign(case_id, data.revision, identity.display_name, data.reason, data.outcome,
                              viewer=viewer, grants=grants)

    @api.put("/api/cases/{case_id}/project")
    def project(case_id: str, data: ProjectInput, request: Request,
                identity: Identity = Depends(_case_plan_guard(*ROLE_PROJECT))):
        viewer, grants = _scope_args(identity)
        return workspace.track(case_id, data.revision, identity.display_name,
                               data.model_dump(exclude={"revision", "actor"}),
                               viewer=viewer, grants=grants)

    @api.get("/api/cases/{case_id}/pack")
    def pack(request: Request, case_id: str,
             identity: Identity = Depends(_case_plan_guard(read=True))):
        viewer, grants = _scope_args(identity)
        raw_detail, app = workspace.get(case_id, viewer=viewer, grants=grants)
        # P0-03 指派閘（讀）恆開：未指派／已迴避者不可取得評審包。
        _require_case_access(raw_detail, identity, request)
        detail = _blind(raw_detail, identity)  # P1-04：評審導出的評審包同樣盲評
        # 修復：評審包由 Application 物件另起一份生成，須用原始細節同步盲評，
        # 否則機構名／團隊成員會在 summary/one_pager 重現，繞過 detail 的盲評。
        app = _blind_app(app, raw_detail, identity)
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
    def traceability(request: Request, case_id: str,
                     identity: Identity = Depends(_require_identity)):
        """即時可追溯物料：依據卡、合規分級、確定性評分與 Trace 評測。

        與 CLI `[7/7]` 共用同一套規則式生成邏輯；輸出已去識別化。這是能力
        可達性端點——Web 操作員無需跑命令列即可查閱五項可追溯模組的結果。
        """
        # 範圍檢查先於狀態檢查：無計劃讀取權者一律 403。
        _require_plan(identity, workspace.case_program(case_id), request=request, read=True)
        viewer, grants = _scope_args(identity)
        raw_detail, _ = workspace.get(case_id, viewer=viewer, grants=grants)
        # P0-03 指派閘（讀）恆開：未指派評審不可讀可追溯物料。
        _require_case_access(raw_detail, identity, request)
        # P1-04：評審角色在簽發前只以本人評分行作確定性評分樣本，避免繞過盲評。
        result = workspace.traceability(
            case_id, reviewer_id=identity.account_id if identity.role == "reviewer" else None)
        from kkg.blind import blind_traceability
        return blind_traceability(result, identity, raw_detail)

    @api.get("/api/cases/{case_id}/report", response_class=PlainTextResponse)
    def report(request: Request, case_id: str, identity: Identity = Depends(_require_identity)):
        viewer, grants = _scope_args(identity)
        detail, app = workspace.get(case_id, viewer=viewer, grants=grants)
        _require_plan(identity, detail["program_id"], request=request, read=True)
        _require_case_access(detail, identity, request)  # P0-03：評審不可越權讀取管理報告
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
    def receipt(request: Request, case_id: str, format: Literal["json", "text"] = "json",
                identity: Identity = Depends(_require_identity)):
        """收件回執（P0-05）：確認系統已收到申請，並按計劃時區核對截止狀態。

        回執不代表受理、通過或資助承諾；正式結果仍由授權人簽發。升級前的舊個案
        沒有 `intake` 記錄，回執由既有收件欄位推導並標示 legacy。
        """
        viewer, grants = _scope_args(identity)
        detail, _app = workspace.get(case_id, viewer=viewer, grants=grants)
        _require_plan(identity, detail["program_id"], request=request, read=True)
        _require_case_access(detail, identity, request)  # P0-03：個案級授權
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
    def notifications(request: Request, state: str | None = None, program_id: str | None = None,
                      limit: int = 50, offset: int = 0,
                      identity: Identity = Depends(_require_identity)):
        """通知佇列：狀態、計劃與分頁篩選（只讀）。

        計劃級授權（規格 §5.2）：呼叫方須在至少一個可見計劃具備經辦或主管角色
        （admin 全權、audit 跨計劃只讀），且只看到自己可操作計劃的通知。明示的
        ``program_id`` 若不在可操作範圍，一律 403——篩選參數不可被靜默忽略。
        """
        plans = _require_some_plan(identity, *ROLE_NOTICE, request=request, allow_audit=True)
        if program_id:
            if program_id not in plans:
                _require_plan(identity, program_id, *ROLE_NOTICE, request=request)
            plans = [program_id]
        states = [state] if state else None
        limit, offset = max(0, min(limit, 500)), max(0, offset)
        return workspace.notices(states=states, limit=limit, offset=offset, plan_ids=plans,
                                 visible_case_ids=_visible_case_ids(identity))

    @api.get("/api/notifications/pending")
    def pending_notifications(request: Request, limit: int = 200, offset: int = 0,
                              identity: Identity = Depends(_require_identity)):
        """已簽發但沒有有效通知的個案（派生清單，不落庫；按可操作計劃過濾）。"""
        plans = _require_some_plan(identity, *ROLE_NOTICE, request=request, allow_audit=True)
        # 分頁上鎖：負數在 SQL 是「無上限」，等於一次拉出整個佇列。
        return workspace.pending_notices(limit=max(0, min(limit, 500)), offset=max(0, offset),
                                         plan_ids=plans,
                                         visible_case_ids=_visible_case_ids(identity))

    @api.get("/api/cases/{case_id}/notice-preview")
    def notice_preview(request: Request, case_id: str,
                       identity: Identity = Depends(_require_identity)):
        """預覽通知草稿（收件人、主旨、正文）與阻斷原因。

        角色受限的只讀端點：經辦／主管（該計劃）與 audit 跨計劃只讀；reviewer／
        finance 仍不可見（通知含申請人聯絡方式與結果內容）。
        """
        detail = _require_case_visible(case_id, identity)  # 不存在與不可見同碼 404（防枚舉）
        _require_plan(identity, detail["program_id"], *ROLE_NOTICE,
                      request=request, allow_audit=True)
        return workspace.notice_preview(case_id, detail=detail)

    @api.post("/api/cases/{case_id}/notifications", status_code=201)
    def notice_dispatch(request: Request, case_id: str,
                        identity: Identity = Depends(_require_identity)):
        """確認派發（冪等）：新建回 201、已存在回 200；未簽發或收件人無效回 409。"""
        detail = _require_case_visible(case_id, identity)  # 不存在與不可見同碼 404（防枚舉）
        _require_plan(identity, detail["program_id"], *ROLE_NOTICE, request=request)
        result = workspace.notice_dispatch(case_id, identity.display_name, detail=detail)
        return JSONResponse(result, status_code=201 if result["created"] else 200)

    @api.post("/api/notifications/preview")
    def notice_preview_batch(request: Request, data: BatchNoticeInput,
                             identity: Identity = Depends(_require_identity)):
        """批次預覽：逐案回報 ok／blocked，單案失敗不影響其他案。

        防枚舉（審評 P1-1）：個案不存在與個案不可見一律整批 404（「找不到申請
        個案。」），與單案端點同碼——不以逐案 blocked 的原因區分兩者，避免持有
        operator／approver 角色者探測任意 case_id 的存在性。角色閘在其後：個案
        可見但無經辦／主管角色仍回 403，不被吞掉。

        已知邊界（審評 P3-4，文檔化不修碼）：本端點先做授權循環、後做執行循環，
        兩段之間管理員可經 ``PUT /api/access/grants`` 並發改寫白名單，出現
        「授權時可見、執行時已不可見」的毫秒級窗口（TOCTOU）。危害僅限單批
        通知結果的瞬時不一致，與 OIDC state 的多 worker 限制同類，按已知限制
        文檔化；如需消除須把授權與執行放進同一寫鎖事務。
        """
        details = {}
        for case_id in data.case_ids:
            detail = _require_case_visible(case_id, identity)
            _require_plan(identity, detail["program_id"], *ROLE_NOTICE, request=request)
            details[case_id] = detail
        results = []
        for case_id in data.case_ids:
            try:
                results.append({"case_id": case_id, "status": "ok",
                                **workspace.notice_preview(case_id, detail=details[case_id])})
            except (WorkspaceConflict, ValueError, MissingCase) as exc:
                results.append({"case_id": case_id, "status": "blocked",
                                "blockers": [str(exc)]})
        return {"results": results}

    @api.post("/api/notifications/dispatch")
    def notice_dispatch_batch(request: Request, data: BatchNoticeInput,
                              identity: Identity = Depends(_require_identity)):
        """批次確認：逐案回報 created／duplicate／blocked。

        與批次預覽同一條規則：先逐案過個案級閘門（不存在與不可見一律整批 404，
        防枚舉；見批次預覽的 docstring），再逐案驗計劃角色（任一案無權即 403），
        其後逐案派發，單案衝突不影響其他案。TOCTOU 已知邊界同樣見批次預覽。
        """
        details = {}
        for case_id in data.case_ids:
            detail = _require_case_visible(case_id, identity)
            _require_plan(identity, detail["program_id"], *ROLE_NOTICE, request=request)
            details[case_id] = detail
        results = []
        for case_id in data.case_ids:
            try:
                outcome = workspace.notice_dispatch(case_id, identity.display_name,
                                                    detail=details[case_id])
                results.append({"case_id": case_id,
                                "status": "created" if outcome["created"] else "duplicate",
                                "notification": outcome["notification"]})
            except (WorkspaceConflict, ValueError, MissingCase) as exc:
                results.append({"case_id": case_id, "status": "blocked",
                                "blockers": [str(exc)]})
        return {"results": results}

    @api.get("/api/notifications/{notification_id}")
    def notification_detail(request: Request, notification_id: str,
                            identity: Identity = Depends(_require_identity)):
        """單一通知詳情：attempts 是次數，逐次結果在 attempt_rows。

        只讀端點：admin 全權、audit 跨計劃只讀，其餘須在該通知所屬個案計劃具備
        經辦或主管角色（reviewer／finance 不可見通知內容）。個案閘門在角色閘門
        之前：通知不存在與所屬個案不可見同碼 404，不以 403 區分存在性（防枚舉）。
        """
        case_id, program_id = workspace.notice_owner(notification_id)
        _require_case_visible(case_id, identity)
        _require_plan(identity, program_id, *ROLE_NOTICE,
                      request=request, allow_audit=True)
        return workspace.notice_detail(notification_id)

    @api.post("/api/notifications/{notification_id}/retry")
    def notification_retry(request: Request, notification_id: str,
                           identity: Identity = Depends(_require_identity)):
        """人工重送：死信、已取消或已退信的通知可重排。"""
        case_id, program_id = workspace.notice_owner(notification_id)
        _require_case_visible(case_id, identity)  # 不存在與不可見同碼 404（防枚舉）
        _require_plan(identity, program_id, *ROLE_NOTICE, request=request)
        return workspace.notice_retry(notification_id, identity.display_name)

    @api.post("/api/notifications/{notification_id}/cancel")
    def notification_cancel(request: Request, notification_id: str, data: NoticeReasonInput,
                            identity: Identity = Depends(_require_identity)):
        """取消尚未寄出的通知（須附原因，寫入稽核）。"""
        case_id, program_id = workspace.notice_owner(notification_id)
        _require_case_visible(case_id, identity)  # 不存在與不可見同碼 404（防枚舉）
        _require_plan(identity, program_id, *ROLE_NOTICE, request=request)
        return workspace.notice_cancel(notification_id, identity.display_name, data.reason)

    @api.post("/api/notifications/{notification_id}/bounce")
    def notification_bounce(request: Request, notification_id: str, data: NoticeReasonInput,
                            identity: Identity = Depends(_require_identity)):
        """人工登記退信（已寄出或死信者，須附備註）。"""
        case_id, program_id = workspace.notice_owner(notification_id)
        _require_case_visible(case_id, identity)  # 不存在與不可見同碼 404（防枚舉）
        _require_plan(identity, program_id, *ROLE_NOTICE, request=request)
        return workspace.notice_bounce(notification_id, identity.display_name, data.reason)

    @api.get("/api/cases/{case_id}/notifications")
    def case_notifications(request: Request, case_id: str,
                           identity: Identity = Depends(_require_identity)):
        """逐案通知記錄（個案詳情頁的通知分頁）：經辦／主管（該計劃）與 audit 只讀。"""
        detail = _require_case_visible(case_id, identity)  # 不存在與不可見同碼 404（防枚舉）
        _require_plan(identity, detail["program_id"], *ROLE_NOTICE,
                      request=request, allow_audit=True)
        return workspace.notices(case_id=case_id, plan_ids=[detail["program_id"]])

    # ---------- Task 6：計劃清單、成員管理與審計端點（規格 §5.2、§6、§8） ----------

    def _plan_or_404(program_id: str) -> Program:
        """計劃設定不存在即 404：成員管理只能對存在的計劃成立。"""
        program = workspace.programs.get(program_id)
        if program is None:
            raise HTTPException(404, "找不到計劃設定。")
        return program

    @api.get("/api/plans")
    def plans(identity: Identity = Depends(_require_identity)):
        """可訪問計劃（含名稱）：計劃下拉與成員管理入口共用同一份可見範圍。"""
        visible = set(access.visible_plans(identity))
        return [{"program_id": program_id, "name": program.name}
                for program_id, program in workspace.programs.items()
                if program_id in visible]

    @api.get("/api/plans/{program_id}/members")
    def plan_members(program_id: str, request: Request,
                     identity: Identity = Depends(_require_identity)):
        """計劃成員清單（admin）：賬號、顯示名、成員角色與停用狀態。"""
        _require_admin(request, identity, action="plan_members_read")
        _plan_or_404(program_id)
        return {"program_id": program_id,
                "members": auth_store.list_plan_members(program_id)}

    @api.post("/api/plans/{program_id}/members", status_code=201)
    def plan_member_grant(program_id: str, data: MemberInput, request: Request,
                          identity: Identity = Depends(_require_identity)):
        """授予／變更計劃成員角色（admin）：寫審計 ``plan_member_granted``。

        審計與成員表分屬兩個 SQLite 庫（auth.sqlite3／個案庫），跨庫無法共用
        交易；因此先套用變更再記帳，記帳失敗回 503 提示人工核對——不回頭
        修改已套用的授權（回滾會變成「授權狀態不明」的更壞結果）。
        """
        _require_admin(request, identity, action="plan_member_grant")
        _plan_or_404(program_id)
        member = auth_store.grant_plan_member(program_id, data.account_id, data.role,
                                              granted_by=identity.account_id)
        if not _audit_auth_event(request, "plan_member_granted",
                                 actor_id=identity.account_id,
                                 actor_name=identity.display_name, subject=program_id,
                                 detail=f"account={member['account_id']} role={member['role']}"):
            return JSONResponse({"detail": "成員已授予，但審計記錄失敗，請檢查審計鏈。"},
                                status_code=503)
        return {"program_id": program_id, "member": member}

    def _revoke_member(program_id: str, account_id: str, request: Request,
                       identity: Identity) -> Response:
        """撤銷成員的共用實作（路徑與查詢字串兩種呼叫形式）。"""
        _require_admin(request, identity, action="plan_member_revoke")
        _plan_or_404(program_id)
        if not auth_store.revoke_plan_member(program_id, account_id):
            raise HTTPException(404, "找不到該計劃成員。")
        normalized = account_id.strip().casefold()
        if not _audit_auth_event(request, "plan_member_revoked",
                                 actor_id=identity.account_id,
                                 actor_name=identity.display_name, subject=program_id,
                                 detail=f"account={normalized}"):
            return JSONResponse({"detail": "成員已撤銷，但審計記錄失敗，請檢查審計鏈。"},
                                status_code=503)
        return JSONResponse({"program_id": program_id, "account_id": normalized,
                             "revoked": True})

    @api.delete("/api/plans/{program_id}/members/{account_id}")
    def plan_member_revoke(program_id: str, account_id: str, request: Request,
                           identity: Identity = Depends(_require_identity)):
        """撤銷計劃成員（admin）：寫審計 ``plan_member_revoked``。"""
        return _revoke_member(program_id, account_id, request, identity)

    @api.delete("/api/plans/{program_id}/members")
    def plan_member_revoke_query(program_id: str, account_id: str, request: Request,
                                 identity: Identity = Depends(_require_identity)):
        """撤銷計劃成員（查詢字串形式，與路徑形式等價）。"""
        return _revoke_member(program_id, account_id, request, identity)

    # 導出上限：端點層必須夾住，否則一次請求會把整條鏈讀進記憶體（規格 §6.1）。
    AUDIT_EXPORT_LIMIT = 10_000

    @api.get("/api/audit/verify")
    def audit_verify(request: Request, identity: Identity = Depends(_require_identity)):
        """重算全鏈並核對 seals（admin／audit）；這次查閱本身也記入鏈。

        ``first_bad`` 為 ``None``（完好）或 ≥ 1 的整數；缺少 seal 不會讓 ``ok``
        變 false，只令 ``seals_checked`` 下降——尾端截斷的證明力依賴定期 seal。
        """
        _require_audit_reader(request, identity, action="audit_verify")
        try:
            with workspace.store.transaction(write=True) as connection:
                result = audit_std.verify(connection)
                audit_std.append(connection, actor_id=identity.account_id,
                                 actor_name=identity.display_name, action="audit_verified",
                                 subject="audit",
                                 detail=(f"ok={int(result['ok'])} count={result['count']} "
                                         f"first_bad={result['first_bad']}"),
                                 request_id=_request_id(request))
        except (sqlite3.Error, ValueError):
            return JSONResponse({"detail": "審計記錄暫時無法使用，請稍後再試。"},
                                status_code=503)
        return result

    @api.get("/api/audit/export")
    def audit_export(request: Request, after_seq: int = 0, limit: int = 1000,
                     identity: Identity = Depends(_require_identity)):
        """JSONL 導出（admin／audit）：每行含全部欄位與 hash，並記錄導出事件。"""
        _require_audit_reader(request, identity, action="audit_export")
        after_seq = max(0, after_seq)
        limit = max(1, min(limit, AUDIT_EXPORT_LIMIT))
        try:
            with workspace.store.transaction(write=True) as connection:
                rows = audit_std.export_rows(connection, after_seq=after_seq, limit=limit)
                audit_std.append(connection, actor_id=identity.account_id,
                                 actor_name=identity.display_name, action="audit_exported",
                                 subject="audit",
                                 detail=f"after_seq={after_seq} count={len(rows)} limit={limit}",
                                 request_id=_request_id(request))
        except (sqlite3.Error, ValueError):
            return JSONResponse({"detail": "審計記錄暫時無法使用，請稍後再試。"},
                                status_code=503)
        body = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
                       for row in rows)
        return Response(body, media_type="application/x-ndjson", headers={
            "Content-Disposition": 'attachment; filename="audit-events.jsonl"',
            "Cache-Control": "no-store"})

    @api.post("/api/audit/seal")
    def audit_seal(request: Request, identity: Identity = Depends(_require_identity)):
        """手動封存當前前綴（admin）：先記錄 seal 事件，再蓋章覆蓋該事件。"""
        _require_admin(request, identity, action="audit_seal")
        try:
            with workspace.store.transaction(write=True) as connection:
                audit_std.append(connection, actor_id=identity.account_id,
                                 actor_name=identity.display_name, action="audit_sealed",
                                 subject="audit", detail="manual seal",
                                 request_id=_request_id(request))
                sealed = audit_std.seal(connection)
        except (sqlite3.Error, ValueError):
            return JSONResponse({"detail": "審計記錄暫時無法使用，請稍後再試。"},
                                status_code=503)
        return sealed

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
    def me(request: Request, identity: Identity = Depends(_require_identity)):
        """當前身份：認證方式與計劃成員角色（供前端顯示與計劃過濾）。

        ``plan_roles`` 只回「已配置計劃 × 白名單角色」的成員身份；成員表的髒資料
        （例如直接寫入的 ``admin``）不會被當成授權或顯示成角色。``case_scope``
        只回開關狀態，不回個案總數或任何存在性資訊，避免枚舉。
        """
        memberships = auth_store.plan_roles(identity.account_id)
        plan_roles = {plan_id: role for plan_id, role in sorted(memberships.items())
                      if plan_id in workspace.programs and role in PLAN_ROLES}
        authorization = request.headers.get("authorization") or ""
        header_method = "bearer" if authorization.lower().startswith("bearer ") else "basic"
        return {"account_id": identity.account_id,
                "display_name": identity.display_name,
                "role": identity.role,
                "auth_kind": getattr(request.state, "auth_kind", header_method),
                "plan_roles": plan_roles,
                "auth_method": header_method,
                "demo_mode": not api.state.runtime.strict_identity,
                "identity_enforced": api.state.runtime.strict_identity,
                "case_scope": api.state.runtime.case_scope}

    @api.post("/api/auth/login")
    def login(request: Request, data: LoginInput):
        """本地口令登入：完整實作路徑（含成功／失敗審計）。

        遠端模式預設關閉，只有 ``GRANTFLOW_ALLOW_LOCAL_LOGIN=1``（尚未遷移的
        舊部署）才開放；本機模式不受影響。
        """
        if api.state.runtime.remote_access and not _allow_local_login():
            raise HTTPException(403, "遠端部署僅支援機構單一登入（OIDC）。")
        # P0：明文 IP 只在 _login_ip_context 內短暫存在，這裡只拿已脫敏摘要。
        ip_hash, region = _login_ip_context(request)
        try:
            identity = auth_store.verify_login(data.username, data.password)
        except AuthError as exc:
            _audit_auth_event(
                request, "login_denied",
                detail=("reason=account_disabled via=local"
                        if isinstance(exc, AccountDisabled)
                        else "reason=invalid_credentials via=local"),
                ip_hash=ip_hash, region=region)
            raise HTTPException(401, str(exc), headers=_auth_challenge(request)) from exc
        previous = _last_success_region(request, identity.account_id)
        # P1：明文 IP 只在此即時參與黑名單評分，用完即棄、不入庫、不進回應。
        ip_plain = client_ip(request, trust_proxy=runtime.trust_proxy)
        decision = _decide(previous, region, runtime.login_verify, ip=ip_plain,
                    tz=runtime.login_timezone)
        risk_note = (f"risk={decision['risk_score']}"
                     f" reasons={','.join(decision['reasons']) or 'none'}"
                     f" mode={decision['mode']}")
        if decision["need_challenge"]:
            # 挑戰分支：口令正確也不立即發 token；先發 OTP 郵件，失敗即 fail-closed。
            return _issue_login_challenge(
                request, identity.account_id, identity.display_name,
                ip_hash=ip_hash, region=region, decision=decision, note=risk_note)
        # 先審計再發 token：審計不可用時不可留下無留痕的登入會話（且無單一撤銷入口）。
        if not _audit_auth_event(request, "login_succeeded", actor_id=identity.account_id,
                                 actor_name=identity.display_name,
                                 subject=identity.account_id, detail=f"via=local {risk_note}",
                                 ip_hash=ip_hash, region=region):
            raise HTTPException(503, "登入記錄失敗，請稍後再試。")
        _record_location_change(request, identity.account_id, identity.display_name,
                                ip_hash, region, previous)
        token = auth_store.create_session(identity, ip_hash=ip_hash, region=region)
        from kkg.auth import SESSION_TTL_HOURS
        response = JSONResponse({
            "token": token, "account_id": identity.account_id,
            "display_name": identity.display_name, "role": identity.role,
            "expires_in_hours": SESSION_TTL_HOURS})
        if api.state.runtime.remote_access:
            # 反向代理可能覆寫 Authorization 或剝離自訂頭；遠端模式額外簽發既有
            # Cookie 會話（寫操作仍須 CSRF 雙提交），前端無須改動即可維持登入態。
            web_session = api.state.sessions.create(
                identity.account_id, ip_hash=ip_hash, region=region)
            max_age = int(DEFAULT_TTL_HOURS * 3600)
            response.set_cookie(SESSION_COOKIE, web_session["token"],
                                max_age=max_age, httponly=True,
                                samesite="none", secure=secure_cookies, path="/")
            response.set_cookie(CSRF_COOKIE, web_session["csrf"],
                                max_age=max_age, httponly=False,
                                samesite="none", secure=secure_cookies, path="/")
        response.headers["Cache-Control"] = "no-store"
        return response

    def _issue_login_challenge(request: Request, account_id: str, display_name: str, *,
                               ip_hash: str, region: str, decision: dict, note: str):
        """建立一次性挑戰並寄發 OTP；不發正式 token、不建會話。

        收件地址缺失（空電郵）或發信失敗一律回 503，絕不放行；challenge token 與
        OTP 明文只回傳一次，庫中只存哈希。審計 detail 記風險評分摘要與原因，不含 OTP。
        """
        email = auth_store.account_email(account_id)
        if not email:
            _audit_auth_event(request, "login_challenge_mail_failed", actor_id=account_id,
                              actor_name=display_name, subject=account_id,
                              detail=f"reason=missing_email {note}",
                              ip_hash=ip_hash, region=region)
            raise HTTPException(503, "未能寄送登入驗證碼：賬號未登記電郵，請聯絡管理員。")
        try:
            token, otp = challenge_store.create(
                account_id, ip_hash=ip_hash, region=region, risk_note=note)
        except ChallengeError as exc:
            if str(exc) != "limit":
                raise
            # P3 加固：每賬號活躍挑戰數達上限時拒絕，不寄新郵件（防驗證碼郵件
            # 轟炸）。回 401 與挑戰失敗共用同一條通用文案，不透露「是上限」
            # 還是其他原因；審計記 challenge_limit_hit 供追查。
            _audit_auth_event(request, "challenge_limit_hit", actor_id=account_id,
                              actor_name=display_name, subject=account_id,
                              detail=f"{note} ip_hash={ip_hash}",
                              ip_hash=ip_hash, region=region)
            raise HTTPException(401, _CHALLENGE_DENIED_MESSAGE) from exc
        notice_id = f"otp-{secrets.token_hex(8)}"
        failure = _send_otp_mail(
            api.state.notice_transport, email, otp, region,
            notice_id=notice_id,
            from_address=os.environ.get("GRANTFLOW_NOTICE_FROM", ""))
        if failure is not None:
            challenge_store.void(token)
            _audit_auth_event(request, "login_challenge_mail_failed", actor_id=account_id,
                              actor_name=display_name, subject=account_id,
                              detail=f"reason={failure} {note}",
                              ip_hash=ip_hash, region=region)
            raise HTTPException(503, "驗證碼郵件寄送失敗，請稍後再試。")
        if not _audit_auth_event(request, "login_challenge_issued", actor_id=account_id,
                                 actor_name=display_name, subject=account_id,
                                 detail=note, ip_hash=ip_hash, region=region):
            challenge_store.void(token)
            raise HTTPException(503, "登入記錄失敗，請稍後再試。")
        return JSONResponse(status_code=202, content={
            "challenge_token": token, "expires_in": DEFAULT_TTL_SECONDS})

    @api.post("/api/auth/login/verify")
    def login_verify(request: Request, data: LoginVerifyInput):
        """異地挑戰的第二道關卡：核驗 OTP 後才建立正式會話並發 token。

        ``challenge_token`` 不是憑證，校驗成功即以原子更新單次消費；失敗累加
        attempts 並寫審計（只記原因與次數，絕不記 OTP）。成功時把挑戰時的
        ip_hash／region 帶入會話，防止「驗證 A 地、使用 B 地」錯位。
        """
        try:
            result = challenge_store.verify(data.challenge_token, data.otp)
        except ChallengeError as exc:
            _audit_auth_event(
                request, "login_challenge_failed",
                actor_id=challenge_store.account_of(data.challenge_token),
                detail=f"reason={exc} attempts={challenge_store.fail_count(data.challenge_token)}")
            raise HTTPException(401, _CHALLENGE_DENIED_MESSAGE) from exc
        identity = auth_store.identity_for_account(result["account_id"])
        if identity is None:
            raise HTTPException(401, "驗證失敗，請重新登入。")
        # 衛生收尾：via=otp 的 login_succeeded 補上與本地路徑一致的風險分摘要
        #（挑戰建立時存入 login_challenges.risk_note，這裡原樣帶入）。
        otp_note = f"via=otp {result['risk_note']}".strip()
        if not _audit_auth_event(
                request, "login_succeeded", actor_id=identity.account_id,
                actor_name=identity.display_name, subject=identity.account_id,
                detail=otp_note, ip_hash=result["ip_hash"], region=result["region"]):
            raise HTTPException(503, "登入記錄失敗，請稍後再試。")
        token = auth_store.create_session(
            identity, ip_hash=result["ip_hash"], region=result["region"])
        from kkg.auth import SESSION_TTL_HOURS
        return {"token": token, "account_id": identity.account_id,
                "display_name": identity.display_name, "role": identity.role,
                "expires_in_hours": SESSION_TTL_HOURS}

    @api.post("/api/auth/login/resend")
    def login_resend(request: Request, data: ResendInput):
        """重發驗證碼：同一 challenge 換新 OTP，重置重試次數，受冷卻期限流。

        仍以 fail-closed 處理發信失敗（回 503），既不延長無限重試，也不因重發
        而放寬校驗。challenge 非憑證，暴力請求由冷卻期與 5 次鎖定雙重攔截。
        """
        account_id = challenge_store.account_of(data.challenge_token)
        try:
            otp, expires_at = challenge_store.resend(data.challenge_token)
        except ChallengeError as exc:
            reason = str(exc)
            # 冷卻期與轟炸上限（每挑戰重發次數／賬號時間窗總量）都屬限流，
            # 統一回 429 與同一句通用文案，不透露「是哪一道上限命中」。
            throttled = reason in {"cooldown", "limit"}
            status = 429 if throttled else 401
            _audit_auth_event(request, "login_challenge_resend_denied",
                              actor_id=account_id, detail=f"reason={reason}")
            raise HTTPException(status, "暫時無法重發，請稍後再試。" if throttled
                                else "挑戰已失效，請重新登入。") from exc
        email = auth_store.account_email(account_id)
        failure = _send_otp_mail(
            api.state.notice_transport, email, otp, "",
            notice_id=f"otp-{secrets.token_hex(8)}",
            from_address=os.environ.get("GRANTFLOW_NOTICE_FROM", ""))
        if failure is not None:
            challenge_store.void(data.challenge_token)
            _audit_auth_event(request, "login_challenge_mail_failed",
                              actor_id=account_id, detail=f"reason={failure} via=resend")
            raise HTTPException(503, "驗證碼郵件寄送失敗，請稍後再試。")
        _audit_auth_event(request, "login_challenge_resent", actor_id=account_id,
                          detail="via=resend")
        return {"expires_in": max(0, int(expires_at - time.time()))}

    @api.post("/api/auth/logout")
    def logout(request: Request, identity: Identity = Depends(_require_identity)):
        """登出：撤銷當前 Bearer 會話，使其即時失效（Basic 無服務端會話可撤）。

        前端持 token 登出後須自行清除本機存儲；此端點只保證服務端 token 失效。
        以 Basic 登入時回 ``session_revoked=False``，提示呼叫方改用 Bearer 登入
        才能享有可登出的會話。
        """
        authorization = request.headers.get("authorization") or ""
        if authorization.lower().startswith("bearer "):
            token = authorization.split(" ", 1)[1].strip()
            revoked = auth_store.revoke_session(token)
            return {"session_revoked": revoked, "auth_method": "bearer"}
        return {"session_revoked": False, "auth_method": "basic",
                "note": "Basic 憑據由瀏覽器快取，服務端無會話可撤；請關閉瀏覽器或改用 Bearer 登入。"}

    @api.get("/api/auth/accounts")
    def auth_accounts(request: Request, identity: Identity = Depends(_require_identity)):
        if identity.role != "admin":
            _audit_auth_event(request, "access_denied", actor_id=identity.account_id,
                              actor_name=identity.display_name,
                              subject=identity.account_id,
                              detail="reason=accounts_requires_admin")
            raise Forbidden("僅管理員可查看賬戶清單。")
        return auth_store.list_accounts()

    @api.get("/api/access/grants")
    def access_grants(identity: Identity = Depends(_require_identity)):
        """P0-02/03 骨架：讀取個案級授權表（僅管理員）。"""
        if identity.role != "admin":
            raise Forbidden("僅管理員可查看個案授權表。")
        current = _load_grants() or {}
        return {"enabled": runtime.case_scope,
                "mode": "whitelist" if current else "assignment-or-unset",
                "grants": {key: sorted(value) for key, value in current.items()}}

    @api.put("/api/access/grants")
    def access_grants_update(data: dict, identity: Identity = Depends(_require_identity)):
        """管理員設定 ``{帳號: [個案 ID, ...]}``；須同時啟用 GRANTFLOW_CASE_SCOPE 才生效。"""
        if identity.role != "admin":
            raise Forbidden("僅管理員可設定個案授權表。")
        saved = _save_grants(data.get("grants", data))
        return {"enabled": runtime.case_scope,
                "grants": {key: sorted(value) for key, value in saved.items()},
                "note": "授權表已儲存；須以 GRANTFLOW_CASE_SCOPE=1 啟動才會過濾。"
                        if not runtime.case_scope else "授權表已儲存並生效。"}

    @api.post("/api/auth/disable")
    def auth_disable(request: Request, data: DisableInput,
                     identity: Identity = Depends(_require_identity)):
        if identity.role != "admin":
            _audit_auth_event(request, "access_denied", actor_id=identity.account_id,
                              actor_name=identity.display_name,
                              subject=identity.account_id,
                              detail="reason=disable_requires_admin")
            raise Forbidden("僅管理員可停用賬戶。")
        if data.username.casefold() == identity.account_id:
            raise ValueError("不可停用當前登入的管理員賬號。")
        found = auth_store.set_disabled(data.username, disabled=not data.restore)
        if not found:
            raise MissingCase("找不到該賬號。")
        if not data.restore:
            # 停用即時生效：除既有 Bearer 會話外，一併撤銷全部 Web 會話。
            sessions.revoke_account(data.username)
        return {"username": data.username.casefold(), "disabled": not data.restore}

    api.mount("/static", StaticFiles(directory=BASE / "web", check_dir=False), name="static")
    return api


app = create_app()


if __name__ == "__main__":
    import uvicorn
    from dataclasses import replace

    runtime: RuntimeConfig = app.state.runtime
    parser = argparse.ArgumentParser(description="啓動 GrantFlow 工作台")
    parser.add_argument("--host", default=runtime.host, help="監聽地址；容器部署用 0.0.0.0")
    parser.add_argument("--port", type=int, default=runtime.port)
    args = parser.parse_args()
    # --host 覆蓋監聽地址時必須同步重建 runtime：否則模組導入時按 loopback
    # 構造的 strict_identity 仍為 False，導致演示弱口令賬號未停用、批量評分
    # 仍走本機寬鬆分支，形成「對外監聽但身份綁定缺席」的漏洞。
    if args.host != runtime.host:
        runtime = replace(runtime, host=args.host)
        app = create_app(runtime=runtime)
    uvicorn.run(app, host=args.host, port=args.port,
                proxy_headers=runtime.trust_proxy, timeout_keep_alive=5)
