# 通知投遞與退信隊列 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 讓已簽發個案的正式結果通知，經授權人預覽確認後進入持久佇列，以檔案或 SMTP 投遞，支援重試、死信、人工退信與全程審計。

**Architecture:** 新增 `notice.py`（模板／收件人／冪等鍵／transport）與 `delivery.py`（兩張表、佇列操作、worker）；通知與個案同一個 SQLite 庫。API 走既有角色守衛，worker 預設隨 FastAPI lifespan 啟動，也可用獨立進程。預設 `file` transport 不觸外網。

**Tech Stack:** Python 3.11+（本機 3.14）、FastAPI、SQLite/sqlite3、smtplib/email（標準庫）、pytest + TestClient、Playwright（E2E）。

**Spec:** `docs/superpowers/specs/2026-11-24-notification-delivery-design.md`

## Global Constraints

- 不新增第三方依賴；SMTP 用標準庫 `smtplib`／`email.message`。
- 使用者可見文字一律繁體中文、不用 emoji；commit 用繁體中文補英文前綴（`feat:`／`fix:`／`docs:`）。
- 測試一律用 `tmp_path` 建庫；**測試不得觸網**（SMTP 用替身或本地假類）。
- 預設 transport 必須是 `file`；`smtp` 只在 `GRANTFLOW_OUTBOUND=1` 且 SMTP 設定完整時啟用；本機模式誤配回落 `file` 並記錄警告，遠端模式誤配啟動失敗。
- notice 配置獨立於 `Program`，不得改變 `Program.rule_version`。
- 派發權限：`operator`、`approver`、`admin`；`reviewer`／`finance` 一律 403。
- 通知一經確認不可改正文；冪等鍵重複不得新建或重發。
- 現有基線：`python -m pytest tests -q` → 244 passed + 7 skipped + 1 個 Windows vault 權限位已知失敗。
- 只做本地 commit，推送前需 `git fetch` 並取得使用者授權。

---

## File Structure

| 檔案 | 責任 |
|---|---|
| `src/kkg/notice.py`（新） | `NoticeConfig` 載入與校驗、`NoticeDraft` 組裝（收件人／主旨／正文／阻斷／冪等鍵）、`FileTransport`／`SmtpTransport`／`FakeTransport`、`select_transport()` |
| `src/kkg/delivery.py`（新） | 資料表 schema、通知與嘗試記錄 CRUD、領取／狀態轉移、退避、`process_due()` worker 單輪、`DeliveryWorker` 執行緒 |
| `src/kkg/workspace.py`（改） | `notice_preview`／`notice_dispatch`／`notice_list`／`notices`／`pending_notices`／`notice_retry`／`notice_cancel`／`notice_bounce`／`append_audit` |
| `app.py`（改） | API 端點、role 守衛、lifespan 啟動 worker、`create_app(start_worker=...)` |
| `scripts/notice_worker.py`（新） | 獨立 worker 進程入口 |
| `web/app.js`（改） | 個案「通知與派發」分頁、`#/notices` 佇列頁、批次預覽與確認 |
| `tests/test_notice.py`（新） | 配置、草稿、transport、傳輸選擇 |
| `tests/test_delivery_queue.py`（新） | schema／CRUD／CAS／worker 重試與死信 |
| `tests/test_notice_api.py`（新） | API、權限矩陣、批次、lifespan 接線 |
| `tests/test_browser_e2e.py`（改） | 真實瀏覽器：簽發→預覽→確認→已寄出（file）＋角色不可見 |
| `docs/...`（改） | TEAM_HANDOFF、architecture、deployment 環境變數 |

---

### Task 1: Notice 配置與草稿組裝

**Files:**
- Create: `src/kkg/notice.py`
- Test: `tests/test_notice.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class NoticeConfig: program_id: str; subject_prefix: str; from_name: str; footer: str; cc: tuple[str, ...]`
  - `load_notice_config(directory: Path, program_id: str) -> NoticeConfig`
  - `@dataclass(frozen=True) class Recipient: kind: str; address: str; source: str`
  - `@dataclass(frozen=True) class NoticeDraft: case_id: str; app_id: str; decision_at: str; rule_version: str; recipients: tuple[Recipient, ...]; subject: str; body: str; blockers: tuple[str, ...]; idempotency_key: str`
  - `build_draft(detail: dict, config: NoticeConfig, *, from_address: str = "") -> NoticeDraft`
- Consumes: `kkg.program` 無關；`kkg.models.identity_key` 用於去重電郵。

- [ ] **Step 1: 寫失敗測試（配置與草稿）**

```python
# tests/test_notice.py
"""P1-07/P1-08：通知配置與草稿組裝（不觸網、不落庫）。"""
import json
from pathlib import Path

import pytest

from kkg.notice import NoticeConfig, build_draft, load_notice_config


def _detail(*, signed=True, email="applicant@example.test", notice="通過。總分 84.5"):
    return {
        "id": "case-1", "app_id": "APP-1", "program_id": "HK-ACC-2027",
        "title": "項目甲", "applicant": "團隊甲", "email": email,
        "decision": {"outcome": "approved", "at": "2026-11-24T02:00:00+00:00",
                     "rule_version": "abc123"} if signed else None,
        "assessment": {"notice": notice if signed else None},
    }


def test_load_notice_config_defaults(tmp_path):
    config = load_notice_config(tmp_path, "HK-ACC-2027")
    assert config.program_id == "HK-ACC-2027"
    assert config.cc == () and config.subject_prefix == "" and config.footer == ""


def test_load_notice_config_reads_yaml_and_rejects_bad_cc(tmp_path):
    folder = tmp_path / "notices"
    folder.mkdir()
    (folder / "HK-ACC-2027.yaml").write_text(
        "subject_prefix: '加速計劃 '\nfrom_name: '秘書處'\nfooter: '查詢：x@example.test'\n"
        "cc: [secretariat@example.test]\n", encoding="utf-8")
    config = load_notice_config(folder, "HK-ACC-2027")
    assert config.subject_prefix == "加速計劃 "
    assert config.cc == ("secretariat@example.test",)

    (folder / "BAD.yaml").write_text("cc: [not-an-email]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cc"):
        load_notice_config(folder, "BAD")


def test_draft_blocks_unsigned_case(tmp_path):
    draft = build_draft(_detail(signed=False), load_notice_config(tmp_path, "HK-ACC-2027"))
    assert "個案尚未簽發" in " ".join(draft.blockers)
    assert "沒有可用的通知正文" in " ".join(draft.blockers)


def test_draft_blocks_missing_applicant_email(tmp_path):
    draft = build_draft(_detail(email=""), load_notice_config(tmp_path, "HK-ACC-2027"))
    assert any("申請人電郵" in item for item in draft.blockers)


def test_draft_renders_subject_body_and_recipients(tmp_path):
    folder = tmp_path / "notices"
    folder.mkdir()
    (folder / "HK-ACC-2027.yaml").write_text(
        "subject_prefix: '加速計劃 '\nfooter: '秘書處'\ncc: [secretariat@example.test]\n",
        encoding="utf-8")
    draft = build_draft(_detail(), load_notice_config(folder, "HK-ACC-2027"))
    assert draft.blockers == ()
    assert draft.subject.startswith("加速計劃 ")
    assert "APP-1" in draft.subject
    assert [row.kind for row in draft.recipients] == ["applicant", "cc"]
    assert draft.recipients[0].address == "applicant@example.test"
    assert "秘書處" in draft.body and "84.5" in draft.body
    assert "不代表受理" in draft.body


def test_idempotency_key_stable_and_sensitive(tmp_path):
    config = load_notice_config(tmp_path, "HK-ACC-2027")
    first = build_draft(_detail(), config)
    assert first.idempotency_key == build_draft(_detail(), config).idempotency_key
    changed_body = build_draft(_detail(notice="未通過。"), config)
    assert first.idempotency_key != changed_body.idempotency_key
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python -m pytest tests/test_notice.py -q`
Expected: FAIL（`ModuleNotFoundError: kkg.notice`）

- [ ] **Step 3: 實作 `src/kkg/notice.py`（配置＋草稿部分）**

```python
"""正式結果通知：計劃層配置、收件人與正文草稿、冪等鍵（P1-07/P1-08）。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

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


def _text(value, limit: int, label: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{label} 必須是不超過 {limit} 字元的文字。")
    return value.strip()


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
        footer=_text(raw.get("footer"), MAX_FOOTER, "footer"),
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
    recipients: list[Recipient] = []
    if not applicant:
        blockers.append("個案沒有申請人電郵，無法派發。")
    elif not EMAIL.match(applicant):
        blockers.append(f"申請人電郵格式無效：{applicant}")
    else:
        recipients.append(Recipient("applicant", applicant, "application.email"))
    for address in config.cc:
        if address.casefold() == applicant.casefold():
            continue
        recipients.append(Recipient("cc", address, "notice.cc"))
    if not recipients:
        blockers.append("沒有有效收件人。")

    subject = f"{config.subject_prefix}{_program_name(detail)} 申請結果通知（{detail.get('app_id', '')}）"
    parts = [notice_text.strip()]
    if config.footer:
        parts.append(config.footer)
    parts.append(RECEIPT_DISCLAIMER)
    body = "\n\n".join(part for part in parts if part)
    key_source = json.dumps({
        "case_id": detail.get("id", ""),
        "decision_at": decision.get("at", ""),
        "recipients": sorted(row.address.casefold() for row in recipients),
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
    return (detail.get("program_name") or detail.get("program_id") or "").strip()
```

- [ ] **Step 4: 跑測試確認通過**

Run: `python -m pytest tests/test_notice.py -q`
Expected: `6 passed`

- [ ] **Step 5: 提交**

```bash
git add src/kkg/notice.py tests/test_notice.py
git commit -m "feat: 通知配置與草稿組裝（P1-07/P1-08）"
```

---

### Task 2: Transport（file／fake／smtp）與安全選擇

**Files:**
- Modify: `src/kkg/notice.py`（追加 transport 段）
- Test: `tests/test_notice.py`（追加）

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class DeliveryResult: outcome: str; detail: str = ""; remote_ref: str = ""`
  - `Transport` 協議（`name`、`send(notification: dict, from_address: str) -> DeliveryResult`）
  - `FileTransport(directory: Path, from_address: str = "grantflow@localhost")`
  - `SmtpTransport(host: str, port: int, *, starttls: bool, username: str, password: str, timeout: float, from_address: str)`
  - `FakeTransport(outcomes: list[str] | None = None)`（`self.messages` 收集 dict）
  - `select_transport(env: dict, *, remote_access: bool, outbox_dir: Path) -> tuple[Transport, list[str]]`

- [ ] **Step 1: 寫失敗測試**

```python
# 追加到 tests/test_notice.py
import smtplib

from kkg.notice import (DeliveryResult, FakeTransport, FileTransport, SmtpTransport,
                        select_transport)


def _notification():
    return {"id": "n-1", "case_id": "case-1", "subject": "結果通知",
            "body": "正文", "recipients_json": json.dumps(
                [{"kind": "applicant", "address": "a@example.test", "source": "x"}])}


def test_file_transport_writes_eml_without_overwrite(tmp_path):
    transport = FileTransport(tmp_path)
    result = transport.send(_notification(), "grantflow@example.test")
    assert result.outcome == "sent"
    path = tmp_path / "n-1.eml"
    text = path.read_text(encoding="utf-8")
    assert "Subject: 結果通知" in text
    assert "a@example.test" in text
    assert "Message-ID:" in text
    again = transport.send(_notification(), "grantflow@example.test")
    assert again.outcome == "sent" and again.remote_ref == str(path)


def test_fake_transport_records_messages():
    transport = FakeTransport()
    assert transport.send(_notification(), "f@example.test").outcome == "sent"
    assert len(transport.messages) == 1


def test_smtp_transport_classifies_errors(monkeypatch):
    class FakeSMTP:
        code = 250
        def __init__(self, host, port, timeout=30): pass
        def ehlo(self): pass
        def starttls(self, context=None): pass
        def login(self, user, password): pass
        def __enter__(self): return self
        def __exit__(self, *exc): return False
        def send_message(self, message, from_addr=None, to_addrs=None):
            if self.code >= 500:
                raise smtplib.SMTPResponseException(self.code, b"rejected")
            if self.code >= 400:
                raise smtplib.SMTPResponseException(self.code, b"try later")
        def quit(self): pass
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    transport = SmtpTransport("mail.example.test", 25, starttls=False, username="",
                              password="", timeout=5, from_address="n@example.test")
    assert transport.send(_notification(), "n@example.test").outcome == "sent"
    FakeSMTP.code = 451
    assert transport.send(_notification(), "n@example.test").outcome == "retryable"
    FakeSMTP.code = 550
    assert transport.send(_notification(), "n@example.test").outcome == "permanent"


def test_select_transport_defaults_to_file(tmp_path):
    transport, notes = select_transport({}, remote_access=False, outbox_dir=tmp_path)
    assert transport.name == "file" and notes


def test_select_transport_requires_outbound_for_smtp(tmp_path):
    env = {"GRANTFLOW_NOTICE_TRANSPORT": "smtp", "GRANTFLOW_SMTP_HOST": "mail.example.test"}
    transport, notes = select_transport(env, remote_access=False, outbox_dir=tmp_path)
    assert transport.name == "file" and any("OUTBOUND" in note for note in notes)
    with pytest.raises(ValueError, match="OUTBOUND"):
        select_transport(env, remote_access=True, outbox_dir=tmp_path)
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python -m pytest tests/test_notice.py -q -k transport`
Expected: FAIL（ImportError）

- [ ] **Step 3: 追加實作**

```python
# 追加到 src/kkg/notice.py
from email.message import EmailMessage
import smtplib
import ssl
from typing import Protocol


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
            path.write_bytes(_message(notification, from_address or self.from_address).as_bytes())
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
```

- [ ] **Step 4: 跑測試確認通過**

Run: `python -m pytest tests/test_notice.py -q`
Expected: 全部 pass（10 項）

- [ ] **Step 5: 提交**

```bash
git add src/kkg/notice.py tests/test_notice.py
git commit -m "feat: 通知 transport 與安全選擇（file/fake/smtp）"
```

---

### Task 3: 通知資料表與佇列操作

**Files:**
- Create: `src/kkg/delivery.py`
- Test: `tests/test_delivery_queue.py`

**Interfaces:**
- Produces:
  - `ensure_schema(connection) -> None`
  - `insert_notification(connection, *, case_id, decision_at, rule_version, recipients, subject, body, body_hash, idempotency_key, owner="operator") -> tuple[dict, bool]`（第二值＝新建）
  - `get_notification(connection, notification_id) -> dict | None`
  - `find_notification(connection, idempotency_key) -> dict | None`
  - `list_notifications(connection, *, states=None, case_id=None, limit=None, offset=0) -> list[dict]`
  - `count_notifications(connection, *, states=None, case_id=None) -> int`
  - `due_notifications(connection, now: str, limit=20) -> list[dict]`
  - `claim_notification(connection, notification_id, now: str) -> bool`
  - `record_attempt(connection, notification_id, *, attempt_no, transport, started_at, finished_at, outcome, detail="", remote_ref="")`
  - `mark_sent(connection, notification_id, *, sent_at, attempts, remote_ref)`
  - `mark_retry(connection, notification_id, *, attempts, next_attempt_at, error)`
  - `mark_dead(connection, notification_id, *, attempts, error)`
  - `mark_cancelled(connection, notification_id, *, reason)`
  - `mark_bounced(connection, notification_id, *, note)`
  - `requeue_notification(connection, notification_id, now: str)`
  - `stale_sending(connection, cutoff: str) -> list[dict]`

- [ ] **Step 1: 寫失敗測試**

```python
# tests/test_delivery_queue.py
"""通知佇列：schema、冪等、CAS 領取與狀態轉移。"""
import json

import pytest

from kkg import delivery
from kkg.storage import CaseStore


def _store(tmp_path):
    return CaseStore(tmp_path / "cases.sqlite3")


def _insert(store, key="k1"):
    with store.transaction(write=True) as connection:
        delivery.ensure_schema(connection)
        row, created = delivery.insert_notification(
            connection, case_id="case-1", decision_at="2026-11-24T02:00:00+00:00",
            rule_version="abc", recipients=json.dumps([{"kind": "applicant",
            "address": "a@example.test", "source": "x"}]), subject="s", body="b",
            body_hash="h", idempotency_key=key)
    return row


def test_insert_is_idempotent_by_key(tmp_path):
    store = _store(tmp_path)
    first = _insert(store, "k1")
    with store.transaction(write=True) as connection:
        second, created = delivery.insert_notification(
            connection, case_id="case-1", decision_at="x", rule_version="abc",
            recipients="[]", subject="s2", body="b2", body_hash="h2", idempotency_key="k1")
    assert first["id"] == second["id"]
    assert created is False


def test_due_and_claim_only_once(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction() as connection:
        due = delivery.due_notifications(connection, "2099-01-01T00:00:00+00:00")
        assert [item["id"] for item in due] == [row["id"]]
    with store.transaction(write=True) as connection:
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is True
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is False
        assert delivery.get_notification(connection, row["id"])["state"] == "sending"


def test_mark_retry_then_sent_records_attempts(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction(write=True) as connection:
        delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00")
        delivery.record_attempt(connection, row["id"], attempt_no=1, transport="fake",
                                started_at="t0", finished_at="t1", outcome="retryable", detail="x")
        delivery.mark_retry(connection, row["id"], attempts=1,
                            next_attempt_at="2099-01-01T00:01:00+00:00", error="x")
        assert delivery.get_notification(connection, row["id"])["state"] == "retry_wait"
    with store.transaction(write=True) as connection:
        remaining = delivery.due_notifications(connection, "2099-01-01T00:02:00+00:00")
        assert [item["id"] for item in remaining] == [row["id"]]


def test_stale_sending_is_reported(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction(write=True) as connection:
        delivery.claim_notification(connection, row["id"], "2000-01-01T00:00:00+00:00")
        stale = delivery.stale_sending(connection, "2000-01-01T00:01:00+00:00")
        assert [item["id"] for item in stale] == [row["id"]]
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python -m pytest tests/test_delivery_queue.py -q`
Expected: FAIL（`kkg.delivery` 不存在）

- [ ] **Step 3: 實作 `src/kkg/delivery.py`（schema＋佇列）**

```python
"""通知持久佇列：兩張表、狀態轉移與 worker 所需查詢（P1-07/P1-08）。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
  id TEXT PRIMARY KEY,
  case_id TEXT NOT NULL,
  decision_at TEXT NOT NULL,
  rule_version TEXT NOT NULL,
  state TEXT NOT NULL,
  recipients_json TEXT NOT NULL,
  subject TEXT NOT NULL,
  body TEXT NOT NULL,
  body_hash TEXT NOT NULL,
  idempotency_key TEXT NOT NULL UNIQUE,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT,
  last_error TEXT,
  owner TEXT,
  created_by TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  sent_at TEXT,
  cancelled_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_notifications_case ON notifications(case_id);
CREATE INDEX IF NOT EXISTS idx_notifications_state ON notifications(state);
CREATE INDEX IF NOT EXISTS idx_notifications_due ON notifications(state, next_attempt_at);
CREATE TABLE IF NOT EXISTS notification_attempts (
  id TEXT PRIMARY KEY,
  notification_id TEXT NOT NULL,
  attempt_no INTEGER NOT NULL,
  transport TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT NOT NULL,
  outcome TEXT NOT NULL,
  detail TEXT,
  remote_ref TEXT
);
CREATE INDEX IF NOT EXISTS idx_attempts_notification ON notification_attempts(notification_id);
"""

COLUMNS = ("id", "case_id", "decision_at", "rule_version", "state", "recipients_json",
           "subject", "body", "body_hash", "idempotency_key", "attempts",
           "next_attempt_at", "last_error", "owner", "created_by", "created_at",
           "updated_at", "sent_at", "cancelled_reason")
STATES = {"queued", "sending", "sent", "retry_wait", "dead", "bounced", "cancelled"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(SCHEMA)


def _row(row) -> dict:
    return dict(zip(COLUMNS, row))


def insert_notification(connection, *, case_id: str, decision_at: str, rule_version: str,
                        recipients: str, subject: str, body: str, body_hash: str,
                        idempotency_key: str, owner: str = "operator",
                        created_by: str = "") -> tuple[dict, bool]:
    ensure_schema(connection)
    existing = find_notification(connection, idempotency_key)
    if existing is not None:
        return existing, False
    now = _now()
    row = (uuid.uuid4().hex, case_id, decision_at, rule_version, "queued", recipients,
           subject, body, body_hash, idempotency_key, 0, now, None, owner,
           created_by, now, now, None, None)
    connection.execute(
        f"INSERT INTO notifications ({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})",
        row)
    return _row(row), True


def find_notification(connection, idempotency_key: str) -> dict | None:
    ensure_schema(connection)
    row = connection.execute(
        f"SELECT {','.join(COLUMNS)} FROM notifications WHERE idempotency_key = ?",
        (idempotency_key,)).fetchone()
    return _row(row) if row else None


def get_notification(connection, notification_id: str) -> dict | None:
    ensure_schema(connection)
    row = connection.execute(
        f"SELECT {','.join(COLUMNS)} FROM notifications WHERE id = ?",
        (notification_id,)).fetchone()
    return _row(row) if row else None


def list_notifications(connection, *, states=None, case_id=None,
                       limit=None, offset=0) -> list[dict]:
    ensure_schema(connection)
    query = f"SELECT {','.join(COLUMNS)} FROM notifications"
    clauses, params = [], []
    if states:
        clauses.append(f"state IN ({','.join('?' * len(states))})")
        params.extend(states)
    if case_id:
        clauses.append("case_id = ?")
        params.append(case_id)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
    params.extend([-1 if limit is None else limit, offset])
    return [_row(row) for row in connection.execute(query, params)]


def count_notifications(connection, *, states=None, case_id=None) -> int:
    ensure_schema(connection)
    query = "SELECT COUNT(*) FROM notifications"
    clauses, params = [], []
    if states:
        clauses.append(f"state IN ({','.join('?' * len(states))})")
        params.extend(states)
    if case_id:
        clauses.append("case_id = ?")
        params.append(case_id)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    return int(connection.execute(query, params).fetchone()[0])


def due_notifications(connection, now: str, limit: int = 20) -> list[dict]:
    ensure_schema(connection)
    rows = connection.execute(
        f"SELECT {','.join(COLUMNS)} FROM notifications "
        "WHERE state IN ('queued','retry_wait') AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
        "ORDER BY next_attempt_at IS NOT NULL, next_attempt_at LIMIT ?", (now, limit)).fetchall()
    return [_row(row) for row in rows]


def claim_notification(connection, notification_id: str, now: str) -> bool:
    cursor = connection.execute(
        "UPDATE notifications SET state='sending', updated_at=? "
        "WHERE id=? AND state IN ('queued','retry_wait')", (now, notification_id))
    return cursor.rowcount == 1


def record_attempt(connection, notification_id: str, *, attempt_no: int, transport: str,
                   started_at: str, finished_at: str, outcome: str,
                   detail: str = "", remote_ref: str = "") -> None:
    connection.execute(
        "INSERT INTO notification_attempts VALUES (?,?,?,?,?,?,?,?,?)",
        (uuid.uuid4().hex, notification_id, attempt_no, transport, started_at,
         finished_at, outcome, detail, remote_ref))


def _update(connection, notification_id: str, **values) -> None:
    values["updated_at"] = _now()
    assignments = ", ".join(f"{key}=?" for key in values)
    connection.execute(f"UPDATE notifications SET {assignments} WHERE id=?",
                       [*values.values(), notification_id])


def mark_sent(connection, notification_id: str, *, sent_at: str, attempts: int,
              remote_ref: str = "") -> None:
    _update(connection, notification_id, state="sent", sent_at=sent_at,
            attempts=attempts, next_attempt_at=None, last_error=None)


def mark_retry(connection, notification_id: str, *, attempts: int,
               next_attempt_at: str, error: str) -> None:
    _update(connection, notification_id, state="retry_wait", attempts=attempts,
            next_attempt_at=next_attempt_at, last_error=error[:500])


def mark_dead(connection, notification_id: str, *, attempts: int, error: str) -> None:
    _update(connection, notification_id, state="dead", attempts=attempts,
            last_error=error[:500])


def mark_cancelled(connection, notification_id: str, *, reason: str) -> None:
    _update(connection, notification_id, state="cancelled",
            cancelled_reason=reason[:500])


def mark_bounced(connection, notification_id: str, *, note: str) -> None:
    _update(connection, notification_id, state="bounced", last_error=note[:500])


def requeue_notification(connection, notification_id: str, now: str) -> bool:
    cursor = connection.execute(
        "UPDATE notifications SET state='queued', next_attempt_at=?, updated_at=? "
        "WHERE id=? AND state IN ('dead','cancelled')", (now, now, notification_id))
    return cursor.rowcount == 1


def stale_sending(connection, cutoff: str) -> list[dict]:
    ensure_schema(connection)
    rows = connection.execute(
        f"SELECT {','.join(COLUMNS)} FROM notifications "
        "WHERE state='sending' AND updated_at <= ?", (cutoff,)).fetchall()
    return [_row(row) for row in rows]
```

- [ ] **Step 4: 跑測試確認通過**

Run: `python -m pytest tests/test_delivery_queue.py -q`
Expected: `5 passed`

- [ ] **Step 5: 提交**

```bash
git add src/kkg/delivery.py tests/test_delivery_queue.py
git commit -m "feat: 通知持久佇列與狀態轉移"
```

---

### Task 4: Worker 單輪處理、退避與死信

**Files:**
- Modify: `src/kkg/delivery.py`
- Test: `tests/test_delivery_queue.py`（追加）

**Interfaces:**
- Consumes: Task 2 `DeliveryResult`、Task 3 佇列函數
- Produces:
  - `process_due(database: Path, transport, *, now: str | None = None, max_attempts=5, backoff_base=30, backoff_cap=3600, send_timeout=120, batch=20, on_event=None, from_address="") -> list[dict]`
  - `class DeliveryWorker(threading.Thread)`：`__init__(database, transport, *, interval=2.0, on_event=None, from_address="", **limits)`、`stop()`

- [ ] **Step 1: 寫失敗測試**

```python
# 追加到 tests/test_delivery_queue.py
from datetime import datetime, timedelta, timezone

from kkg.notice import FakeTransport


def _iso(offset_seconds=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).isoformat()


def test_process_due_sends_and_records_attempt(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    events = []
    results = delivery.process_due(tmp_path / "cases.sqlite3", FakeTransport(),
                                   now=_iso(), on_event=lambda *args: events.append(args))
    assert [item["outcome"] for item in results] == ["sent"]
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "sent" and saved["attempts"] == 1
        attempts = connection.execute(
            "SELECT outcome FROM notification_attempts WHERE notification_id=?", (row["id"],)).fetchall()
        assert attempts == [("sent",)]
    assert events


def test_process_due_retries_then_sends(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    transport = FakeTransport(["retryable", "sent"])
    first = delivery.process_due(tmp_path / "cases.sqlite3", transport, now=_iso())
    assert first[0]["outcome"] == "retryable"
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "retry_wait" and saved["attempts"] == 1
    second = delivery.process_due(tmp_path / "cases.sqlite3", transport,
                                 now=_iso(3600))
    assert second[0]["outcome"] == "sent"


def test_permanent_error_goes_dead_and_can_requeue(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    delivery.process_due(tmp_path / "cases.sqlite3", FakeTransport(["permanent"]), now=_iso())
    with store.transaction() as connection:
        assert delivery.get_notification(connection, row["id"])["state"] == "dead"
    with store.transaction(write=True) as connection:
        assert delivery.requeue_notification(connection, row["id"], _iso()) is True
        assert delivery.get_notification(connection, row["id"])["state"] == "queued"


def test_max_attempts_marks_dead(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    transport = FakeTransport(["retryable"] * 2)
    delivery.process_due(tmp_path / "cases.sqlite3", transport, now=_iso(),
                         max_attempts=2)
    delivery.process_due(tmp_path / "cases.sqlite3", transport, now=_iso(7200),
                         max_attempts=2)
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "dead" and saved["attempts"] == 2
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python -m pytest tests/test_delivery_queue.py -q -k process_due`
Expected: FAIL（`process_due` 不存在）

- [ ] **Step 3: 實作 worker 單輪與執行緒**

```python
# 追加到 src/kkg/delivery.py
import threading
from datetime import timedelta

from .notice import DeliveryResult  # 型別用；實際由呼叫端注入 transport
from .storage import CaseStore


def process_due(database: Path, transport, *, now: str | None = None,
                max_attempts: int = 5, backoff_base: int = 30, backoff_cap: int = 3600,
                send_timeout: int = 120, batch: int = 20, on_event=None,
                from_address: str = "") -> list[dict]:
    """處理到期通知：CAS 領取 → 傳送 → 記錄結果；回傳本輪結果摘要。"""
    moment = now or _now()
    store = CaseStore(database)
    results: list[dict] = []
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
        cutoff = (datetime.fromisoformat(moment) - timedelta(seconds=send_timeout)).isoformat()
        for stale in stale_sending(connection, cutoff):
            mark_retry(connection, stale["id"], attempts=stale["attempts"],
                       next_attempt_at=moment, error="傳送中斷，可能已寄出；安排重試")
        due = due_notifications(connection, moment, limit=batch)
    for notification in due:
        with store.transaction(write=True) as connection:
            if not claim_notification(connection, notification["id"], moment):
                continue
            case_id = notification["case_id"]
        started = _now()
        attempt_no = notification["attempts"] + 1
        try:
            result: DeliveryResult = transport.send(notification, from_address)
        except Exception as exc:                     # transport 不得拋出；保守轉可重試
            result = DeliveryResult("retryable", f"transport 例外：{str(exc)[:180]}")
        finished = _now()
        with store.transaction(write=True) as connection:
            record_attempt(connection, notification["id"], attempt_no=attempt_no,
                           transport=getattr(transport, "name", "unknown"),
                           started_at=started, finished_at=finished,
                           outcome=result.outcome, detail=result.detail,
                           remote_ref=result.remote_ref)
            if result.outcome == "sent":
                mark_sent(connection, notification["id"], sent_at=finished,
                          attempts=attempt_no, remote_ref=result.remote_ref)
                action, detail = "notice_sent", f"通知已寄出（{getattr(transport, 'name', '?')}）。"
            elif result.outcome == "permanent":
                mark_dead(connection, notification["id"], attempts=attempt_no,
                          error=result.detail or "永久失敗")
                action, detail = "notice_dead", f"通知永久失敗：{result.detail[:200]}"
            elif attempt_no >= max_attempts:
                mark_dead(connection, notification["id"], attempts=attempt_no,
                          error=result.detail or "重試次數耗盡")
                action, detail = "notice_dead", f"重試耗盡：{result.detail[:200]}"
            else:
                delay = min(backoff_cap, backoff_base * (2 ** (attempt_no - 1)))
                retry_at = (datetime.fromisoformat(finished)
                            + timedelta(seconds=delay)).isoformat()
                mark_retry(connection, notification["id"], attempts=attempt_no,
                           next_attempt_at=retry_at, error=result.detail or "可重試錯誤")
                action, detail = "notice_failed", f"第 {attempt_no} 次失敗，稍後重試。"
        if on_event:
            on_event(case_id, action, detail, notification["id"])
        results.append({"notification_id": notification["id"], "outcome": result.outcome,
                        "state": get_notification_safe(store, notification["id"])})
    return results


def get_notification_safe(store: CaseStore, notification_id: str) -> dict:
    with store.transaction() as connection:
        return get_notification(connection, notification_id) or {}


class DeliveryWorker(threading.Thread):
    def __init__(self, database: Path, transport, *, interval: float = 2.0,
                 on_event=None, from_address: str = "", **limits):
        super().__init__(name="grantflow-notice-worker", daemon=True)
        self.database = Path(database)
        self.transport = transport
        self.interval = interval
        self.on_event = on_event
        self.from_address = from_address
        self.limits = limits
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                process_due(self.database, self.transport, on_event=self.on_event,
                            from_address=self.from_address, **self.limits)
            except Exception:
                continue

    def stop(self) -> None:
        self._stop.set()
```

- [ ] **Step 4: 跑測試確認通過**

Run: `python -m pytest tests/test_delivery_queue.py -q`
Expected: `9 passed`

- [ ] **Step 5: 提交**

```bash
git add src/kkg/delivery.py tests/test_delivery_queue.py
git commit -m "feat: 通知 worker 重試與死信處理"
```

---

### Task 5: Workspace 整合（預覽／派發／佇列／重送／取消／退信）

**Files:**
- Modify: `src/kkg/workspace.py`
- Test: `tests/test_notice_api.py`（本任務先寫 Workspace 層測試，Task 6 再加 API 測試）

**Interfaces:**
- Consumes: Task 1 `build_draft`／`load_notice_config`；Task 3 `delivery.*`
- Produces（`Workspace` 方法）:
  - `notice_preview(case_id) -> dict`（`{draft: {...}, blockers: [...]}`）
  - `notice_dispatch(case_id, actor) -> dict`（`{created: bool, notification: dict}`；未簽發拋 `WorkspaceConflict`）
  - `notices(*, states=None, case_id=None, limit=None, offset=0) -> dict`（`{items,total,limit,offset}`）
  - `pending_notices(limit=200, offset=0) -> dict`（已簽發、無有效通知）
  - `notice_detail(notification_id) -> dict`（含 attempts）
  - `notice_retry(notification_id, actor)`／`notice_cancel(notification_id, actor, reason)`／`notice_bounce(notification_id, actor, note)`
  - `append_audit(case_id, action, actor, detail)`（不遞增 revision）
- 新增 `Workspace.__init__(self, store, programs, notices=None)`（`notices: Path | None`）

- [ ] **Step 1: 寫失敗測試**

```python
# tests/test_notice_api.py（先放 Workspace 層）
import base64
import json
from pathlib import Path

import pytest

import app
from kkg.storage import CaseStore
from kkg.workspace import WorkspaceConflict


def _headers(user, password="demo"):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _client(path, configs=None):
    from fastapi.testclient import TestClient
    client = TestClient(app.create_app(path, configs=configs, start_worker=False),
                        client=("127.0.0.1", 41000))
    client.headers.update(_headers("demo"))
    return client


def _metadata(app_id="NOTICE-1"):
    return {"app_id": app_id, "program_id": "HK-ACC-2027", "title": "通知測試",
            "applicant": "測試團隊", "email": "applicant@example.test",
            "team": ["Lead"], "fields": {"org_type": "university", "contact": "Lead",
            "email": "applicant@example.test", "budget": 120000, "duration_m": 6}}


def _files():
    return [("files", ("proposal.txt", b"requested_budget: 120000 HKD", "text/plain")),
            ("files", ("budget.csv", b"item,amount\nMaterials,120000\n", "text/csv")),
            ("files", ("cv.txt", b"Lead bio.", "text/plain"))]


def _sign_case(client):
    case = client.post("/api/cases", data={"metadata": json.dumps(_metadata())},
                       files=_files()).json()
    for reviewer in ("reviewer_demo", "reviewer2_demo"):
        detail = client.get(f"/api/cases/{case['id']}").json()
        client.post(f"/api/cases/{case['id']}/assignments", json={
            "revision": detail["revision"], "reviewer_id": reviewer})
    detail = client.get(f"/api/cases/{case['id']}").json()
    criteria = {item["name"]: item["max_score"] for item in
                next(p["criteria"] for p in client.get("/api/programs").json()
                     if p["program_id"] == case["program_id"])}
    scored = client.put(f"/api/cases/{case['id']}/scores", json={
        "revision": detail["revision"],
        "scores": [{"reviewer": f"Reviewer {x}", "criteria": criteria} for x in "AB"]},
        headers=_headers("reviewer_demo"))
    signed = client.post(f"/api/cases/{case['id']}/decision", json={
        "revision": scored.json()["revision"], "outcome": "approved",
        "actor": "主管", "reason": "通過"}, headers=_headers("approver_demo"))
    assert signed.status_code == 200, signed.text
    return signed.json()


def test_workspace_preview_and_dispatch(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    case = client.post("/api/cases", data={"metadata": json.dumps(_metadata("N-UNSIGNED"))},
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
    assert detail["revision"] == signed["revision"]  # 派發不遞增業務版本
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python -m pytest tests/test_notice_api.py -q -k workspace`
Expected: FAIL（`notice_preview` 不存在）

- [ ] **Step 3: 實作 Workspace 方法**

在 `src/kkg/workspace.py` 頂部加入 imports：

```python
from pathlib import Path
from . import delivery
from .notice import build_draft, load_notice_config
```

`_view` 回傳加入計劃名稱（主旨要用）：在 `return {` 的欄位中加
`"program_name": program.name if program else app["program"],`。

`Workspace.__init__` 改為：

```python
    def __init__(self, store: CaseStore, programs: dict[str, Program],
                 notices: Path | None = None):
        self.store = store
        self.programs = programs
        self.notices = Path(notices) if notices is not None else Path("configs") / "notices"
```

新增方法（放在 `traceability` 之後）：

```python
    # ---------- P1-07/P1-08：通知預覽、派發與佇列 ----------

    def _notice_config(self, program_id: str):
        return load_notice_config(self.notices, program_id)

    def _case_detail(self, case_id: str) -> tuple[dict, dict]:
        detail, _ = self.get(case_id)
        return detail, self._notice_config(detail["program_id"])

    def notice_preview(self, case_id: str) -> dict:
        detail, config = self._case_detail(case_id)
        draft = build_draft(detail, config)
        return {"case_id": case_id, "app_id": detail["app_id"],
                "program_id": detail["program_id"],
                "draft": {"recipients": [row.__dict__ for row in draft.recipients],
                          "subject": draft.subject, "body": draft.body},
                "blockers": list(draft.blockers)}

    def notice_dispatch(self, case_id: str, actor: str) -> dict:
        actor = _actor(actor)
        detail, config = self._case_detail(case_id)
        draft = build_draft(detail, config)
        if draft.blockers:
            raise WorkspaceConflict("；".join(draft.blockers))
        import hashlib
        body_hash = hashlib.sha256(draft.body.encode("utf-8")).hexdigest()
        with self.store.transaction(write=True) as connection:
            case = self.store.get(connection, case_id)
            notification, created = delivery.insert_notification(
                connection, case_id=case_id, decision_at=draft.decision_at,
                rule_version=draft.rule_version,
                recipients=json.dumps([row.__dict__ for row in draft.recipients],
                                      ensure_ascii=False),
                subject=draft.subject, body=draft.body, body_hash=body_hash,
                idempotency_key=draft.idempotency_key, created_by=actor)
            if created:
                _event(case, "notice_queued", actor,
                       f"通知已排入派發佇列（{notification['id']}）。")
                self.store.update(connection, case)
        return {"created": created, "notification": notification}

    def notices(self, *, states=None, case_id=None, limit=None, offset=0) -> dict:
        with self.store.transaction() as connection:
            items = delivery.list_notifications(connection, states=states, case_id=case_id,
                                                limit=limit, offset=offset)
            total = delivery.count_notifications(connection, states=states, case_id=case_id)
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def pending_notices(self, limit: int = 200, offset: int = 0) -> dict:
        """已簽發但沒有有效通知（或最後一條已取消）的個案。"""
        with self.store.transaction() as connection:
            cases = self.store.list(connection)
            active = {row["case_id"] for row in delivery.list_notifications(
                connection, states=["queued", "sending", "sent", "retry_wait", "dead", "bounced"])}
        items = []
        for case in cases:
            if not case.get("decision"):
                continue
            if case["id"] in active:
                continue
            app = _application(case)
            items.append({"case_id": case["id"], "app_id": app.app_id,
                          "program_id": app.program, "title": app.title,
                          "applicant": app.applicant, "email": app.email,
                          "decided_at": case["decision"].get("at", "")})
        return {"items": items[offset:offset + limit], "total": len(items)}

    def notice_detail(self, notification_id: str) -> dict:
        with self.store.transaction() as connection:
            row = delivery.get_notification(connection, notification_id)
            if row is None:
                raise ValueError("找不到通知記錄。")
            attempts = [dict(zip(("id", "notification_id", "attempt_no", "transport",
                                  "started_at", "finished_at", "outcome", "detail",
                                  "remote_ref"), values))
                        for values in connection.execute(
                            "SELECT id, notification_id, attempt_no, transport, started_at, "
                            "finished_at, outcome, detail, remote_ref FROM notification_attempts "
                            "WHERE notification_id=? ORDER BY attempt_no", (notification_id,))]
        return {**row, "attempts": attempts}

    def notice_retry(self, notification_id: str, actor: str) -> dict:
        actor = _actor(actor)
        with self.store.transaction(write=True) as connection:
            row = delivery.get_notification(connection, notification_id)
            if row is None:
                raise ValueError("找不到通知記錄。")
            if not delivery.requeue_notification(connection, notification_id, _now()):
                raise WorkspaceConflict("只有死信或已取消的通知可以重送。")
            case = self.store.get(connection, row["case_id"])
            _event(case, "notice_queued", actor, f"通知重送（{notification_id}）。")
            self.store.update(connection, case)
            return delivery.get_notification(connection, notification_id)

    def notice_cancel(self, notification_id: str, actor: str, reason: str) -> dict:
        actor, reason = _actor(actor), _reason(reason)
        with self.store.transaction(write=True) as connection:
            row = delivery.get_notification(connection, notification_id)
            if row is None:
                raise ValueError("找不到通知記錄。")
            if row["state"] not in {"queued", "retry_wait"}:
                raise WorkspaceConflict("只有未發送的通知可以取消。")
            delivery.mark_cancelled(connection, notification_id, reason=reason)
            case = self.store.get(connection, row["case_id"])
            _event(case, "notice_cancelled", actor, reason)
            self.store.update(connection, case)
            return delivery.get_notification(connection, notification_id)

    def notice_bounce(self, notification_id: str, actor: str, note: str) -> dict:
        actor, note = _actor(actor), _reason(note)
        with self.store.transaction(write=True) as connection:
            row = delivery.get_notification(connection, notification_id)
            if row is None:
                raise ValueError("找不到通知記錄。")
            if row["state"] not in {"sent", "dead"}:
                raise WorkspaceConflict("只有已寄出或死信的通知可以登記退信。")
            delivery.mark_bounced(connection, notification_id, note=note)
            case = self.store.get(connection, row["case_id"])
            _event(case, "notice_bounced", actor, note)
            self.store.update(connection, case)
            return delivery.get_notification(connection, notification_id)

    def append_audit(self, case_id: str, action: str, actor: str, detail: str) -> None:
        with self.store.transaction(write=True) as connection:
            case = self.store.get(connection, case_id)
            _event(case, action, actor, detail)
            self.store.update(connection, case)
```

同時在 `app.py` 的 `Workspace(...)` 建立處傳入 `notices=BASE / "configs" / "notices"`，並在 `api.state` 保存 `workspace`：

```python
    workspace = Workspace(CaseStore(database), _programs(configs or BASE / "configs"),
                          notices=(configs or BASE / "configs") / "notices")
    api.state.workspace = workspace
```

- [ ] **Step 4: 跑測試確認通過**

Run: `python -m pytest tests/test_notice_api.py -q -k workspace`
Expected: `1 passed`（或全部通過）

- [ ] **Step 5: 提交**

```bash
git add src/kkg/workspace.py app.py tests/test_notice_api.py
git commit -m "feat: 工作台通知預覽、派發與佇列操作"
```

---

### Task 6: API 端點、權限與 lifespan worker

**Files:**
- Modify: `app.py`
- Test: `tests/test_notice_api.py`（追加 API 測試）

**Interfaces:**
- Consumes: Task 3–5、Task 2 `select_transport`
- Produces: 規格 §8 的 11 個端點；`create_app(..., start_worker: bool | None = None)`；`app.state.delivery_worker`

- [ ] **Step 1: 寫失敗測試**

```python
# 追加到 tests/test_notice_api.py
def test_notice_api_permission_matrix(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    case = client.post("/api/cases", data={"metadata": json.dumps(_metadata("N-PERM"))},
                       files=_files()).json()
    unsigned = client.get(f"/api/cases/{case['id']}/notice-preview")
    assert unsigned.status_code == 200 and unsigned.json()["blockers"]
    signed = _sign_case(client)
    assert client.get(f"/api/cases/{signed['id']}/notice-preview").status_code == 200
    for role, expected in (("reviewer_demo", 403), ("finance_demo", 403),
                           ("approver_demo", 200), ("demo", 200)):
        response = client.get(f"/api/cases/{signed['id']}/notice-preview",
                              headers=_headers(role))
        assert response.status_code == expected, (role, response.text)


def test_notice_dispatch_duplicate_and_batch(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    signed = _sign_case(client)
    first = client.post(f"/api/cases/{signed['id']}/notifications",
                        json={"actor": "經辦"})
    assert first.status_code == 201 and first.json()["created"] is True
    again = client.post(f"/api/cases/{signed['id']}/notifications",
                        json={"actor": "經辦"})
    assert again.status_code == 200 and again.json()["created"] is False
    batch = client.post("/api/notifications/dispatch", json={
        "case_ids": [signed["id"]], "actor": "經辦"})
    assert batch.status_code == 200
    assert batch.json()["results"][0]["status"] == "duplicate"
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python -m pytest tests/test_notice_api.py -q -k "permission or dispatch"`
Expected: FAIL（404）

- [ ] **Step 3: 實作端點與 lifespan**

在 `app.py` 加入 import 與角色常數：

```python
from contextlib import asynccontextmanager
from kkg.delivery import DeliveryWorker
from kkg.notice import select_transport

ROLE_NOTICE = ("operator", "approver")
```

在 `create_app` 簽名加入 `start_worker: bool | None = None`；建立 app 前解析 worker 設定：

```python
    notices_dir = (configs or BASE / "configs") / "notices"
    outbox_dir = Path(os.environ.get("GRANTFLOW_OUTBOX_DIR") or (Path(database).parent / "outbox"))
    transport, transport_notes = select_transport(
        dict(os.environ), remote_access=runtime.remote_access, outbox_dir=outbox_dir)
    worker_enabled = (os.environ.get("GRANTFLOW_WORKER", "1") != "0") if start_worker is None else start_worker
    interval = float(os.environ.get("GRANTFLOW_WORKER_INTERVAL") or 2.0)

    # 注意：lifespan 必須定義在 workspace 建立之後（現有 workspace 在 api = FastAPI 之前建立）。
    @asynccontextmanager
    async def lifespan(_app):
        worker = None
        if worker_enabled:
            worker = DeliveryWorker(
                database, transport, interval=interval,
                on_event=lambda case_id, action, detail, notice_id: workspace.append_audit(
                    case_id, action, "系統（通知）", f"{detail}（{notice_id}）"),
                from_address=os.environ.get("GRANTFLOW_NOTICE_FROM", ""),
                max_attempts=int(os.environ.get("GRANTFLOW_NOTICE_MAX_ATTEMPTS") or 5),
                backoff_base=int(os.environ.get("GRANTFLOW_NOTICE_BACKOFF_BASE") or 30),
                backoff_cap=int(os.environ.get("GRANTFLOW_NOTICE_BACKOFF_CAP") or 3600),
                send_timeout=int(os.environ.get("GRANTFLOW_NOTICE_SEND_TIMEOUT") or 120))
            worker.start()
            _app.state.delivery_worker = worker
        try:
            yield
        finally:
            if worker is not None:
                worker.stop()
    api = FastAPI(..., lifespan=lifespan)
```

同時在 `tests/conftest.py` 頂部加入 `os.environ.setdefault("GRANTFLOW_WORKER", "0")`（單元測試不啟 worker；E2E 伺服器會顯式覆寫為 1）。

端點（放在 `/api/cases/{id}/receipt` 之後）：

```python
    @api.get("/api/notifications")
    def notifications(state: str | None = None, program_id: str | None = None,
                      limit: int = 50, offset: int = 0,
                      identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        states = [state] if state else None
        return workspace.notices(states=states, limit=limit, offset=offset)

    @api.get("/api/notifications/pending")
    def pending_notifications(limit: int = 200, offset: int = 0,
                              identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        return workspace.pending_notices(limit=limit, offset=offset)

    @api.get("/api/cases/{case_id}/notice-preview")
    def notice_preview(case_id: str,
                       identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        try:
            return workspace.notice_preview(case_id)
        except WorkspaceConflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @api.post("/api/cases/{case_id}/notifications", status_code=201)
    def notice_dispatch(case_id: str,
                        identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        result = workspace.notice_dispatch(case_id, identity.display_name)
        return JSONResponse(result, status_code=201 if result["created"] else 200)

    @api.post("/api/notifications/preview")
    def notice_preview_batch(data: BatchNoticeInput,
                             identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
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
        return workspace.notice_detail(notification_id)

    @api.post("/api/notifications/{notification_id}/retry")
    def notification_retry(notification_id: str,
                           identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        return workspace.notice_retry(notification_id, identity.display_name)

    @api.post("/api/notifications/{notification_id}/cancel")
    def notification_cancel(notification_id: str, data: NoticeReasonInput,
                            identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        return workspace.notice_cancel(notification_id, identity.display_name, data.reason)

    @api.post("/api/notifications/{notification_id}/bounce")
    def notification_bounce(notification_id: str, data: NoticeReasonInput,
                            identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        return workspace.notice_bounce(notification_id, identity.display_name, data.reason)

    @api.get("/api/cases/{case_id}/notifications")
    def case_notifications(case_id: str,
                           identity: Identity = Depends(_require_role(*ROLE_NOTICE))):
        return workspace.notices(case_id=case_id)
```

新增輸入模型（`app.py` 現有 Input 區）：

```python
class BatchNoticeInput(Input):
    case_ids: list[str] = Field(min_length=1, max_length=50)


class NoticeReasonInput(Input):
    reason: str = Field(min_length=1, max_length=2000)
```

`notice_preview` 一律回 200 並帶 `blockers`（供預覽顯示阻斷原因）；只有 `notice_dispatch` 在 blockers 非空時拋 `WorkspaceConflict`（409）。

- [ ] **Step 4: 跑測試確認通過**

Run: `python -m pytest tests/test_notice_api.py -q`
Expected: 全部 pass

- [ ] **Step 5: 提交**

```bash
git add app.py tests/test_notice_api.py src/kkg/workspace.py
git commit -m "feat: 通知派發 API、權限與背景 worker 接線"
```

---

### Task 7: 前端（個案分頁＋佇列頁＋批次預覽）

**Files:**
- Modify: `web/app.js`
- Test: `node --check web/app.js`（瀏覽器行為由 Task 8 E2E 驗收）

**Interfaces:**
- Consumes: Task 6 端點（`/api/notifications*`、`/api/cases/{id}/notice-preview`）
- Produces: `#/notices` 路由、個案 `notice` 分頁（僅 operator／approver／admin 可見）、批次選取與預覽

- [ ] **Step 1: 角色、tab、路由與側欄**

```js
// 放在 canSignDecision 附近
const canDispatchNotice = () => !state.me || ["operator", "approver", "admin"].includes(state.me.role);

const tabs = {
  overview: "個案資料",
  review: "評審與批核",
  notice: "通知與派發",
  trace: "可追溯",
  project: "項目管理",
  audit: "操作紀錄",
};
```

`readRoute()` 加：

```js
  if (view === "notices") return { view: "notices" };
```

`renderBreadcrumbs()` 加：

```js
  if (view === "notices") {
    const label = el("span", "", "通知派發");
    label.setAttribute("aria-current", "page");
    breadcrumbs.replaceChildren(home, icon("right"), label);
    return;
  }
```

`navigate()` 加：

```js
  if (route.view === "notices") { renderNotices(); return; }
```

`renderRail()` 在個案進度後追加：

```js
  const noticeLink = link("通知派發", "#/notices", "rail-link", "mail");
  if (state.route?.view === "notices") noticeLink.setAttribute("aria-current", "page");
  rail.append(el("span", "rail-label", "營運"), noticeLink);
```

`renderCase()` 內 tab 清單改為按角色過濾（通知分頁不對 reviewer／finance 顯示）：

```js
  const availableTabs = Object.fromEntries(
    Object.entries(tabs).filter(([key]) => key !== "notice" || canDispatchNotice()));
  if (!availableTabs[state.tab]) state.tab = "overview";
  const keys = Object.keys(availableTabs);
  ...
    const control = button(availableTabs[key], () => selectTab(key));
```

並在 `const views = {...}` 加入 `notice: noticeView`。

- [ ] **Step 2: 個案「通知與派發」分頁**

```js
const noticeLabels = {
  queued: ["排隊中", ""], sending: ["發送中", ""], sent: ["已寄出", "success"],
  retry_wait: ["重試中", "warning"], dead: ["死信", "error"],
  bounced: ["已退信", "error"], cancelled: ["已取消", ""],
};

function noticeStatusBadge(state) {
  const [label, tone] = noticeLabels[state] || [state, ""];
  return badge(label, tone);
}

async function noticeView(record) {
  const holder = el("div", "stack");
  try {
    const data = await api(`${casePath(record.id)}/notifications`);
    const items = data.items || [];
    holder.append(
      panel("通知與派發",
        el("div", "stack",
          el("p", "hint",
            "正式通知只會發給申請人電郵與計劃副本；本機示範為檔案型 outbox，不會對外寄出。"),
          items.length ? table(
            [["建立時間", "number"], ["狀態", ""], ["主旨", ""], ["嘗試", "number"], ["操作", ""]],
            items.map((row) => [
              timeText(row.created_at), noticeStatusBadge(row.state),
              valueText(row.subject), numberText(row.attempts),
              el("div", "actions",
                ["dead", "cancelled"].includes(row.state)
                  ? button("重送", () => noticeAction(record, row.id, "retry", holder)) : null,
                row.state === "sent" || row.state === "dead"
                  ? button("登記退信", () => noticeReason(record, row.id, "bounce", holder)) : null,
                ["queued", "retry_wait"].includes(row.state)
                  ? button("取消", () => noticeReason(record, row.id, "cancel", holder)) : null),
            ]))
            : el("p", "muted", "尚未派發。"),
          button("預覽並派發", () => previewNotice(record, holder), "primary"))));
  } catch (error) {
    holder.append(messageBox(error.message, "error"));
  }
  return holder;
}

async function previewNotice(record, holder) {
  try {
    const data = await api(`${casePath(record.id)}/notice-preview`);
    const draft = data.draft;
    const blockers = data.blockers || [];
    const panelNode = panel("派發預覽",
      el("div", "stack",
        pairs([
          ["收件人", draft.recipients.filter((row) => row.kind === "applicant").map((row) => row.address).join("、")],
          ["副本", draft.recipients.filter((row) => row.kind === "cc").map((row) => row.address).join("、")],
          ["主旨", draft.subject],
        ], "assessment-totals"),
        blockers.length ? messageBox(blockers.join("；"), "error") : null,
        blockers.length ? null : el("p", "block-text", draft.body),
        blockers.length ? null : button("確認派發", () => confirmNotice(record, holder), "primary")));
    holder.replaceChildren(panelNode);
  } catch (error) {
    holder.replaceChildren(messageBox(error.message, "error"));
  }
}

async function confirmNotice(record, holder) {
  try {
    const data = await jsonRequest(`${casePath(record.id)}/notifications`, "POST", {});
    notices.replaceChildren(messageBox(
      data.created ? "通知已排入派發佇列。" : "同一份通知已在佇列中，未重複建立。", "success"));
    holder.replaceChildren(await noticeView(record));
  } catch (error) {
    notices.replaceChildren(messageBox(error.message, "error"));
  }
}

async function noticeAction(record, id, action, holder) {
  try {
    await jsonRequest(`/api/notifications/${encodeURIComponent(id)}/${action}`, "POST", {});
    notices.replaceChildren(messageBox("通知已更新。", "success"));
    holder.replaceChildren(await noticeView(record));
  } catch (error) {
    notices.replaceChildren(messageBox(error.message, "error"));
  }
}

async function noticeReason(record, id, action, holder) {
  const reason = input("textarea", "", { required: true });
  const form = panel(action === "bounce" ? "登記退信" : "取消通知",
    el("div", "stack",
      field(action === "bounce" ? "退信原因" : "取消原因", reason),
      el("div", "actions",
        button("返回", () => { holder.replaceChildren(); noticeView(record).then((node) => holder.append(node)); }, "secondary"),
        button("確認", async () => {
          try {
            await jsonRequest(`/api/notifications/${encodeURIComponent(id)}/${action}`, "POST",
              { reason: reason.value.trim() });
            notices.replaceChildren(messageBox("通知已更新。", "success"));
            holder.replaceChildren(await noticeView(record));
          } catch (error) {
            notices.replaceChildren(messageBox(error.message, "error"));
          }
        }, "primary"))));
  holder.replaceChildren(form);
}
```

- [ ] **Step 3: `#/notices` 佇列頁與批次預覽**

```js
function renderNotices() {
  show(viewTitle("通知派發", "已簽發個案在此核對收件人與內容後派發。",
    button("重新載入", () => renderNotices(), "secondary")),
    el("p", "loading-label", "正在載入待派發個案…"));
  Promise.all([api("/api/notifications/pending"), api("/api/notifications?limit=50")])
    .then(([pending, records]) => {
      const selected = new Set();
      const rows = (pending.items || []).map((row) => {
        const check = input("checkbox");
        check.setAttribute("aria-label", `選取 ${row.app_id}`);
        check.addEventListener("change", () => {
          if (check.checked) selected.add(row.case_id); else selected.delete(row.case_id);
        });
        return [check, valueText(row.app_id), valueText(row.title),
          valueText(row.applicant), timeText(row.decided_at)];
      });
      const pendingTable = rows.length
        ? table([["選取", ""], ["申請編號", ""], ["項目", ""], ["申請人", ""], ["簽發時間", "number"]], rows)
        : el("p", "muted", "沒有待派發的個案。");
      const history = (records.items || []).length
        ? table([["建立時間", "number"], ["申請編號", ""], ["狀態", ""], ["主旨", ""], ["嘗試", "number"]],
          records.items.map((row) => [timeText(row.created_at), valueText(row.case_id.slice(0, 8)),
            noticeStatusBadge(row.state), valueText(row.subject), numberText(row.attempts)]))
        : el("p", "muted", "尚無派發記錄。");
      show(viewTitle("通知派發", "已簽發個案在此核對收件人與內容後派發。",
        el("div", "actions",
          button("重新載入", () => renderNotices(), "secondary"),
          button("批次預覽", () => batchPreview([...selected]), "primary"))),
        panel("待派發", pendingTable),
        panel("最近派發記錄", history));
    })
    .catch((error) => show(messageBox(error.message, "error")));
}

async function batchPreview(caseIds) {
  if (!caseIds.length) {
    notices.replaceChildren(messageBox("請先選取至少一宗個案。", "error"));
    return;
  }
  try {
    const data = await jsonRequest("/api/notifications/preview", "POST", { case_ids: caseIds });
    const cards = data.results.map((item) => {
      const blockers = item.blockers || [];
      const draft = item.draft || { recipients: [], subject: "" };
      return panel(`${item.app_id || item.case_id} · ${draft.subject || "無法預覽"}`,
        el("div", "stack",
          pairs([
            ["收件人", (draft.recipients || []).filter((row) => row.kind === "applicant").map((row) => row.address).join("、")],
            ["副本", (draft.recipients || []).filter((row) => row.kind === "cc").map((row) => row.address).join("、")],
          ], "assessment-totals"),
          blockers.length ? messageBox(blockers.join("；"), "error") : el("p", "block-text", draft.body)));
    });
    const confirm = button("確認派發", async () => {
      try {
        const result = await jsonRequest("/api/notifications/dispatch", "POST", { case_ids: caseIds });
        const summary = result.results.map((item) => `${item.case_id.slice(0, 8)}：${
          { created: "已排入佇列", duplicate: "已存在，未重複", blocked: "已阻斷" }[item.status] || item.status}`).join("；");
        notices.replaceChildren(messageBox(summary, "success"));
        renderNotices();
      } catch (error) {
        notices.replaceChildren(messageBox(error.message, "error"));
      }
    }, "primary");
    show(viewTitle("批次派發預覽", "逐案核對後確認；已存在者不會重複建立。", confirm),
      el("div", "stack", ...cards));
  } catch (error) {
    notices.replaceChildren(messageBox(error.message, "error"));
  }
}
```

- [ ] **Step 4: 語法檢查**

Run: `node --check web/app.js`
Expected: 無輸出、exit 0

- [ ] **Step 5: 提交**

```bash
git add web/app.js
git commit -m "feat: 工作台通知派發分頁與佇列頁"
```

### Task 8: 瀏覽器 E2E 與文件

**Files:**
- Modify: `tests/test_browser_e2e.py`
- Modify: `TEAM_HANDOFF.md`、`docs/architecture.md`、`docs/deployment.md`
- Test: E2E

- [ ] **Step 1: 擴充 E2E**

在現有流程「approver 簽發成功」之後加入：

```python
        # 8. operator：通知與派發 → 預覽 → 確認（檔案型 outbox，不觸外網）
        operator.reload()
        expect(operator.get_by_role("tab", name="通知與派發")).to_be_visible()
        operator.get_by_role("tab", name="通知與派發").click()
        expect(operator.get_by_text("預覽並派發")).to_be_visible()
        operator.get_by_role("button", name="預覽並派發").click()
        expect(operator.get_by_text("applicant@example.test")).to_be_visible()
        operator.get_by_role("button", name="確認派發").click()
        expect(operator.locator("#notices")).to_contain_text("已排入派發佇列")
        operator.reload()
        _open_demo_case(operator, expect)
        operator.get_by_role("tab", name="通知與派發").click()
        expect(operator.get_by_text("已寄出")).to_be_visible(timeout=15000)
        # 9. reviewer 不應看到派發分頁
        reviewer_page.reload()
        expect(reviewer_page.get_by_role("tab", name="通知與派發")).to_have_count(0)
```

同時 `live_server` fixture 的環境加入：

```python
        "GRANTFLOW_OUTBOX_DIR": str(workdir / "outbox"),
        "GRANTFLOW_WORKER": "1",          # conftest 預設關閉 worker，E2E 需顯式開啟
        "GRANTFLOW_WORKER_INTERVAL": "0.2",
```

- [ ] **Step 2: 跑 E2E**

Run: `$env:GRANTFLOW_E2E='1'; python -m pytest tests/test_browser_e2e.py -q; Remove-Item Env:GRANTFLOW_E2E`
Expected: `1 passed`

- [ ] **Step 3: 更新文件**

- `TEAM_HANDOFF.md` §1 表格加「通知派發」列、§5 加第 11 條設計約束、§7 風險加 SMTP 非恰好一次／outbox 權限、§8 勾 P1-07/P1-08 代碼側、§9 檔案地圖。
- `docs/architecture.md` Web 生命週期加 `notice_preview → notice_dispatch → worker → notifications/attempts`。
- `docs/deployment.md` 環境變數表加 `GRANTFLOW_NOTICE_TRANSPORT`／`_OUTBOUND`／`GRANTFLOW_SMTP_*`／`GRANTFLOW_NOTICE_FROM`／`GRANTFLOW_OUTBOX_DIR`／`GRANTFLOW_WORKER*`。

- [ ] **Step 4: 提交**

```bash
git add tests/test_browser_e2e.py TEAM_HANDOFF.md docs/architecture.md docs/deployment.md
git commit -m "test: 瀏覽器 E2E 覆蓋通知派發；docs 同步"
```

---

### Task 9: 獨立 worker 腳本與最終驗收

**Files:**
- Create: `scripts/notice_worker.py`
- Test: `tests/test_notice_api.py`（lifespan＋腳本 smoke）

**Interfaces:**
- Consumes: Task 2–4

- [ ] **Step 1: 寫失敗測試**

```python
def test_worker_script_imports_and_dry_runs(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "notice_worker", Path(__file__).resolve().parents[1] / "scripts" / "notice_worker.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    database = tmp_path / "cases.sqlite3"
    code = module.main(["--db", str(database), "--once", "--transport", "file",
                        "--outbox", str(tmp_path / "outbox")])
    assert code == 0
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python -m pytest tests/test_notice_api.py -q -k worker_script`
Expected: FAIL（檔案不存在）

- [ ] **Step 3: 實作腳本**

```python
#!/usr/bin/env python3
"""獨立通知 worker：讀取環境設定，處理佇列直到停止或 --once。"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from kkg.delivery import DeliveryWorker, process_due
from kkg.notice import select_transport
from kkg.serve import RuntimeConfig


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="GrantFlow 通知投遞 worker")
    parser.add_argument("--db", required=True)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--transport", choices=["file", "smtp"], default=None)
    parser.add_argument("--outbox", default=None)
    args = parser.parse_args(argv)
    env = dict(os.environ)
    if args.transport:
        env["GRANTFLOW_NOTICE_TRANSPORT"] = args.transport
    outbox = Path(args.outbox) if args.outbox else Path(args.db).parent / "outbox"
    runtime = RuntimeConfig.from_env()
    transport, _notes = select_transport(env, remote_access=runtime.remote_access,
                                         outbox_dir=outbox)
    from_address = env.get("GRANTFLOW_NOTICE_FROM", "")
    if args.once:
        process_due(Path(args.db), transport, from_address=from_address)
        return 0
    worker = DeliveryWorker(Path(args.db), transport, from_address=from_address)
    try:
        worker.run()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 4: 跑定向與全套**

Run: `python -m pytest tests/test_notice_api.py tests/test_notice.py tests/test_delivery_queue.py -q`
Then: `python -m pytest tests -q`
Expected: 定向全綠；全套在基線 244 上增加新測試且只剩已知 vault 失敗。

- [ ] **Step 5: 語言與 JS 檢查**

Run: `node --check web/app.js`
Run: `& '.\.venv\Scripts\python.exe' scripts/check_language.py`

- [ ] **Step 6: 提交**

```bash
git add scripts/notice_worker.py tests/test_notice_api.py
git commit -m "feat: 獨立通知 worker 腳本與最終驗收"
```

---

## Self-Review

- **Spec coverage：** 第 3 節架構→Task 3/4/6；第 4 節資料模型→Task 3；第 5 節狀態機→Task 3/4/5；第 6 節內容配置→Task 1；第 7 節 transport/worker→Task 2/4/9；第 8 節 API/權限→Task 6；第 9 節界面→Task 7；第 10 節測試驗收→各 Task＋Task 8/9；第 11 節風險→Task 8 文件。
- **Placeholder：** 掃描後未發現未完成段落；Task 7 的 `batchPreview` 已含完整程式碼與端點回傳格式。
- **型別一致：** `insert_notification` 回傳 `(dict, bool)`、`notice_dispatch` 回傳 `{"created", "notification"}`、`process_due` 回傳 `[{"notification_id","outcome","state"}]`，前後任務一致。
