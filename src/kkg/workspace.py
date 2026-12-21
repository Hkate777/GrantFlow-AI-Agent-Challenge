"""持久化工作流：收件、評審、人工簽發與資助後追蹤。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextvars import ContextVar
from dataclasses import asdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from . import audit, delivery
from .check import check_completeness
from .extract import cross_verify, extract_fields
from .llm import MockLLM
from .money import parse_hkd
from .models import (Application, Document, DocType, EvidenceSpan, Finding, FindingType, Milestone,
                     ReviewScore, Severity, identity_key)
from .notice import NoticeConfig, build_draft, load_notice_config
from .output_gate import gate_text
from .pipeline import Pipeline
from .privacy import Redactor
from .program import Program
from .review import aggregate, assess, followup_todos, result_notice
from .storage import CaseStore, WorkspaceConflict
from .submission import application_from, attachment_key, fingerprint, parse_attachments, safe_filename
from .timezone import local_date
from .track import Disbursement, PeriodicReport, project_status


class AuditWriteFailed(RuntimeError):
    """審計鏈寫入失敗：業務交易必須回滾，端點回 503（規格 §10）。"""


# 審計雙寫的請求上下文：``app`` 每個請求設定一次，寫入路徑由此取得操作者與請求編號，
# 不必把兩者逐層傳進 ``_event``。``ContextVar`` 在 asyncio 任務與 threadpool 副本內
# 各自獨立，故並發請求不會互相污染；未設定時退回「system」與空請求編號
# （CLI、demo 種子與背景 worker 皆走此預設）。
ACTOR_ID: ContextVar[str] = ContextVar("grantflow_actor_id", default="system")
REQUEST_ID: ContextVar[str] = ContextVar("grantflow_request_id", default="")


def set_audit_context(actor_id: str, request_id: str = "") -> None:
    """設定當前請求的審計身份（由 ``app`` 的認證依賴呼叫）。"""
    ACTOR_ID.set(actor_id or "system")
    REQUEST_ID.set(request_id or "")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _application(record: dict) -> Application:
    data = record["application"]
    documents = [Document(**{**doc, "doc_type": DocType(doc["doc_type"]),
                             "segments": [EvidenceSpan(**segment) for segment in doc.get("segments", [])]})
                 for doc in data["docs"]]
    return Application(**{**data, "docs": documents})


def _event(case: dict, action: str, actor: str, detail: str,
           connection: sqlite3.Connection | None = None, *,
           actor_id: str | None = None) -> None:
    """記錄個案事件（投影），並在提供 ``connection`` 時同步寫入審計哈希鏈。

    規格 §6：個案 ``audit`` 只是展示投影，權威記錄是 ``audit_events``。因此呼叫端
    一律傳入**當前的業務交易連線**，兩者同生共死——避免「有業務無審計」。鏈寫入
    失敗時轉成 ``AuditWriteFailed``（端點 503），例外一離開
    ``CaseStore.transaction`` 就會回滾整個業務寫入。

    ``actor_id`` 供背景 worker 明確標示「非互動」操作者；互動請求則取
    ``ACTOR_ID`` 上下文（服務端登入身份，不是前端自填的 actor）。
    """
    case["audit"].append({"ts": _now(), "action": action, "actor": actor, "detail": detail})
    if connection is None:
        return
    try:
        audit.append(connection, actor_id=ACTOR_ID.get() if actor_id is None else actor_id,
                     actor_name=actor, action=action, subject=case["id"],
                     detail=detail, request_id=REQUEST_ID.get())
    except (sqlite3.Error, ValueError) as exc:
        # 只保留例外類型：SQL 訊息可能含表名或參數，不進日誌／回應。
        raise AuditWriteFailed(f"審計記錄失敗（{type(exc).__name__}），操作已取消。") from exc


def _actor(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 120:
        raise ValueError("請填寫有效的操作員名稱。")
    return value.strip()


def _reason(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 2000:
        raise ValueError("請填寫操作依據，長度不超過 2,000 個字元。")
    return value.strip()


def _gate_note(hits: dict[str, int]) -> str:
    """輸出閘門命中摘要：只記類型與次數，不含原始敏感值。"""
    if not hits:
        return ""
    return "輸出閘門命中：" + "、".join(
        f"{kind}×{count}" for kind, count in sorted(hits.items())) + "，需人工覆核。"


def _project(data: dict) -> tuple[list[Milestone], list[PeriodicReport], list[Disbursement]]:
    return ([Milestone(**item) for item in data["milestones"]],
            [PeriodicReport(**item) for item in data["periodic_reports"]],
            [Disbursement(**item) for item in data["disbursements"]])


def _received_local_date(case: dict, program: Program | None) -> date | None:
    """服務端收件時刻換算成計劃時區的當地日期（截止判定的權威口徑）。"""
    try:
        received = datetime.fromisoformat(case.get("received_at") or "")
    except ValueError:
        return None
    if received.tzinfo is None:
        received = received.replace(tzinfo=timezone.utc)
    return local_date(received, program.timezone if program else "")


def _deadline_view(case: dict, program: Program | None) -> dict:
    """回執用的截止判定：due、計劃時區、當地收件日期與狀態。"""
    due = program.deadline if program else ""
    zone = program.timezone if program else ""
    local = _received_local_date(case, program)
    view = {"due": due, "timezone": zone,
            "received_local_date": local.isoformat() if local else "", "state": "no_deadline"}
    if not due:
        return view
    if local is None:
        view["state"] = "unknown"
        return view
    view["state"] = "late" if local > date.fromisoformat(due) else "on_time"
    return view


def _intake_view(case: dict, program: Program | None) -> dict:
    """收件回執：新個案用入庫時保存的 intake；升級前的舊個案給推導回執。"""
    intake = case.get("intake")
    if isinstance(intake, dict) and intake.get("receipt_id"):
        return dict(intake)
    return {"receipt_id": f"LEGACY-{str(case.get('id', ''))[:8].upper()}",
            "channel": case.get("channel", ""), "received_at": case.get("received_at", ""),
            "timezone": program.timezone if program else "",
            "digest": case.get("receipt", ""), "message_id": "", "legacy": True}


def mask_foreign_app_ids(rows: list[dict], app_id: str) -> list[dict]:
    """把跨個案批次發現中的其他申請編號遮蔽為「另一宗申請」。

    P0-03：批次查重會把同組其他個案編號寫進 finding（message 與
    application_ids），評審只獲授權本案，不應從發現文字得知其他申請的
    存在與編號。經辦/主管/財務/admin 仍見完整清單。替換按長度由長到短，
    避免 APP-1 / APP-10 這類前綴關係把較長編號切壞。
    """
    masked = []
    for row in rows:
        others = [item for item in (row.get("application_ids") or []) if item and item != app_id]
        if not others:
            masked.append(row)
            continue
        cleaned = dict(row)
        cleaned["application_ids"] = [app_id] + ["（另一宗申請）"] * len(others)
        message = str(cleaned.get("message", ""))
        for other in sorted(others, key=len, reverse=True):
            message = message.replace(other, "另一宗申請")
        cleaned["message"] = message
        masked.append(cleaned)
    return masked


class Workspace:
    def __init__(self, store: CaseStore, programs: dict[str, Program],
                 notices: Path | None = None):
        self.store = store
        self.programs = programs
        # 屬性名不留 notices：與下面的 notices() 佇列查詢方法同名會把方法遮蔽掉。
        self.notice_dir = Path(notices) if notices is not None else Path("configs") / "notices"

    def program(self, program_id: str) -> Program:
        try:
            return self.programs[program_id]
        except KeyError as exc:
            raise ValueError(f"找不到計劃「{program_id}」。") from exc

    @staticmethod
    def _snapshot_program(case: dict) -> Program | None:
        """由隨案快照重建計劃：當前配置被移除後，回執與截止判定仍可顯示。"""
        snapshot = case.get("program_snapshot")
        if not isinstance(snapshot, dict):
            return None
        try:
            return Program.from_snapshot(snapshot)
        except (KeyError, TypeError, ValueError):
            return None

    @staticmethod
    def _prepare(app: Application, program: Program) -> dict:
        extracted = extract_fields(app, MockLLM())
        extracted["_program_name"] = program.name
        extracted["_criteria_hint"] = " / ".join(rule.name for rule in program.criteria)
        return extracted

    def _new_case(self, app: Application, channel: str, digest: str,
                  scores: list[ReviewScore] | None = None, *, actor: str | None = None,
                  message_id: str = "", connection=None) -> dict:
        program = self.program(app.program)
        received_at = _now()
        # 回執編號的日期段用「計劃時區的當地日期」，與截止判定同一口徑；
        # 若用 UTC 日期，香港清晨收件會出現回執寫 11-23、截止判定寫 11-24 的矛盾。
        stamp = local_date(datetime.fromisoformat(received_at), program.timezone).strftime("%Y%m%d")
        intake = {
            # 回執編號由「收件日期 + 內容摘要」決定：同一份申請重送可重現同一編號。
            "receipt_id": f"GF-{stamp}-"
                          f"{hashlib.sha256(digest.encode('utf-8')).hexdigest()[:8].upper()}",
            "channel": channel, "received_at": received_at,
            "timezone": program.timezone, "digest": digest,
            "message_id": (message_id or "").strip()[:300],
        }
        case = {
            "id": uuid.uuid4().hex, "application": asdict(app), "channel": channel,
            "received_at": received_at, "revision": 1, "receipt": digest,
            "intake": intake,  # 收件回執（P0-05）：渠道、服務端時刻、計劃時區、原文識別
            "rule_version": program.rule_version, "extracted": self._prepare(app, program),
            "program_snapshot": asdict(program),
            "assignments": [],  # P1-04：評審指派（非空列表即工作流個案；舊個案無此鍵，走純評分計數）
            "scores": [asdict(score) for score in scores or []], "resolution": None, "decision": None,
            "project": {"milestones": [], "periodic_reports": [], "disbursements": []}, "audit": [],
        }
        # 收件事件綁定服務端提交者身份（P0-06）；本機/歷史路徑無身份時記「系統」。
        # 呼叫端傳入寫入連線時，同一筆事件同步進入審計鏈（規格 §6 雙寫）。
        _event(case, "received", actor or "系統",
               f"{app.app_id} · {channel} · {app.program}@{program.rule_version}",
               connection=connection)
        return case

    def _batch_findings(self, connection, program_ids: set[str] | None = None
                        ) -> dict[tuple[str, str], list[Finding]]:
        """按計劃全集計算批次發現（跨申請查重與預算離羣）。

        P0-10：批次發現不能只看當前分頁——否則同一宗個案會因為落在不同頁、
        詳情或評審包而得到不同狀態。此處以輕量投影讀取整個計劃的鍵值（不載入
        全文與證據），對仍存在的計劃計算；已移除計劃的歷史個案不參與跨案比對
        （但仍可查閱與匯出）。
        """
        wanted = {program_id for program_id in (program_ids if program_ids is not None else self.programs)
                  if program_id in self.programs}
        findings: dict[tuple[str, str], list[Finding]] = {}
        for program_id in sorted(wanted):
            briefs = [brief for brief in self.store.briefs(connection, program_id) if brief["app_id"]]
            if not briefs:
                continue
            applications = [
                Application(brief["app_id"], program_id, brief["title"] or "",
                            brief["applicant"] or "", email=brief["email"] or "",
                            fields={"budget": brief["budget"]})
                for brief in briefs
            ]
            pipeline = Pipeline(self.program(program_id), MockLLM())
            for finding in pipeline.batch_checks(applications):
                for app_id in finding.application_ids:
                    findings.setdefault((program_id, app_id), []).append(finding)
        return findings

    def _evaluate(self, case: dict, batch: dict[tuple[str, str], list[Finding]]) -> tuple[dict, list[dict], str]:
        if case["decision"]:
            signed = case["decision"]
            return signed["assessment"], signed["findings"], ""
        app = _application(case)
        program = self.programs.get(app.program)
        if program is None:
            findings = [asdict(Finding(FindingType.ELIGIBILITY, Severity.ERROR,
                                       "這份申請的計劃設定目前無法使用。",
                                       source="program_id", needs_human=True))]
            result = assess([], Program(app.program, app.program), [], pass_threshold=60)
            result.update(status="needs_compliance", holds=["needs_compliance"],
                          approval_allowed=False, decline_allowed=False)
            result["todos"] = followup_todos(app.app_id, result)
            return result, findings, ""
        findings = check_completeness(app, program) + cross_verify(app, case["extracted"])
        findings.extend(batch.get((app.program, app.app_id), []))
        if case["rule_version"] != program.rule_version:
            findings.append(Finding(FindingType.ELIGIBILITY, Severity.WARNING, "計劃規則已更新，請按新規則覆核。",
                                    source="rule_version", needs_human=True))
        # 截止時間以服務端收件時刻、按計劃時區換算的當地日期為準
        # （缺陷修復：不再依賴申請人自報的 submitted_at，也不再沿用主機時區）。
        received_local = _received_local_date(case, program)
        if program.deadline and received_local and received_local > date.fromisoformat(program.deadline):
            findings.append(Finding(FindingType.ELIGIBILITY, Severity.ERROR,
                                    f"服務端收件時間 {received_local.isoformat()}（{program.timezone}）已超過計劃截止日期 "
                                    f"{program.deadline}，須人工裁定是否受理。",
                                    source="deadline", needs_human=True))
        rows = [asdict(finding) for finding in findings]
        encoded = json.dumps([case["scores"], rows, program.rule_version], sort_keys=True, ensure_ascii=False)
        basis = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        reviewed = bool(case["resolution"] and case["resolution"]["basis"] == basis)
        scores = [ReviewScore(**score) for score in case["scores"]]
        result = assess(scores, program, findings, pass_threshold=program.pass_threshold, reviewed=reviewed,
                        assignments=case.get("assignments"))
        result["todos"] = followup_todos(app.app_id, result)
        return result, rows, basis

    def _view(self, case: dict, batch: dict[tuple[str, str], list[Finding]]) -> dict:
        app = case["application"]
        assessment, findings, basis = self._evaluate(case, batch)
        resolution = case["resolution"]
        decision = case["decision"]
        if resolution:
            resolution = {**{key: resolution[key] for key in ("actor", "reason", "at")},
                          "current": bool(decision or resolution["basis"] == basis)}
        if decision:
            # 保留簽發時的計劃快照：歷史包與個案查閱必須對應簽發時的規則版本
            # （審評第三輪實測：投影丟棄快照會令導出出現 V1 清單配 V2 評估）。
            decision = {key: decision[key] for key in ("actor", "reason", "outcome", "at", "rule_version",
                                                       "program_snapshot")}
        program = self.programs.get(app["program"])
        # 回執與截止判定以「當前配置，否則隨案快照」為準：計劃被移除後仍可回答
        # 收件時刻與截止狀態（與評審包的快照回退優先序一致）。
        display_program = program or self._snapshot_program(case)
        return {
            "id": case["id"], "app_id": app["app_id"], "program_id": app["program"], "title": app["title"],
            # 通知主旨用計劃名稱（缺配置時退回計劃編號），與 notice.build_draft 的取值一致。
            "program_name": program.name if program else app["program"],
            "applicant": app["applicant"], "email": app["email"], "team": app["team"], "fields": app["fields"],
            "channel": case["channel"], "revision": case["revision"], "received_at": case["received_at"],
            "intake": _intake_view(case, display_program),
            "deadline": _deadline_view(case, display_program),
            "rule_version": (decision["rule_version"] if decision else
                             program.rule_version if program else case["rule_version"]),
            "documents": [{key: doc[key] for key in ("name", "doc_type", "error")} for doc in app["docs"]],
            "findings": findings, "extracted": case["extracted"], "scores": case["scores"],
            "assignments": case.get("assignments", []),
            "assessment": assessment, "resolution": resolution, "decision": decision,
            "project": project_status(*_project(case["project"])), "audit": case["audit"],
        }

    def list(self, *, limit: int | None = None, offset: int = 0,
             reviewer_id: str | None = None, plan_ids: list[str] | None = None,
             viewer: object = None, grants: dict | None = None) -> dict:
        """個案列表。默認全量（舊行為）；傳 limit/offset 時分頁並回傳總數。

        過濾兩線並存：``plan_ids`` 為計劃級授權的可見計劃集合（SQL 內過濾，空
        序列代表不可見任何計劃）；``reviewer_id`` 為 P0-03 指派可見性（評審只見
        本人被指派且未迴避的個案，total 同步縮小）；``viewer``/``grants`` 為
        case_scope 開啟時的個案級白名單（P0-02/03）。P0-10：批次發現按計劃全集
        計算，任一頁、詳情與評審包對同一案一致。
        """
        if limit is not None and limit < 0:
            raise ValueError("limit 不可為負數。")
        if offset < 0:
            raise ValueError("offset 不可為負數。")
        with self.store.transaction() as connection:
            if reviewer_id is not None:
                ids = self.store.assigned_ids(connection, reviewer_id, program_ids=plan_ids)
                total = len(ids)
                window = ids[offset:] if limit is None else ids[offset:offset + limit]
                records = [self.store.get(connection, case_id) for case_id in window]
            else:
                records = self.store.list(connection, limit=limit, offset=offset,
                                          program_ids=plan_ids,
                                          viewer=viewer, grants=grants)
                total = self.store.count(connection, program_ids=plan_ids,
                                         viewer=viewer, grants=grants)
            batch = self._batch_findings(connection, {record["application"]["program"]
                                                      for record in records})
        fields = ("id", "channel", "revision", "received_at")
        app_fields = ("app_id", "title", "applicant")
        items = [
            {**{key: case[key] for key in fields}, **{key: case["application"][key] for key in app_fields},
             "program_id": case["application"]["program"],
             "status": assessment["status"], "holds": assessment["holds"],
             "weighted_total": assessment["weighted_total"]}
            for case in records for assessment, _, _ in [self._evaluate(case, batch)]
        ]
        if limit is None:
            return {"items": items, "total": len(items)}
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def get(self, case_id: str, *, viewer: object = None,
            grants: dict | None = None) -> tuple[dict, Application]:
        with self.store.transaction() as connection:
            # 只有目標個案做可見性檢查；批次查找其他個案需全量，否則批處結果會缺失。
            case = self.store.get(connection, case_id, viewer=viewer, grants=grants)
            batch = self._batch_findings(connection, {case["application"]["program"]})
        return self._view(case, batch), _application(case)

    def traceability(self, case_id: str, *, reviewer_id: str | None = None) -> dict:
        """為單一個案即時生成可追溯物料：依據卡、合規分級、確定性評分與評測。

        與 CLI 的 ``[7/7]`` 共用 ``Pipeline.traceability()``，差別只在於資料
        取自已入庫的個案而非批次目錄——Web 操作員因此無需跑 CLI 也能看到
        同一套物料。全部規則式、零 LLM、零新數字，且對外輸出經輸出閘門
        去識別化，避免依據卡摘錄夾帶敏感值。

        已簽發個案沿用簽發時的評分；未簽發個案用目前暫存的評分作示範，
        兩者皆標明來源。發現不足時仍回傳空卡片與聲明，絶不虛構判定。

        盲評（P1-04）：傳入 ``reviewer_id`` 且個案尚未簽發時，只用該評審
        本人的評分行作確定性評分樣本——否則「可追溯」分頁會把首位評審的
        逐維度原始分當成樣本外洩，繞過評審之間的盲評。
        """
        from .models import ReviewScore

        detail, app = self.get(case_id)
        program_id = app.program
        program = self.programs.get(program_id)
        if program is None:
            program = Program(program_id, program_id)
        blinded = bool(reviewer_id) and not detail["decision"]
        finding_rows = detail["findings"]
        if reviewer_id:
            # P0-03：依據卡的 claim/narrative 由 finding.message 生成，會在
            # 「可追溯」分頁帶出同組其他申請編號。遮罩與簽發狀態無關——
            # 與 app._blind 對評審一律遮罩保持一致（簽發只解除分數盲評）。
            finding_rows = mask_foreign_app_ids(finding_rows, app.app_id)
        findings = [
            Finding(**{**row, "finding_type": FindingType(row["finding_type"]),
                       "severity": Severity(row["severity"])})
            for row in finding_rows
        ]
        rows = detail["scores"]
        if blinded:
            rows = [row for row in rows
                    if identity_key(row.get("reviewer_id") or row.get("reviewer", ""))
                    == identity_key(reviewer_id)]
        scores = [ReviewScore(**row) for row in rows]
        # traceability 是零 LLM 流程；MockLLM 只作為 Pipeline 佔位，不發出請求。
        result = Pipeline(program, MockLLM()).traceability(app, findings, scores)
        result["signed"] = bool(detail["decision"])
        if detail["decision"]:
            result["score_source"] = "簽發時評分"
        elif blinded:
            result["score_source"] = "本人評分（簽發前盲評）"
        else:
            result["score_source"] = "目前暫存評分（示範）"
        # 對外物料一律經輸出閘門：整份 JSON 去識別化後才回傳前端。
        from .output_gate import gate_text
        safe, hits = gate_text(json.dumps(result, ensure_ascii=False))
        gated = json.loads(safe)
        if hits:
            gated["gate_hits"] = hits
        return gated

    # ---------- P1-07/P1-08：通知預覽、派發與佇列 ----------

    NOTICE_ACTIVE_STATES = ("queued", "sending", "sent", "retry_wait", "dead", "bounced")

    def _notice_config(self, program_id: str) -> NoticeConfig:
        return load_notice_config(self.notice_dir, program_id)

    def _case_detail(self, case_id: str, *, detail: dict | None = None) -> tuple[dict, NoticeConfig]:
        """個案詳情（含簽發時的評估與通知正文）與其計劃層通知配置。

        ``detail`` 供授權閘門已取過詳情的呼叫端復用（審評 P2-3）：批次端點的
        授權循環經 ``workspace.get(viewer, grants)`` 解析過同一份 payload，執行
        循環直接傳入即可省去重複解析。
        """
        if detail is None:
            detail, _ = self.get(case_id)
        return detail, self._notice_config(detail["program_id"])

    def _gate_body(self, case: dict, detail: dict, body: str) -> tuple[str, dict[str, int]]:
        """通知正文的輸出閘門（預覽與派發共用，規格 §6）。

        `body` 是通知正文＋計劃頁腳＋免責聲明的完整草稿；數字台賬取自可信原始數據
        （申請表、簽發時的評估、計劃預算上限）。以個案為單位的固定 salt 去識別化：
        同一案的預覽與實際寄出必須得到同一組佔位符，操作員確認的文字才會與收件人
        收到的一致（跨個案仍不可由佔位符互相關聯）。
        """
        from .guard import build_ledger
        program = self.programs.get(detail["program_id"]) or self._snapshot_program(case)
        ledger = build_ledger(_application(case), detail.get("assessment") or {},
                              program.budget_cap if program else None)
        return gate_text(body, Redactor(salt=f"notice:{case['id']}"), ledger=ledger)

    def notice_preview(self, case_id: str, *, detail: dict | None = None) -> dict:
        """預覽通知草稿：未簽發或收件人無效時不拋錯，原因一律放進 blockers 供畫面顯示。

        真正派發時才以 WorkspaceConflict 攔下（見 notice_dispatch），預覽與派發的
        這個差別是刻意的：預覽要能解釋「為什麼現在不能寄」。預覽與派發共用同一個
        輸出閘門（`_gate_body`），操作員確認的就是收件人實際收到的文字；閘門命中
        另列 `gate_hits` 供畫面提示。
        """
        detail, config = self._case_detail(case_id, detail=detail)
        draft = build_draft(detail, config)
        with self.store.transaction() as connection:
            case = self.store.get(connection, case_id)
        body, gate_hits = self._gate_body(case, detail, draft.body)
        return {"case_id": case_id, "app_id": detail["app_id"],
                "program_id": detail["program_id"],
                "draft": {"recipients": [asdict(row) for row in draft.recipients],
                          "subject": draft.subject, "body": body},
                "gate_hits": gate_hits,
                "blockers": list(draft.blockers)}

    def notice_dispatch(self, case_id: str, actor: str, *, detail: dict | None = None) -> dict:
        """派發通知：以冪等鍵寫入佇列，重複呼叫回傳既有記錄（created=False）。

        與預覽的差別是這裡不接受任何阻斷原因——未簽發或收件人無效一律衝突，
        避免把半成品的通知送進佇列。冪等鍵相同時不覆寫既有通知，也不重複稽核，
        純重複確認不寫入個案（不遞增版本、不新增審計，也不白佔寫鎖）。
        唯一例外是已取消的通知（規格 §5）：它從未寄出，重派即把同一列重新排入
        佇列（created=True 並記新的 notice_queued），否則該個案會一直留在待派發
        清單卻永遠只回報 duplicate；已寄出、死信、退信等仍回 created=False，
        須由操作員明確「重送」。

        正文在寫入前再過一次輸出閘門（規格 §6）：簽發時只檢查 decision.notice，
        頁腳與免責聲明是派發時才拼接的外部文字，命中只記錄在審計，不阻斷派發。
        """
        actor = _actor(actor)
        detail, config = self._case_detail(case_id, detail=detail)
        draft = build_draft(detail, config)
        if draft.blockers:
            raise WorkspaceConflict("；".join(draft.blockers))
        with self.store.transaction(write=True) as connection:
            case = self.store.get(connection, case_id)
            body, gate_hits = self._gate_body(case, detail, draft.body)
            body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
            # 冪等鍵由 build_draft 以「確認前的草稿正文」產生：鍵必須對同一份草稿
            # 穩定，而閘門後的正文含去識別化佔位符，不能拿來造鍵。資料表存的
            # body_hash 則是實際寄出的閘門後正文雜湊——兩者分工不同，不是同一個值。
            notification, created = delivery.insert_notification(
                connection, case_id=case_id, decision_at=draft.decision_at,
                rule_version=draft.rule_version,
                recipients=json.dumps([asdict(row) for row in draft.recipients],
                                      ensure_ascii=False),
                subject=draft.subject, body=body, body_hash=body_hash,
                idempotency_key=draft.idempotency_key, created_by=actor)
            if created:
                _event(case, "notice_queued", actor,
                       f"通知已排入派發佇列（{notification['id']}）。{_gate_note(gate_hits)}",
                       connection=connection)
                self.store.update(connection, case)
            elif notification["state"] == "cancelled" and delivery.requeue_notification(
                    connection, notification["id"], _now()):
                notification = delivery.get_notification(connection, notification["id"])
                created = True
                _event(case, "notice_queued", actor,
                       f"已取消的通知重新排入佇列（{notification['id']}）。",
                       connection=connection)
                self.store.update(connection, case)
        return {"created": created, "notification": notification}

    def notices(self, *, states=None, case_id=None, limit=None, offset=0,
                plan_ids: list[str] | None = None,
                visible_case_ids: set[str] | None = None) -> dict:
        """通知清單：states 為 None 不篩選，空序列表示不合乎任何狀態（與 delivery 同語意）。

        ``plan_ids`` 為計劃級授權的可見計劃集合（規格 §5.2）：通知列本身不帶計劃
        別，先以個案歸屬投影出計劃再篩選；分頁在篩選後才切片，故 total 與畫面
        一致（不會出現空頁）。空集合代表不可見任何計劃。
        ``visible_case_ids`` 為個案級白名單的可見個案集合（case_scope）：與計劃級
        取交集，避免白名單模式下仍列出「看不到個案」的通知正文與收件人。None
        表示不做個案級過濾（舊行為／管理員）。

        性能預算（審評 P2-2，文檔化不下推）：``plan_ids`` 或 ``visible_case_ids``
        非 None 時，``delivery.list_notifications`` 不帶 LIMIT 全量拉取後再以
        Python 過濾、切片分頁，每請求 O(全部通知)。實測約每千條通知增加數十
        毫秒；通知隨個案累積，長期運行的機構部署應把可見個案集合下推到 SQL
        （``case_id IN (...)`` 子查詢，LIMIT/OFFSET 留在 SQL 端），下推前後的
        可見範圍必須一致並加對照測試後才可切換。
        """
        if visible_case_ids is not None and not visible_case_ids:
            return {"items": [], "total": 0, "limit": limit, "offset": offset}
        with self.store.transaction() as connection:
            if plan_ids is None and visible_case_ids is None:
                items = delivery.list_notifications(connection, states=states, case_id=case_id,
                                                    limit=limit, offset=offset)
                total = delivery.count_notifications(connection, states=states, case_id=case_id)
                return {"items": items, "total": total, "limit": limit, "offset": offset}
            visible = self.store.ids_for_plans(connection, list(plan_ids)) if plan_ids is not None else None
            if visible is not None and visible_case_ids is not None:
                visible = visible & visible_case_ids
            elif visible_case_ids is not None:
                visible = visible_case_ids
            rows = [row for row in delivery.list_notifications(
                connection, states=states, case_id=case_id)
                if row["case_id"] in visible]
        total = len(rows)
        window = rows if limit is None else rows[offset:offset + max(0, limit)]
        return {"items": window, "total": total, "limit": limit, "offset": offset}

    def pending_notices(self, limit: int = 200, offset: int = 0,
                        plan_ids: list[str] | None = None,
                        visible_case_ids: set[str] | None = None) -> dict:
        """已簽發但沒有有效通知（或最後一條已取消）的個案。

        ``plan_ids`` 同 ``notices``：只列出可見計劃內待派發的個案。
        ``visible_case_ids`` 同 ``notices``：個案級白名單過濾，避免列出看不到個案
        的申請人資料。性能預算同 ``notices``（審評 P2-2）：``visible_case_ids``
        非 None 時載入計劃內全部個案後再 Python 過濾，規模控制與下推路徑見
        ``notices`` 與 ``CaseStore.list`` 的 docstring。
        """
        if visible_case_ids is not None and not visible_case_ids:
            return {"items": [], "total": 0}
        with self.store.transaction() as connection:
            cases = self.store.list(connection, program_ids=plan_ids)
            if visible_case_ids is not None:
                cases = [case for case in cases if case["id"] in visible_case_ids]
            active = {row["case_id"] for row in delivery.list_notifications(
                connection, states=list(self.NOTICE_ACTIVE_STATES))}
        items = []
        for case in cases:
            if not case.get("decision") or case["id"] in active:
                continue
            app = _application(case)
            items.append({"case_id": case["id"], "app_id": app.app_id,
                          "program_id": app.program, "title": app.title,
                          "applicant": app.applicant, "email": app.email,
                          "decided_at": case["decision"].get("at", "")})
        return {"items": items[offset:offset + limit], "total": len(items)}

    def notice_owner(self, notification_id: str) -> tuple[str, str]:
        """通知所屬個案 ID 與其計劃編號（一次查詢供個案級＋計劃級兩道閘共用）。

        取代舊的 ``notice_case``／``notice_plan`` 兩次查詢；通知不存在即
        ``MissingNotification``。
        """
        with self.store.transaction() as connection:
            row = delivery.get_notification(connection, notification_id)
            if row is None:
                raise delivery.MissingNotification("找不到通知記錄。")
            return row["case_id"], self.store.program_of(connection, row["case_id"])

    def notice_detail(self, notification_id: str) -> dict:
        """單一通知含嘗試記錄：`attempts` 是寄送次數（資料表欄位），逐次結果在 `attempt_rows`。"""
        with self.store.transaction() as connection:
            row = delivery.get_notification(connection, notification_id)
            if row is None:
                raise delivery.MissingNotification("找不到通知記錄。")
            attempt_rows = [dict(zip(("id", "notification_id", "attempt_no", "transport",
                                     "started_at", "finished_at", "outcome", "detail",
                                     "remote_ref"), values))
                            for values in connection.execute(
                                "SELECT id, notification_id, attempt_no, transport, started_at, "
                                "finished_at, outcome, detail, remote_ref FROM notification_attempts "
                                "WHERE notification_id=? ORDER BY attempt_no", (notification_id,))]
        return {**row, "attempt_rows": attempt_rows}

    def notice_retry(self, notification_id: str, actor: str) -> dict:
        """人工重送：死信、已取消或已登記退信的通知可重排（重設計數與錯誤摘要）。"""
        actor = _actor(actor)
        with self.store.transaction(write=True) as connection:
            row = delivery.get_notification(connection, notification_id)
            if row is None:
                raise delivery.MissingNotification("找不到通知記錄。")
            # 狀態守衛由 delivery 的 CAS 承擔：失敗即代表狀態已被改動。
            if not delivery.requeue_notification(connection, notification_id, _now()):
                raise WorkspaceConflict("只有死信、已取消或退信的通知可以重送。")
            case = self.store.get(connection, row["case_id"])
            _event(case, "notice_queued", actor, f"通知重送（{notification_id}）。",
                   connection=connection)
            self.store.update(connection, case)
            return delivery.get_notification(connection, notification_id)

    def notice_cancel(self, notification_id: str, actor: str, reason: str) -> dict:
        """取消尚未寄出的通知（已寄出或判死後改登記退信）。"""
        actor, reason = _actor(actor), _reason(reason)
        with self.store.transaction(write=True) as connection:
            row = delivery.get_notification(connection, notification_id)
            if row is None:
                raise delivery.MissingNotification("找不到通知記錄。")
            if row["state"] not in {"queued", "retry_wait"}:
                raise WorkspaceConflict("只有未發送的通知可以取消。")
            if not delivery.mark_cancelled(connection, notification_id, reason=reason):
                raise WorkspaceConflict("通知狀態已變更，請重新載入後再操作。")
            case = self.store.get(connection, row["case_id"])
            _event(case, "notice_cancelled", actor, reason, connection=connection)
            self.store.update(connection, case)
            return delivery.get_notification(connection, notification_id)

    def notice_bounce(self, notification_id: str, actor: str, note: str) -> dict:
        """登記退信：只有已寄出或判死的通知可轉；退信後仍可人工重送（見 notice_retry）。"""
        actor, note = _actor(actor), _reason(note)
        with self.store.transaction(write=True) as connection:
            row = delivery.get_notification(connection, notification_id)
            if row is None:
                raise delivery.MissingNotification("找不到通知記錄。")
            if row["state"] not in {"sent", "dead"}:
                raise WorkspaceConflict("只有已寄出或死信的通知可以登記退信。")
            if not delivery.mark_bounced(connection, notification_id, note=note):
                raise WorkspaceConflict("通知狀態已變更，請重新載入後再操作。")
            case = self.store.get(connection, row["case_id"])
            _event(case, "notice_bounced", actor, note, connection=connection)
            self.store.update(connection, case)
            return delivery.get_notification(connection, notification_id)

    def append_audit(self, case_id: str, action: str, actor: str, detail: str) -> None:
        """補記稽核事件（worker 的寄送結果掛勾）：只動審計，不遞增業務版本。

        背景 worker 沒有互動身份，故以「system（通知）」作為審計 actor_id：
        與人手操作區分開，事後可由 actor_id 一眼看出是自動寄送回報。
        """
        with self.store.transaction(write=True) as connection:
            case = self.store.get(connection, case_id)
            _event(case, action, actor, detail, connection=connection,
                   actor_id="system（通知）")
            self.store.update(connection, case)

    def case_program(self, case_id: str) -> str:
        """個案所屬計劃（計劃級授權判定用）；個案不存在即 ``MissingCase``。"""
        with self.store.transaction() as connection:
            return self.store.program_of(connection, case_id)

    def submit(self, metadata: dict, files: list[tuple[str, bytes]], channel: str,
               *, actor: str | None = None, message_id: str = "") -> dict:
        digest = fingerprint(metadata, files)
        app = application_from(metadata, [], fallback_id=f"APP-{digest[:12].upper()}", require_identity=True)
        self.program(app.program)
        with self.store.transaction() as connection:
            previous = self.store.find(connection, app.program, app.app_id)
        if previous is not None:
            if previous["receipt"] != digest:
                raise WorkspaceConflict("此計劃已有相同申請編號，請在現有個案補交或更正。")
            return self.get(previous["id"])[0]
        app.docs = parse_attachments(files)
        with self.store.transaction(write=True) as connection:
            previous = self.store.find(connection, app.program, app.app_id)
            if previous is None:
                case = self._new_case(app, channel, digest, actor=actor,
                                      message_id=message_id, connection=connection)
                self.store.insert(connection, case)
            elif previous["receipt"] != digest:
                raise WorkspaceConflict("此計劃已有相同申請編號，請在現有個案補交或更正。")
            else:
                case = previous
        return self.get(case["id"])[0]

    def seed(self, apps: list[Application], scores: dict[str, list[ReviewScore]]) -> int:
        added = 0
        with self.store.transaction(write=True) as connection:
            for app in apps:
                if self.store.find(connection, app.program, app.app_id) is not None:
                    continue
                case = self._new_case(app, "demo", "demo:" + app.app_id,
                                      scores.get(app.app_id), connection=connection)
                self.store.insert(connection, case)
                added += 1
        return added

    def _edit(self, case_id: str, revision: int, operation, *, post_award: bool = False,
              viewer: object = None, grants: dict | None = None) -> dict:
        # 寫操作強制過可見性閘門：viewer/grants 由 API 層按服務端身份構造。
        # 下沉到此處而非逐端點呼叫，避免日後新增寫端點時忘記接線而再次寫穿。
        with self.store.transaction(write=True) as connection:
            case = self.store.get(connection, case_id, viewer=viewer, grants=grants)
            if case["revision"] != revision:
                raise WorkspaceConflict("此個案已更新。請重新載入後再操作。")
            if case["decision"] and not post_award:
                raise WorkspaceConflict("結果已簽發，評審記錄已鎖定。")
            if post_award and (not case["decision"] or case["decision"]["outcome"] != "approved"):
                raise WorkspaceConflict("請先簽發通過結果，再更新項目台帳。")
            batch = self._batch_findings(connection, {case["application"]["program"]})
            operation(case, batch, connection)
            case["revision"] += 1
            self.store.update(connection, case)
            return self._view(case, self._batch_findings(connection, {case["application"]["program"]}))

    def amend(self, case_id: str, revision: int, actor: str, metadata: dict,
              files: list[tuple[str, bytes]], removed: list[str], *,
              viewer: object = None, grants: dict | None = None) -> dict:
        actor = _actor(actor)
        additions = parse_attachments(files)
        removal_keys = {attachment_key(safe_filename(name)) for name in removed}

        def apply(case, _batch, connection):
            app = _application(case)
            docs = {attachment_key(doc.name): doc for doc in app.docs if attachment_key(doc.name) not in removal_keys}
            docs.update({attachment_key(doc.name): doc for doc in additions})
            amended = application_from(metadata, list(docs.values()), fallback_id=app.app_id,
                                       default_program=app.program, require_identity=True)
            if (amended.app_id, amended.program) != (app.app_id, app.program):
                raise ValueError("補件時請保留原有計劃及申請編號。")
            program = self.program(app.program)
            case.update(application=asdict(amended), extracted=self._prepare(amended, program),
                        scores=[], resolution=None, rule_version=program.rule_version)
            # P4：補件清空評分後，所有非迴避指派一律重置為 declared（須重新提交評分），
            # 否則個案掛回 pending_scores 但指派仍是 submitted，UI 出現「已提交但待評分」矛盾。
            # recused（迴避）保持不變——迴避者本就不該再評分。
            reset = 0
            for row in case.get("assignments") or []:
                if row.get("status") != "recused":
                    row["status"] = "declared"
                    reset += 1
            note = (f"評分已清空，需重新提交（{reset} 名評審）。" if reset
                    else "評分已清空，需重新提交。")
            _event(case, "materials_updated", actor,
                   f"資料更新，新增或更換 {len(additions)} 份附件；{note}", connection=connection)

        return self._edit(case_id, revision, apply, viewer=viewer, grants=grants)

    def score(self, case_id: str, revision: int, scores: list[ReviewScore], actor: str, *,
              viewer: object = None, grants: dict | None = None) -> dict:
        actor = _actor(actor)

        def apply(case, _batch, connection):
            program = self.program(case["application"]["program"])
            errors = aggregate(scores, program)["validation_errors"]
            if errors:
                raise ValueError(" ".join(errors))
            case.update(scores=[asdict(score) for score in scores], resolution=None)
            names = "、".join(score.reviewer for score in scores) or "未有評分"
            _event(case, "scores_saved", actor, f"更新評審員：{names}。",
                   connection=connection)

        return self._edit(case_id, revision, apply, viewer=viewer, grants=grants)

    # ---------- P1-04：評審指派、利益申報與身份綁定的獨立評分 ----------

    MAX_ASSIGNMENTS = 20  # 單一個案的指派人數上限（含已迴避）

    @staticmethod
    def _assignment(case: dict, reviewer_id: str) -> dict:
        for row in case.get("assignments") or []:
            if row["reviewer_id"] == reviewer_id:
                return row
        raise ValueError("評審未被指派此個案。")

    def assign(self, case_id: str, revision: int, actor: str, reviewer_id: str, display_name: str, *,
               viewer: object = None, grants: dict | None = None) -> dict:
        """經辦把 reviewer 賬號指派到個案（賬號存在性/角色/啓用狀態由 API 層對 auth 校驗）。"""
        actor = _actor(actor)
        if not isinstance(reviewer_id, str) or not reviewer_id.strip() or len(reviewer_id) > 120:
            raise ValueError("請提供有效的評審賬號。")
        reviewer_id = reviewer_id.strip().casefold()
        if not isinstance(display_name, str) or not display_name.strip() or len(display_name) > 120:
            raise ValueError("請提供有效的評審姓名。")

        def apply(case, _batch, connection):
            assignments = case.setdefault("assignments", [])
            if any(row["reviewer_id"] == reviewer_id for row in assignments):
                raise ValueError("此評審已被指派該個案。")
            if len(assignments) >= self.MAX_ASSIGNMENTS:
                raise ValueError(f"單一個案最多指派 {self.MAX_ASSIGNMENTS} 名評審。")
            assignments.append({"reviewer_id": reviewer_id, "display_name": display_name.strip(),
                                "assigned_at": _now(), "assigned_by": actor,
                                "status": "assigned", "note": ""})
            _event(case, "reviewer_assigned", actor,
                   f"指派評審：{display_name.strip()}（{reviewer_id}）。", connection=connection)

        return self._edit(case_id, revision, apply, viewer=viewer, grants=grants)

    def declare(self, case_id: str, revision: int, reviewer_id: str, display_name: str,
                has_conflict: bool, note: str = "", *,
                viewer: object = None, grants: dict | None = None) -> dict:
        """被指派評審申報利益衝突；申報有衝突即迴避（已有評分一併移除並記錄審計）。"""
        reviewer_id = _actor(reviewer_id)
        note = (note or "").strip()
        if len(note) > 2000:
            raise ValueError("申報說明長度不超過 2,000 個字元。")

        def apply(case, _batch, connection):
            assignment = self._assignment(case, reviewer_id)
            assignment["note"] = note
            if not has_conflict:
                assignment["status"] = "declared"
                _event(case, "conflict_declared", display_name,
                       "申報無利益衝突，可提交評分。", connection=connection)
                return
            assignment["status"] = "recused"
            before = len(case["scores"])
            case["scores"] = [row for row in case["scores"] if row.get("reviewer_id") != reviewer_id
                              and row["reviewer"] != display_name]
            case["resolution"] = None
            detail = "申報利益衝突，迴避本個案評審。"
            removed = before - len(case["scores"])
            if removed:
                detail += f"其原有評分（{removed} 行）已移除。"
            _event(case, "conflict_declared", display_name, detail, connection=connection)

        return self._edit(case_id, revision, apply, viewer=viewer, grants=grants)

    def score_own(self, case_id: str, revision: int, reviewer_id: str, display_name: str,
                  criteria: dict, comment: str = "", *,
                  viewer: object = None, grants: dict | None = None) -> dict:
        """評審本人提交評分：服務端強制評委名=賬號顯示名，按 reviewer_id 覆寫既有行（upsert）。"""
        reviewer_id = _actor(reviewer_id)

        def apply(case, _batch, connection):
            assignment = self._assignment(case, reviewer_id)
            if assignment["status"] == "recused":
                raise ValueError("已申報利益衝突迴避，不可提交評分。")
            if assignment["status"] == "assigned":
                raise ValueError("請先完成利益申報，再提交評分。")
            program = self.program(case["application"]["program"])
            bound = ReviewScore(display_name, criteria,
                                comment if isinstance(comment, str) else "", reviewer_id=reviewer_id)
            errors = aggregate([bound], program)["validation_errors"]
            if errors:
                raise ValueError(" ".join(errors))
            case["scores"] = [row for row in case["scores"] if row.get("reviewer_id") != reviewer_id]
            case["scores"].append(asdict(bound))
            case["resolution"] = None
            assignment["status"] = "submitted"
            _event(case, "scores_saved", display_name, "評審提交本人評分（身份綁定）。",
                   connection=connection)

        return self._edit(case_id, revision, apply, viewer=viewer, grants=grants)

    def resolve(self, case_id: str, revision: int, actor: str, reason: str, *,
                viewer: object = None, grants: dict | None = None) -> dict:
        actor, reason = _actor(actor), _reason(reason)

        def apply(case, batch, connection):
            assessment, _, basis = self._evaluate(case, batch)
            if not basis or not set(assessment["holds"]) & {"needs_review", "needs_compliance", "pending_deliberation"}:
                raise WorkspaceConflict("此個案目前毋須記錄人工覆核或複議。")
            if assessment["active_conflicts"]:
                raise WorkspaceConflict("請安排有利益衝突的評審員迴避並更正評分。")
            case["resolution"] = {"actor": actor, "reason": reason, "basis": basis, "at": _now()}
            _event(case, "resolution_recorded", actor, reason, connection=connection)

        return self._edit(case_id, revision, apply, viewer=viewer, grants=grants)

    def sign(self, case_id: str, revision: int, actor: str, reason: str, outcome: str, *,
             viewer: object = None, grants: dict | None = None) -> dict:
        actor, reason = _actor(actor), _reason(reason)

        def apply(case, batch, connection):
            assessment, findings, _ = self._evaluate(case, batch)
            if not assessment["approval_allowed" if outcome == "approved" else "decline_allowed"]:
                raise WorkspaceConflict("個案仍有待處理事項，或分數未達通過門檻。")
            app = _application(case)
            program = self.program(app.program)
            # 數字台賬：原始申請 + 規則計算出的 assessment（總分/人數/閾值均為可信數字）。
            # 通知中若有台賬外的金額/分數，即視為幻覺並記入閘門統計，交人工覆核。
            from .guard import build_ledger
            notice_ledger = build_ledger(app, assessment, program.budget_cap)
            notice, notice_hits = gate_text(
                result_notice(app.app_id, app.title, assessment, outcome == "approved"),
                ledger=notice_ledger)
            if "數字幻覺" in notice_hits:
                _event(case, "output_gate", actor,
                       f"結果通知含台賬外數字 {notice_hits['數字幻覺']} 處，需人工覆核",
                       connection=connection)
            assessment.update(status=outcome, holds=[], approval_allowed=False, decline_allowed=False,
                              notice=notice)
            assessment["todos"] = followup_todos(app.app_id, assessment)
            case["decision"] = {
                "actor": actor, "reason": reason, "outcome": outcome, "at": _now(),
                "rule_version": program.rule_version, "assessment": assessment, "findings": findings,
                "program_snapshot": asdict(program),  # 簽發版本鎖定：歷史包對應簽發時的規則
            }
            _event(case, "decision_signed", actor,
                   f"{outcome} · {program.rule_version} · {reason}", connection=connection)

        return self._edit(case_id, revision, apply, viewer=viewer, grants=grants)

    def track(self, case_id: str, revision: int, actor: str, project: dict, *,
              viewer: object = None, grants: dict | None = None) -> dict:
        actor = _actor(actor)
        milestones, reports, payments = _project(project)
        for item in milestones:
            if not item.name.strip() or item.status not in {"pending", "done"}:
                raise ValueError("請填寫里程碑名稱及有效狀態。")
            if date.fromisoformat(item.due).isoformat() != item.due:
                raise ValueError("里程碑須使用 YYYY-MM-DD 日期。")
        project_status(milestones, reports, payments)

        def apply(case, _batch, connection):
            # P0-11：撥款計劃合計不得超出核准額度（申請表單的 budget）。
            # 分錄級的日期/金額/實付≤計劃校驗由 Disbursement/PeriodicReport 構造完成。
            # 舊資料若帶 NaN 等贓值，Decimal 比較會拋 InvalidOperation；統一轉 ValueError
            # 讓端點回 422 而非 500（API 層已用 allow_inf_nan=False 提前攔截正常請求）。
            try:
                per_item = ([Decimal(str(item.amount)) for item in payments] if payments
                            else [Decimal(str(item.funding_release)) for item in milestones])
                scheduled = sum(per_item, Decimal(0))
                approved = parse_hkd(case["application"]["fields"].get("budget"))
                if approved is not None:
                    cap = Decimal(str(approved))
                    # 合計校驗擋「正負抵消後看似未超額」；單筆校驗擋「單筆暴衝超核准」。
                    # 兩者缺一都會讓 -50萬/+80萬 或單筆超額通過，必須並存。
                    if scheduled > cap:
                        raise ValueError(
                            f"撥款計劃合計 HK${scheduled:,.0f} 超出核准額度 HK${approved:,.0f}，請調整分期金額。")
                    for item_amount in per_item:
                        if item_amount > cap:
                            raise ValueError(
                                f"單筆撥款 HK${item_amount:,.0f} 超出核准額度 HK${approved:,.0f}，請調整分期金額。")
            except InvalidOperation as exc:
                raise ValueError("撥款金額須為有限數字，請檢查分期金額。") from exc
            case["project"] = project
            _event(case, "project_updated", actor,
                   f"{len(milestones)} 項里程碑、{len(payments)} 筆付款記錄及 {len(reports)} 份報告。",
                   connection=connection)

        return self._edit(case_id, revision, apply, post_award=True, viewer=viewer, grants=grants)
