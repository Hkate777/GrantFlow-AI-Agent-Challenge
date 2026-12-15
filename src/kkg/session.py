"""Web 會話的存儲層：隨機 token、SHA-256 入庫、絕對／閒置過期、CSRF 比對。

設計邊界（規格 §4.2／§10）：

- 本模組只產生與查詢會話，不碰 HTTP：Cookie 名稱、HttpOnly／Secure／SameSite
  等屬性由 ``app`` 設定，避免同一套安全規則在兩處各寫一遍。
- 原始 token 只在 ``create`` 回傳一次；庫中只存 SHA-256，資料庫洩露不等於
  會話可被直接使用。
- 每次 ``resolve`` 都重新檢查撤銷與過期；閒置期限隨活動滑動，絕對期限永不延長。
- 會話查詢本身不判斷賬號狀態（避免與 auth 表耦合）；組合守衛
  ``identity_from_session`` 再經 ``AuthStore.identity_for_account`` 校驗，
  停用即時生效；停用／改角色路徑另呼叫 ``revoke_account_sessions``。
- 所有時間以帶時區的 UTC ISO-8601 字串入庫；``now`` 可注入以利測試。
- 錯誤訊息與日誌不含 token／CSRF 值；CSRF 比較一律 ``hmac.compare_digest``。
- **交易邊界**：本存儲用自己的 autocommit 連線（與 ``AuthStore`` 同庫但不同連線），
  無法加入呼叫方已開啟的交易。Task 5 的登入流程必須自行處理順序／補償：建立
  會話後若審計寫入失敗，應立即 ``revoke`` 該 token；或接受「先建會話、後寫審計」
  在審計失敗時留下短命會話（不影響授權，但留痕缺一筆）。
- ``resolve`` 預設不回傳 ``token_hash``／``csrf_secret``；只有需要比對 CSRF 的
  上層才傳 ``include_secrets=True``。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:       # 只為型別；auth 不反向依賴 session，不會循環匯入。
    from kkg.auth import AuthStore, Identity

TOKEN_BYTES = 32          # urlsafe token 的隨機位元組數
CSRF_BYTES = 32
DEFAULT_TTL_HOURS = 12    # 絕對期限：自建立起算，不隨活動延長
DEFAULT_IDLE_HOURS = 8    # 閒置期限：自最後活動起算

# 逐條 execute 建表（不用 executescript）：與 auth／audit 一致，且升級欄位時
# 不會因為腳本隱式提交而打斷呼叫方可能已有的事務。
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS web_sessions (
        token_hash TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        revoked INTEGER NOT NULL DEFAULT 0,
        csrf_secret TEXT NOT NULL,
        idle_expires_at TEXT,
        created_ip_hash TEXT NOT NULL DEFAULT '',
        created_region TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS web_sessions_account ON web_sessions(account_id)",
    "CREATE INDEX IF NOT EXISTS web_sessions_expires ON web_sessions(expires_at)",
)

# 舊庫升級只補欄位、不重建表（重建會丟失既有會話）。
_UPGRADE_COLUMNS = {
    "last_seen": "TEXT NOT NULL DEFAULT ''",
    "csrf_secret": "TEXT NOT NULL DEFAULT ''",
    "idle_expires_at": "TEXT",
    # P0 登入 IP 留痕：只存哈希與地點標籤，明文 IP 永不入庫。
    "created_ip_hash": "TEXT NOT NULL DEFAULT ''",
    "created_region": "TEXT NOT NULL DEFAULT ''",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _moment(value: datetime | str | None) -> datetime:
    """校驗並正規化時刻為 UTC；``None`` 取當前時間。

    只接受帶時區的 datetime／ISO-8601，避免裸本地時間在不同機器上指向不同瞬間。
    """
    if value is None:
        return _utc_now()
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value.strip())
        except ValueError as exc:
            raise ValueError(f"會話時刻必須是 ISO-8601，收到 {value!r}。") from exc
    else:
        raise ValueError("會話時刻必須是 datetime 或 ISO-8601 字串。")
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(f"會話時刻必須帶時區，避免本地時間入庫：{value!r}。")
    return moment.astimezone(timezone.utc)


def _stamp(moment: datetime) -> str:
    """入庫格式：UTC ISO-8601（保留微秒，避免邊界被截斷影響過期判斷）。"""
    return moment.astimezone(timezone.utc).isoformat()


def _parse_stamp(value: object) -> datetime | None:
    """解析庫中時刻；缺值或壞值回 ``None``（由呼叫方決定失敗方向）。"""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if moment.tzinfo is None or moment.utcoffset() is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _token_hash(token: object) -> str | None:
    """token → SHA-256 hex；非文字或空值回 ``None``（查無此會話）。"""
    if not isinstance(token, str) or not token:
        return None
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _account_id(account_id: object) -> str | None:
    """賬號識別正規化：去空白並 casefold（與 ``AuthStore`` 的存法一致）。"""
    if not isinstance(account_id, str) or not account_id.strip():
        return None
    return account_id.strip().casefold()


def _hours(value: object, name: str) -> timedelta:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"{name} 必須是正數。")
    return timedelta(hours=float(value))


def _projection(row: sqlite3.Row, include_secrets: bool) -> dict:
    """會話的對外投影：預設不含 token 哈希與 CSRF secret。"""
    data = dict(row)
    if not include_secrets:
        data.pop("token_hash", None)
        data.pop("csrf_secret", None)
    return data


class WebSessionStore:
    """Web 會話存儲（與 ``AuthStore`` 共用同一個 auth.sqlite3，但獨立連線）。

    Schema 只在建構時建立／升級；後續讀寫沿用自己的 autocommit 連線，**不加入**
    呼叫方的交易。需要與審計同事務的上層，應自行在失敗時撤銷剛建立的會話。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        with self._connect() as connection:
            self._ensure_schema(connection)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _ensure_schema(connection: sqlite3.Connection) -> None:
        """冪等建立／升級 ``web_sessions``；只 execute，不提交呼叫方事務。"""
        for statement in _SCHEMA:
            connection.execute(statement)
        existing = {row["name"] for row in connection.execute(
            "PRAGMA table_info(web_sessions)")}
        upgraded = False
        for column, definition in _UPGRADE_COLUMNS.items():
            if column not in existing:
                connection.execute(
                    f"ALTER TABLE web_sessions ADD COLUMN {column} {definition}")
                upgraded = True
        if upgraded:
            # 只在真的補過欄位時回填一次，避免每次請求都做無謂的寫入：
            # 缺 last_seen 以建立時間代替；缺 idle 期限則只受絕對期限約束。
            connection.execute(
                "UPDATE web_sessions SET last_seen=created_at"
                " WHERE last_seen IS NULL OR last_seen=''")
            connection.execute(
                "UPDATE web_sessions SET idle_expires_at=expires_at"
                " WHERE idle_expires_at IS NULL OR idle_expires_at=''")

    def create(self, account_id: str, *, ttl_hours: float = DEFAULT_TTL_HOURS,
               idle_hours: float = DEFAULT_IDLE_HOURS, csrf_secret: str | None = None,
               now: datetime | str | None = None, ip_hash: str = "",
               region: str = "") -> dict:
        """建立會話；回傳 ``{token, csrf, expires_at}``，原始 token 僅此一次。

        庫中只寫入 token 的 SHA-256。``csrf_secret`` 省略時隨機產生；呼叫方若
        自行持有（例如由登入流程生成）可傳入，但不得為空字串。``ip_hash``／
        ``region`` 為 P0 登入留痕：只接受已脫敏的摘要與地點標籤，明文 IP 由
        上層在呼叫前丟棄，本層不碰原始地址。
        """
        account = _account_id(account_id)
        if account is None:
            raise ValueError("會話必須綁定非空賬號。")
        if not isinstance(ip_hash, str) or not isinstance(region, str):
            raise ValueError("ip_hash／region 必須是文字。")
        ttl = _hours(ttl_hours, "ttl_hours")
        idle = _hours(idle_hours, "idle_hours")
        if csrf_secret is not None and (not isinstance(csrf_secret, str)
                                        or not csrf_secret):
            raise ValueError("csrf_secret 必須是非空文字。")
        moment = _moment(now)
        token = secrets.token_urlsafe(TOKEN_BYTES)
        csrf = csrf_secret or secrets.token_urlsafe(CSRF_BYTES)
        expires_at = moment + ttl
        idle_expires_at = min(moment + idle, expires_at)
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO web_sessions"
                " (token_hash, account_id, created_at, expires_at, last_seen,"
                "  revoked, csrf_secret, idle_expires_at, created_ip_hash, created_region)"
                " VALUES (?,?,?,?,?,0,?,?,?,?)",
                (_token_hash(token), account, _stamp(moment), _stamp(expires_at),
                 _stamp(moment), csrf, _stamp(idle_expires_at), ip_hash, region))
        return {"token": token, "csrf": csrf, "expires_at": _stamp(expires_at)}

    def resolve(self, token: object, *, now: datetime | str | None = None,
                touch: bool = True, include_secrets: bool = False) -> dict | None:
        """查詢有效會話；無效（未知／已撤銷／過期）回 ``None``。

        ``touch=True``（預設）在有效時把 ``last_seen`` 與閒置期限順延，但閒置
        期限不會越過絕對期限；``touch=False`` 供只讀校驗使用。預設回傳的投影
        不含 ``token_hash``／``csrf_secret``；需要比對 CSRF 的上層才傳
        ``include_secrets=True``。
        """
        token_hash = _token_hash(token)
        if token_hash is None:
            return None
        moment = _moment(now)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM web_sessions WHERE token_hash=?", (token_hash,)).fetchone()
            if row is None or row["revoked"]:
                return None
            expires_at = _parse_stamp(row["expires_at"])
            idle_expires_at = _parse_stamp(row["idle_expires_at"]) or expires_at
            # 壞掉或缺失的絕對期限一律視為失效（fail closed）。
            if expires_at is None or moment >= expires_at:
                return None
            if idle_expires_at is not None and moment >= idle_expires_at:
                return None
            if touch:
                window = self._idle_window(row, expires_at)
                new_idle = min(moment + window, expires_at)
                connection.execute(
                    "UPDATE web_sessions SET last_seen=?, idle_expires_at=?"
                    " WHERE token_hash=?",
                    (_stamp(moment), _stamp(new_idle), token_hash))
                row = connection.execute(
                    "SELECT * FROM web_sessions WHERE token_hash=?",
                    (token_hash,)).fetchone()
        return _projection(row, include_secrets) if row is not None else None

    @staticmethod
    def _idle_window(row: sqlite3.Row, expires_at: datetime | None) -> timedelta:
        """由既有行推回閒置視窗長度（``idle_expires_at - last_seen``）。

        會話表只需存兩個期限，不必再存一份 ``idle_hours``；建立後每次觸碰都讓
        ``idle_expires_at = last_seen + 視窗`` 成立，故差值即視窗。舊行缺值時退
        回絕對期限（沒有閒置限制）或預設 8 小時。
        """
        last_seen = _parse_stamp(row["last_seen"])
        idle_at = _parse_stamp(row["idle_expires_at"])
        if idle_at is not None and last_seen is not None and idle_at > last_seen:
            return idle_at - last_seen
        created_at = _parse_stamp(row["created_at"])
        if expires_at is not None and created_at is not None and expires_at > created_at:
            return expires_at - created_at
        return timedelta(hours=DEFAULT_IDLE_HOURS)

    def touch(self, token: object, *, now: datetime | str | None = None) -> dict | None:
        """只續期（``resolve(..., touch=True)`` 的同義入口）。"""
        return self.resolve(token, now=now, touch=True)

    def revoke(self, token: object) -> bool:
        """撤銷單一會話；回傳是否確有一行由未撤銷轉為撤銷（重複撤銷為 False）。"""
        token_hash = _token_hash(token)
        if token_hash is None:
            return False
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE web_sessions SET revoked=1"
                " WHERE token_hash=? AND revoked=0", (token_hash,))
        return cursor.rowcount == 1

    def revoke_account(self, account_id: str) -> int:
        """撤銷某賬號的全部未撤銷會話；回傳被撤銷的行數（停用／改角色時使用）。"""
        account = _account_id(account_id)
        if account is None:
            return 0
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE web_sessions SET revoked=1"
                " WHERE account_id=? AND revoked=0", (account,))
        return cursor.rowcount

    def purge_expired(self, *, now: datetime | str | None = None) -> int:
        """刪除已撤銷、絕對過期與閒置過期的會話；回傳刪除行數。

        以單一 SQL ``DELETE`` 完成；庫中時刻是本模組寫入的 UTC ISO-8601 同格式
        字串，字典序即時間序。``datetime(...) IS NULL`` 額外把壞值視為過期
        （fail closed），不讓畸形時間戳永久留在表內。
        """
        stamp = _stamp(_moment(now))
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM web_sessions"
                " WHERE revoked<>0"
                "    OR expires_at IS NULL"
                "    OR datetime(expires_at) IS NULL"
                "    OR expires_at <= ?"
                "    OR (idle_expires_at IS NOT NULL"
                "        AND (datetime(idle_expires_at) IS NULL"
                "             OR idle_expires_at <= ?))",
                (stamp, stamp))
        return cursor.rowcount

    @staticmethod
    def csrf_matches(expected: str, provided: str) -> bool:
        """CSRF 雙提交比對：型別不符、空值或不等一律 False，比較為常數時間。"""
        if not isinstance(expected, str) or not isinstance(provided, str):
            return False
        if not expected or not provided:
            return False
        return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))


def identity_from_session(raw_token: object, sessions: WebSessionStore,
                          auth_store: AuthStore, *, now: datetime | str | None = None
                          ) -> Identity | None:
    """Cookie 會話的組合守衛：有效會話 → 啟用中的服務端身份。

    這是 Task 5 的 Cookie 認證應呼叫的入口（而非只呼叫 ``resolve``）：
    ``resolve`` 只證明 token 本身有效；本函式再經 ``identity_for_account``
    重新校驗賬號存在且未停用，令停用／刪號即時生效。未知、已撤銷、絕對或
    閒置過期、賬號停用一律回 ``None``。``now`` 供測試注入。
    """
    row = sessions.resolve(raw_token, now=now, touch=True)
    if row is None:
        return None
    return auth_store.identity_for_account(row["account_id"])


def revoke_account_sessions(account_id: str, sessions: WebSessionStore) -> int:
    """停用賬號／變更角色時的會話撤銷入口；回傳撤銷行數。

    與 ``identity_from_session`` 成對使用：前者令現有會話立即失效，後者確保
    即使漏撤銷也無法以停用賬號取得身份。Task 5 的 disable／role-change 路徑
    應呼叫本函式（``AuthStore.set_disabled`` 不直接碰會話表）。
    """
    return sessions.revoke_account(account_id)
