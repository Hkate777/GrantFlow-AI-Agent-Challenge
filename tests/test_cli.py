import json
import subprocess
import sys
from pathlib import Path

from kkg.pipeline import load_applications


BASE = Path(__file__).resolve().parents[1]


def test_cli_emits_draft_and_structured_review_without_overwriting_prior_run(tmp_path):
    output = tmp_path / "results"
    command = [sys.executable, "-X", "utf8", str(BASE / "cli.py"), "--out", str(output)]
    first = subprocess.run(command, cwd=BASE, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert first.returncode == 0, first.stderr
    path = output / "review/APP-2027-002_review.json"
    review = json.loads(path.read_text(encoding="utf-8"))
    assert review["status"] == "pending_deliberation"
    assert review["notice"] is None
    assert len(review["comments"]) == 2
    previous = (output / "audit_log.json").read_bytes()
    second = subprocess.run(command, cwd=BASE, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert second.returncode == 0, second.stderr
    assert (output / "audit_log.json").read_bytes() == previous
    assert len(list(output.glob("runs/*/audit_log.json"))) == 1


def test_directory_import_keeps_valid_applications_after_a_broken_manifest(tmp_path):
    bad = tmp_path / "a-invalid"
    good = tmp_path / "b-valid"
    bad.mkdir()
    good.mkdir()
    (bad / "meta.json").write_text("{", encoding="utf-8")
    (good / "meta.json").write_text('{"app_id":"VALID-1"}', encoding="utf-8")
    errors = []
    applications = load_applications(tmp_path, errors=errors)
    assert [app.app_id for app in applications] == ["VALID-1"]
    assert len(errors) == 1
    assert "a-invalid" in errors[0]


def test_cleanup_subcommand_removes_expired_challenges_and_sessions(tmp_path):
    """cli.py cleanup 清掉過期挑戰與過期會話，並列印各自刪除行數。"""
    import sqlite3

    from kkg.login_guard import LoginChallengeStore
    from kkg.session import WebSessionStore

    database = tmp_path / "grantflow.sqlite3"
    auth_db = tmp_path / "auth.sqlite3"
    challenges = LoginChallengeStore(auth_db)
    sessions = WebSessionStore(auth_db)
    import time
    challenges.create("acct-expired", ip_hash="h", region="8.8.8.0/24",
                      now=1000.0, ttl=5)  # 1970 年即過期
    challenges.create("acct-active", ip_hash="h", region="8.8.8.0/24",
                      now=time.time(), ttl=600)  # 真實現在＋10 分鐘：有效
    connection = sqlite3.connect(auth_db)
    try:
        connection.execute(
            "INSERT INTO web_sessions (token_hash, account_id, created_at,"
            " expires_at, last_seen, revoked, csrf_secret, idle_expires_at)"
            " VALUES ('expired-hash', 'acct-expired', '2020-01-01T00:00:00+00:00',"
            " '2020-01-01T01:00:00+00:00', '2020-01-01T00:00:00+00:00', 0, 'x',"
            " '2020-01-01T00:30:00+00:00')")
        connection.commit()
    finally:
        connection.close()
    command = [sys.executable, "-X", "utf8", str(BASE / "cli.py"),
               "cleanup", "--db", str(database)]
    result = subprocess.run(command, cwd=BASE, capture_output=True, text=True,
                            encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    assert "過期挑戰：1 行" in result.stdout
    assert "過期 Web 會話：1 行" in result.stdout
    connection = sqlite3.connect(auth_db)
    try:
        tokens = [row[0] for row in connection.execute(
            "SELECT account_id FROM login_challenges")]
        session_rows = connection.execute(
            "SELECT COUNT(*) FROM web_sessions").fetchone()[0]
    finally:
        connection.close()
    assert tokens == ["acct-active"]
    assert session_rows == 0


def test_app_startup_prunes_expired_challenges(tmp_path):
    """create_app 啟動時自愈：過期挑戰行消失，有效挑戰保留。"""
    import sqlite3

    import app as app_module
    from kkg.login_guard import LoginChallengeStore
    from kkg.serve import RuntimeConfig

    auth_db = tmp_path / "auth.sqlite3"
    store = LoginChallengeStore(auth_db)
    store.create("acct-expired", now=1000.0, ttl=5)
    token, _ = store.create("acct-kept", now=__import__("time").time(), ttl=600)
    app_module.create_app(tmp_path / "grantflow.sqlite3",
                          runtime=RuntimeConfig(), session_secret=SECRET_FOR_STARTUP,
                          start_worker=False)
    connection = sqlite3.connect(auth_db)
    try:
        accounts = [row[0] for row in connection.execute(
            "SELECT account_id FROM login_challenges")]
    finally:
        connection.close()
    assert accounts == ["acct-kept"]
    assert len(token) > 20


SECRET_FOR_STARTUP = "startup-prune-test-secret-0123456789"
