"""正式結果通知：計劃層配置、收件人與正文草稿、冪等鍵（P1-07/P1-08）。"""
from __future__ import annotations

import email.policy
import hashlib
import json
import math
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
    """由個案詳情組出通知草稿；任何缺失都以 blockers 回報，不靜默略過。

    冪等鍵以本函式組出的**草稿正文**（尚未過確認時的輸出閘門）計算：鍵必須對同一
    份草稿穩定，而閘門後正文含去識別化佔位符；派發時另存的 `body_hash` 是本函式
    正文過閘門後的雜湊，兩者分工不同、不是同一個值。
    """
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


# 通知編號會直接成為 outbox 檔名：只接受安全字元集，杜絕路徑穿越與超長檔名。
NOTICE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# STARTTLS 只在明確的否定值下關閉；其餘（含未設定）一律要求 TLS，避免帳密走明文。
STARTTLS_OFF = frozenset({"0", "false", "no", "off"})


def _notice_id(notification: dict) -> tuple[str, DeliveryResult | None]:
    """驗證 outbox 檔名用的通知編號；不合格回 permanent，不讓例外穿出。"""
    if not isinstance(notification, dict):
        return "", DeliveryResult("permanent", "通知內容無效：通知必須是物件。")
    raw = notification.get("id")
    if not isinstance(raw, str) or not NOTICE_ID.match(raw):
        return "", DeliveryResult("permanent", "通知編號無效，不能作為 outbox 檔名。")
    return raw, None


def _starttls_enabled(value) -> bool:
    """TLS 預設開啟；只有 0/false/no/off（不分大小寫、容許前後空白）才關閉。"""
    if value is None:
        return True
    return str(value).strip().casefold() not in STARTTLS_OFF


def env_number(env: dict, name: str, default, *, kind=int,
               minimum=None, maximum=None) -> tuple[int | float, bool]:
    """讀數值型環境設定，回傳 ``(值, 是否可用)``：非法的環境變數不得令程序起不來。

    空白／未設定視為「用預設值」且可用（``(default, True)``）；無法解析或非有限
    值（nan／inf）回 ``(default, False)``，由呼叫端決定要提示、中止還是忽略；
    超範圍的值夾到 ``[minimum, maximum]``，避免 0 次嘗試、負退避或 0 秒間隔
    這類「打錯字就變緊密重試」的設定真的生效。
    """
    raw = env.get(name)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default, True
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default, False
    if not math.isfinite(value):
        return default, False
    value = int(value) if kind is int else float(value)
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value, True


def _prepare(notification: dict, from_address: str
             ) -> tuple[EmailMessage | None, DeliveryResult | None]:
    """組訊息；畸形資料（壞 JSON、缺 address、標頭換行）一律轉 permanent 失敗。"""
    try:
        return _message(notification, from_address), None
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return None, DeliveryResult("permanent", f"通知內容無效：{_short(exc)}")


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
        notice_id, invalid = _notice_id(notification)
        if invalid is not None:
            return invalid
        message, failure = _prepare(notification, from_address or self.from_address)
        if failure is not None:
            return failure
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{notice_id}.eml"
        # outbox 檔案要能直接用文字編輯器檢視，所以標頭與正文一律以 UTF-8 直寫；
        # 經 SMTP 寄送時仍用預設政策（RFC 2047 編碼），兼容不支援 SMTPUTF8 的伺服器。
        data = message.as_bytes(policy=email.policy.SMTPUTF8)
        try:
            with open(path, "xb") as handle:
                handle.write(data)
        except FileExistsError:
            # 冪等重送：同編號已寫過就保留原檔，不覆寫（"xb" 令此保證對併發亦成立）。
            return DeliveryResult("sent", "outbox 已有同編號檔案，保留原檔。", str(path))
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
        message, failure = _prepare(notification, from_address or self.from_address)
        if failure is not None:
            return failure
        refused: dict = {}
        try:
            with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as client:
                client.ehlo()
                if self.starttls:
                    client.starttls(context=ssl.create_default_context())
                    client.ehlo()
                if self.username:
                    client.login(self.username, self.password)
                refused = client.send_message(message) or {}
        except smtplib.SMTPRecipientsRefused as exc:
            # 全部被拒：不重送，交退信佇列處理，避免對任何收件者重複投遞。
            return DeliveryResult(
                "permanent", f"收件人全部被拒：{len(exc.recipients)} 位未送達，已交退信佇列。")
        except smtplib.SMTPSenderRefused as exc:
            return DeliveryResult("permanent", f"寄件人被拒：{_short(exc)}")
        except smtplib.SMTPResponseException as exc:
            outcome = "permanent" if exc.smtp_code >= 500 else "retryable"
            return DeliveryResult(outcome, f"SMTP {exc.smtp_code}")
        except (smtplib.SMTPException, OSError, TimeoutError) as exc:
            return DeliveryResult("retryable", f"連線或傳輸失敗：{_short(exc)}")
        if refused:
            # 部分被拒一律 permanent：重送會令已接受的收件人重複收信，交由退信佇列。
            return DeliveryResult(
                "permanent", f"部分收件人被拒：{len(refused)} 位未送達，已交退信佇列。")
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

    def fallback(note: str) -> tuple[Transport, list[str]]:
        """回落檔案型 outbox，並把原因交回啟動流程顯示。"""
        notes.append(note)
        return FileTransport(outbox_dir, from_address or "grantflow@localhost"), notes

    if requested == "file":
        return fallback("未啟用 smtp，通知只寫入檔案型 outbox；如需寄信請設 "
                        "GRANTFLOW_NOTICE_TRANSPORT=smtp 與 GRANTFLOW_OUTBOUND=1。")
    if requested != "smtp":
        raise ValueError(f"不支援的通知 transport：{requested}")
    if not outbound:
        message = "未設 GRANTFLOW_OUTBOUND=1，smtp 不會啟用"
        if remote_access:
            raise ValueError(message + "（遠端部署必須明確設定或改用 file）。")
        return fallback(message + "；已回落 file transport。")
    if not host or not from_address:
        message = "smtp 需設定 GRANTFLOW_SMTP_HOST 與 GRANTFLOW_NOTICE_FROM"
        if remote_access:
            raise ValueError(message + "。")
        return fallback(message + "；已回落 file transport。")
    # 埠與逾時容許打錯字：非法／非有限值在本機模式只提示並回落 file，遠端模式
    # 仍以 ValueError 中止啟動（避免「以為已寄出」）；超範圍值夾到合法區間。
    port, port_ok = env_number(env, "GRANTFLOW_SMTP_PORT", 587,
                               kind=int, minimum=1, maximum=65535)
    timeout, timeout_ok = env_number(env, "GRANTFLOW_SMTP_TIMEOUT", 30,
                                     kind=float, minimum=1)
    if not port_ok or not timeout_ok:
        key = "GRANTFLOW_SMTP_PORT" if not port_ok else "GRANTFLOW_SMTP_TIMEOUT"
        message = f"{key} 必須是數字"
        if remote_access:
            raise ValueError(message + "。")
        return fallback(message + "；已回落 file transport。")
    transport = SmtpTransport(
        host, port,
        starttls=_starttls_enabled(env.get("GRANTFLOW_SMTP_STARTTLS")),
        username=(env.get("GRANTFLOW_SMTP_USER") or "").strip(),
        password=(env.get("GRANTFLOW_SMTP_PASSWORD") or ""),
        timeout=timeout, from_address=from_address)
    return transport, notes
