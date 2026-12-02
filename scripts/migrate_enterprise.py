#!/usr/bin/env python3
"""企業信任階段一次性遷移（規格 §7）：建表、計劃成員回填、創世審計、覆核。

背景：Task 1–6 把身份（OIDC＋服務端會話）、計劃級授權與獨立審計鏈加進系統後，
既有安裝的資料庫還是舊形狀：

* 個案庫沒有 ``audit_events``／``audit_seals``，也就沒有可自證的審計起點；
* 認證庫沒有 ``plan_members``（與 ``accounts.email``／``oidc_subject``），
  升級後所有人會因為「不是任何計劃的成員」而看不到自己的個案；
* 舊安裝的成員表是空的，等於一次靜默的權限歸零。

本腳本把這三件事一次做完，並保留可回滾的備份。它只包裝既有模組，不重寫規則：

* 成員映射沿用 ``kkg.access.backfill_plan_members``（非 admin／audit 賬號按全局
  角色加入每個已配置計劃；已存在的成員角色不覆寫）；
* 建表沿用 ``kkg.audit.ensure_schema``、``kkg.auth.AuthStore.ensure_schema`` 與
  ``kkg.session.WebSessionStore``，因此 CLI 與應用啟動建立的是同一份結構；
* 創世審計用 ``kkg.audit.append``（actor=system），首行 ``prev_hash`` 由模組保證
  是 64 個 0。

**安全預設**：不加 ``--apply`` 一律是 dry-run，只讀庫並印出計畫；``--verify``
只覆核。``--apply`` 會先備份個案庫與認證庫（``<db>.bak-<UTC 時間戳>``），可用
``--no-backup`` 明確跳過（不建議）或 ``--backup DIR`` 指定備份目錄。

**冪等**：成員回填只補缺失的 (計劃, 賬號)，既有角色不動；創世審計以
``action='system_migrated'`` 去重，重跑不會產生第二筆。第二次 ``--apply`` 的
新增數應為 0。

**交易邊界**：個案庫與認證庫是兩個 SQLite 檔案，沒有跨檔案的原子交易。這裡的
順序是「認證庫取寫鎖 → 回填（未提交）→ 個案庫審計交易提交 → 認證庫提交」，
因此個案庫失敗會整批撤銷成員回填；只有「個案庫已提交、認證庫提交失敗」這一種
極窄情況會留下創世審計而沒有成員，重跑一次即可補齊（兩步都冪等）。認證庫的
建表在交易之前完成：建表本身冪等且不破壞資料，失敗時備份仍在。

用法：
    python scripts/migrate_enterprise.py --db output/grantflow.sqlite3            # dry-run
    python scripts/migrate_enterprise.py --db output/grantflow.sqlite3 --apply
    python scripts/migrate_enterprise.py --db output/grantflow.sqlite3 --verify
    python scripts/migrate_enterprise.py --db output/grantflow.sqlite3 --apply \
        --backup backups/ --report output/enterprise-migration.json

退出碼：0 成功（``--verify`` 表示全部通過）；1 遷移失敗或覆核發現不一致；
2 參數或環境問題（找不到資料庫／配置目錄、配置全部載入失敗）。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from kkg import audit as audit_chain              # noqa: E402
from kkg.access import backfill_plan_members      # noqa: E402
from kkg.auth import PLAN_ROLES, AuthStore        # noqa: E402
from kkg.program import Program                   # noqa: E402
from kkg.session import WebSessionStore           # noqa: E402
from kkg.storage import CaseStore                 # noqa: E402

MIGRATION_ACTION = "system_migrated"
MIGRATION_ACTOR_ID = "system"
MIGRATION_ACTOR_NAME = "系統（遷移）"
MIGRATION_SUBJECT = "enterprise"

# 遷移後應存在的表：覆核據此判斷「半遷移」而不是只看個別錯誤。
CASE_TABLES = ("cases", "audit_events", "audit_seals")
AUTH_TABLES = ("accounts", "plan_members", "web_sessions")

BACKUP_STAMP = "%Y%m%d%H%M%S"


class MigrationError(RuntimeError):
    """前置條件不成立（資料庫或配置無法讀取），不應繼續寫入。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_stamp(moment: datetime | None = None) -> str:
    return (moment or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime(BACKUP_STAMP)


# ---------- 配置與資料庫 ----------

def load_programs(configs: Path) -> tuple[dict[str, Program], list[str]]:
    """載入計劃配置，回傳（program_id → Program, 錯誤清單）。

    應用從 ``configs/*.yaml`` 載入（``app._programs``）；同時接受規格草稿提到的
    ``configs/programs/*.yaml``，讓兩種目錄佈局都能遷移。單一配置失敗不中斷其他
    計劃：寧可少授權，也不要用猜測的計劃編號建立成員。
    """
    paths = sorted(configs.glob("*.yaml"))
    nested = configs / "programs"
    if nested.is_dir():
        paths.extend(sorted(nested.glob("*.yaml")))
    programs: dict[str, Program] = {}
    errors: list[str] = []
    for path in paths:
        try:
            program = Program.load(path)
        except (OSError, ValueError) as exc:
            errors.append(f"{path.name}：{exc}")
            continue
        if program.program_id in programs:
            errors.append(f"{path.name}：計劃編號 {program.program_id} 與其他配置重複，已忽略本檔")
            continue
        programs[program.program_id] = program
    return programs, errors


def _read_only(path: Path) -> sqlite3.Connection:
    """唯讀連線：dry-run 與 --verify 在驅動層就不可能寫入。"""
    try:
        return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise MigrationError(f"無法唯讀開啟資料庫 {path}：{exc}") from exc


def _read_write(path: Path) -> sqlite3.Connection:
    """讀寫連線（autocommit）：交易由呼叫方明確 BEGIN／COMMIT。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        return sqlite3.connect(path, timeout=10, isolation_level=None)
    except sqlite3.Error as exc:
        raise MigrationError(f"無法開啟資料庫 {path}：{exc}") from exc


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _pending(plans: list[str], accounts: list[tuple[str, str]],
             existing: set[tuple[str, str]]) -> list[tuple[str, str, str]]:
    """尚不存在的 (計劃, 賬號, 角色) 三元組。

    與 ``AuthStore._pending_memberships`` 同一條規則（非 admin／audit、按全局角色
    加入每個計劃、已存在者不動）；這裡以唯讀 SQL 重算，因為 dry-run 不得建表，而
    ``AuthStore`` 的建構子會建表。``--apply`` 的實際寫入仍走
    ``backfill_plan_members``，報告同時列出計畫數與實際新增數供對賬。
    """
    return [(plan, account_id, role)
            for plan in plans
            for account_id, role in accounts
            if (plan, account_id) not in existing]


@dataclass
class Scan:
    """一次掃描的結果（dry-run、apply、verify 共用）。"""

    plans: list[str] = field(default_factory=list)
    accounts: list[tuple[str, str]] = field(default_factory=list)   # (id, 全局角色)
    existing: set[tuple[str, str]] = field(default_factory=set)
    pending: list[tuple[str, str, str]] = field(default_factory=list)
    cases_total: int = 0
    plans_in_cases: list[str] = field(default_factory=list)
    audit_events: int = 0
    migration_recorded: bool = False
    case_tables: set[str] = field(default_factory=set)
    auth_tables: set[str] = field(default_factory=set)
    auth_exists: bool = False
    config_errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def counts(self) -> dict:
        return {
            "cases": self.cases_total,
            "plans_configured": len(self.plans),
            "plans_in_cases": len(self.plans_in_cases),
            "accounts": len(self.accounts),
            "memberships_existing": len(self.existing),
            "memberships_pending": len(self.pending),
            "audit_events": self.audit_events,
        }


def scan(db: Path, auth_db: Path, programs: dict[str, Program]) -> Scan:
    """只讀掃描兩個資料庫：計畫、賬號、既有成員、待補成員、審計現況。"""
    result = Scan(plans=list(programs))
    case = _read_only(db)
    try:
        result.case_tables = _tables(case)
        if "cases" in result.case_tables:
            result.cases_total = int(case.execute("SELECT COUNT(*) FROM cases").fetchone()[0])
            result.plans_in_cases = [row[0] for row in case.execute(
                "SELECT DISTINCT program_id FROM cases WHERE program_id IS NOT NULL"
                " ORDER BY program_id")]
        if "audit_events" in result.case_tables:
            result.audit_events = int(
                case.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0])
            result.migration_recorded = case.execute(
                "SELECT 1 FROM audit_events WHERE action=? LIMIT 1",
                (MIGRATION_ACTION,)).fetchone() is not None
    except sqlite3.Error as exc:
        raise MigrationError(f"讀取個案庫失敗（可能不是 GrantFlow 個案庫）：{exc}") from exc
    finally:
        case.close()

    if auth_db.is_file():
        result.auth_exists = True
        auth = _read_only(auth_db)
        try:
            result.auth_tables = _tables(auth)
            if "accounts" in result.auth_tables:
                result.accounts = [row for row in auth.execute(
                    "SELECT id, role FROM accounts ORDER BY id")
                    if row[1] in PLAN_ROLES]
            if "plan_members" in result.auth_tables:
                result.existing = {(row[0], row[1]) for row in auth.execute(
                    "SELECT plan_id, account_id FROM plan_members")}
        except sqlite3.Error as exc:
            raise MigrationError(f"讀取認證庫失敗：{exc}") from exc
        finally:
            auth.close()
    else:
        result.warnings.append("認證庫不存在：--apply 會建立，dry-run 只顯示計畫。")

    result.pending = _pending(result.plans, result.accounts, result.existing)

    unknown = [plan for plan in result.plans_in_cases if plan not in programs]
    if unknown:
        result.warnings.append(
            "個案庫引用了未配置的計劃（不會授權，歷史個案仍由 admin／audit 查閱）："
            + "、".join(unknown))
    return result


# ---------- 備份 ----------

def backup_path(db: Path, directory: Path | None = None,
                moment: datetime | None = None) -> Path:
    """``<db>.bak-<UTC 時間戳>``；同一秒重跑時加序號，不覆寫既有備份。"""
    folder = directory if directory is not None else db.parent
    base = folder / f"{db.name}.bak-{_utc_stamp(moment)}"
    if not base.exists():
        return base
    for index in range(2, 100):
        candidate = base.with_name(f"{base.name}-{index}")
        if not candidate.exists():
            return candidate
    raise MigrationError("同一秒內的備份檔過多，請改用其他 --backup 目錄。")


def make_backup(source: Path, target: Path) -> Path:
    """以 SQLite 在線備份 API 複製：即使有並發讀取也得到一致副本。"""
    if target.exists():
        raise MigrationError(f"備份目標已存在，請先移走舊檔：{target}")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        origin = sqlite3.connect(source)
        try:
            destination = sqlite3.connect(target)
            try:
                origin.backup(destination)
            finally:
                destination.close()
        finally:
            origin.close()
    except (OSError, sqlite3.Error) as exc:
        raise MigrationError(f"備份失敗（{source}）：{exc}") from exc
    return target


# ---------- 寫入 ----------

def _has_migration_event(connection: sqlite3.Connection) -> bool:
    return connection.execute(
        "SELECT 1 FROM audit_events WHERE action=? LIMIT 1",
        (MIGRATION_ACTION,)).fetchone() is not None


def _write_genesis(connection: sqlite3.Connection, scan_result: Scan) -> dict | None:
    """在呼叫方的寫事務內追加創世審計；已寫過就回 ``None``（不重複）。"""
    if _has_migration_event(connection):
        return None
    _, last = audit_chain.last_hash(connection)
    detail = (f"plans={len(scan_result.plans)} accounts={len(scan_result.accounts)}"
              f" pending={len(scan_result.pending)}")
    if last != audit_chain.GENESIS_HASH:
        # 已有其他事件（例如應用先啟動過）：如實記錄遷移，但不冒充鏈首。
        detail += " chain=existing"
    return audit_chain.append(
        connection, actor_id=MIGRATION_ACTOR_ID, actor_name=MIGRATION_ACTOR_NAME,
        action=MIGRATION_ACTION, subject=MIGRATION_SUBJECT, detail=detail)


def apply_migration(db: Path, auth_db: Path, scan_result: Scan, *,
                    backup_dir: Path | None = None, backup: bool = True) -> dict:
    """執行遷移；回傳實際結果（新增成員數、創世事件、備份路徑）。"""
    backups: list[str] = []
    if backup:
        for source in (db, auth_db):
            if source.is_file():
                backups.append(str(make_backup(source, backup_path(source, backup_dir))))

    store = AuthStore(auth_db)          # 建表（accounts／plan_members／app_meta）
    WebSessionStore(auth_db)            # 建表（web_sessions），與應用啟動一致
    connection = _read_write(auth_db)
    try:
        store.ensure_schema(connection)
        connection.execute("BEGIN IMMEDIATE")
        try:
            summary = backfill_plan_members(store, scan_result.plans,
                                           dry_run=False, connection=connection)
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        # 成員回填尚未提交：個案庫的審計交易若失敗，整批成員回填一併撤銷。
        event = None
        try:
            with CaseStore(db).transaction(write=True) as case:
                audit_chain.ensure_schema(case)
                event = _write_genesis(case, scan_result)
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        connection.execute("COMMIT")
    finally:
        connection.close()
    return {"memberships_added": int(summary["changed"]),
            "eligible_accounts": int(summary["accounts"]),
            "event": event, "backups": backups}


# ---------- 覆核 ----------

def verify(db: Path, auth_db: Path, programs: dict[str, Program],
           scan_result: Scan) -> dict:
    """覆核表結構、成員完整性與審計鏈；回傳可序列化的結果（不寫庫）。"""
    mismatches: list[str] = []
    warnings: list[str] = list(scan_result.warnings)

    missing_case = [name for name in CASE_TABLES if name not in scan_result.case_tables]
    if missing_case:
        mismatches.append("個案庫缺表：" + "、".join(missing_case))
    missing_auth = [name for name in AUTH_TABLES if name not in scan_result.auth_tables]
    if not scan_result.auth_exists:
        mismatches.append("認證庫不存在（遷移尚未執行）")
    elif missing_auth:
        mismatches.append("認證庫缺表：" + "、".join(missing_auth))

    if scan_result.auth_exists and not missing_auth:
        for plan in scan_result.plans:
            for account_id, role in scan_result.accounts:
                if (plan, account_id) not in scan_result.existing:
                    mismatches.append(
                        f"賬號 {account_id}（全局角色 {role}）缺少計劃 {plan} 的成員記錄")

    chain: dict = {}
    if "audit_events" in scan_result.case_tables:
        connection = _read_only(db)
        try:
            chain = audit_chain.verify(connection)
        except sqlite3.Error as exc:
            mismatches.append(f"審計鏈校驗失敗：{exc}")
        finally:
            connection.close()
        if chain and not chain.get("ok"):
            mismatches.append(
                f"審計鏈在 seq {chain.get('first_bad')} 出現異常（已檢查 {chain.get('count')} 筆）")
        if not scan_result.migration_recorded:
            mismatches.append(f"審計鏈缺少創世事件 {MIGRATION_ACTION}（遷移尚未完成）")

    return {"ok": not mismatches, "mismatches": mismatches, "warnings": warnings,
            "chain": chain, "counts": scan_result.counts,
            "tables": {"case": sorted(scan_result.case_tables),
                       "auth": sorted(scan_result.auth_tables)}}


# ---------- 報告與輸出 ----------

def build_report(db: Path, auth_db: Path, configs: Path, scan_result: Scan, *, mode: str,
                 at: str, applied: dict | None, verified: dict | None,
                 actions: list[str]) -> dict:
    return {
        "generated_at": at,
        "database": str(db.resolve()),
        "auth_database": str(auth_db.resolve()),
        "configs": str(configs.resolve()),
        "mode": mode,
        "plans": list(scan_result.plans),
        "plans_in_cases": list(scan_result.plans_in_cases),
        "totals": scan_result.counts,
        "actions": list(actions),
        "applied": {
            "memberships_added": (applied or {}).get("memberships_added", 0),
            "eligible_accounts": (applied or {}).get("eligible_accounts", 0),
            "audit_event": (applied or {}).get("event"),
            "backups": (applied or {}).get("backups", []),
        },
        "verify": verified,
        "warnings": list(scan_result.warnings),
        "config_errors": list(scan_result.config_errors),
    }


def write_report(path: Path, report: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _print_scan(scan_result: Scan, programs: dict[str, Program]) -> None:
    for message in scan_result.config_errors:
        print(f"  [錯誤] 配置載入失敗：{message}")
    print(f"  已配置計劃：{len(programs)} 份 → "
          + "、".join(f"{program_id}（{program.name}）"
                     for program_id, program in programs.items()))
    print(f"  個案庫：{scan_result.cases_total} 宗個案；引用計劃 "
          + ("、".join(scan_result.plans_in_cases) or "（無）"))
    print(f"  認證庫：{len(scan_result.accounts)} 個非 admin／audit 賬號；"
          f"既有成員 {len(scan_result.existing)} 筆；待補 {len(scan_result.pending)} 筆")
    print(f"  審計鏈：{scan_result.audit_events} 筆事件；"
          f"創世事件{'已存在' if scan_result.migration_recorded else '未寫入'}")
    for warning in scan_result.warnings:
        print(f"  [注意] {warning}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrate_enterprise.py",
        description="企業信任階段一次性遷移（計劃成員、審計鏈、會話表）。"
                    "預設 dry-run，--apply 才寫入。",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=None,
                        help="個案資料庫路徑（預設 GRANTFLOW_DB 或 output/grantflow.sqlite3）")
    parser.add_argument("--auth-db", default=None,
                        help="認證資料庫路徑（預設與個案庫同目錄的 auth.sqlite3）")
    parser.add_argument("--configs", default=str(ROOT / "configs"),
                        help="計劃配置目錄（預設 repo/configs）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true",
                      help="實際寫入（成員回填＋創世審計；先備份）")
    mode.add_argument("--verify", action="store_true",
                      help="只覆核表結構、成員完整性與審計鏈；全部通過才回 0")
    backup = parser.add_mutually_exclusive_group()
    backup.add_argument("--backup", metavar="DIR",
                        help="備份目錄（--apply 時使用；預設與各資料庫同目錄）")
    backup.add_argument("--no-backup", action="store_true",
                        help="--apply 時明確跳過備份（不建議）")
    parser.add_argument("--report", metavar="PATH", help="把 JSON 摘要寫入此路徑")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    db = Path(args.db or os.environ.get("GRANTFLOW_DB")
              or ROOT / "output/grantflow.sqlite3").expanduser()
    auth_db = (Path(args.auth_db).expanduser() if args.auth_db
               else db.parent / "auth.sqlite3")
    configs = Path(args.configs).expanduser()
    mode = "verify" if args.verify else "apply" if args.apply else "dry-run"
    at = _now()

    print("[計劃] GrantFlow 企業信任遷移（身份／成員／審計鏈）")
    print(f"  個案庫：{db}")
    print(f"  認證庫：{auth_db}")
    print(f"  配置目錄：{configs}")
    print(f"  模式：{mode}" + ("（只讀覆核）" if mode == "verify"
                              else "（不寫入資料庫）" if mode == "dry-run" else "（寫入）"))
    if not db.is_file():
        print(f"[錯誤] 找不到個案資料庫：{db}", file=sys.stderr)
        return 2
    if not configs.is_dir():
        print(f"[錯誤] 找不到配置目錄：{configs}", file=sys.stderr)
        return 2

    programs, config_errors = load_programs(configs)
    if not programs:
        print("[錯誤] 沒有任何可載入的計劃配置，拒絕遷移（否則等於不授權任何計劃）。",
              file=sys.stderr)
        for message in config_errors:
            print(f"  {message}", file=sys.stderr)
        return 2

    try:
        scan_result = scan(db, auth_db, programs)
    except MigrationError as exc:
        print(f"[錯誤] {exc}", file=sys.stderr)
        return 2
    scan_result.config_errors = config_errors
    _print_scan(scan_result, programs)

    if mode == "verify":
        result = verify(db, auth_db, programs, scan_result)
        for message in result["mismatches"]:
            print(f"  [不一致] {message}")
        for message in result["warnings"]:
            print(f"  [注意] {message}")
        print(f"[完成] 覆核{'通過' if result['ok'] else '未通過'}："
              f"不一致 {len(result['mismatches'])} 項；審計鏈 "
              f"{'完好' if result['chain'].get('ok') else '異常'}。")
        report = build_report(db, auth_db, configs, scan_result, mode=mode, at=at,
                              applied=None, verified=result, actions=[])
        code = 0 if result["ok"] else 1
    elif mode == "dry-run":
        actions = []
        if [name for name in ("audit_events", "audit_seals")
                if name not in scan_result.case_tables]:
            actions.append("建立／升級個案庫的 audit_events、audit_seals")
        if not scan_result.auth_exists or any(
                name not in scan_result.auth_tables for name in AUTH_TABLES):
            actions.append("建立／升級認證庫的 accounts、plan_members、web_sessions")
        if scan_result.pending:
            actions.append(f"補上 {len(scan_result.pending)} 筆計劃成員（各賬號按全局角色加入每個計劃）")
        if not scan_result.migration_recorded:
            actions.append(f"追加創世審計 {MIGRATION_ACTION}（actor={MIGRATION_ACTOR_ID}）")
        if not actions:
            actions.append("資料庫已是遷移後狀態，沒有待辦動作（重跑仍安全）")
        for action in actions:
            print(f"  [將執行] {action}")
        print("[完成] dry-run 未寫入資料庫；確認計畫無誤後加 --apply 執行。")
        report = build_report(db, auth_db, configs, scan_result, mode=mode, at=at,
                              applied=None, verified=None, actions=actions)
        code = 0
    else:
        actions = [f"補上 {len(scan_result.pending)} 筆計劃成員",
                   f"追加創世審計 {MIGRATION_ACTION}"]
        applied: dict = {}
        try:
            applied = apply_migration(
                db, auth_db, scan_result,
                backup_dir=Path(args.backup).expanduser() if args.backup else None,
                backup=not args.no_backup)
        except (MigrationError, sqlite3.Error, OSError, ValueError, KeyError, LookupError) as exc:
            print(f"[錯誤] 遷移失敗，成員回填已撤銷：{exc}", file=sys.stderr)
            return 1
        for path in applied["backups"]:
            print(f"  [備份] {path}")
        if args.no_backup:
            print("  [注意] 已用 --no-backup 跳過備份。")
        print(f"[完成] 新增計劃成員 {applied['memberships_added']} 筆"
              f"（計畫 {len(scan_result.pending)} 筆）。")
        event = applied["event"]
        if event is None:
            print(f"[完成] 創世審計 {MIGRATION_ACTION} 已存在，未重複寫入。")
        else:
            print(f"[完成] 已寫入審計 seq {event['seq']}（{MIGRATION_ACTION}，"
                  f"actor={MIGRATION_ACTOR_ID}）。")
        report = build_report(db, auth_db, configs, scan_result, mode=mode, at=at,
                              applied=applied, verified=None, actions=actions)
        code = 0

    if args.report:
        try:
            written = write_report(Path(args.report).expanduser(), report)
        except OSError as exc:
            print(f"[錯誤] 無法寫入報告：{exc}", file=sys.stderr)
            return 1
        print(f"[報告] JSON 摘要已寫入：{written}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
