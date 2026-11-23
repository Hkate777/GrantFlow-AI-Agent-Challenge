#!/usr/bin/env python3
"""舊個案計劃快照回填遷移（P0-08「版本化業務資料與遷移」）。

背景：未保存 `program_snapshot` 的舊版本 GrantFlow 在個案 payload 內只留計劃
編號。個案本身尚可沿用當前配置，但計劃配置一旦被移除或改版，
`/api/cases/{id}/pack` 的計劃來源回退鏈（簽發快照 → 收件快照 → 當前配置）就會
斷裂：舊個案匯出回 422，或出現「舊結果配新評分維度」的歷史包。本腳本把仍可由
`configs/` 載入的計劃寫回收件快照，讓這些舊個案重新具備版本鎖定能力。

數據形狀（見 src/kkg/workspace.py::_new_case 與 src/kkg/storage.py）：
    cases(id, program_id, application_key, payload)；payload 是整份個案的 JSON。
    本腳本只讀取其中 `application.program`、`rule_version`、`audit` 三處事實。

為何只附加、不改業務欄位：
    * 不遞增 `revision`：revision 表示「有人按業務流程改過個案」；遷移是資料
      形狀修補，若遞增，操作員的並發保護（409 重新載入）與審計線索都會失真。
    * 不改 `rule_version`：它記錄收件當時的規則版本，屬歷史事實；用當前配置
      覆寫會把舊個案誤標為按新規則審核。
    * 只寫 `program_snapshot`、`snapshot_backfill`，並追加一筆審計事件。回填
      所用的規則版本另記在 `snapshot_backfill.rule_version` 以便對賬；若它與
      個案的 `rule_version` 不同（配置在收件後改過），報告會列為警告。
    * 已簽發個案既有的 `decision.program_snapshot` 不動，回填只補個案層級快照。

安全性與可重跑性：
    * 預設 dry-run：以唯讀 URI 開啟資料庫，只掃描與報告，不寫入。
    * `--apply` 全程單一 `BEGIN IMMEDIATE` 交易（沿用 CaseStore.transaction），
      任何一步失敗即整批撤銷；寫入前先以 SQLite 在線備份 API 複製一份副本
      （預設 `<db>.bak-<UTC時間戳>`，同一秒重跑會自動加序號；`--no-backup`
      可明確跳過）。
    * 冪等：`program_snapshot` 已存在（非 None）的個案不再被改動，第二次
      `--apply` 的變更數為 0。
    * 計劃配置已移除：跳過並在報告列出，不虛構快照；payload 損壞（非法 JSON、
      缺 application.program）：記入錯誤清單，不中斷其他個案。
    * 交易內會重新讀取 payload 並再次確認快照仍然缺失，避免掃描與寫入之間有
      其他行程補上快照卻被覆寫。

用法：
    python scripts/migrate_cases.py --db data/workspace.db                 # dry-run
    python scripts/migrate_cases.py --db data/workspace.db --apply
    python scripts/migrate_cases.py --db data/workspace.db --verify        # 覆核殘餘
    python scripts/migrate_cases.py --db data/workspace.db --apply --report output/migration.json

退出碼：0 成功且無錯誤；1 有錯誤，或 `--verify` 時仍有可回填個案；2 參數或
環境問題（找不到資料庫／配置目錄、資料庫結構不符）。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from kkg.program import Program     # noqa: E402
from kkg.storage import CaseStore   # noqa: E402

BACKFILL_ACTION = "snapshot_backfilled"
BACKFILL_ACTOR = "系統（遷移）"
BACKUP_STAMP = "%Y%m%dT%H%M%SZ"


class MigrationError(RuntimeError):
    """遷移前置條件不成立（資料庫或配置目錄無法讀取），不應繼續寫入。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utc_stamp(moment: datetime | None = None) -> str:
    return (moment or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime(BACKUP_STAMP)


def load_programs(configs: Path) -> tuple[dict[str, Program], list[str]]:
    """載入配置目錄下所有 YAML 計劃定義，回傳（program_id 對應表, 錯誤清單）。

    單一配置檔載入失敗不會中斷其他計劃；該計劃的個案因而只會被列為「計劃配置
    已移除」而跳過——寧可少回填，也不虛構快照。
    """
    programs: dict[str, Program] = {}
    errors: list[str] = []
    for path in sorted(configs.glob("*.yaml")):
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


@dataclass
class Candidate:
    """可回填個案：缺 program_snapshot，且其計劃配置仍可載入。"""

    case_id: str
    app_id: str
    program_id: str
    case_rule_version: str
    snapshot_rule_version: str
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"case_id": self.case_id, "app_id": self.app_id, "program_id": self.program_id,
                "case_rule_version": self.case_rule_version,
                "snapshot_rule_version": self.snapshot_rule_version,
                "warnings": list(self.warnings)}


@dataclass
class Skipped:
    """計劃配置已移除的個案：跳過，且不虛構快照。"""

    case_id: str
    app_id: str
    program_id: str
    reason: str

    def as_dict(self) -> dict:
        return {"case_id": self.case_id, "app_id": self.app_id, "program_id": self.program_id,
                "reason": self.reason}


@dataclass
class Broken:
    """payload 損壞或缺必要結構的個案：記入錯誤，不中斷其他個案。"""

    case_id: str
    program_id: str
    error: str

    def as_dict(self) -> dict:
        return {"case_id": self.case_id, "program_id": self.program_id, "error": self.error}


@dataclass
class Scan:
    """一次掃描的分類結果。"""

    total: int = 0
    present: int = 0
    candidates: list[Candidate] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    errors: list[Broken] = field(default_factory=list)
    config_errors: list[str] = field(default_factory=list)

    @property
    def problem_count(self) -> int:
        return len(self.errors) + len(self.config_errors)


def _read_only_connection(db: Path) -> sqlite3.Connection:
    """以唯讀 URI 開啟資料庫：dry-run 與 --verify 在驅動層就不可能寫入。"""
    try:
        return sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise MigrationError(f"無法唯讀開啟資料庫 {db}：{exc}") from exc


def scan(db: Path, programs: dict[str, Program]) -> Scan:
    """掃描全部個案，分類為可回填／已具快照／計劃已移除／損壞。

    判定可回填的條件與審評要求一致：`program_snapshot` 鍵不存在或為 None，
    且該個案 `application.program` 指定的計劃仍在已載入的配置中。
    """
    result = Scan()
    connection = _read_only_connection(db)
    try:
        rows = connection.execute("SELECT id, program_id, payload FROM cases ORDER BY rowid").fetchall()
    except sqlite3.Error as exc:
        raise MigrationError(f"讀取 cases 表失敗（資料庫可能不是 GrantFlow 個案庫）：{exc}") from exc
    finally:
        connection.close()

    result.total = len(rows)
    for case_id, column_program, payload in rows:
        column_program = column_program or ""
        try:
            case = json.loads(payload)
        except (TypeError, ValueError) as exc:
            result.errors.append(Broken(case_id, column_program, f"payload 不是有效 JSON：{exc}"))
            continue
        if not isinstance(case, dict):
            result.errors.append(Broken(case_id, column_program, "payload 不是 JSON 物件"))
            continue
        application = case.get("application")
        program_id = application.get("program") if isinstance(application, dict) else None
        if not isinstance(program_id, str) or not program_id:
            result.errors.append(Broken(case_id, column_program, "payload 缺少 application.program"))
            continue
        if case.get("program_snapshot") is not None:
            result.present += 1
            continue
        program = programs.get(program_id)
        if program is None:
            result.skipped.append(Skipped(case_id, str(application.get("app_id") or ""), program_id,
                                          "計劃配置已移除，保留原狀不作虛構快照"))
            continue
        warnings: list[str] = []
        if column_program and column_program != program_id:
            warnings.append(f"資料表 program_id（{column_program}）與 payload 的 "
                            f"application.program（{program_id}）不一致，以 payload 為準")
        case_rule_version = case.get("rule_version") or ""
        if case_rule_version != program.rule_version:
            warnings.append(f"個案規則版本 {case_rule_version or '（空白）'} 與當前配置 "
                            f"{program.rule_version} 不同：回填的是當前配置快照，個案的 rule_version 保持不變")
        result.candidates.append(Candidate(case_id, str(application.get("app_id") or ""), program_id,
                                           str(case_rule_version), program.rule_version, warnings))
    return result


def _backfill(case: dict, program: Program, *, at: str) -> None:
    """就地把回填結果寫入個案 dict：只新增三個位置，不動任何業務欄位。"""
    case["program_snapshot"] = asdict(program)
    case["snapshot_backfill"] = {"at": at, "source": "migration", "rule_version": program.rule_version}
    if not isinstance(case.get("audit"), list):
        case["audit"] = []
    # 審計事件沿用 workspace._event 的鍵序，個案時間軸的呈現方式保持一致。
    case["audit"].append({
        "ts": at,
        "action": BACKFILL_ACTION,
        "actor": BACKFILL_ACTOR,
        "detail": f"回填計劃快照 {program.program_id}@{program.rule_version}"
                  "（原始個案未保存收件時的計劃設定）。",
    })


def apply_scan(db: Path, programs: dict[str, Program], candidates: list[Candidate], *,
               at: str | None = None) -> tuple[list[str], list[str]]:
    """在單一 BEGIN IMMEDIATE 交易內回填，回傳（已寫入個案 id, 交易期間改為略過）。

    交易內重新讀取 payload：若掃描與寫入之間已有其他行程補上快照，這裡不再
    覆寫。任何例外都會令整批交易撤銷（CaseStore 的交易管理器負責 rollback 並重拋）。
    """
    stamp = at or _now()
    applied: list[str] = []
    skipped: list[str] = []
    store = CaseStore(db)
    with store.transaction(write=True) as connection:
        for candidate in candidates:
            case = store.get(connection, candidate.case_id)
            program = programs.get(candidate.program_id)
            if program is None or case.get("program_snapshot") is not None:
                skipped.append(candidate.case_id)
                continue
            _backfill(case, program, at=stamp)
            store.update(connection, case)
            applied.append(candidate.case_id)
    return applied, skipped


def default_backup_path(db: Path, moment: datetime | None = None) -> Path:
    """預設備份路徑：`<db>.bak-<UTC時間戳>`；同一秒重跑時加序號，不覆寫舊備份。"""
    base = db.with_name(f"{db.name}.bak-{_utc_stamp(moment)}")
    if not base.exists():
        return base
    for index in range(2, 100):
        candidate = base.with_name(f"{base.name}-{index}")
        if not candidate.exists():
            return candidate
    raise MigrationError("同一秒內的備份檔過多，請以 --backup 指定路徑。")


def make_backup(db: Path, target: Path) -> Path:
    """以 SQLite 在線備份 API 複製個案庫：即使有並發讀取也得到一致的副本。"""
    if target.exists():
        raise MigrationError(f"備份目標已存在，請改用其他路徑或先移走舊檔：{target}")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(db)
        try:
            destination = sqlite3.connect(target)
            try:
                source.backup(destination)
            finally:
                destination.close()
        finally:
            source.close()
    except (OSError, sqlite3.Error) as exc:
        raise MigrationError(f"備份失敗：{exc}") from exc
    return target


def build_report(db: Path, configs: Path, result: Scan, *, mode: str, at: str,
                 backfilled: list[str], skipped_during_apply: list[str],
                 backup: Path | None, notes: list[str]) -> dict:
    """組出可保存的 JSON 摘要（供審計與人工覆核，不寫入資料庫）。"""
    return {
        "generated_at": at,
        "database": str(db.resolve()),
        "configs": str(configs.resolve()),
        "mode": mode,
        "changed": len(backfilled),
        "backup": str(backup) if backup is not None else None,
        "totals": {"cases": result.total, "candidates": len(result.candidates),
                   "already_backfilled": result.present,
                   "missing_program": len(result.skipped),
                   "errors": result.problem_count},
        "candidates": [item.as_dict() for item in result.candidates],
        "backfilled": list(backfilled),
        "skipped_missing_program": [item.as_dict() for item in result.skipped],
        "skipped_during_apply": list(skipped_during_apply),
        "errors": [item.as_dict() for item in result.errors],
        "config_errors": list(result.config_errors),
        "notes": list(notes),
    }


def write_report(path: Path, report: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _print_scan(result: Scan) -> None:
    for message in result.config_errors:
        print(f"  [錯誤] 配置載入失敗：{message}")
    for candidate in result.candidates:
        label = candidate.app_id or "（無申請編號）"
        print(f"  [可回填] {candidate.case_id} · {candidate.program_id}"
              f"@{candidate.snapshot_rule_version} · {label}")
        for warning in candidate.warnings:
            print(f"    [注意] {warning}")
    for skipped in result.skipped:
        print(f"  [略過] {skipped.case_id} · {skipped.program_id} · {skipped.reason}")
    for broken in result.errors:
        print(f"  [錯誤] {broken.case_id} · {broken.error}")
    print(f"[摘要] 個案總數 {result.total}；可回填 {len(result.candidates)}；"
          f"已具快照 {result.present}；計劃已移除 {len(result.skipped)}；"
          f"錯誤 {result.problem_count}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrate_cases.py",
        description="回填舊個案缺少的計劃快照（P0-08）。預設 dry-run，--apply 才寫入。",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True, help="個案資料庫路徑（GrantFlow workspace.db）")
    parser.add_argument("--configs", default=str(ROOT / "configs"),
                        help="計劃配置目錄（預設 repo/configs）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="實際寫入（單一 BEGIN IMMEDIATE 交易）")
    mode.add_argument("--verify", action="store_true",
                      help="只覆核是否仍有可回填個案；沒有殘餘才以狀態碼 0 結束")
    backup = parser.add_mutually_exclusive_group()
    backup.add_argument("--backup", metavar="PATH", help="備份路徑（--apply 時使用）")
    backup.add_argument("--no-backup", action="store_true", help="--apply 時明確跳過備份（不建議）")
    parser.add_argument("--report", metavar="PATH", help="把 JSON 摘要寫入此路徑")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    db = Path(args.db).expanduser()
    configs = Path(args.configs).expanduser()
    mode = "verify" if args.verify else "apply" if args.apply else "dry-run"
    at = _now()

    print("[計劃] GrantFlow 舊個案計劃快照回填（P0-08）")
    print(f"  資料庫：{db}")
    print(f"  配置目錄：{configs}")
    print(f"  模式：{mode}" + ("（只讀覆核）" if mode == "verify"
                              else "（不寫入資料庫）" if mode == "dry-run" else "（寫入）"))
    if not db.is_file():
        print(f"[錯誤] 找不到資料庫：{db}", file=sys.stderr)
        return 2
    if not configs.is_dir():
        print(f"[錯誤] 找不到配置目錄：{configs}", file=sys.stderr)
        return 2

    programs, config_errors = load_programs(configs)
    print(f"  已載入計劃配置：{len(programs)} 份"
          + (f"；載入失敗 {len(config_errors)} 份" if config_errors else ""))

    try:
        result = scan(db, programs)
    except MigrationError as exc:
        print(f"[錯誤] {exc}", file=sys.stderr)
        return 2
    result.config_errors = config_errors
    _print_scan(result)

    backfilled: list[str] = []
    skipped_during_apply: list[str] = []
    backup_used: Path | None = None
    notes: list[str] = []
    exit_code = 1 if result.problem_count else 0

    if mode == "apply":
        if args.no_backup:
            notes.append("已用 --no-backup 跳過備份。")
            print("[備份] 已按要求跳過備份。")
        else:
            target = Path(args.backup).expanduser() if args.backup else default_backup_path(db)
            try:
                backup_used = make_backup(db, target)
            except MigrationError as exc:
                print(f"[錯誤] {exc}", file=sys.stderr)
                return 1
            print(f"[備份] 已備份至：{backup_used}")
        if result.candidates:
            try:
                backfilled, skipped_during_apply = apply_scan(db, programs, result.candidates, at=at)
            except (MigrationError, sqlite3.Error, ValueError, KeyError, LookupError) as exc:
                print(f"[錯誤] 回填失敗，交易已撤銷，資料庫未變更：{exc}", file=sys.stderr)
                return 1
            print(f"[完成] 已回填 {len(backfilled)} 個個案（單一交易已提交）。")
            for case_id in backfilled:
                print(f"  [已寫入] {case_id}")
            for case_id in skipped_during_apply:
                print(f"  [略過] {case_id} · 交易期間已具快照或計劃配置已變更")
            if not backfilled:
                notes.append("本次交易沒有寫入任何個案。")
        else:
            print("[完成] 沒有可回填的個案，資料庫未寫入。")
            notes.append("沒有可回填的個案。")
    elif mode == "verify":
        if result.candidates:
            # 覆核用途：仍有殘餘即以非零狀態碼結束，可直接接在部署檢查之後。
            exit_code = 1
            print(f"[待辦] 仍有 {len(result.candidates)} 個個案缺計劃快照，請以 --apply 回填。")
        else:
            print("[完成] 覆核通過：沒有需要回填的個案。")
    else:
        print("[完成] dry-run 模式未寫入資料庫；確認清單無誤後加 --apply 執行回填。")
        notes.append("dry-run 未寫入資料庫。")

    if result.problem_count:
        print(f"[注意] 有 {result.problem_count} 項錯誤需人工處理，詳見上方清單。", file=sys.stderr)

    report = build_report(db, configs, result, mode=mode, at=at, backfilled=backfilled,
                          skipped_during_apply=skipped_during_apply, backup=backup_used,
                          notes=notes)
    if args.report:
        try:
            written = write_report(Path(args.report).expanduser(), report)
        except OSError as exc:
            print(f"[錯誤] 無法寫入報告：{exc}（資料庫變更已完成，見上方摘要）", file=sys.stderr)
            return 1
        print(f"[報告] JSON 摘要已寫入：{written}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
