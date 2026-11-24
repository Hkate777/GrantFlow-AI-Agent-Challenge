"""正式結果通知：計劃層配置、收件人與正文草稿、冪等鍵（P1-07/P1-08）。"""
from __future__ import annotations

import email.policy
import hashlib
import json
import re
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Protocol

from .models import identity_key

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_SUBJECT = 200
MAX_FOOTER = 2000
MAX_CC = 20
RECEIPT_DISCLAIMER = (
    "本通知只確認已按簽發決定生成結果，不代表受理、通過或任何未列明的承諾；"
    "如有查詢請聯絡計劃秘書處。")


@dataclass(frozen=True)
class NoticeConfig:
    program_id: str
    subject_prefix: str = ""
    from_name: str = ""
    footer: str = ""
    cc: tuple[str, ...] = ()


def _text(value, limit: int, label: str, *, single_line: bool = True) -> str:
    """配置文字原樣保留（前綴尾隨空白屬排版），只有純空白視為未設定。"""
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{label} 必須是不超過 {limit} 字元的文字。")
    if single_line and ("\r" in value or "\n" in value):
        raise ValueError(f"{label} 不得包含換行。")
    return value if value.strip() else ""


def load_notice_config(directory: Path, program_id: str) -> NoticeConfig:
    """讀取 configs/notices/<program_id>.yaml；缺檔即預設值，壞值大聲失敗。"""
    import yaml

    path = Path(directory) / f"{program_id}.yaml"
    if not path.is_file():
        return NoticeConfig(program_id=program_id)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"通知配置載入失敗：{exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("通知配置必須是 YAML 物件。")
    cc_raw = raw.get("cc") or []
    if not isinstance(cc_raw, list) or len(cc_raw) > MAX_CC:
        raise ValueError(f"cc 必須是不超過 {MAX_CC} 項的電郵清單。")
    cc: list[str] = []
    for item in cc_raw:
        if not isinstance(item, str) or not EMAIL.match(item.strip()):
            raise ValueError(f"cc 含無效電郵：{item!r}")
        if item.strip().casefold() not in {row.casefold() for row in cc}:
            cc.append(item.strip())
    return NoticeConfig(
        program_id=program_id,
        subject_prefix=_text(raw.get("subject_prefix"), MAX_SUBJECT, "subject_prefix"),
        from_name=_text(raw.get("from_name"), MAX_SUBJECT, "from_name"),
        footer=_text(raw.get("footer"), MAX_FOOTER, "footer", single_line=False),
        cc=tuple(cc),
    )


@dataclass(frozen=True)
class Recipient:
    kind: str      # applicant | cc
    address: str
    source: str    # application.email | notice.cc


@dataclass(frozen=True)
class NoticeDraft:
    case_id: str
    app_id: str
    decision_at: str
    rule_version: str
    recipients: tuple[Recipient, ...]
    subject: str
    body: str
    blockers: tuple[str, ...]
    idempotency_key: str


def build_draft(detail: dict, config: NoticeConfig, *, from_address: str = "") -> NoticeDraft:
    """由個案詳情組出通知草稿；任何缺失都以 blockers 回報，不靜默略過。"""
    decision = detail.get("decision") or {}
    notice_text = (detail.get("assessment") or {}).get("notice") or ""
    blockers: list[str] = []
    if not decision or not decision.get("at"):
        blockers.append("個案尚未簽發，不能派發正式通知。")
    if not notice_text.strip():
        blockers.append("簽發記錄沒有可用的通知正文。")
    applicant = (detail.get("email") or "").strip()
    applicant_key = identity_key(applicant) if applicant else ""
    recipients: list[Recipient] = []
    if not applicant:
        blockers.append("個案沒有申請人電郵，無法派發。")
    elif not EMAIL.match(applicant):
        blockers.append(f"申請人電郵格式無效：{applicant}")
    else:
        recipients.append(Recipient("applicant", applicant, "application.email"))
    for address in config.cc:
        if applicant_key and identity_key(address) == applicant_key:
            continue
        recipients.append(Recipient("cc", address, "notice.cc"))
    if not recipients:
        blockers.append("沒有有效收件人。")

    subject = f"{config.subject_prefix}{_program_name(detail)} 申請結果通知（{_subject_part(detail.get('app_id'))}）"
    parts = [notice_text.strip()]
    if config.footer:
        parts.append(config.footer)
    parts.append(RECEIPT_DISCLAIMER)
    body = "\n\n".join(part for part in parts if part)
    key_source = json.dumps({
        "case_id": detail.get("id", ""),
        "decision_at": decision.get("at", ""),
        "recipients": sorted(identity_key(row.address) for row in recipients),
        "subject": subject,
        "body_hash": hashlib.sha256(body.encode("utf-8")).hexdigest(),
    }, ensure_ascii=False, sort_keys=True)
    return NoticeDraft(
        case_id=detail.get("id", ""), app_id=detail.get("app_id", ""),
        decision_at=decision.get("at", ""), rule_version=decision.get("rule_version", ""),
        recipients=tuple(recipients), subject=subject, body=body,
        blockers=tuple(blockers),
        idempotency_key=hashlib.sha256(key_source.encode("utf-8")).hexdigest(),
    )


def _program_name(detail: dict) -> str:
    return _subject_part(detail.get("program_name") or detail.get("program_id"))


def _subject_part(value) -> str:
    """主旨是由外部欄位拼出的單行標頭：一律收斂空白，杜絕 CR/LF 標頭注入。"""
    if value is None:
        return ""
    return " ".join(re.sub(r"[\r\n\t]+", " ", str(value)).split())


@dataclass(frozen=True)
class DeliveryResult:
    outcome: str          # sent | retryable | permanent
    detail: str = ""
    remote_ref: str = ""


class Transport(Protocol):
    name: str
    def send(self, notification: dict, from_address: str) -> DeliveryResult: ...


def _message(notification: dict, from_address: str) -> EmailMessage:
    message = EmailMessage()
    recipients = json.loads(notification.get("recipients_json") or "[]")
    message["From"] = from_address
    message["To"] = ", ".join(row["address"] for row in recipients if row.get("kind") == "applicant")
    cc = [row["address"] for row in recipients if row.get("kind") == "cc"]
    if cc:
        message["Cc"] = ", ".join(cc)
    message["Subject"] = notification.get("subject", "")
    message["Message-ID"] = f"<{notification.get('id', 'notice')}@{from_address.split('@')[-1]}>"
    message.set_content(notification.get("body", ""), subtype="plain", charset="utf-8")
    return message


class FileTransport:
    name = "file"

    def __init__(self, directory: Path, from_address: str = "grantflow@localhost"):
        self.directory = Path(directory)
        self.from_address = from_address

    def send(self, notification: dict, from_address: str) -> DeliveryResult:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{notification['id']}.eml"
        if not path.exists():
            # outbox 檔案要能直接用文字編輯器檢視，所以標頭與正文一律以 UTF-8 直寫；
            # 經 SMTP 寄送時仍用預設政策（RFC 2047 編碼），兼容不支援 SMTPUTF8 的伺服器。
            message = _message(notification, from_address or self.from_address)
            path.write_bytes(message.as_bytes(policy=email.policy.SMTPUTF8))
        return DeliveryResult("sent", "已寫入檔案型 outbox。", str(path))


class FakeTransport:
    name = "fake"

    def __init__(self, outcomes: list[str] | None = None):
        self.outcomes = list(outcomes or [])
        self.messages: list[dict] = []

    def send(self, notification: dict, from_address: str) -> DeliveryResult:
        self.messages.append(notification)
        outcome = self.outcomes.pop(0) if self.outcomes else "sent"
        return DeliveryResult(outcome, f"fake:{outcome}", f"fake:{len(self.messages)}")


class SmtpTransport:
    name = "smtp"

    def __init__(self, host: str, port: int, *, starttls: bool, username: str,
                 password: str, timeout: float, from_address: str):
        self.host, self.port, self.starttls = host, port, starttls
        self.username, self.password, self.timeout = username, password, timeout
        self.from_address = from_address

    def send(self, notification: dict, from_address: str) -> DeliveryResult:
        message = _message(notification, from_address or self.from_address)
        try:
            with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as client:
                client.ehlo()
                if self.starttls:
                    client.starttls(context=ssl.create_default_context())
                    client.ehlo()
                if self.username:
                    client.login(self.username, self.password)
                client.send_message(message)
        except smtplib.SMTPRecipientsRefused as exc:
            return DeliveryResult("permanent", f"收件人被拒：{_short(exc)}")
        except smtplib.SMTPSenderRefused as exc:
            return DeliveryResult("permanent", f"寄件人被拒：{_short(exc)}")
        except smtplib.SMTPResponseException as exc:
            outcome = "permanent" if exc.smtp_code >= 500 else "retryable"
            return DeliveryResult(outcome, f"SMTP {exc.smtp_code}")
        except (smtplib.SMTPException, OSError, TimeoutError) as exc:
            return DeliveryResult("retryable", f"連線或傳輸失敗：{_short(exc)}")
        return DeliveryResult("sent", "", message["Message-ID"])


def _short(exc: Exception) -> str:
    return str(exc)[:200]


def select_transport(env: dict, *, remote_access: bool, outbox_dir: Path
                     ) -> tuple[Transport, list[str]]:
    """依環境變數選 transport：預設 file；smtp 需 OUTBOUND=1 與完整設定。"""
    notes: list[str] = []
    requested = (env.get("GRANTFLOW_NOTICE_TRANSPORT") or "file").strip().casefold()
    outbound = (env.get("GRANTFLOW_OUTBOUND") or "").strip() == "1"
    host = (env.get("GRANTFLOW_SMTP_HOST") or "").strip()
    from_address = (env.get("GRANTFLOW_NOTICE_FROM") or "").strip()
    if requested == "file":
        notes.append("未啟用 smtp，通知只寫入檔案型 outbox；如需寄信請設 "
                     "GRANTFLOW_NOTICE_TRANSPORT=smtp 與 GRANTFLOW_OUTBOUND=1。")
        return FileTransport(outbox_dir, from_address or "grantflow@localhost"), notes
    if requested != "smtp":
        raise ValueError(f"不支援的通知 transport：{requested}")
    if not outbound:
        message = "未設 GRANTFLOW_OUTBOUND=1，smtp 不會啟用"
        if remote_access:
            raise ValueError(message + "（遠端部署必須明確設定或改用 file）。")
        notes.append(message + "；已回落 file transport。")
        return FileTransport(outbox_dir, from_address or "grantflow@localhost"), notes
    if not host or not from_address:
        message = "smtp 需設定 GRANTFLOW_SMTP_HOST 與 GRANTFLOW_NOTICE_FROM"
        if remote_access:
            raise ValueError(message + "。")
        notes.append(message + "；已回落 file transport。")
        return FileTransport(outbox_dir, from_address or "grantflow@localhost"), notes
    transport = SmtpTransport(
        host, int(env.get("GRANTFLOW_SMTP_PORT") or 587),
        starttls=(env.get("GRANTFLOW_SMTP_STARTTLS") or "1") == "1",
        username=(env.get("GRANTFLOW_SMTP_USER") or "").strip(),
        password=(env.get("GRANTFLOW_SMTP_PASSWORD") or ""),
        timeout=float(env.get("GRANTFLOW_SMTP_TIMEOUT") or 30),
        from_address=from_address)
    return transport, notes
