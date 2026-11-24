"""通知持久佇列：兩張表、狀態轉移與 worker 所需查詢（P1-07/P1-08）。"""
from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .notice import DeliveryResult
from .storage import CaseStore

SCHEMA = ("""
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
)""", """
CREATE INDEX IF NOT EXISTS idx_notifications_case ON notifications(case_id)""", """
CREATE INDEX IF NOT EXISTS idx_notifications_state ON notifications(state)""", """
CREATE INDEX IF NOT EXISTS idx_notifications_due ON notifications(state, next_attempt_at)""", """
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
)""", """
CREATE INDEX IF NOT EXISTS idx_attempts_notification ON notification_attempts(notification_id)""",
)

COLUMNS = ("id", "case_id", "decision_at", "rule_version", "state", "recipients_json",
           "subject", "body", "body_hash", "idempotency_key", "attempts",
           "next_attempt_at", "last_error", "owner", "created_by", "created_at",
           "updated_at", "sent_at", "cancelled_reason")

# transport 允許回報的結果；其他值一律視為永久失敗（見 process_due）。
OUTCOMES = ("sent", "retryable", "permanent")


class MissingNotification(LookupError):
    """找不到通知記錄：與輸入驗證錯誤（ValueError）分開，API 層可據此回 404。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


TABLES = ("notifications", "notification_attempts")


def ensure_schema(connection: sqlite3.Connection) -> None:
    """建立通知佇列資料表；資料表齊備時只做一次讀取，不在讀取交易內執行 DDL。

    讀取路徑（list/find/count/due）都會呼叫本函式。若每次都執行 ``CREATE TABLE``，
    deferred 交易會在讀取途中升級為寫入，與另一條連線的寫入互斥時 SQLite 立刻回
    ``database is locked``（busy timeout 對「讀取交易升級」幫不上忙）。因此先查
    ``sqlite_master``，齊備即返回；缺表時才建表（啟動時由 ``create_app`` 在寫入
    交易內先建好，見 app.py）。

    逐句 execute（不用 executescript）：executescript 會先隱含提交呼叫端已開啟的
    交易，使後續寫入失去交易保護；逐句執行讓建表加入呼叫端的交易，回滾時一併復原。
    """
    found = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        f"AND name IN ({','.join('?' * len(TABLES))})", TABLES)}
    if found.issuperset(TABLES):
        return
    for statement in SCHEMA:
        connection.execute(statement)


def _row(row) -> dict:
    return dict(zip(COLUMNS, row))


def insert_notification(connection, *, case_id: str, decision_at: str, rule_version: str,
                        recipients: str, subject: str, body: str, body_hash: str,
                        idempotency_key: str, owner: str = "operator",
                        created_by: str = "") -> tuple[dict, bool]:
    """寫入一筆待寄通知；同一 idempotency_key 重複呼叫時回傳既有資料（不覆寫）。

    第二個回傳值表示是否為本次新建，呼叫端可據此避免重複紀錄稽核事件。
    """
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
    """以冪等鍵查找通知（寄送前重複觸發時的唯一防線）。"""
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


def _filters(states, case_id) -> tuple[str, list]:
    """組出共用的篩選子句；None 表示不篩選，空序列表示不合乎任何狀態。"""
    clauses, params = [], []
    if states is not None:
        clauses.append(f"state IN ({','.join('?' * len(states)) or 'NULL'})")
        params.extend(states)
    if case_id is not None:
        clauses.append("case_id = ?")
        params.append(case_id)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def list_notifications(connection, *, states=None, case_id=None,
                       limit=None, offset=0) -> list[dict]:
    """列出通知（新到舊）；states／case_id 為 None 時不篩選（空字串照常篩選）。"""
    ensure_schema(connection)
    where, params = _filters(states, case_id)
    query = f"SELECT {','.join(COLUMNS)} FROM notifications{where}"
    query += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
    params.extend([-1 if limit is None else limit, offset])
    return [_row(row) for row in connection.execute(query, params)]


def count_notifications(connection, *, states=None, case_id=None) -> int:
    """計算符合條件的通知數（與 list_notifications 共用篩選語意，供分頁用）。"""
    ensure_schema(connection)
    where, params = _filters(states, case_id)
    query = f"SELECT COUNT(*) FROM notifications{where}"
    return int(connection.execute(query, params).fetchone()[0])


def due_notifications(connection, now: str, limit: int = 20) -> list[dict]:
    """取出到期可寄的通知；從未排程者優先，其次依預定時間排序。"""
    ensure_schema(connection)
    rows = connection.execute(
        f"SELECT {','.join(COLUMNS)} FROM notifications "
        "WHERE state IN ('queued','retry_wait') AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
        "ORDER BY next_attempt_at IS NOT NULL, next_attempt_at LIMIT ?", (now, limit)).fetchall()
    return [_row(row) for row in rows]


def claim_notification(connection, notification_id: str, now: str) -> bool:
    """CAS 領取：只有首次的 queued/retry_wait 轉換會成功，避免重複寄送。"""
    cursor = connection.execute(
        "UPDATE notifications SET state='sending', updated_at=? "
        "WHERE id=? AND state IN ('queued','retry_wait')", (now, notification_id))
    return cursor.rowcount == 1


def record_attempt(connection, notification_id: str, *, attempt_no: int, transport: str,
                   started_at: str, finished_at: str, outcome: str,
                   detail: str = "", remote_ref: str = "") -> None:
    """保存單次寄送嘗試（成功與失敗皆留存，供稽核與退信追查）。"""
    connection.execute(
        "INSERT INTO notification_attempts VALUES (?,?,?,?,?,?,?,?,?)",
        (uuid.uuid4().hex, notification_id, attempt_no, transport, started_at,
         finished_at, outcome, detail, remote_ref))


def _update(connection, notification_id: str, allowed_states, **values) -> bool:
    """條件式狀態轉移（CAS）：只有目前狀態在 allowed_states 內才寫入，回傳是否成功。

    守衛可避免 worker 遲到的結果覆寫操作員已作的決定（例如取消後才寄出完成）。
    """
    values["updated_at"] = _now()
    assignments = ", ".join(f"{key}=?" for key in values)
    marks = ",".join("?" * len(allowed_states))
    cursor = connection.execute(
        f"UPDATE notifications SET {assignments} WHERE id=? AND state IN ({marks})",
        [*values.values(), notification_id, *allowed_states])
    return cursor.rowcount == 1


def mark_sent(connection, notification_id: str, *, sent_at: str, attempts: int,
              remote_ref: str = "") -> bool:
    """寄出成功（僅 sending 可轉）；remote_ref 為簽名預留：傳送憑證由呼叫端寫在
    notification_attempts 的 remote_ref 欄（Task 4 的 record_attempt），副本不落於
    notifications 表，避免兩處各存一份而失去一致性。"""
    return _update(connection, notification_id, ("sending",), state="sent",
                   sent_at=sent_at, attempts=attempts, next_attempt_at=None,
                   last_error=None)


def mark_retry(connection, notification_id: str, *, attempts: int,
               next_attempt_at: str, error: str) -> bool:
    """可重試失敗（僅 sending 可轉）；排定下次嘗試時間並保留錯誤摘要。"""
    return _update(connection, notification_id, ("sending",), state="retry_wait",
                   attempts=attempts, next_attempt_at=next_attempt_at,
                   last_error=error[:500])


def mark_dead(connection, notification_id: str, *, attempts: int, error: str) -> bool:
    """永久失敗或重試耗盡（僅 sending 可轉），保留待人工處理。"""
    return _update(connection, notification_id, ("sending",), state="dead",
                   attempts=attempts, last_error=error[:500])


def mark_cancelled(connection, notification_id: str, *, reason: str) -> bool:
    """操作員取消（僅尚未寄出的 queued／retry_wait 可轉）。"""
    return _update(connection, notification_id, ("queued", "retry_wait"),
                   state="cancelled", cancelled_reason=reason[:500])


def mark_bounced(connection, notification_id: str, *, note: str) -> bool:
    """退信回報（僅已寄出或已判死的通知可轉），保留退信說明待人工處理。"""
    return _update(connection, notification_id, ("sent", "dead"), state="bounced",
                   last_error=note[:500])


def requeue_notification(connection, notification_id: str, now: str) -> bool:
    """人工重新排入佇列（僅 dead／cancelled／bounced）：重設計數與錯誤，歷史留在嘗試表。

    bounced 也可重排：人工登記的退信必須可復原（更正收件人後重寄），否則該通知
    就永遠卡在退信狀態。attempts 歸零讓重排後的重試上限重新計算；已發生的嘗試
    紀錄仍完整保存在 notification_attempts，可稽核原寄送過程。
    """
    cursor = connection.execute(
        "UPDATE notifications SET state='queued', attempts=0, last_error=NULL, "
        "next_attempt_at=?, updated_at=? WHERE id=? AND state IN ('dead','cancelled','bounced')",
        (now, now, notification_id))
    return cursor.rowcount == 1


def stale_sending(connection, cutoff: str) -> list[dict]:
    """找出卡在 sending 超過期限的通知（worker 崩潰後由下一輪回收）。"""
    ensure_schema(connection)
    rows = connection.execute(
        f"SELECT {','.join(COLUMNS)} FROM notifications "
        "WHERE state='sending' AND updated_at <= ?", (cutoff,)).fetchall()
    return [_row(row) for row in rows]


def process_due(database: Path, transport, *, now: str | None = None,
                max_attempts: int = 5, backoff_base: int = 30, backoff_cap: int = 3600,
                send_timeout: int = 120, batch: int = 20, on_event=None,
                from_address: str = "") -> list[dict]:
    """處理一輪到期通知：回收逾時的 sending → CAS 領取 → 傳送 → 記錄結果。

    領取、嘗試紀錄與狀態轉移各是一個短交易，網絡呼叫落在交易之外：寄送可能長
    達數十秒，若含在交易內會讓 Web 端的寫入整段時間取不到鎖。代價是寄送途中
    崩潰會留下 sending，由下一輪的 stale_sending 回收：回收算一次嘗試（稽核列
    的 transport 為 reclaim、結果可能已寄出），耗盡 max_attempts 即判死。
    """
    moment = now or _now()
    store = CaseStore(database)
    results: list[dict] = []
    reclaim_events: list[tuple] = []
    note = "傳送中斷，可能已寄出"
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
        cutoff = (datetime.fromisoformat(moment) - timedelta(seconds=send_timeout)).isoformat()
        for stale in stale_sending(connection, cutoff):
            # 中斷的寄送仍算一次嘗試：留下稽核列，再依剩餘次數重試或判死。次數必須
            # 遞增（不可沿用原值），否則同一列中斷再多次也永遠到不了上限。
            attempts = stale["attempts"] + 1
            record_attempt(connection, stale["id"], attempt_no=attempts, transport="reclaim",
                           started_at=stale["updated_at"], finished_at=moment,
                           outcome="retryable", detail=note)
            if attempts >= max_attempts:
                mark_dead(connection, stale["id"], attempts=attempts, error=note)
                reclaim_events.append((stale["case_id"], "notice_dead",
                                       f"重試耗盡：{note}", stale["id"]))
            else:
                mark_retry(connection, stale["id"], attempts=attempts,
                           next_attempt_at=moment, error=note)
                reclaim_events.append((stale["case_id"], "notice_failed",
                                       f"第 {attempts} 次失敗，稍後重試。", stale["id"]))
        due = due_notifications(connection, moment, limit=batch)
    # 審計掛勾一律在交易提交後才呼叫：掛勾通常另開寫入交易（個案審計），若在
    # BEGIN IMMEDIATE 內呼叫，它會等待自己持有的鎖直到逾時。
    for event in reclaim_events:
        _emit(on_event, event)
    for notification in due:
        attempt_no = notification["attempts"] + 1
        with store.transaction(write=True) as connection:
            # 先領取再寄送：領取失敗（已被他人領走或已取消）即跳過這一列。
            if not claim_notification(connection, notification["id"], moment):
                continue
            case_id = notification["case_id"]
        started = _now()
        try:
            result: DeliveryResult = transport.send(notification, from_address)
        except Exception as exc:                 # transport 不得拋出；保守轉可重試
            result = DeliveryResult("retryable", f"transport 例外：{str(exc)[:180]}")
        finished = _now()
        outcome, detail = result.outcome, result.detail or ""
        if outcome not in OUTCOMES:
            # 未知結果大聲失敗：寧可判死交人工，也不默默重試（重送可能重複投遞）。
            outcome, detail = "permanent", f"未知的傳送結果：{outcome}。{detail}"
        with store.transaction(write=True) as connection:
            record_attempt(connection, notification["id"], attempt_no=attempt_no,
                           transport=getattr(transport, "name", "unknown"),
                           started_at=started, finished_at=finished,
                           outcome=outcome, detail=detail,
                           remote_ref=result.remote_ref)
            if outcome == "sent":
                mark_sent(connection, notification["id"], sent_at=finished,
                          attempts=attempt_no, remote_ref=result.remote_ref)
                action, message = "notice_sent", f"通知已寄出（{getattr(transport, 'name', '?')}）。"
            elif outcome == "permanent":
                mark_dead(connection, notification["id"], attempts=attempt_no,
                          error=detail or "永久失敗")
                action, message = "notice_dead", f"通知永久失敗：{detail[:200]}"
            elif attempt_no >= max_attempts:
                mark_dead(connection, notification["id"], attempts=attempt_no,
                          error=detail or "重試次數耗盡")
                action, message = "notice_dead", f"重試耗盡：{detail[:200]}"
            else:
                # 退避自本輪的邏輯時間起算（而非寄送完成時間）：排程只取決於
                # 嘗試次數與參數，不受單次寄送耗時影響，行為可預期亦可測試。
                delay = min(backoff_cap, backoff_base * (2 ** (attempt_no - 1)))
                retry_at = (datetime.fromisoformat(moment)
                            + timedelta(seconds=delay)).isoformat()
                mark_retry(connection, notification["id"], attempts=attempt_no,
                           next_attempt_at=retry_at, error=detail or "可重試錯誤")
                action, message = "notice_failed", f"第 {attempt_no} 次失敗，稍後重試。"
        _emit(on_event, (case_id, action, message, notification["id"]))
        results.append({"notification_id": notification["id"], "outcome": outcome,
                        "state": get_notification_safe(store, notification["id"])})
    return results


def _emit(on_event, event: tuple) -> None:
    """呼叫審計掛勾並吞掉其例外：狀態已提交，掛勾失敗不得拖累同輪其他通知。"""
    if not on_event:
        return
    try:
        on_event(*event)
    except Exception:
        return


def get_notification_safe(store: CaseStore, notification_id: str) -> dict:
    """讀回通知現況；列若已不存在（例如被清庫）回空字典，不讓 worker 因讀取而中斷。"""
    with store.transaction() as connection:
        return get_notification(connection, notification_id) or {}


class DeliveryWorker(threading.Thread):
    """背景 worker：每 interval 秒跑一輪 process_due，直到 stop() 被呼叫。

    停止旗標命名為 `_stop_event`：`Thread` 自己有私有方法 `_stop`，在 3.11／3.12
    的 `join()`／`is_alive()` 內會被呼叫，覆寫它會讓執行緒生命週期直接爆掉。
    """

    def __init__(self, database: Path, transport, *, interval: float = 2.0,
                 on_event=None, from_address: str = "", **limits):
        super().__init__(name="grantflow-notice-worker", daemon=True)
        self.database = Path(database)
        self.transport = transport
        self.interval = interval
        self.on_event = on_event
        self.from_address = from_address
        self.limits = limits
        self._stop_event = threading.Event()

    def run(self) -> None:
        # 單輪失敗（資料庫忙碌、審計寫入失敗等）只跳過該輪：worker 執行緒一旦
        # 因例外結束，通知佇列就再也不會前進，且外部無從得知。
        while not self._stop_event.wait(self.interval):
            try:
                process_due(self.database, self.transport, on_event=self.on_event,
                            from_address=self.from_address, **self.limits)
            except Exception:
                continue

    def stop(self) -> None:
        self._stop_event.set()
