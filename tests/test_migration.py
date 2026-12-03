"""遷移腳本的驗收測試：舊個案快照回填（P0-08）與企業信任遷移（Task 7）。

上半部（``scripts/migrate_cases.py``）：每個測試都在 tempfile 建立的暫存目錄內
建庫，不接觸 output/、也不接觸任何既有 SQLite 檔；測試以 sqlite3 直接寫出
「未保存 program_snapshot」的舊格式 payload，重現升級前的資料形狀。

下半部（``scripts/migrate_enterprise.py``）：計劃成員回填、審計鏈創世事件與
``--verify``；一律在 pytest 的 ``tmp_path`` 內建出「升級前」的個案庫與認證庫。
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

from kkg.auth import AuthStore  # noqa: E402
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


# ---------- 企業信任遷移：scripts/migrate_enterprise.py（Task 7） ----------
#
# 驗收面：dry-run 不寫庫、apply 建立成員／創世審計／備份、重跑冪等且不改收窄
# 過的角色、--verify 通過與否、退出碼，以及全程不接觸 repo 內任何真實資料庫。


def _load_enterprise_module():
    """以檔案路徑載入 scripts/migrate_enterprise.py（scripts/ 不是套件）。"""
    path = ROOT / "scripts" / "migrate_enterprise.py"
    name = "grantflow_migrate_enterprise"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


enterprise = _load_enterprise_module()

ENTERPRISE_CONFIGS = ("program_demo.yaml", "campus_pilot.yaml")
ENTERPRISE_PLANS = {"HK-ACC-2027", "HK-CAMPUS-2027"}
# (賬號, 顯示名, 全局角色)：admin／audit 是全局例外，不進成員表。
ENTERPRISE_ACCOUNTS = (("admin", "系統管理員", "admin"), ("auditor", "審計員", "audit"),
                       ("demo", "本機演示員", "operator"), ("reviewer_demo", "評審員", "reviewer"),
                       ("approver_demo", "主管", "approver"), ("finance_demo", "財務", "finance"))


def _ent_workspace(root: Path) -> dict:
    """在 tmp_path 建出「升級前」的工作區：舊個案庫、舊認證庫與計劃配置。"""
    configs = root / "configs"
    configs.mkdir()
    for name in ENTERPRISE_CONFIGS:
        (configs / name).write_text((ROOT / "configs" / name).read_text(encoding="utf-8"),
                                    encoding="utf-8")
    auth_db = root / "auth.sqlite3"
    store = AuthStore(auth_db)
    for account_id, display_name, role in ENTERPRISE_ACCOUNTS:
        store.create_account(account_id, display_name, "demo-pass", role=role)
    db = root / "grantflow.sqlite3"
    connection = sqlite3.connect(db)
    try:
        connection.execute(CASES_TABLE)
        connection.execute("INSERT INTO cases VALUES ('case-a', 'HK-ACC-2027', 'app-a', '{}')")
        connection.execute("INSERT INTO cases VALUES ('case-b', 'HK-CAMPUS-2027', 'app-b', '{}')")
        connection.commit()
    finally:
        connection.close()
    return {"root": root, "configs": configs, "db": db, "auth_db": auth_db}


def _ent_run(workspace: dict, *args: str) -> int:
    return enterprise.main(["--db", str(workspace["db"]),
                            "--auth-db", str(workspace["auth_db"]),
                            "--configs", str(workspace["configs"]), *args])


def _ent_tables(db: Path) -> set[str]:
    connection = sqlite3.connect(db)
    try:
        return {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        connection.close()


def _ent_members(auth_db: Path) -> set[tuple[str, str, str]]:
    connection = sqlite3.connect(auth_db)
    try:
        return {(row[0], row[1], row[2]) for row in connection.execute(
            "SELECT plan_id, account_id, role FROM plan_members")}
    finally:
        connection.close()


def _ent_audit(db: Path) -> list[tuple]:
    connection = sqlite3.connect(db)
    try:
        return connection.execute(
            "SELECT seq, action, actor_id, prev_hash FROM audit_events ORDER BY seq").fetchall()
    finally:
        connection.close()


def _ent_backups(root: Path) -> list[Path]:
    return sorted(root.glob("*.bak-*"))


def test_enterprise_dry_run_reports_plan_without_writing(tmp_path):
    """dry-run：印出計畫與待補數量，但不建表、不寫成員、不留備份。"""
    workspace = _ent_workspace(tmp_path)
    report_path = tmp_path / "dry.json"

    assert _ent_run(workspace, "--report", str(report_path)) == 0

    assert "audit_events" not in _ent_tables(workspace["db"])
    assert _ent_members(workspace["auth_db"]) == set()
    assert _ent_backups(tmp_path) == []
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["mode"] == "dry-run"
    assert set(report["plans"]) == ENTERPRISE_PLANS
    # 4 個非 admin／audit 賬號 × 2 個計劃。
    assert report["totals"]["memberships_pending"] == 8
    assert report["applied"]["memberships_added"] == 0
    assert any("audit_events" in action for action in report["actions"])


def test_enterprise_apply_creates_members_genesis_and_backups(tmp_path):
    """apply：非 admin／audit 賬號按全局角色加入每個計劃、寫創世審計、兩個庫都有備份。"""
    workspace = _ent_workspace(tmp_path)

    assert _ent_run(workspace, "--apply") == 0

    members = _ent_members(workspace["auth_db"])
    assert {plan for plan, _account, _role in members} == ENTERPRISE_PLANS
    assert ("HK-ACC-2027", "demo", "operator") in members
    assert ("HK-ACC-2027", "reviewer_demo", "reviewer") in members
    assert ("HK-CAMPUS-2027", "approver_demo", "approver") in members
    assert ("HK-CAMPUS-2027", "finance_demo", "finance") in members
    assert not any(account in ("admin", "auditor") for _plan, account, _role in members)

    events = _ent_audit(workspace["db"])
    assert len(events) == 1
    seq, action, actor_id, prev_hash = events[0]
    assert (seq, action, actor_id) == (1, "system_migrated", "system")
    assert prev_hash == "0" * 64
    assert {"audit_events", "audit_seals"} <= _ent_tables(workspace["db"])

    backups = _ent_backups(tmp_path)
    assert sorted(path.name.rsplit(".bak-", 1)[0] for path in backups) == [
        "auth.sqlite3", "grantflow.sqlite3"]
    # 備份保留遷移前狀態：認證庫還沒有成員、個案庫還沒有審計鏈。
    auth_backup = next(path for path in backups if path.name.startswith("auth.sqlite3"))
    case_backup = next(path for path in backups if path.name.startswith("grantflow.sqlite3"))
    assert _ent_members(auth_backup) == set()
    assert "audit_events" not in _ent_tables(case_backup)


def test_enterprise_second_apply_is_idempotent_and_keeps_narrowed_roles(tmp_path):
    """重跑：不再新增成員、不重複創世事件，且不把管理員收窄過的角色改回全局角色。"""
    workspace = _ent_workspace(tmp_path)
    assert _ent_run(workspace, "--apply", "--no-backup") == 0
    connection = sqlite3.connect(workspace["auth_db"])
    try:
        connection.execute("UPDATE plan_members SET role='finance'"
                           " WHERE plan_id='HK-ACC-2027' AND account_id='reviewer_demo'")
        connection.commit()
    finally:
        connection.close()

    report_path = tmp_path / "second.json"
    assert _ent_run(workspace, "--apply", "--no-backup", "--report", str(report_path)) == 0

    members = _ent_members(workspace["auth_db"])
    assert len(members) == 8
    assert ("HK-ACC-2027", "reviewer_demo", "finance") in members
    assert len(_ent_audit(workspace["db"])) == 1
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["applied"]["memberships_added"] == 0
    assert report["applied"]["audit_event"] is None
    assert report["applied"]["backups"] == []


def test_enterprise_verify_fails_before_apply_and_passes_after(tmp_path):
    """--verify：遷移前指出缺表／缺成員並回 1；apply 後回 0，且覆核本身不寫庫。"""
    workspace = _ent_workspace(tmp_path)

    assert _ent_run(workspace, "--verify") == 1

    assert _ent_run(workspace, "--apply", "--no-backup") == 0
    report_path = tmp_path / "verify.json"
    assert _ent_run(workspace, "--verify", "--report", str(report_path)) == 0

    result = json.loads(report_path.read_text(encoding="utf-8"))["verify"]
    assert result["ok"] is True
    assert result["mismatches"] == []
    assert result["chain"]["ok"] is True
    # 覆核不寫庫：成員與審計鏈維持 apply 後的狀態。
    assert len(_ent_members(workspace["auth_db"])) == 8
    assert len(_ent_audit(workspace["db"])) == 1
    assert _ent_backups(tmp_path) == []


def test_enterprise_verify_detects_missing_membership(tmp_path):
    """撤銷一筆成員後覆核：指名賬號與計劃，並以非零狀態碼結束。"""
    workspace = _ent_workspace(tmp_path)
    assert _ent_run(workspace, "--apply", "--no-backup") == 0
    connection = sqlite3.connect(workspace["auth_db"])
    try:
        connection.execute("DELETE FROM plan_members"
                           " WHERE plan_id='HK-CAMPUS-2027' AND account_id='demo'")
        connection.commit()
    finally:
        connection.close()
    report_path = tmp_path / "verify-missing.json"

    assert _ent_run(workspace, "--verify", "--report", str(report_path)) == 1

    mismatches = json.loads(report_path.read_text(encoding="utf-8"))["verify"]["mismatches"]
    assert len(mismatches) == 1
    assert "demo" in mismatches[0] and "HK-CAMPUS-2027" in mismatches[0]


def test_enterprise_verify_detects_tampered_audit_chain(tmp_path):
    """改寫任一審計事件欄位：覆核必須以非零狀態碼指出鏈異常。"""
    workspace = _ent_workspace(tmp_path)
    assert _ent_run(workspace, "--apply", "--no-backup") == 0
    connection = sqlite3.connect(workspace["db"])
    try:
        connection.execute("UPDATE audit_events SET detail='tampered' WHERE seq=1")
        connection.commit()
    finally:
        connection.close()
    report_path = tmp_path / "verify-chain.json"

    assert _ent_run(workspace, "--verify", "--report", str(report_path)) == 1

    result = json.loads(report_path.read_text(encoding="utf-8"))["verify"]
    assert result["ok"] is False
    assert result["chain"]["first_bad"] == 1
    assert any("審計鏈" in message for message in result["mismatches"])


def test_enterprise_backup_directory_and_no_backup(tmp_path):
    """--no-backup 不產生備份；--backup DIR 把兩個庫的備份放進指定目錄。"""
    workspace = _ent_workspace(tmp_path)
    assert _ent_run(workspace, "--apply", "--no-backup") == 0
    assert _ent_backups(tmp_path) == []

    target = tmp_path / "backups"
    assert _ent_run(workspace, "--apply", "--backup", str(target)) == 0

    names = sorted(path.name for path in target.glob("*.bak-*"))
    assert len(names) == 2
    assert names[0].startswith("auth.sqlite3.bak-")
    assert names[1].startswith("grantflow.sqlite3.bak-")


def test_enterprise_missing_database_or_configs_exit_two(tmp_path):
    """前置條件不成立回 2（參數／環境問題），不是 1（覆核不一致）。"""
    workspace = _ent_workspace(tmp_path)
    assert enterprise.main(["--db", str(tmp_path / "missing.sqlite3"),
                            "--auth-db", str(workspace["auth_db"]),
                            "--configs", str(workspace["configs"])]) == 2

    empty = tmp_path / "empty-configs"
    empty.mkdir()
    assert enterprise.main(["--db", str(workspace["db"]),
                            "--auth-db", str(workspace["auth_db"]),
                            "--configs", str(empty)]) == 2


# ---------------------------------------------------------------------------
# 計劃內模組化遷移：src/kkg/migrate.py + scripts/migrate.py（隊友線）
# 與上方 scripts/migrate_cases.py 是兩套並存的 P0-08 實現：本組測試覆蓋
# 模組化的最小實現（dry-run/冪等/不覆蓋既有快照/unresolved 不臆造）。
# ---------------------------------------------------------------------------


import json

from kkg.migrate import migrate_snapshots
from kkg.program import Program
from kkg.storage import CaseStore


def _kkg_programs() -> dict[str, Program]:
    from pathlib import Path
    import sys
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "src"))
    return {"HK-ACC-2027": Program.load(root / "configs" / "program_demo.yaml")}


def _kkg_insert_case(store: CaseStore, case_id: str, *, with_snapshot: bool,
                 program_id: str = "HK-ACC-2027") -> None:
    case = {
        "id": case_id,
        "application": {"program": program_id, "app_id": case_id.lower(),
                        "app_name": "T", "applicant": "A", "email": "a@b.test",
                        "team": [], "fields": {}, "docs": []},
        "channel": "web", "revision": 1, "received_at": "2026-01-01T00:00:00+00:00",
        "assignments": [], "scores": [], "audit": [],
        "project": {"milestones": [], "periodic_reports": [], "disbursements": []},
    }
    if with_snapshot:
        case["program_snapshot"] = {"marker": "original"}
    with store.transaction(write=True) as connection:
        store.insert(connection, case)


def _kkg_has_snapshot(db, case_id: str) -> bool:
    with CaseStore(db).transaction() as connection:
        case = connection.execute("SELECT payload FROM cases WHERE id = ?", (case_id,)).fetchone()
    return bool(json.loads(case[0]).get("program_snapshot"))


def test_dry_run_reports_without_writing(tmp_path):
    db = str(tmp_path / "c.sqlite3")
    store = CaseStore(db)
    _kkg_insert_case(store, "OLD-1", with_snapshot=False)
    report = migrate_snapshots(db, _kkg_programs(), apply=False)
    assert report["total"] == 1
    assert report["migrated"] == 1
    assert report["applied"] is False
    assert _kkg_has_snapshot(db, "OLD-1") is False


def test_apply_fills_snapshot_and_is_idempotent(tmp_path):
    db = str(tmp_path / "c.sqlite3")
    store = CaseStore(db)
    _kkg_insert_case(store, "OLD-1", with_snapshot=False)
    _kkg_insert_case(store, "NEW-1", with_snapshot=True)

    first = migrate_snapshots(db, _kkg_programs(), apply=True)
    assert first["migrated"] == 1
    assert first["already_ok"] == 1
    assert _kkg_has_snapshot(db, "OLD-1") is True
    with store.transaction() as connection:
        old = connection.execute("SELECT payload FROM cases WHERE id = 'OLD-1'").fetchone()
    snapshot = json.loads(old[0])["program_snapshot"]
    assert snapshot["program_id"] == "HK-ACC-2027"

    # 再跑一次：已有快照的不動，migrated 歸零。
    second = migrate_snapshots(db, _kkg_programs(), apply=True)
    assert second["migrated"] == 0
    assert second["already_ok"] == 2


def test_unresolved_program_is_reported_not_guessed(tmp_path):
    db = str(tmp_path / "c.sqlite3")
    store = CaseStore(db)
    _kkg_insert_case(store, "GONE-1", with_snapshot=False, program_id="REMOVED-PLAN")
    report = migrate_snapshots(db, _kkg_programs(), apply=True)
    assert report["migrated"] == 0
    assert report["unresolved"] == [{"id": "GONE-1", "program_id": "REMOVED-PLAN"}]
    assert _kkg_has_snapshot(db, "GONE-1") is False


def test_original_snapshot_not_overwritten(tmp_path):
    """已有快照（即使看似舊格式）不被當前配置覆蓋，保護簽發時鎖定的規則版本。"""
    db = str(tmp_path / "c.sqlite3")
    store = CaseStore(db)
    _kkg_insert_case(store, "SIGNED-1", with_snapshot=True)
    migrate_snapshots(db, _kkg_programs(), apply=True)
    with store.transaction() as connection:
        row = connection.execute("SELECT payload FROM cases WHERE id = 'SIGNED-1'").fetchone()
    assert json.loads(row[0])["program_snapshot"] == {"marker": "original"}
