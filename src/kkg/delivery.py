"""通知持久佇列：兩張表、狀態轉移與 worker 所需查詢（P1-07/P1-08）。"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone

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


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_schema(connection: sqlite3.Connection) -> None:
    """建立通知佇列資料表；每次呼叫皆為冪等，可安全用於既有資料庫。

    逐句 execute（不用 executescript）：executescript 會先隱含提交呼叫端已開啟的
    交易，使後續寫入失去交易保護；逐句執行讓建表加入呼叫端的交易，回滾時一併復原。
    """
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
    """人工重新排入佇列（僅 dead／cancelled）：重設計數與錯誤，歷史留在嘗試表。

    attempts 歸零讓重排後的重試上限重新計算；已發生的嘗試紀錄仍完整保存在
    notification_attempts，可稽核原寄送過程。
    """
    cursor = connection.execute(
        "UPDATE notifications SET state='queued', attempts=0, last_error=NULL, "
        "next_attempt_at=?, updated_at=? WHERE id=? AND state IN ('dead','cancelled')",
        (now, now, notification_id))
    return cursor.rowcount == 1


def stale_sending(connection, cutoff: str) -> list[dict]:
    """找出卡在 sending 超過期限的通知（worker 崩潰後由下一輪回收）。"""
    ensure_schema(connection)
    rows = connection.execute(
        f"SELECT {','.join(COLUMNS)} FROM notifications "
        "WHERE state='sending' AND updated_at <= ?", (cutoff,)).fetchall()
    return [_row(row) for row in rows]
