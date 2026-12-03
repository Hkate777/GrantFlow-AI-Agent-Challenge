"""計劃成員授權（規格 §5）：每計劃角色判定、可見計劃與遷移回填。

全局角色回答「這個人在機構裡做什麼」；本模組回答「他在哪個計劃裡做什麼」：

- ``admin``：全部啟用計劃全權；
- 全局 ``audit``：全部啟用計劃**只讀**；
- 其他賬號：只看 ``plan_members`` 的成員角色，全局角色僅作顯示與遷移兼容。

三條容易寫錯的邊界，在此模組一次講清：

1. **未配置的計劃一律拒絕**（含 admin）。授權只能對「存在的計劃」成立，
   否則計劃設定移除後舊成員記錄會繼續放行。
2. **成員角色必須落在白名單內**才生效。``plan_members.role`` 在資料庫層沒有
   CHECK 約束，故髒資料（例如直接寫入的 ``role='admin'``）一律視同無授權：
   寧可拒絕，也不 fail-open 成提權。
3. **``audit`` 的只讀不是「角色清單包含 audit」**：寫入檢查（``read=False``）
   必須拒絕，即使呼叫方誤傳了 ``("audit",)`` 也不會通過；只有讀取檢查
   （``read=True``／``can_read``／``require_read``）才放行。反之，成員在讀取
   檢查下可讀本計劃，但寫入仍須命中指定角色。

本模組不寫審計、不處理 HTTP：越權事件由呼叫方（``app``）在捕捉 ``Forbidden``
後記帳，避免授權判定與審計寫入互相牽扯（也讓判定可被單獨測試）。
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from .auth import PLAN_ROLES, AuthStore, Forbidden, Identity, normalise_plan_ids
from .program import Program

ADMIN = "admin"
AUDIT = "audit"


class AccessControl:
    """以 ``AuthStore`` 的成員表＋全局角色判定每個計劃的有效角色。

    ``programs`` 只是建立當下的快照；計劃設定熱載入後必須重建 ``AccessControl``，
    否則新增／移除的計劃不會反映在授權判定與可見清單上。
    """

    def __init__(self, store: AuthStore, programs: dict[str, Program]):
        self.store = store
        # 拷貝一份：呼叫方日後改動原字典不應悄悄改變已建立的授權邊界。
        self.programs = dict(programs)

    def role_for(self, identity: Identity, program_id: str) -> str | None:
        """有效角色：admin／audit／白名單內的成員角色；未配置計劃或髒資料回 ``None``。"""
        if program_id not in self.programs:
            return None
        if identity.role in (ADMIN, AUDIT):
            return identity.role
        role = self.store.plan_role(program_id, identity.account_id)
        return role if role in PLAN_ROLES else None

    def can(self, identity: Identity, program_id: str, *roles: str,
            read: bool = False) -> bool:
        """是否可執行：``read=True`` 為讀取檢查（成員與 audit 皆可讀）。"""
        try:
            self.require(identity, program_id, *roles, read=read)
        except Forbidden:
            return False
        return True

    def require(self, identity: Identity, program_id: str, *roles: str,
                read: bool = False) -> str:
        """要求指定角色，回傳有效角色；不足即 raise ``Forbidden``。

        回傳值供呼叫方寫審計（例如 ``role=approver``），避免再查一次成員表。
        """
        role = self.role_for(identity, program_id)
        if role is None:
            raise self._forbidden(program_id, None, roles, read)
        if role == ADMIN:
            return role
        if role == AUDIT:
            if read:
                return role
            raise self._forbidden(program_id, role, roles, read)
        if read or role in roles:
            return role
        raise self._forbidden(program_id, role, roles, read)

    def can_read(self, identity: Identity, program_id: str) -> bool:
        """讀取檢查的便捷入口；Task 5 的 GET 端點一律用它，避免誤用寫入語義。"""
        return self.can(identity, program_id, read=True)

    def require_read(self, identity: Identity, program_id: str) -> str:
        """要求計劃讀取權，回傳有效角色；不足即 raise ``Forbidden``。"""
        return self.require(identity, program_id, read=True)

    def visible_plans(self, identity: Identity) -> list[str]:
        """可訪問的計劃編號（配置順序）：admin／audit 全部，其餘為成員計劃交集。"""
        if identity.role in (ADMIN, AUDIT):
            return list(self.programs)
        memberships = self.store.plan_roles(identity.account_id)
        return [plan_id for plan_id in self.programs
                if memberships.get(plan_id) in PLAN_ROLES]

    @staticmethod
    def _forbidden(program_id: str, role: str | None, roles: Iterable[str],
                   read: bool) -> Forbidden:
        """越權訊息：指明計劃、所需權限與當前角色（不含個案內容，可安全記審計）。"""
        need = "只讀" if read else ("、".join(roles) if roles else "計劃成員")
        return Forbidden(f"計劃 {program_id} 需要權限：{need}"
                         f"（當前角色：{role or '無'}）。")


def backfill_plan_members(store: AuthStore, program_ids: Iterable[str], *,
                          dry_run: bool = True,
                          connection: sqlite3.Connection | None = None) -> dict:
    """遷移核心（規格 §7 第 2 步，CLI 由 Task 7 包裝）：回填計劃成員。

    **預設 dry-run**：未明示 ``dry_run=False`` 不會寫庫，與遷移 CLI 的
    「dry-run 預設」一致。回傳 ``{"accounts": 符合條件的賬號數,
    "memberships": 候選成員總數, "changed": 實際新增（dry_run 時為「會新增」）}``。
    ``accounts`` 與 ``memberships`` 皆為**計劃集合的完整基數**，故重跑時
    ``changed`` 為 0、另外兩個數字不變——這正是冪等的可核對特徵。

    ``connection`` 由呼叫方提供時（Task 7 的單一交易遷移）在該連線上計數與寫入，
    **不自行 BEGIN／COMMIT**；成員回填與創世審計因此同生共死。

    只補缺失的 (計劃, 賬號)：已存在成員的角色不覆寫，避免重跑遷移把管理員
    收窄過的角色改回全局角色。停用賬號仍建立成員記錄（停用只在登入與授予時
    生效），重新啟用後即恢復原有訪問範圍。
    """
    plans = normalise_plan_ids(program_ids)
    if connection is None:
        account_count = sum(1 for row in store.list_accounts() if row["role"] in PLAN_ROLES)
    else:
        # 位置索引：呼叫方連線未必設 Row factory（Task 7 的個案連線是 tuple）。
        account_count = sum(1 for row in connection.execute("SELECT role FROM accounts")
                            if row[0] in PLAN_ROLES)
    changed = store.ensure_plan_members(plans, connection=connection, dry_run=dry_run)
    return {"accounts": account_count, "memberships": account_count * len(plans),
            "changed": changed}


# ---------------------------------------------------------------------------
# 個案級可見性（隊友線 P0-02/03）：與上方的計劃級授權是兩層互補——
# AccessControl 回答「這個人在某計劃裡能做什麼」，以下函式回答
# 「這個人能看哪幾個案子」。授權表白名單模式與指派模式見各函式說明。
# ---------------------------------------------------------------------------


from typing import Any, Mapping


class CaseNotVisible(LookupError):
    """個案存在但當前身份無權查看：對外按「找不到」處理，避免枚舉。"""


ADMIN_ROLE = "admin"
REVIEWER_ROLE = "reviewer"


def _role(identity: Any) -> str:
    return str(getattr(identity, "role", "") or "").casefold()


def _account(identity: Any) -> str:
    return str(getattr(identity, "account_id", "") or "").casefold()


def can_view_case(case: dict, identity: Any,
                  grants: Mapping[str, set[str]] | None = None) -> bool:
    """判定 ``identity`` 是否可見 ``case``；不做任何修改。

    ``grants`` 為 ``None`` 表示未啟用白名單，走指派模式；給定字典（可為空）
    即啟用白名單。空字典代表尚未授權任何人（管理員除外）。
    """
    if _role(identity) == ADMIN_ROLE:
        return True
    account = _account(identity)
    if not account:
        return False
    if grants is not None:
        allowed = grants.get(account)
        return allowed is not None and str(case.get("id", "")) in allowed
    if _role(identity) != REVIEWER_ROLE:
        return True
    assignments = case.get("assignments") or []
    if not assignments:
        # 舊個案沒有指派概念，維持原有可見性。
        return True
    return any(str(row.get("reviewer_id", "")).casefold() == account
               for row in assignments if isinstance(row, Mapping))


def grant_key(account_id: str) -> str:
    """授權表鍵的正規化：與登入帳號一致，大小寫不敏感。"""
    return str(account_id or "").strip().casefold()


def normalize_grants(raw: Any) -> dict[str, set[str]]:
    """把外部傳入的授權表正規化為 ``{account_id: {case_id, ...}}``。

    接受 ``{"帳號": ["案A", "案B"]}`` 或 ``{"帳號": {"cases": [...]}}`` 兩種
    形狀；無效條目略過，不拋例外，避免管理員設定錯誤時令整個工作台不可用。
    """
    result: dict[str, set[str]] = {}
    if not isinstance(raw, Mapping):
        return result
    for account, value in raw.items():
        key = grant_key(str(account))
        if not key:
            continue
        if isinstance(value, Mapping):
            value = value.get("cases", ())
        if isinstance(value, str) or not isinstance(value, (list, tuple, set)):
            continue
        result[key] = {str(case_id) for case_id in value if str(case_id).strip()}
    return result
