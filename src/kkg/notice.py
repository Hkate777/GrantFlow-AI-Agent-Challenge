"""正式結果通知：計劃層配置、收件人與正文草稿、冪等鍵（P1-07/P1-08）。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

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
