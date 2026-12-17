"""審計哈希鏈：只追加的事件表、前序哈希、seal 與全鏈校驗。

企業信任階段要回答的問題是「事後能否自證記錄未被改動」，因此審計不放在
個案 JSON 的 ``audit`` 陣列（可被整份改寫），而是獨立、只追加的表：

- ``audit_events`` 以 ``seq`` 由 1 嚴格遞增；每行 ``prev_hash`` 指向前一行
  的 ``hash``，首行（創世）用 64 個 ``0``；
- ``hash`` 是整行欄位（含 ``seq``、``at`` 與 ``prev_hash``）以 JSON 規範化
  （鍵排序、無多餘空白、UTF-8 不轉義）後取 SHA-256，改動任一位元組都重算不符；
- ``audit_seals`` 記錄某一時刻最後一個 ``seq``／``hash``／前綴事件數，
  供日後證明「這段前綴當時已經存在」；
- ``verify`` 由 1 重算全鏈並核對每個 seal，指出第一個出錯的 ``seq``。

**可證明到哪裡，不可證明到哪裡**（規格 6.1／12 的落地說明）：

- 中間插入或刪除事件：必被發現。該位置之後的 ``prev_hash`` 接不上，``verify``
  在缺號或斷鏈處即回報 ``first_bad``。
- 改動任一既有事件的任何欄位（含 ``seq``、``at``）：必被發現，因整行參與哈希。
- **尾端截斷（刪掉最後幾行）留下的前綴本身是自洽的**：``verify`` 會判定鏈完好，
  只有覆蓋到被刪位置的 seal 才能證明「這裡當時更長」。因此定期 ``seal`` 是尾端
  截斷的唯一憑證；沒有 seal 覆蓋時，截斷無法被本模組發現。
- **seal 可以被刪**：``audit_seals`` 缺少一列時，``verify`` 只能回報
  ``seals_checked`` 下降，無從得知「應有幾枚章」。``sealed_at`` 不入哈希，只是
  說明性時間戳，不具證明力（證明力在 ``seq``／``hash``／``count``）。
- 因此本模組能證明「已有記錄未被改寫」，不能證明「沒有記錄被移除」；同庫存儲也
  擋不住擁有資料庫寫權限者重寫整條鏈（含刪章）。外部 WORM／SIEM 實時轉發、
  seal 的異地保存屬下一階段。

**事務前提**：``append``／``seal`` 必須在呼叫方已開啟的**寫**事務內執行
（``CaseStore.transaction(write=True)``，即 ``BEGIN IMMEDIATE``）。SQLite 的
單寫者鎖在取鎖那一刻就決定順序，故讀事務（deferred ``BEGIN``）內追加會在併發
寫者存在時以 ``sqlite3.OperationalError: database is locked`` **明確失敗**，而不是
悄悄排到別人後面造成亂序——這是刻意保留的失敗模式，上層應讓整個業務事務回滾。

本模組只做記錄與校驗：身份、授權與 HTTP 端點由 ``auth``／``access``／``app``
組合，這裡不重複實作安全規則。所有函式都在呼叫方既有事務內工作、**不自行
commit**——審計寫入失敗時必須連同業務寫入一起回滾，避免「有業務無審計」。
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

_SCENARIO_INDEXES = (
    # 登入路徑熱查詢：_last_success_region 按 (action, subject) 取最近一條；
    # 審計條數上萬後無索引即每次登入全表掃描（P2 性能加固）。
    "CREATE INDEX IF NOT EXISTS idx_audit_action_subject"
    " ON audit_events(action, subject)",
)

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


def _timestamp(value: object) -> str:
    """校驗並正規化時刻為 UTC ISO-8601；``None`` 取當前時間。

    只接受帶時區的 ISO-8601 字串（或 datetime 物件，取其 ISO 字串）：本地時間
    或裸 datetime 會令同一瞬間在不同機器上得到不同紀錄值，也會讓哈希無法重算，
    故一律以 ``ValueError`` 拒絕。接受後一律換算成 UTC 再入庫，令匯出的 JSONL
    只有一種寫法（``+08:00`` 與 ``Z`` 的同一瞬間存成同一個字串）。
    """
    if value is None:
        return _now()
    text = str(value).strip()
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"審計時刻必須是 ISO-8601 字串，收到 {text!r}。") from exc
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(f"審計時刻必須帶時區，避免本地時間進入哈希：{text!r}。")
    return moment.astimezone(timezone.utc).isoformat()


def _text(value: object) -> str:
    """統一存成字串：``None`` 存空字串，避免 NULL 與 "" 在哈希上歧義。"""
    return "" if value is None else str(value)


def _row(values: tuple) -> dict:
    return dict(zip(_EVENT_COLUMNS, values))


def ensure_schema(connection: sqlite3.Connection) -> None:
    """冪等建立審計表與查詢索引；只 execute，不提交呼叫方的事務。

    索引用 ``CREATE INDEX IF NOT EXISTS``：老庫首次升級後即可建成，
    重複呼叫不重做、不鎖表超過毫秒級。
    """
    for statement in _SCHEMA:
        connection.execute(statement)
    for statement in _SCENARIO_INDEXES:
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
    """在呼叫方**寫**事務內追加一格事件並回傳整行。

    讀取目前最後的 (seq, hash) 後寫入下一行。呼叫方須已開啟寫事務
    （``CaseStore.transaction(write=True)``，``BEGIN IMMEDIATE``）：讀事務內追
    加在併發寫者存在時會以 ``sqlite3.OperationalError: database is locked`` 失敗，
    而不是悄悄亂序。``at`` 須帶時區（見 ``_timestamp``）。
    ``detail`` 只接受已脫敏摘要，憑據、口令、正文不得寫入。
    """
    action = _text(action)
    if not action:
        raise ValueError("審計事件的 action 不可為空。")
    moment = _timestamp(at)
    ensure_schema(connection)
    seq, prev = _last(connection)
    row = {
        "seq": seq + 1,
        "at": moment,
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

    回傳 ``{ok, count, last_seq, first_bad, seals_checked}``。``first_bad`` 只會
    是 ``None``（完好）或 **≥ 1 的整數**（第一個異常位置：欄位被改＝該行 ``seq``；
    中間被刪＝缺號；seal 聲稱的前綴已不存在＝該 seal 的 ``seq``；非正序號一律
    歸為 1）。消費者必須以 ``first_bad is None`` 判斷，不可用真假值判斷。

    鏈已斷裂時不再核對 seals，故 ``seals_checked`` 為 0——那是「未檢查」，不是
    「seal 通過」。尾端截斷與缺章不在 ``first_bad`` 的偵測範圍（見模組說明）。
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
            first_bad = index if seq > index else max(seq, 1)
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
            return checked, max(seq, 1)  # first_bad 一律 ≥ 1
    return checked, None


def seal(connection: sqlite3.Connection, *, at: str | None = None) -> dict:
    """為目前最後一格蓋章（seq／hash／前綴事件數），回傳該 seal 列。

    以 ``seq`` 冪等：同一 ``seq`` 重複 seal 回傳既有列，不產生重複章
    （重跑遷移或端點被重送都安全）。空鏈也能蓋章（seq 0，供起點證明）。
    與 ``append`` 一樣須在呼叫方的**寫**事務內執行。``sealed_at`` 須帶時區
    （見 ``_timestamp``），但不入哈希，只是說明性時間戳。
    """
    ensure_schema(connection)
    seq, digest = _last(connection)
    existing = connection.execute(
        "SELECT seq, hash, count, sealed_at FROM audit_seals WHERE seq = ?", (seq,)).fetchone()
    if existing is not None:
        return {"seq": int(existing[0]), "hash": existing[1],
                "count": int(existing[2]), "sealed_at": existing[3]}
    sealed_at = _timestamp(at)
    connection.execute(
        "INSERT INTO audit_seals (seq, hash, count, sealed_at) VALUES (?, ?, ?, ?)",
        (seq, digest, seq, sealed_at),
    )
    return {"seq": seq, "hash": digest, "count": seq, "sealed_at": sealed_at}


def export_rows(connection: sqlite3.Connection, *, after_seq: int = 0,
                limit: int | None = None) -> list[dict]:
    """按 ``seq`` 升序導出事件列（JSONL 端點直接逐行序列化）。

    本函式**不設上限**：``limit=None`` 會一次取回全部事件。端點層（Task 6）
    必須自己夾一個上限（例如每頁 1000），否則大庫的導出請求會把整條鏈讀進記憶體。
    """
    ensure_schema(connection)
    query = _SELECT_EVENTS + " WHERE seq > ? ORDER BY seq"
    params: list = [int(after_seq)]
    if limit is not None:
        query += " LIMIT ?"
        params.append(max(0, int(limit)))
    return [_row(values) for values in connection.execute(query, params)]
