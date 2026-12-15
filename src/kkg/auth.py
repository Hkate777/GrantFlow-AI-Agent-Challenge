"""機構身份的最小實現（P0-06）：本地帳戶 + HTTP Basic + 即時停用/撤銷。

設計邊界：
- 單一機構、本機演示級。正式部署應換 OIDC/SSO（審評 P0-06 的遠期形態），
  但「服務端身分、事件綁定、停用即時生效」這三個契約自本層起成立。
- 口令以 scrypt 加鹽存儲，數據庫洩露不等於口令洩露。
- 每次請求都重新校驗賬號狀態——停用即時生效，無需等待會話過期。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .program import PROGRAM_ID


SESSION_TTL_HOURS = 12
# 已驗證 Basic 憑據的短時快取：避免每請求重算 scrypt（約 27 ms/次）。
# 只保存憑據的哈希與服務端身份，不保存口令；停用帳號時立即清空。
BASIC_CACHE_TTL_SECONDS = 300

# 計劃層角色：全局角色只保留 admin（全權）與 audit（只讀）兩個跨計劃例外，
# 其餘一律以 `plan_members` 為準；全局角色僅作遷移與顯示兼容。
PLAN_ROLES = ("operator", "reviewer", "approver", "finance")

# 成員查詢一律帶上賬號公開資料，供管理界面直接展示（口令欄位絕不外洩）。
_SELECT_MEMBERS = (
    "SELECT m.plan_id, m.account_id, a.display_name, m.role, a.role AS global_role,"
    " a.disabled, m.granted_by, m.granted_at"
    " FROM plan_members m LEFT JOIN accounts a ON a.id = m.account_id")

# OIDC 查找可回傳的賬號欄位：刻意不含 salt／password_hash。
_PUBLIC_ACCOUNT_FIELDS = ("id", "display_name", "role", "disabled", "email",
                          "oidc_subject", "created_at")

# 逐條 execute 建表（與 audit.ensure_schema 一致）：executescript 會先提交呼叫方
# 的事務，破壞 Task 7「建表＋成員回填＋創世審計同一交易」的遷移契約。
_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS accounts (
        id TEXT PRIMARY KEY,
        display_name TEXT NOT NULL UNIQUE,
        role TEXT NOT NULL,
        salt TEXT NOT NULL,
        password_hash TEXT NOT NULL,
        disabled INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        email TEXT,
        oidc_subject TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS sessions (
        token TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        revoked INTEGER NOT NULL DEFAULT 0,
        created_ip_hash TEXT NOT NULL DEFAULT '',
        created_region TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS plan_members (
        plan_id TEXT NOT NULL,
        account_id TEXT NOT NULL,
        role TEXT NOT NULL,
        granted_by TEXT,
        granted_at TEXT,
        PRIMARY KEY (plan_id, account_id)
    )""",
    """CREATE TABLE IF NOT EXISTS app_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
)
# 一次性遷移標記：計劃成員回填只做一次，之後的撤銷才不會被下一次啟動還原。
_SEEDED_KEY = "plan_members_seeded"
# 唯一性只約束「已綁定」的主體：NULL 與空字串都代表未綁定，可有多個。
_INDEX_STATEMENTS = (
    "CREATE UNIQUE INDEX IF NOT EXISTS accounts_oidc_subject_unique"
    " ON accounts(oidc_subject)"
    " WHERE oidc_subject IS NOT NULL AND oidc_subject <> ''",
    "CREATE INDEX IF NOT EXISTS plan_members_account ON plan_members(account_id)",
)


class AuthError(Exception):
    """401：未認證或憑據無效。"""


class AccountDisabled(AuthError):
    """403：賬號已被停用。"""


class Forbidden(Exception):
    """403：已認證但角色不足（管理操作）。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
    """scrypt 加鹽哈希；返回 (salt_hex, hash_hex)。"""
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return salt.hex(), digest.hex()


def verify_password(password: str, salt_hex: str, hash_hex: str) -> bool:
    try:
        expected = bytes.fromhex(hash_hex)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex),
                                n=2 ** 14, r=8, p=1, dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def normalise_plan_ids(program_ids: Iterable[str]) -> list[str]:
    """正規化計劃清單：去空白、去重、保序，並套用 ``Program.PROGRAM_ID`` 格式。

    遷移與回填的輸入若含空白、非文字或非法編號，寧可早爆也不要寫入半套成員
    記錄，因此非清單（含單一字串，會被逐字迭代）與空白編號一律拒絕。
    """
    if program_ids is None or isinstance(program_ids, str):
        raise ValueError("program_ids 必須是計劃編號清單。")
    plans: list[str] = []
    for program_id in program_ids:
        if not isinstance(program_id, str) or not program_id.strip():
            raise ValueError("program_ids 含空白或非文字的計劃編號。")
        value = program_id.strip()
        if not PROGRAM_ID.fullmatch(value):
            raise ValueError(f"計劃編號格式無效：{value}。")
        if value not in plans:
            plans.append(value)
    return plans


def _public_account(row: sqlite3.Row) -> dict:
    """賬號的公開投影（不含口令材料），供 OIDC 查找等上層使用。"""
    return {key: row[key] for key in _PUBLIC_ACCOUNT_FIELDS}


@dataclass(frozen=True)
class Identity:
    """服務端身份：工作台事件的操作者以此為準，前端自填的 actor 僅作展示。"""
    account_id: str      # 用戶名（唯一，casefold）
    display_name: str
    role: str            # admin / operator / reviewer / finance / audit


class AuthStore:
    """賬戶與會話存儲（獨立 SQLite；停用即撤銷全部會話）。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._basic_cache: dict[str, tuple[Identity, float]] = {}
        self._basic_lock = threading.Lock()
        with self._connect() as connection:
            self.ensure_schema(connection)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def ensure_schema(connection: sqlite3.Connection) -> None:
        """冪等建立／升級表結構；只 ``execute``，不提交呼叫方的事務。

        對外公開給 Task 7 的遷移 CLI：規格要求「建表＋成員回填＋創世審計」同處
        一個交易，因此本函式不得使用 ``executescript``（它會隱式提交），也只在
        呼叫方尚未開啟交易時才自行 ``BEGIN IMMEDIATE``／``COMMIT``——補欄的
        「先查後改」需要寫鎖才不會與併發首次啟動互撞。
        """
        for statement in _SCHEMA_STATEMENTS:
            connection.execute(statement)
        owner = not connection.in_transaction
        if owner:
            connection.execute("BEGIN IMMEDIATE")
        try:
            # 舊庫升級：只補欄位、不重建表（重建會丟失口令哈希與會話記錄）。
            # 位置索引（row[1]）而非欄名：呼叫方連線未必設 Row factory（Task 7 的
            # 個案連線就是 tuple），本函式必須對兩者都成立。
            existing = {row[1] for row in connection.execute("PRAGMA table_info(accounts)")}
            for column in ("email", "oidc_subject"):
                if column in existing:
                    continue
                try:
                    connection.execute(f"ALTER TABLE accounts ADD COLUMN {column} TEXT")
                except sqlite3.OperationalError as exc:
                    # 併發首次啟動：另一寫者已補欄（SQLite 的 ALTER 沒有
                    # IF NOT EXISTS）。重查後繼續，其他錯誤照舊拋出。
                    if "duplicate column name" not in str(exc).lower():
                        raise
                    existing.add(column)
            # P0 登入 IP 留痕：Bearer 會話表只補哈希與地點標籤，明文永不入庫。
            session_columns = {row[1] for row in connection.execute("PRAGMA table_info(sessions)")}
            for column in ("created_ip_hash", "created_region"):
                if column in session_columns:
                    continue
                try:
                    connection.execute(
                        f"ALTER TABLE sessions ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" not in str(exc).lower():
                        raise
            for statement in _INDEX_STATEMENTS:
                connection.execute(statement)
            if owner:
                connection.execute("COMMIT")
        except BaseException:
            if owner and connection.in_transaction:
                connection.execute("ROLLBACK")
            raise

    # ---------- 賬戶管理 ----------

    def create_account(self, username: str, display_name: str, password: str,
                       role: str = "operator") -> Identity:
        account_id = username.strip().casefold()
        if not account_id or not isinstance(password, str) or len(password) < 4:
            raise ValueError("賬號不可留空，口令至少 4 個字元。")
        salt, digest = hash_password(password)
        with self._connect() as connection:
            self.ensure_schema(connection)
            connection.execute(
                "INSERT INTO accounts (id, display_name, role, salt, password_hash, disabled, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (account_id, display_name.strip() or account_id, role, salt, digest,
                 0, _now().isoformat(timespec="seconds")))
        return Identity(account_id, display_name.strip() or account_id, role)

    def set_disabled(self, username: str, *, disabled: bool = True) -> bool:
        """停用/恢復賬戶；停用即撤銷其全部會話（即時生效）。"""
        account_id = username.strip().casefold()
        with self._connect() as connection:
            self.ensure_schema(connection)
            cursor = connection.execute(
                "UPDATE accounts SET disabled=? WHERE id=?", (int(disabled), account_id))
            if disabled:
                connection.execute(
                    "UPDATE sessions SET revoked=1 WHERE account_id=?", (account_id,))
        # 停用即時生效：快取的 Basic 身份一併失效。
        with self._basic_lock:
            self._basic_cache.clear()
        return cursor.rowcount == 1

    def list_accounts(self) -> list[dict]:
        with self._connect() as connection:
            self.ensure_schema(connection)
            return [dict(row) for row in connection.execute(
                "SELECT id, display_name, role, disabled, created_at FROM accounts ORDER BY id")]

    def account_email(self, account_id: str) -> str:
        """回傳賬號已登記的電郵（僅供 OTP 收件），無／空回空字串。

        只讀 accounts.email，不回口令材料與其他個資；OTP 寄送端據此 fail-closed。
        """
        account_id = account_id.strip().casefold() if isinstance(account_id, str) else ""
        if not account_id:
            return ""
        with self._connect() as connection:
            self.ensure_schema(connection)
            row = connection.execute(
                "SELECT email FROM accounts WHERE id=?", (account_id,)).fetchone()
        email = row["email"] if row else None
        return email.strip() if isinstance(email, str) else ""

    def ensure_defaults(self, bootstrap_password: str | None = None, *, demo: bool = True) -> dict:
        """首次啟動建立賬戶。admin 口令來自環境或隨機；遠端部署（demo=False）
        絶不建立弱口令演示賬號，避免職責分離形同虛設。"""
        created: dict[str, str] = {}
        with self._connect() as connection:
            self.ensure_schema(connection)
            (count,) = connection.execute("SELECT COUNT(*) FROM accounts").fetchone()
        if count:
            if demo:
                self._ensure_reviewer2()   # 舊本機安裝補建第二評審（P1-04，冪等）
            return created
        admin_password = bootstrap_password or secrets.token_urlsafe(12)
        self.create_account("admin", "系統管理員", admin_password, role="admin")
        if demo:
            self.create_account("demo", "本機演示員", "demo", role="operator")
            self.create_account("reviewer_demo", "評審員（演示）", "demo", role="reviewer")
            self.create_account("reviewer2_demo", "評審乙（演示）", "demo", role="reviewer")
            self.create_account("approver_demo", "主管（演示）", "demo", role="approver")
            self.create_account("finance_demo", "財務（演示）", "demo", role="finance")
            created.update({"demo": "demo", "reviewer_demo": "demo", "reviewer2_demo": "demo",
                            "approver_demo": "demo", "finance_demo": "demo"})
        created["admin"] = admin_password
        return created

    def _ensure_reviewer2(self) -> None:
        """已存在的本機安裝補建第二個評審演示賬號（口令 demo）；已存在或遠端部署則不動。"""
        if any(account["id"] == "reviewer2_demo" for account in self.list_accounts()):
            return
        self.create_account("reviewer2_demo", "評審乙（演示）", "demo", role="reviewer")

    # ---------- 計劃成員 ----------

    def list_plan_members(self, plan_id: str) -> list[dict]:
        """列出某計劃成員；附上顯示名、全局角色與停用狀態，供管理界面與遷移核對。"""
        plan_id = plan_id.strip() if isinstance(plan_id, str) else ""
        if not plan_id:
            return []
        with self._connect() as connection:
            self.ensure_schema(connection)
            return [dict(row) for row in connection.execute(
                _SELECT_MEMBERS + " WHERE m.plan_id=? ORDER BY m.account_id", (plan_id,))]

    def plan_role(self, plan_id: str, account_id: str) -> str | None:
        """該賬號在該計劃的成員角色；非成員回 None（不涉及 admin/audit 例外）。"""
        plan_id = plan_id.strip() if isinstance(plan_id, str) else ""
        account_id = account_id.strip().casefold() if isinstance(account_id, str) else ""
        if not plan_id or not account_id:
            return None
        with self._connect() as connection:
            self.ensure_schema(connection)
            row = connection.execute(
                "SELECT role FROM plan_members WHERE plan_id=? AND account_id=?",
                (plan_id, account_id)).fetchone()
        return row["role"] if row else None

    def plan_roles(self, account_id: str) -> dict[str, str]:
        """該賬號的全部成員身份（plan_id → 成員角色），供可見計劃過濾使用。"""
        account_id = account_id.strip().casefold() if isinstance(account_id, str) else ""
        if not account_id:
            return {}
        with self._connect() as connection:
            self.ensure_schema(connection)
            return {row["plan_id"]: row["role"] for row in connection.execute(
                "SELECT plan_id, role FROM plan_members WHERE account_id=? ORDER BY plan_id",
                (account_id,))}

    def grant_plan_member(self, plan_id: str, account_id: str, role: str,
                          granted_by: str | None) -> dict:
        """授予／變更計劃成員角色；同一 (plan_id, account_id) 只保留一行。

        只接受四種計劃角色；admin／audit 是全局例外，不入成員表（避免「成員角色
        寫 admin」這種可繞過全局角色的提權路徑）。停用賬號不得新授予或改授。
        """
        plan_id = plan_id.strip() if isinstance(plan_id, str) else ""
        if not plan_id:
            raise ValueError("計劃編號不可留空。")
        if not PROGRAM_ID.fullmatch(plan_id):
            raise ValueError(f"計劃編號格式無效：{plan_id}。")
        if role not in PLAN_ROLES:
            raise ValueError(f"計劃角色無效：{role}（可用：{'/'.join(PLAN_ROLES)}）。")
        account_id = account_id.strip().casefold() if isinstance(account_id, str) else ""
        granted_by = (str(granted_by).strip() or None) if granted_by is not None else None
        with self._connect() as connection:
            self.ensure_schema(connection)
            account = connection.execute(
                "SELECT id, disabled FROM accounts WHERE id=?", (account_id,)).fetchone()
            if account is None:
                raise ValueError(f"賬號不存在：{account_id or '（空白）'}。")
            if account["disabled"]:
                raise ValueError(f"賬號已停用，無法授予計劃角色：{account_id}。")
            connection.execute(
                "INSERT INTO plan_members (plan_id, account_id, role, granted_by, granted_at)"
                " VALUES (?,?,?,?,?)"
                " ON CONFLICT(plan_id, account_id) DO UPDATE SET"
                " role=excluded.role, granted_by=excluded.granted_by,"
                " granted_at=excluded.granted_at",
                (plan_id, account_id, role, granted_by,
                 _now().isoformat(timespec="seconds")))
            row = connection.execute(
                _SELECT_MEMBERS + " WHERE m.plan_id=? AND m.account_id=?",
                (plan_id, account_id)).fetchone()
        return dict(row)

    def revoke_plan_member(self, plan_id: str, account_id: str) -> bool:
        """撤銷計劃成員；回傳是否確有一行被刪除（重複撤銷為 False）。"""
        plan_id = plan_id.strip() if isinstance(plan_id, str) else ""
        account_id = account_id.strip().casefold() if isinstance(account_id, str) else ""
        if not plan_id or not account_id:
            return False
        with self._connect() as connection:
            self.ensure_schema(connection)
            cursor = connection.execute(
                "DELETE FROM plan_members WHERE plan_id=? AND account_id=?",
                (plan_id, account_id))
        return cursor.rowcount == 1

    def ensure_plan_members(self, program_ids: Iterable[str], *,
                            connection: sqlite3.Connection | None = None,
                            dry_run: bool = False, once: bool = False,
                            force: bool = False) -> int:
        """遷移回填：把每個非 admin/audit 賬號按全局角色加入每個計劃。

        只補「尚不存在的 (計劃, 賬號)」；已存在的成員角色一律不動——否則重跑回填
        會把管理員收窄過的角色改回全局角色，等同悄悄擴權。回傳新增行數（dry_run
        時為「若執行會新增的行數」，不寫庫）。

        **``once`` 是啟動語義**（規格 §7 的「一次性遷移」）：只要 ``app_meta`` 已
        標記 ``plan_members_seeded``，或成員表已有任何一列，即視為此庫已完成遷移，
        直接回 0 且不寫庫。這解決「撤銷成員後重啟即復活」的 fail-open：
        ``DELETE /api/plans/{id}/members/{account}`` 沒有墓碑，若每次啟動都重新
        回填，撤銷只是暫時的。成員表非空即跳過，也讓升級既有安裝時不會把管理員
        收窄過的權限改回全局角色。

        ``force=True`` 供遷移 CLI（Task 7）明確重跑，忽略標記。
        ``connection`` 由呼叫方提供時沿用它、**不自行 BEGIN／COMMIT**。
        """
        plans = normalise_plan_ids(program_ids)
        if not plans:
            return 0
        once = once and not force
        if connection is not None:
            self.ensure_schema(connection)
            if once and self._migration_done(connection):
                return 0
            changed = self._backfill_memberships(connection, plans, dry_run=dry_run)
            if once and not dry_run:
                self._mark_seeded(connection)
            return changed
        with self._connect() as own:
            self.ensure_schema(own)
            if once and self._migration_done(own):
                return 0
            if dry_run:
                return len(self._pending_memberships(own, plans))
            own.execute("BEGIN IMMEDIATE")
            try:
                # 取得寫鎖後重讀標記：兩個 worker 同時首次啟動時，只有先取鎖者回填。
                if once and self._migration_done(own):
                    own.execute("ROLLBACK")
                    return 0
                changed = self._backfill_memberships(own, plans, dry_run=False)
                if once:
                    self._mark_seeded(own)
                own.execute("COMMIT")
            except BaseException:
                if own.in_transaction:
                    own.execute("ROLLBACK")
                raise
        return changed

    @staticmethod
    def _meta(connection: sqlite3.Connection, key: str) -> str | None:
        """讀取 ``app_meta`` 標記；位置索引（呼叫方連線未必設 Row factory）。"""
        row = connection.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def _migration_done(self, connection: sqlite3.Connection) -> bool:
        """此庫是否已完成計劃成員遷移（已標記，或成員表已有任何一列）。"""
        if self._meta(connection, _SEEDED_KEY):
            return True
        return connection.execute("SELECT 1 FROM plan_members LIMIT 1").fetchone() is not None

    @staticmethod
    def _mark_seeded(connection: sqlite3.Connection) -> None:
        """標記成員回填已完成（與插入同一交易，失敗即一併回滾）。"""
        connection.execute(
            "INSERT INTO app_meta (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_SEEDED_KEY, _now().isoformat(timespec="seconds")))

    def _backfill_memberships(self, connection: sqlite3.Connection, plans: Iterable[str],
                              *, dry_run: bool) -> int:
        """在呼叫方連線上補缺失成員；不自行提交，``dry_run`` 只計數。"""
        pending = self._pending_memberships(connection, plans)
        if dry_run or not pending:
            return len(pending)
        connection.executemany(
            "INSERT INTO plan_members (plan_id, account_id, role, granted_by, granted_at)"
            " VALUES (?,?,?,?,?)"
            " ON CONFLICT(plan_id, account_id) DO NOTHING",
            [(plan, account_id, role, "system", _now().isoformat(timespec="seconds"))
             for plan, account_id, role in pending])
        return len(pending)

    @staticmethod
    def _pending_memberships(connection: sqlite3.Connection,
                             plans: Iterable[str]) -> list[tuple[str, str, str]]:
        """尚不存在的 (計劃, 賬號, 角色) 三元組；admin/audit 等非計劃角色自動略過。

        以全局角色為候選角色（規格 §7 的遷移映射）；查詢在呼叫方事務內執行，
        確保「先查後寫」不會與併發寫者錯開。
        """
        accounts = [(row[0], row[1]) for row in connection.execute(
            "SELECT id, role FROM accounts ORDER BY id") if row[1] in PLAN_ROLES]
        existing = {(row[0], row[1]) for row in connection.execute(
            "SELECT plan_id, account_id FROM plan_members")}
        return [(plan, account_id, role)
                for plan in plans
                for account_id, role in accounts
                if (plan, account_id) not in existing]

    # ---------- OIDC 綁定 ----------

    def set_oidc_binding(self, account_id: str, *, oidc_subject: str | None = None,
                         email: str | None = None, force: bool = False) -> bool:
        """設定 OIDC 主體／電郵綁定；``None`` 表示不改動，空字串表示解除綁定。

        回傳賬號是否存在。已有非空主體的賬號改綁（含解除）須 ``force=True``：
        否則一次電郵改派就能把他人 OIDC 登入接到本賬號的成員身份上。主體有部分
        唯一索引，重複綁定同樣以 ``ValueError`` 明示（而非 ``sqlite3.IntegrityError``）。
        """
        account_id = account_id.strip().casefold() if isinstance(account_id, str) else ""
        if not account_id:
            return False
        if oidc_subject is not None and not isinstance(oidc_subject, str):
            raise ValueError("OIDC 主體必須是文字。")
        if email is not None and not isinstance(email, str):
            raise ValueError("電郵必須是文字。")
        requested_subject = oidc_subject.strip() if oidc_subject is not None else None
        assignments: list[str] = []
        values: list[str] = []
        if requested_subject is not None:
            assignments.append("oidc_subject=?")
            values.append(requested_subject)
        if email is not None:
            assignments.append("email=?")
            values.append(email.strip())
        with self._connect() as connection:
            self.ensure_schema(connection)
            account = connection.execute(
                "SELECT oidc_subject FROM accounts WHERE id=?", (account_id,)).fetchone()
            if account is None:
                return False
            current = (account["oidc_subject"] or "").strip()
            if (requested_subject is not None and current
                    and requested_subject != current and not force):
                raise ValueError(
                    f"賬號 {account_id} 已綁定其他 OIDC 主體，改綁須明確 force。")
            if not assignments:
                return True
            try:
                cursor = connection.execute(
                    f"UPDATE accounts SET {', '.join(assignments)} WHERE id=?",
                    (*values, account_id))
            except sqlite3.IntegrityError as exc:
                raise ValueError("此 OIDC 主體已綁定其他賬號。") from exc
        return cursor.rowcount == 1

    def find_by_oidc(self, subject: str | None = None,
                     email: str | None = None) -> dict | None:
        """按主體優先、其次電郵（casefold）查找已啟用賬號；查無／停用／歧義回 None。

        主體是權威綁定：一旦命中（即使已停用）即定案，不改走電郵，避免「停用賬號
        被另一個同電郵賬號接管」的歧義。電郵匹配不分大小寫（Unicode 亦適用）；
        同一電郵命中多個賬號時一律拒絕——猜錯一個就等於把登入接到別人身上。
        """
        subject = subject.strip() if isinstance(subject, str) and subject.strip() else None
        email = email.strip() if isinstance(email, str) and email.strip() else None
        if not subject and not email:
            return None
        with self._connect() as connection:
            self.ensure_schema(connection)
            if subject:
                row = connection.execute(
                    "SELECT * FROM accounts WHERE oidc_subject=?", (subject,)).fetchone()
                if row is not None:
                    return None if row["disabled"] else _public_account(row)
            if email:
                wanted = email.casefold()
                matches = [row for row in connection.execute(
                    "SELECT * FROM accounts WHERE email IS NOT NULL AND email <> ''")
                    if row["email"].strip().casefold() == wanted]
                if len(matches) != 1:
                    return None
                return None if matches[0]["disabled"] else _public_account(matches[0])
        return None

    # ---------- 認證 ----------

    def _identity(self, row: sqlite3.Row) -> Identity:
        return Identity(row["id"], row["display_name"], row["role"])

    def identity_for_account(self, account_id: str) -> Identity | None:
        """由會話綁定的賬號解出身份；賬號不存在或已停用回 ``None``。

        Web 會話只保存 account_id，每次請求都經此重新校驗，停用／刪號即時生效。
        """
        wanted = account_id.strip().casefold() if isinstance(account_id, str) else ""
        if not wanted:
            return None
        with self._connect() as connection:
            self.ensure_schema(connection)
            row = connection.execute(
                "SELECT * FROM accounts WHERE id=?", (wanted,)).fetchone()
        if row is None or row["disabled"]:
            return None
        return self._identity(row)

    def verify_login(self, username: str, password: str) -> Identity:
        account_id = username.strip().casefold()
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        if row is None or not verify_password(password, row["salt"], row["password_hash"]):
            raise AuthError("賬號或口令無效。")
        if row["disabled"]:
            raise AccountDisabled("賬號已停用，請聯絡管理員。")
        return self._identity(row)

    def create_session(self, identity: Identity, *, ip_hash: str = "",
                       region: str = "") -> str:
        """建立 Bearer 會話。``ip_hash``／``region`` 只接受已脫敏值，不明文存 IP。"""
        if not isinstance(ip_hash, str) or not isinstance(region, str):
            raise ValueError("ip_hash／region 必須是文字。")
        token = secrets.token_urlsafe(32)
        expires = (_now() + timedelta(hours=SESSION_TTL_HOURS)).isoformat(timespec="seconds")
        with self._connect() as connection:
            self.ensure_schema(connection)
            connection.execute(
                "INSERT INTO sessions (token, account_id, created_at, expires_at, revoked,"
                " created_ip_hash, created_region) VALUES (?,?,?,?,0,?,?)",
                (token, identity.account_id, _now().isoformat(timespec="seconds"), expires,
                 ip_hash, region))
        return token

    def revoke_session(self, token: str) -> bool:
        """撤銷單一會話（登出）；回傳是否找到並撤銷。冪等：已撤銷仍回 True。"""
        token = (token or "").strip()
        if not token:
            return False
        with self._connect() as connection:
            self.ensure_schema(connection)
            cursor = connection.execute(
                "UPDATE sessions SET revoked=1 WHERE token=?", (token,))
        return cursor.rowcount == 1

    def identity_from_token(self, token: str) -> Identity:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone()
            account = (connection.execute("SELECT * FROM accounts WHERE id=?", (row["account_id"],))
                       .fetchone() if row else None)
        if row is None or row["revoked"]:
            raise AuthError("會話已失效，請重新登入。")
        if datetime.fromisoformat(row["expires_at"]) < _now():
            raise AuthError("會話已過期，請重新登入。")
        if account is None or account["disabled"]:
            raise AccountDisabled("賬號已停用，請聯絡管理員。")
        return self._identity(account)

    def identity_from_basic(self, authorization: str | None) -> Identity:
        """解析 HTTP Basic 憑據；短時快取已驗證身份，停用時由 set_disabled 清空。"""
        import base64
        if not authorization or not authorization.lower().startswith("basic "):
            raise AuthError("請先登入。")
        # 快取鍵是憑據的 SHA-256，不保存口令明文；命中後仍受停用清空與 TTL 約束。
        key = hashlib.sha256(authorization.encode("utf-8")).hexdigest()
        now = time.monotonic()
        with self._basic_lock:
            cached = self._basic_cache.get(key)
            if cached and cached[1] > now:
                return cached[0]
        try:
            decoded = base64.b64decode(authorization.split(" ", 1)[1].strip()).decode("utf-8")
            username, _, password = decoded.partition(":")
        except (ValueError, UnicodeError) as exc:
            raise AuthError("認證憑據格式無效。") from exc
        identity = self.verify_login(username, password)
        with self._basic_lock:
            self._basic_cache[key] = (identity, now + BASIC_CACHE_TTL_SECONDS)
        return identity

    def identity_from_header(self, authorization: str | None) -> Identity:
        """Bearer 會話優先，其次 Basic；無憑據即 401。"""
        if authorization and authorization.lower().startswith("bearer "):
            return self.identity_from_token(authorization.split(" ", 1)[1].strip())
        return self.identity_from_basic(authorization)
