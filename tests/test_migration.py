"""舊個案資料遷移腳本（scripts/migrate_cases.py）的驗收測試（P0-08）。

每個測試都在 tempfile 建立的暫存目錄內建庫，不接觸 output/、也不接觸任何
既有 SQLite 檔。測試以 sqlite3 直接寫出「未保存 program_snapshot」的舊格式
payload，重現升級前的資料形狀。
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kkg.program import Program  # noqa: E402


def _load_migration_module():
    """以檔案路徑載入 scripts/migrate_cases.py（scripts/ 不是套件）。"""
    path = ROOT / "scripts" / "migrate_cases.py"
    name = "grantflow_migrate_cases"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    # dataclass 需要模組先註冊在 sys.modules，才能解析延遲求值的字串型別註解。
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


migration = _load_migration_module()

DEMO_CONFIG = ROOT / "configs" / "program_demo.yaml"

CASES_TABLE = """CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY,
    program_id TEXT NOT NULL,
    application_key TEXT NOT NULL,
    payload TEXT NOT NULL,
    UNIQUE (program_id, application_key)
)"""


@contextmanager
def _sandbox():
    """建立暫存目錄（tempfile），內含空的 configs/ 目錄。"""
    with tempfile.TemporaryDirectory(prefix="grantflow-migration-") as folder:
        root = Path(folder)
        (root / "configs").mkdir()
        yield root


def _install_config(root: Path) -> Program:
    """把示範計劃配置複製進暫存配置目錄，回傳載入後的 Program。"""
    target = root / "configs" / "program_demo.yaml"
    target.write_text(DEMO_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
    return Program.load(target)


def _create_schema(db: Path) -> None:
    """建立與 src/kkg/storage.py 一致的 cases 表，模擬既有生產庫。"""
    connection = sqlite3.connect(db)
    try:
        connection.execute(CASES_TABLE)
        connection.commit()
    finally:
        connection.close()


def _insert_row(db: Path, case_id: str, program_id: str, application_key: str, payload_text: str) -> None:
    connection = sqlite3.connect(db)
    try:
        connection.execute("INSERT INTO cases VALUES (?, ?, ?, ?)",
                           (case_id, program_id, application_key, payload_text))
        connection.commit()
    finally:
        connection.close()


def _insert_case(db: Path, case: dict) -> None:
    """以既有的（program_id, application_key）慣例寫入一個舊格式個案。"""
    application = case["application"]
    _insert_row(db, case["id"], application["program"], application["app_id"].casefold(),
                json.dumps(case, ensure_ascii=False, separators=(",", ":")))


def _legacy_case(case_id: str, program_id: str, app_id: str, *, rule_version: str,
                 revision: int = 3, snapshot: dict | None = None) -> dict:
    """建出升級前的個案 payload：除 program_snapshot 外沿用現行欄位形狀。"""
    case = {
        "id": case_id,
        "application": {"app_id": app_id, "program": program_id, "title": "舊個案標題",
                        "applicant": "舊團隊", "email": "legacy@example.test", "team": ["成員甲"],
                        "fields": {"budget": 120000}, "docs": []},
        "channel": "portal",
        "received_at": "2026-01-05T00:00:00+00:00",
        "revision": revision,
        "receipt": f"legacy:{app_id}",
        "rule_version": rule_version,
        "extracted": {"_program_name": "舊計劃"},
        "audit": [{"ts": "2026-01-05T00:00:00+00:00", "action": "received", "actor": "系統",
                   "detail": f"{app_id} · portal · {program_id}"}],
        "scores": [],
        "resolution": None,
        "decision": None,
        "project": {"milestones": [], "periodic_reports": [], "disbursements": []},
    }
    if snapshot is not None:
        case["program_snapshot"] = snapshot
    return case


def _payloads(db: Path) -> dict[str, str]:
    """讀回每個個案的原始 payload 字串，用於比對是否真的沒被寫入。"""
    connection = sqlite3.connect(db)
    try:
        return {row[0]: row[1] for row in connection.execute("SELECT id, payload FROM cases")}
    finally:
        connection.close()


def _payload(db: Path, case_id: str) -> dict:
    return json.loads(_payloads(db)[case_id])


def _run(root: Path, *args: str) -> int:
    """以 CLI 參數執行遷移，回傳結束碼（stdout 交由 pytest 擷取）。"""
    return migration.main(["--db", str(root / "workspace.db"),
                           "--configs", str(root / "configs"), *args])


def _seed_one(root: Path, program: Program) -> dict:
    """建庫並放入一個可回填的舊個案，回傳其 payload。"""
    db = root / "workspace.db"
    _create_schema(db)
    case = _legacy_case("case-legacy", program.program_id, "APP-OLD-1",
                        rule_version=program.rule_version)
    _insert_case(db, case)
    return case


def test_dry_run_reports_candidates_without_writing():
    """dry-run 只列清單：payload 一字不改，報告標明變更數為 0。"""
    with _sandbox() as root:
        program = _install_config(root)
        _seed_one(root, program)
        db = root / "workspace.db"
        before = _payloads(db)
        report_path = root / "report-dry.json"

        code = _run(root, "--report", str(report_path))

        assert code == 0
        assert _payloads(db) == before
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["mode"] == "dry-run"
        assert report["changed"] == 0
        assert [item["case_id"] for item in report["candidates"]] == ["case-legacy"]


def test_apply_backfills_snapshot_rebuildable_and_rule_version_consistent():
    """apply 後 snapshot 可由 Program.from_snapshot 重建，規則版本與配置一致。"""
    with _sandbox() as root:
        program = _install_config(root)
        _seed_one(root, program)
        db = root / "workspace.db"

        assert _run(root, "--apply", "--no-backup") == 0

        case = _payload(db, "case-legacy")
        rebuilt = Program.from_snapshot(case["program_snapshot"])
        assert rebuilt.rule_version == program.rule_version
        assert rebuilt.program_id == program.program_id
        assert case["rule_version"] == program.rule_version
        assert case["snapshot_backfill"]["source"] == "migration"
        assert case["snapshot_backfill"]["rule_version"] == program.rule_version
        assert case["snapshot_backfill"]["at"]
        # --no-backup 明確跳過備份，暫存目錄不應出現備份檔。
        assert not list(root.glob("workspace.db.bak-*"))


def test_backfill_only_appends_audit_event_and_keeps_business_fields():
    """回填只追加審計事件：revision、rule_version 與業務欄位原樣保留。"""
    with _sandbox() as root:
        program = _install_config(root)
        legacy = _seed_one(root, program)
        db = root / "workspace.db"

        assert _run(root, "--apply", "--no-backup") == 0

        case = _payload(db, "case-legacy")
        assert case["revision"] == legacy["revision"]
        assert case["rule_version"] == legacy["rule_version"]
        assert case["application"] == legacy["application"]
        assert case["audit"][0]["action"] == "received"
        events = [row for row in case["audit"] if row["action"] == "snapshot_backfilled"]
        assert len(events) == 1
        assert events[0]["actor"] == "系統（遷移）"
        assert "回填" in events[0]["detail"]


def test_second_apply_changes_nothing():
    """冪等：第二次 --apply 變更數為 0，payload 位元組完全相同。"""
    with _sandbox() as root:
        program = _install_config(root)
        _seed_one(root, program)
        db = root / "workspace.db"
        assert _run(root, "--apply", "--no-backup") == 0
        after_first = _payloads(db)

        report_path = root / "report-second.json"
        code = _run(root, "--apply", "--no-backup", "--report", str(report_path))

        assert code == 0
        assert _payloads(db) == after_first
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["changed"] == 0
        assert report["candidates"] == []
        assert report["totals"]["already_backfilled"] == 1


def test_apply_creates_timestamped_backup_by_default():
    """--apply 預設備份到 <db>.bak-<UTC時間戳>，且備份保留遷移前狀態。"""
    with _sandbox() as root:
        program = _install_config(root)
        _seed_one(root, program)
        db = root / "workspace.db"
        before = _payloads(db)

        assert _run(root, "--apply") == 0

        backups = list(root.glob("workspace.db.bak-*"))
        assert len(backups) == 1
        assert backups[0].name.startswith("workspace.db.bak-")
        assert _payloads(backups[0]) == before
        # 自訂 --backup 路徑同樣可用（此時已無可回填個案）。
        custom = root / "manual-backup.db"
        assert _run(root, "--apply", "--backup", str(custom)) == 0
        assert custom.is_file()
        assert list(root.glob("workspace.db.bak-*")) == backups
        # 同一秒重跑時自動加序號，不覆寫既有備份（以固定時間驗證命名規則）。
        fixed = datetime(2026, 1, 1, tzinfo=timezone.utc)
        first = migration.default_backup_path(root / "workspace.db", moment=fixed)
        first.touch()
        assert migration.default_backup_path(root / "workspace.db", moment=fixed).name == first.name + "-2"


def test_missing_program_case_is_skipped_and_reported():
    """計劃配置已移除的個案：不虛構快照、原樣保留，並在報告列出。"""
    with _sandbox() as root:
        _install_config(root)
        db = root / "workspace.db"
        _create_schema(db)
        gone = _legacy_case("case-gone", "HK-GONE-2027", "APP-GONE-1", rule_version="deadbeefdeadbeef")
        _insert_case(db, gone)
        before = _payloads(db)
        report_path = root / "report-gone.json"

        code = _run(root, "--apply", "--no-backup", "--report", str(report_path))

        assert code == 0  # 缺計劃不屬錯誤：安全跳過
        assert _payloads(db)["case-gone"] == before["case-gone"]
        assert "program_snapshot" not in json.loads(before["case-gone"])
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["changed"] == 0
        assert report["totals"]["missing_program"] == 1
        assert report["skipped_missing_program"][0]["case_id"] == "case-gone"
        assert report["skipped_missing_program"][0]["program_id"] == "HK-GONE-2027"


def test_corrupt_payload_is_reported_without_blocking_other_cases():
    """payload 損壞：記入錯誤清單，其他個案照常回填，行程以非零狀態碼結束。"""
    with _sandbox() as root:
        program = _install_config(root)
        _seed_one(root, program)
        db = root / "workspace.db"
        broken_text = "{不是合法 JSON"
        _insert_row(db, "case-broken", "HK-ACC-2027", "app-broken-1", broken_text)
        report_path = root / "report-broken.json"

        code = _run(root, "--apply", "--no-backup", "--report", str(report_path))

        assert code == 1
        assert "program_snapshot" in _payload(db, "case-legacy")
        assert _payloads(db)["case-broken"] == broken_text
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert [item["case_id"] for item in report["errors"]] == ["case-broken"]
        assert report["changed"] == 1


def test_failed_transaction_rolls_back_every_backfill(monkeypatch):
    """交易內任一步失敗：整批撤銷，先前已寫入的個案一併復原，不留半套遷移。"""
    with _sandbox() as root:
        program = _install_config(root)
        db = root / "workspace.db"
        _create_schema(db)
        for index in (1, 2):
            _insert_case(db, _legacy_case(f"case-{index}", program.program_id, f"APP-OLD-{index}",
                                          rule_version=program.rule_version))
        before = _payloads(db)
        original = migration._backfill
        calls = {"count": 0}

        def flaky(case, target, *, at):
            # 故障注入：第二個個案才失敗，證明第一個已寫入的變更會被整批撤銷。
            calls["count"] += 1
            if calls["count"] == 2:
                raise ValueError("模擬第二個個案寫入失敗")
            original(case, target, at=at)

        monkeypatch.setattr(migration, "_backfill", flaky)
        code = _run(root, "--apply", "--no-backup")

        assert calls["count"] == 2
        assert code == 1
        assert _payloads(db) == before


def test_verify_mode_reports_remaining_candidates():
    """--verify 只覆核：遷移前回 1 並指出殘餘，遷移後回 0，全程不寫入。"""
    with _sandbox() as root:
        program = _install_config(root)
        _seed_one(root, program)
        db = root / "workspace.db"
        before = _payloads(db)

        assert _run(root, "--verify") == 1
        assert _payloads(db) == before
        assert _run(root, "--apply", "--no-backup") == 0
        assert _run(root, "--verify") == 0
