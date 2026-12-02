"""審計哈希鏈：只追加的事件表、前序哈希、seal 與全鏈校驗。

企業信任階段要回答的問題是「事後能否自證記錄未被改動」，因此審計不放在
個案 JSON 的 ``audit`` 陣列（可被整份改寫），而是獨立、只追加的表：

- ``audit_events`` 以 ``seq`` 由 1 嚴格遞增；每行 ``prev_hash`` 指向前一行
  的 ``hash``，首行（創世）用 64 個 ``0``，故任何一行的增刪都會斷鏈；
- ``hash`` 是整行欄位（含 ``seq``、``at`` 與 ``prev_hash``）以 JSON 規範化
  （鍵排序、無多餘空白、UTF-8 不轉義）後取 SHA-256；改動任一位元組都重算不符；
- ``audit_seals`` 記錄某一時刻最後一個 ``seq``／``hash``／前綴事件數，
  供日後證明「這段前綴當時已經存在」；
- ``verify`` 由 1 重算全鏈並核對每個 seal，指出第一個出錯的 ``seq``；

本模組只做記錄與校驗：身份、授權與 HTTP 端點由 ``auth``／``access``／``app``
組合，這裡不重複實作安全規則。所有函式都在呼叫方既有事務內工作、**不自行
commit**——審計寫入失敗時必須連同業務寫入一起回滾，避免「有業務無審計」。

限制：同庫存儲能證明未被改寫，卻不能阻止擁有資料庫寫權限者重寫整條鏈；
外部 WORM／SIEM 實時轉發屬下一階段。``audit_events`` 不提供 UPDATE／DELETE
介面，但校驗必須假設它們可能被繞過（例如直接改資料庫），故逐行重算。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone

# 創世前序哈希：首行之前「沒有事件」，用全 0 表示。
GENESIS_HASH = "0" * 64

_EVENT_COLUMNS = ("seq", "at", "actor_id", "actor_name", "action", "subject", "detail",
                  "request_id", "prev_hash", "hash")
# 參與哈希的欄位：整行除 hash 自身之外全部入帳，避免「只鎖部分欄位」的漏洞。
_HASH_FIELDS = ("seq", "at", "actor_id", "actor_name", "action", "subject", "detail",
                "request_id", "prev_hash")
_SELECT_EVENTS = "SELECT " + ", ".join(_EVENT_COLUMNS) + " FROM audit_events"

# 逐條 execute 建表：executescript 會先提交呼叫方的事務，破壞「審計與業務同一事務」。
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS audit_events (
        seq INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        actor_id TEXT,
        actor_name TEXT,
        action TEXT NOT NULL,
        subject TEXT,
        detail TEXT,
        request_id TEXT,
        prev_hash TEXT NOT NULL,
        hash TEXT NOT NULL UNIQUE
    )""",
    """CREATE TABLE IF NOT EXISTS audit_seals (
        seq INTEGER PRIMARY KEY,
        hash TEXT NOT NULL,
        count INTEGER NOT NULL,
        sealed_at TEXT NOT NULL
    )""",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: object) -> str:
    """統一存成字串：``None`` 存空字串，避免 NULL 與 "" 在哈希上歧義。"""
    return "" if value is None else str(value)


def _row(values: tuple) -> dict:
    return dict(zip(_EVENT_COLUMNS, values))


def ensure_schema(connection: sqlite3.Connection) -> None:
    """冪等建立審計表；只 execute，不提交呼叫方的事務。"""
    for statement in _SCHEMA:
        connection.execute(statement)


def event_hash(fields: dict) -> str:
    """依規格重算單一事件的哈希（供校驗、遷移與導出端點比對）。"""
    payload = {name: fields[name] for name in _HASH_FIELDS}
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _last(connection: sqlite3.Connection) -> tuple[int, str]:
    """讀取最後一格的 (seq, hash)；呼叫方已確保建表。"""
    row = connection.execute(
        "SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1").fetchone()
    return (0, GENESIS_HASH) if row is None else (int(row[0]), row[1])


def last_hash(connection: sqlite3.Connection) -> tuple[int, str]:
    """回傳 (最後 seq, 最後 hash)；空鏈為 (0, 創世哈希)。"""
    ensure_schema(connection)
    return _last(connection)


def append(connection: sqlite3.Connection, *, actor_id: str, actor_name: str, action: str,
           subject: str = "", detail: str = "", request_id: str = "",
           at: str | None = None) -> dict:
    """在呼叫方事務內追加一格事件並回傳整行。

    讀取目前最後的 (seq, hash) 後寫入下一行；``detail`` 只接受已脫敏摘要，
    憑據、口令、正文不得寫入。同一事務內並發追加由 SQLite 單寫者保證有序。
    """
    action = _text(action)
    if not action:
        raise ValueError("審計事件的 action 不可為空。")
    ensure_schema(connection)
    seq, prev = _last(connection)
    row = {
        "seq": seq + 1,
        "at": _text(at) or _now(),
        "actor_id": _text(actor_id),
        "actor_name": _text(actor_name),
        "action": action,
        "subject": _text(subject),
        "detail": _text(detail),
        "request_id": _text(request_id),
        "prev_hash": prev,
    }
    row["hash"] = event_hash(row)
    connection.execute(
        "INSERT INTO audit_events (" + ", ".join(_EVENT_COLUMNS) + ")"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        tuple(row[name] for name in _EVENT_COLUMNS),
    )
    return row


def verify(connection: sqlite3.Connection) -> dict:
    """由 seq 1 重算全鏈並核對 seals。

    回傳 ``{ok, count, last_seq, first_bad, seals_checked}``：``first_bad`` 是
    第一個與重算結果不符的 ``seq``（鏈被截斷時是缺號；seal 標記的前綴已不存在
    時是該 seal 聲稱的 ``seq``）。鏈已斷裂時不再核對 seals，故
    ``seals_checked`` 為 0——那是「未檢查」，不是「seal 通過」。
    """
    ensure_schema(connection)
    rows = [_row(values) for values in connection.execute(_SELECT_EVENTS + " ORDER BY seq")]
    count = len(rows)
    last_seq = int(rows[-1]["seq"]) if rows else 0

    first_bad: int | None = None
    prev = GENESIS_HASH
    for index, row in enumerate(rows, start=1):
        seq = int(row["seq"])
        if seq != index:  # 中間有列被刪除：缺號即第一個異常位置
            first_bad = index if seq > index else seq
            break
        if row["prev_hash"] != prev or event_hash(row) != row["hash"]:
            first_bad = seq
            break
        prev = row["hash"]

    seals_checked = 0
    if first_bad is None:
        seals_checked, first_bad = _verify_seals(connection, rows)
    return {"ok": first_bad is None, "count": count, "last_seq": last_seq,
            "first_bad": first_bad, "seals_checked": seals_checked}


def _verify_seals(connection: sqlite3.Connection, rows: list[dict]) -> tuple[int, int | None]:
    """每個 seal 必須對應一條自 1 起、內容未改的前綴；回傳 (已檢查數, 第一個異常)。"""
    chain = {int(row["seq"]): row["hash"] for row in rows}
    checked = 0
    for seq, digest, count in connection.execute(
            "SELECT seq, hash, count FROM audit_seals ORDER BY seq"):
        checked += 1
        seq = int(seq)
        # 事件由 1 起連續編號，故前綴事件數等於該 seq；seq 0 是「空鏈」創世 seal。
        expected_hash = GENESIS_HASH if seq <= 0 else chain.get(seq)
        if expected_hash is None or digest != expected_hash or int(count) != max(seq, 0):
            return checked, seq
    return checked, None


def seal(connection: sqlite3.Connection, *, at: str | None = None) -> dict:
    """為目前最後一格蓋章（seq／hash／前綴事件數），回傳該 seal 列。

    以 ``seq`` 冪等：同一 ``seq`` 重複 seal 回傳既有列，不產生重複章
    （重跑遷移或端點被重送都安全）。空鏈也能蓋章（seq 0，供起點證明）。
    """
    ensure_schema(connection)
    seq, digest = _last(connection)
    existing = connection.execute(
        "SELECT seq, hash, count, sealed_at FROM audit_seals WHERE seq = ?", (seq,)).fetchone()
    if existing is not None:
        return {"seq": int(existing[0]), "hash": existing[1],
                "count": int(existing[2]), "sealed_at": existing[3]}
    sealed_at = _text(at) or _now()
    connection.execute(
        "INSERT INTO audit_seals (seq, hash, count, sealed_at) VALUES (?, ?, ?, ?)",
        (seq, digest, seq, sealed_at),
    )
    return {"seq": seq, "hash": digest, "count": seq, "sealed_at": sealed_at}


def export_rows(connection: sqlite3.Connection, *, after_seq: int = 0,
                limit: int | None = None) -> list[dict]:
    """按 ``seq`` 升序導出事件列（JSONL 端點直接逐行序列化）。"""
    ensure_schema(connection)
    query = _SELECT_EVENTS + " WHERE seq > ? ORDER BY seq"
    params: list = [int(after_seq)]
    if limit is not None:
        query += " LIMIT ?"
        params.append(max(0, int(limit)))
    return [_row(values) for values in connection.execute(query, params)]
