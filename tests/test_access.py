"""Task 2 回歸：計劃成員、每計劃授權判定與遷移回填。

全局角色（P0-06/P0-07）只回答「這個人在機構裡做什麼」；本階段再補一層
「他在哪個計劃裡做什麼」：``plan_members`` 是計劃層的唯一授權來源，全局
角色僅保留 admin／audit 兩個跨計劃例外。測試全部走真實 SQLite（tmp_path），
不模擬存儲——遷移、唯一索引與冪等回填正是最容易「本地模擬通過、真庫失敗」
的部分。
"""
from __future__ import annotations

import sqlite3
import threading

import pytest

from kkg.access import AccessControl, backfill_plan_members
from kkg.auth import PLAN_ROLES, AuthStore, Forbidden, Identity, hash_password
from kkg.program import Program


PASSWORD = "demo-pass"

# 企業信任批次之前的 accounts 表：沒有 email／oidc_subject，也沒有 plan_members。
LEGACY_SCHEMA = """
CREATE TABLE accounts (
    id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL,
    salt TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE sessions (
    token TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0
);
"""


def _store(tmp_path) -> AuthStore:
    return AuthStore(tmp_path / "auth.sqlite3")


def _account(store: AuthStore, username: str, role: str, display_name: str = "") -> Identity:
    return store.create_account(username, display_name or f"用戶 {username}", PASSWORD, role=role)


def _identity(store: AuthStore, username: str) -> Identity:
    return store.verify_login(username, PASSWORD)


def _programs() -> dict[str, Program]:
    return {
        "P-A": Program(program_id="P-A", name="計劃甲"),
        "P-B": Program(program_id="P-B", name="計劃乙"),
    }


def _table_columns(database, table: str) -> set[str]:
    with sqlite3.connect(database) as connection:
        return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


# ---------- 架構升級 ----------


def test_legacy_database_is_upgraded_in_place(tmp_path):
    database = tmp_path / "auth.sqlite3"
    salt, digest = hash_password("legacy-pass")
    with sqlite3.connect(database) as connection:
        connection.executescript(LEGACY_SCHEMA)
        connection.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?)",
                           ("legacy", "舊賬號", "operator", salt, digest, 0,
                            "2026-01-01T00:00:00+00:00"))

    store = AuthStore(database)

    assert {"email", "oidc_subject"} <= _table_columns(database, "accounts")
    with sqlite3.connect(database) as connection:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        index_sql = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='accounts_oidc_subject_unique'"
        ).fetchone()
    assert "plan_members" in tables
    assert index_sql is not None
    # 唯一性只約束非空主體：多個未綁定賬號必須能共存。
    assert "WHERE oidc_subject IS NOT NULL" in " ".join(index_sql[0].split())

    # 舊數據保留且仍可登入（ALTER TABLE 不重建表）。
    assert store.verify_login("legacy", "legacy-pass").role == "operator"
    assert {row["id"] for row in store.list_accounts()} == {"legacy"}

    # 升級後即可承載新功能；再開一次不因重複 ALTER 失敗。
    store.set_oidc_binding("legacy", email="Legacy@Example.TEST")
    reopened = AuthStore(database)
    assert reopened.find_by_oidc(email="legacy@example.test")["id"] == "legacy"
    reopened.create_account("new", "新賬號", PASSWORD, role="reviewer")
    assert {row["id"] for row in reopened.list_accounts()} == {"legacy", "new"}


def test_schema_creation_is_idempotent_on_fresh_database(tmp_path):
    database = tmp_path / "auth.sqlite3"
    AuthStore(database)
    AuthStore(database)
    columns = _table_columns(database, "accounts")
    assert {"id", "display_name", "role", "salt", "password_hash", "disabled", "created_at",
            "email", "oidc_subject"} <= columns


# ---------- 成員 CRUD ----------


def test_grant_list_and_revoke_lifecycle(tmp_path):
    store = _store(tmp_path)
    _account(store, "Alice", "operator", "陳大文")
    _account(store, "Bob", "reviewer", "李小明")

    granted = store.grant_plan_member("P-A", "ALICE", "reviewer", "admin")
    assert granted["plan_id"] == "P-A"
    assert granted["account_id"] == "alice"          # 賬號一律 casefold
    assert granted["display_name"] == "陳大文"
    assert granted["role"] == "reviewer"            # 成員角色
    assert granted["global_role"] == "operator"     # 全局角色原樣保留
    assert granted["disabled"] == 0
    assert granted["granted_by"] == "admin"
    assert granted["granted_at"]

    members = store.list_plan_members("P-A")
    assert [row["account_id"] for row in members] == ["alice"]
    assert members[0]["display_name"] == "陳大文"
    assert members[0]["role"] == "reviewer"

    # 重複授予 = 更新角色與授予者，不產生第二行。
    store.grant_plan_member("P-A", "alice", "approver", "root")
    members = store.list_plan_members("P-A")
    assert len(members) == 1
    assert members[0]["role"] == "approver"
    assert members[0]["granted_by"] == "root"

    assert store.revoke_plan_member("P-A", "alice") is True
    assert store.list_plan_members("P-A") == []
    assert store.revoke_plan_member("P-A", "alice") is False
    # 其他計劃不受影響（授予只作用於該計劃）。
    assert store.list_plan_members("P-B") == []


@pytest.mark.parametrize("role", ["admin", "audit", "viewer", "", "OPERATOR"])
def test_grant_rejects_roles_outside_plan_roles(tmp_path, role):
    store = _store(tmp_path)
    _account(store, "alice", "operator")
    with pytest.raises(ValueError):
        store.grant_plan_member("P-A", "alice", role, "admin")
    assert store.list_plan_members("P-A") == []


def test_grant_rejects_unknown_or_disabled_account(tmp_path):
    store = _store(tmp_path)
    _account(store, "alice", "operator")

    with pytest.raises(ValueError, match="不存在"):
        store.grant_plan_member("P-A", "ghost", "operator", "admin")

    store.set_disabled("alice")
    with pytest.raises(ValueError, match="停用"):
        store.grant_plan_member("P-A", "alice", "operator", "admin")
    assert store.list_plan_members("P-A") == []

    # 計劃編號不可留空。
    with pytest.raises(ValueError):
        store.grant_plan_member("   ", "alice", "operator", "admin")
    with pytest.raises(ValueError, match="不存在"):
        store.grant_plan_member("P-A", "   ", "operator", "admin")


def test_plan_role_and_plan_roles_lookup(tmp_path):
    store = _store(tmp_path)
    _account(store, "op", "operator")
    store.grant_plan_member("P-A", "op", "operator", "admin")
    assert store.plan_role("P-A", "OP") == "operator"
    assert store.plan_role("P-B", "op") is None
    assert store.plan_roles("op") == {"P-A": "operator"}
    assert store.plan_roles("ghost") == {}
    # 空白計劃／賬號一律視為查無，不做例外處理。
    assert store.list_plan_members("  ") == []
    assert store.plan_role("", "op") is None
    assert store.plan_roles("  ") == {}
    assert store.revoke_plan_member("  ", "op") is False
    assert store.revoke_plan_member("P-A", "  ") is False


@pytest.mark.parametrize("program_ids", ["P-A", None, [""], ["P-A", "  "], ["P-A", 1],
                                         ["P-A", "bad id"], ["../etc"]])
def test_ensure_plan_members_rejects_malformed_plan_list(tmp_path, program_ids):
    """遷移設定錯誤必須早爆，不得寫入半套成員記錄。"""
    store = _store(tmp_path)
    _account(store, "op", "operator")
    with pytest.raises(ValueError):
        store.ensure_plan_members(program_ids)
    with pytest.raises(ValueError):
        backfill_plan_members(store, program_ids)
    assert store.list_plan_members("P-A") == []


# ---------- 冪等回填 ----------


def test_ensure_plan_members_maps_global_roles_once(tmp_path):
    store = _store(tmp_path)
    _account(store, "admin", "admin")
    _account(store, "audit", "audit")
    _account(store, "op", "operator")
    _account(store, "rev", "reviewer")
    _account(store, "app", "approver")
    _account(store, "fin", "finance")
    _account(store, "odd", "viewer")      # 非四角色一概不加入

    # 4 個角色賬號 × 2 個計劃；admin/audit/viewer 不入成員。
    assert store.ensure_plan_members(["P-A", "P-B"]) == 8
    roles = {row["account_id"]: row["role"] for row in store.list_plan_members("P-A")}
    assert roles == {"op": "operator", "rev": "reviewer",
                     "app": "approver", "fin": "finance"}
    assert [row["account_id"] for row in store.list_plan_members("P-A")] == \
        ["app", "fin", "op", "rev"]
    assert len(store.list_plan_members("P-B")) == 4

    # 冪等：第二次 0 筆；重複的計劃編號只算一次。
    assert store.ensure_plan_members(["P-A", "P-B"]) == 0
    assert store.ensure_plan_members(["P-A", "P-A"]) == 0
    assert store.ensure_plan_members([]) == 0


def test_ensure_plan_members_does_not_overwrite_narrowed_role(tmp_path):
    """admin 事後收窄過的角色不得被回填改回全局角色（否則重跑遷移會擴權）。"""
    store = _store(tmp_path)
    _account(store, "admin", "admin")
    _account(store, "op", "operator")
    _account(store, "rev", "reviewer")
    store.grant_plan_member("P-A", "rev", "operator", "admin")

    assert store.ensure_plan_members(["P-A", "P-B"]) == 3
    assert store.plan_role("P-A", "rev") == "operator"
    assert store.plan_role("P-B", "rev") == "reviewer"
    assert store.plan_role("P-A", "op") == "operator"


# ---------- AccessControl ----------


def test_role_for_resolves_admin_audit_member_and_unknown_program(tmp_path):
    store = _store(tmp_path)
    _account(store, "admin", "admin")
    _account(store, "audit", "audit")
    _account(store, "op", "operator")
    _account(store, "rev", "reviewer")
    store.ensure_plan_members(["P-A"])

    control = AccessControl(store, _programs())
    assert control.role_for(_identity(store, "admin"), "P-A") == "admin"
    assert control.role_for(_identity(store, "admin"), "P-Z") is None   # 未配置即不存在
    assert control.role_for(_identity(store, "audit"), "P-A") == "audit"
    assert control.role_for(_identity(store, "audit"), "P-B") == "audit"  # audit 全計劃只讀
    assert control.role_for(_identity(store, "op"), "P-A") == "operator"
    assert control.role_for(_identity(store, "op"), "P-B") is None
    assert control.role_for(_identity(store, "rev"), "P-A") == "reviewer"
    assert control.role_for(_identity(store, "rev"), "P-Z") is None


@pytest.mark.parametrize(("username", "program_id", "roles", "read", "expected"), [
    ("admin", "P-A", ("reviewer",), False, True),
    ("admin", "P-A", (), False, True),
    ("admin", "P-A", (), True, True),
    ("admin", "P-Z", ("operator",), False, False),       # 未配置的計劃無從授權
    ("audit", "P-A", ("audit",), False, False),          # audit 只讀：寫入檢查一律拒絕
    ("audit", "P-A", ("operator",), False, False),
    ("audit", "P-B", (), True, True),                    # 只讀檢查
    ("audit", "P-B", (), False, False),                  # 無角色清單且非讀取
    ("op", "P-A", ("operator",), False, True),
    ("op", "P-A", ("approver",), False, False),
    ("op", "P-A", ("operator", "approver"), False, True),
    ("op", "P-A", (), False, False),
    ("op", "P-A", (), True, True),                       # 成員可讀本計劃
    ("op", "P-B", (), True, False),                      # 非成員不可讀
    ("rev", "P-A", ("reviewer",), False, True),
    ("rev", "P-B", ("reviewer",), False, False),
])
def test_can_matrix(tmp_path, username, program_id, roles, read, expected):
    store = _store(tmp_path)
    for name, role in (("admin", "admin"), ("audit", "audit"),
                       ("op", "operator"), ("rev", "reviewer")):
        _account(store, name, role)
    store.ensure_plan_members(["P-A"])

    control = AccessControl(store, _programs())
    assert control.can(_identity(store, username), program_id, *roles, read=read) is expected


def test_require_returns_effective_role_and_raises_forbidden(tmp_path):
    store = _store(tmp_path)
    _account(store, "admin", "admin")
    _account(store, "audit", "audit")
    _account(store, "op", "operator")
    store.ensure_plan_members(["P-A"])
    control = AccessControl(store, _programs())

    assert control.require(_identity(store, "admin"), "P-A", "approver") == "admin"
    assert control.require(_identity(store, "audit"), "P-A", read=True) == "audit"
    assert control.require(_identity(store, "op"), "P-A", "operator") == "operator"

    with pytest.raises(Forbidden) as excinfo:
        control.require(_identity(store, "op"), "P-A", "approver")
    message = str(excinfo.value)
    assert "P-A" in message          # 訊息要指明計劃
    assert "operator" in message     # 與當前角色

    with pytest.raises(Forbidden):
        control.require(_identity(store, "op"), "P-Z", "operator")
    with pytest.raises(Forbidden):
        control.require(_identity(store, "op"), "P-B", read=True)


def test_visible_plans_admin_audit_all_members_subset(tmp_path):
    store = _store(tmp_path)
    _account(store, "admin", "admin")
    _account(store, "audit", "audit")
    _account(store, "op", "operator")
    _account(store, "rev", "reviewer")
    _account(store, "odd", "viewer")
    store.grant_plan_member("P-A", "op", "operator", "admin")
    store.grant_plan_member("P-Z", "op", "operator", "admin")   # 已移除的計劃設定

    control = AccessControl(store, _programs())
    assert control.visible_plans(_identity(store, "admin")) == ["P-A", "P-B"]
    assert control.visible_plans(_identity(store, "audit")) == ["P-A", "P-B"]
    assert control.visible_plans(_identity(store, "op")) == ["P-A"]
    assert control.visible_plans(_identity(store, "rev")) == []
    assert control.visible_plans(_identity(store, "odd")) == []


# ---------- OIDC 綁定 ----------


def test_oidc_binding_and_lookup_prefers_subject_then_casefold_email(tmp_path):
    store = _store(tmp_path)
    _account(store, "Alice", "operator", "陳大文")
    _account(store, "Bob", "reviewer", "李小明")
    _account(store, "Carol", "finance", "王小美")

    assert store.set_oidc_binding("alice", oidc_subject="sub-alice",
                                  email="Alice@Example.TEST") is True
    assert store.set_oidc_binding("Bob", email="bob@example.test") is True
    assert store.set_oidc_binding("ghost", email="x@example.test") is False
    # 兩個欄位皆省略＝只查存在性，不改動任何綁定。
    assert store.set_oidc_binding("alice") is True
    assert store.set_oidc_binding("ghost") is False
    with pytest.raises(ValueError):
        store.set_oidc_binding("alice", email=123)

    found = store.find_by_oidc(subject="sub-alice")
    assert found is not None and found["id"] == "alice"
    # 公開視圖不得帶出口令材料。
    assert "salt" not in found and "password_hash" not in found

    assert store.find_by_oidc(email="ALICE@example.test")["id"] == "alice"
    assert store.find_by_oidc(subject="sub-alice", email="bob@example.test")["id"] == "alice"
    assert store.find_by_oidc() is None
    assert store.find_by_oidc(subject="sub-unknown") is None

    # 停用後 OIDC 不得成為繞道。
    store.set_disabled("alice")
    assert store.find_by_oidc(subject="sub-alice") is None
    assert store.find_by_oidc(email="alice@example.test") is None
    store.set_disabled("alice", disabled=False)
    assert store.find_by_oidc(subject="sub-alice")["id"] == "alice"

    # 空字串代表解除綁定（改綁既有主體須 force）。
    store.set_oidc_binding("bob", email="")
    assert store.find_by_oidc(email="bob@example.test") is None


def test_oidc_subject_rebinding_requires_force(tmp_path):
    """改綁主體會改變「誰能以此身份登入」，必須明示 force，且失敗時原綁定不變。"""
    store = _store(tmp_path)
    _account(store, "alice", "operator")

    store.set_oidc_binding("alice", oidc_subject="sub-1")
    with pytest.raises(ValueError, match="force"):
        store.set_oidc_binding("alice", oidc_subject="sub-2")
    assert store.find_by_oidc(subject="sub-1")["id"] == "alice"
    assert store.find_by_oidc(subject="sub-2") is None

    # 同值重綁是冪等的，不需 force。
    assert store.set_oidc_binding("alice", oidc_subject="sub-1") is True

    # 解除同樣是改綁：必須 force。
    with pytest.raises(ValueError, match="force"):
        store.set_oidc_binding("alice", oidc_subject="")
    assert store.find_by_oidc(subject="sub-1")["id"] == "alice"

    assert store.set_oidc_binding("alice", oidc_subject="sub-2", force=True) is True
    assert store.find_by_oidc(subject="sub-1") is None
    assert store.find_by_oidc(subject="sub-2")["id"] == "alice"


def test_oidc_email_is_ambiguous_denies(tmp_path):
    """同一電郵命中多個賬號＝資料歧義：寧可拒絕，也不猜一個（猜錯就是接管）。"""
    store = _store(tmp_path)
    _account(store, "alice", "operator")
    _account(store, "bob", "reviewer")
    store.set_oidc_binding("alice", email="shared@example.test")
    store.set_oidc_binding("bob", email="Shared@Example.TEST")

    assert store.find_by_oidc(email="shared@example.test") is None

    # 其中一個停用後仍然是歧義（不能靠停用「清空」另一個人的登入）。
    store.set_disabled("bob")
    assert store.find_by_oidc(email="shared@example.test") is None

    # 主體仍各自唯一可解。
    store.set_oidc_binding("alice", oidc_subject="sub-alice")
    assert store.find_by_oidc(subject="sub-alice")["id"] == "alice"


def test_oidc_subject_unique_only_where_non_empty(tmp_path):
    store = _store(tmp_path)
    _account(store, "alice", "operator")
    _account(store, "bob", "reviewer")

    store.set_oidc_binding("alice", oidc_subject="sub-1")
    with pytest.raises(ValueError, match="綁定"):
        store.set_oidc_binding("bob", oidc_subject="sub-1")

    # 多個「未綁定」可共存：唯一索引只作用於非空主體。
    store.set_oidc_binding("alice", oidc_subject="", force=True)
    store.set_oidc_binding("bob", oidc_subject="")
    store.set_oidc_binding("bob", oidc_subject="sub-1")
    assert store.find_by_oidc(subject="sub-1")["id"] == "bob"


# ---------- 遷移核心 ----------


def test_backfill_dry_run_counts_without_writing(tmp_path):
    store = _store(tmp_path)
    _account(store, "admin", "admin")
    _account(store, "audit", "audit")
    _account(store, "op", "operator")
    _account(store, "rev", "reviewer")
    store.grant_plan_member("P-A", "op", "operator", "admin")

    # 未明示 dry_run=False 時預設 dry-run：只計數、不落盤。
    dry = backfill_plan_members(store, ["P-A", "P-B"])
    assert dry == {"accounts": 2, "memberships": 4, "changed": 3}
    # dry-run 絕不落盤：既有成員保持原樣，新計劃保持空白。
    assert len(store.list_plan_members("P-A")) == 1
    assert store.list_plan_members("P-B") == []

    real = backfill_plan_members(store, ["P-A", "P-B"], dry_run=False)
    assert real == {"accounts": 2, "memberships": 4, "changed": 3}
    roles = {row["account_id"]: row["role"] for row in store.list_plan_members("P-B")}
    assert roles == {"op": "operator", "rev": "reviewer"}

    again = backfill_plan_members(store, ["P-A", "P-B"], dry_run=False)
    assert again == {"accounts": 2, "memberships": 4, "changed": 0}

    # 空計劃清單：沒有任何候選成員，也不應誤報 changed。
    empty = backfill_plan_members(store, [], dry_run=False)
    assert empty["accounts"] == 2
    assert empty["memberships"] == 0
    assert empty["changed"] == 0


# ---------- 審查修正回歸 ----------


def test_rogue_membership_role_is_denied(tmp_path):
    """資料庫層沒有 CHECK：直接寫入 role='admin' 的成員列不得提權（fail closed）。"""
    store = _store(tmp_path)
    _account(store, "op", "operator")
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "INSERT INTO plan_members (plan_id, account_id, role, granted_by, granted_at)"
            " VALUES ('P-A','op','admin','rogue','2026-12-03T00:00:00+00:00')")

    control = AccessControl(store, _programs())
    identity = _identity(store, "op")
    assert store.plan_role("P-A", "op") == "admin"     # 存儲層照實回傳
    assert control.role_for(identity, "P-A") is None   # 授權層 fail closed
    assert control.can(identity, "P-A", "admin") is False
    assert control.can(identity, "P-A", read=True) is False
    assert control.visible_plans(identity) == []


def test_grant_rejects_invalid_plan_id_format(tmp_path):
    store = _store(tmp_path)
    _account(store, "alice", "operator")
    for plan_id in ("bad id", "P/A", "計劃甲", "a" * 65):
        with pytest.raises(ValueError):
            store.grant_plan_member(plan_id, "alice", "operator", "admin")
    assert store.list_plan_members("P-A") == []


def test_can_read_and_require_read_cover_audit_and_members(tmp_path):
    store = _store(tmp_path)
    _account(store, "admin", "admin")
    _account(store, "audit", "audit")
    _account(store, "op", "operator")
    store.ensure_plan_members(["P-A"])
    control = AccessControl(store, _programs())

    assert control.can_read(_identity(store, "admin"), "P-A") is True
    assert control.can_read(_identity(store, "audit"), "P-A") is True
    assert control.can_read(_identity(store, "op"), "P-A") is True
    assert control.can_read(_identity(store, "op"), "P-B") is False
    assert control.require_read(_identity(store, "audit"), "P-A") == "audit"
    with pytest.raises(Forbidden):
        control.require_read(_identity(store, "op"), "P-B")

    # 讀取便捷入口不放寬寫入：audit 仍不可做 operator 的寫操作。
    assert control.can(_identity(store, "audit"), "P-A", "operator") is False


def test_backfill_memberships_keep_disabled_accounts_but_grant_refuses_them(tmp_path):
    store = _store(tmp_path)
    _account(store, "op", "operator")
    _account(store, "rev", "reviewer")
    store.set_disabled("rev")

    assert store.ensure_plan_members(["P-A"]) == 2
    members = {row["account_id"]: row["disabled"] for row in store.list_plan_members("P-A")}
    assert members == {"op": 0, "rev": 1}
    with pytest.raises(ValueError, match="停用"):
        store.grant_plan_member("P-A", "rev", "reviewer", "admin")


def test_programs_snapshot_is_stable_until_rebuilt(tmp_path):
    """設定熱載入後必須重建 AccessControl；舊快照不得悄悄接受新計劃。"""
    store = _store(tmp_path)
    _account(store, "admin", "admin")
    programs = _programs()
    control = AccessControl(store, programs)
    programs["P-C"] = Program(program_id="P-C", name="計劃丙")

    assert control.role_for(_identity(store, "admin"), "P-C") is None
    rebuilt = AccessControl(store, programs)
    assert rebuilt.role_for(_identity(store, "admin"), "P-C") == "admin"


# ---------- 交易組合與併發（Task 7 前置） ----------


def test_migration_composes_schema_members_and_audit_in_one_transaction(tmp_path):
    """Task 7：建表＋成員＋創世審計同一交易，全數可見且審計鏈完好。"""
    from kkg import audit
    from kkg.storage import CaseStore

    database = tmp_path / "enterprise.sqlite3"
    store = AuthStore(database)
    _account(store, "op", "operator")
    _account(store, "admin", "admin")

    with CaseStore(database).transaction(write=True) as connection:
        AuthStore.ensure_schema(connection)
        audit.ensure_schema(connection)
        inserted = store.ensure_plan_members(["P-A", "P-B"], connection=connection)
        audit.append(connection, actor_id="system", actor_name="系統",
                     action="system_migrated", subject="enterprise")

    assert inserted == 2
    assert [row["account_id"] for row in store.list_plan_members("P-A")] == ["op"]
    with CaseStore(database).transaction() as connection:
        assert audit.verify(connection)["ok"] is True


def test_migration_rollback_leaves_no_memberships(tmp_path):
    """成員回填後失敗（例如創世審計寫不進去）必須整體回滾，不留半套授權。"""
    from kkg.storage import CaseStore

    database = tmp_path / "rollback.sqlite3"
    store = AuthStore(database)
    _account(store, "op", "operator")

    with pytest.raises(RuntimeError):
        with CaseStore(database).transaction(write=True) as connection:
            assert store.ensure_plan_members(["P-A"], connection=connection) == 1
            raise RuntimeError("genesis audit failed")

    assert store.list_plan_members("P-A") == []


def test_concurrent_first_boot_upgrades_schema_once(tmp_path):
    """多個首次啟動同時補欄：BEGIN IMMEDIATE 序列化，後者不得因補欄衝突失敗。"""
    database = tmp_path / "race.sqlite3"
    salt, digest = hash_password("legacy-pass")
    with sqlite3.connect(database) as connection:
        connection.executescript(LEGACY_SCHEMA)
        connection.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?)",
                           ("legacy", "舊賬號", "operator", salt, digest, 0,
                            "2026-01-01T00:00:00+00:00"))

    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def boot():
        try:
            barrier.wait(timeout=10)
            AuthStore(database)
        except BaseException as exc:   # 測試要看到任何失敗，不限於 sqlite3
            errors.append(exc)

    threads = [threading.Thread(target=boot) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert errors == []
    assert {"email", "oidc_subject"} <= _table_columns(database, "accounts")


def test_duplicate_column_race_is_tolerated(tmp_path):
    """模擬「檢查後、ALTER 前另一寫者已補欄」：重查後繼續，不整批失敗。"""
    database = tmp_path / "duplicate.sqlite3"
    salt, digest = hash_password("legacy-pass")
    with sqlite3.connect(database) as connection:
        connection.executescript(LEGACY_SCHEMA)
        connection.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?)",
                           ("legacy", "舊賬號", "operator", salt, digest, 0,
                            "2026-01-01T00:00:00+00:00"))

    class RacingConnection:
        """另一寫者在我們的 check 與 ALTER 之間搶先補欄。"""

        def __init__(self, inner):
            self._inner = inner
            self._raced = False

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def execute(self, sql, parameters=()):
            if "ADD COLUMN email" in sql and not self._raced:
                self._raced = True
                self._inner.execute("ALTER TABLE accounts ADD COLUMN email TEXT")
                raise sqlite3.OperationalError("duplicate column name: email")
            return self._inner.execute(sql, parameters)

    connection = sqlite3.connect(database, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        AuthStore.ensure_schema(RacingConnection(connection))
    finally:
        connection.close()

    assert {"email", "oidc_subject"} <= _table_columns(database, "accounts")


def test_plan_roles_constant_covers_exactly_four_plan_roles():
    assert set(PLAN_ROLES) == {"operator", "reviewer", "approver", "finance"}
