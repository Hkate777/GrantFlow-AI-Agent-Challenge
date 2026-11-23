"""P0-05 收件回執與權威收件時刻的回歸測試。

驗收重點：
- 收件時寫入可追溯回執：回執編號、渠道、服務端時刻、計劃時區、內容摘要、
  （郵件）Message-ID；同一份申請重送得到同一回執編號。
- 截止判定以「計劃時區」換算的當地日期為準，不再沿用主機時區。
- `GET /api/cases/{id}/receipt` 受個案級授權保護，支援 JSON 與可下載文字回執。
- 升級前沒有 intake 的舊個案，回執由既有欄位推導並標示 legacy。
"""
import base64
import hashlib
import json
import shutil
from dataclasses import asdict
from datetime import date, datetime
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

import app
from kkg.program import Program
from kkg.storage import CaseStore


def _headers(user, password="demo"):
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _client(path, configs=None):
    client = TestClient(app.create_app(path, configs=configs), client=("127.0.0.1", 41000))
    client.headers.update(_headers("demo"))
    return client


def _metadata(app_id="RCPT-1", email="rcpt@example.test"):
    return {"app_id": app_id, "program_id": "HK-ACC-2027", "title": "Receipt fixture",
            "applicant": "Receipt team", "email": email, "team": ["Team lead"],
            "fields": {"org_type": "university", "contact": "Team lead", "email": email,
                       "budget": 120000, "duration_m": 6}}


def _files():
    return [("files", ("proposal.txt", b"requested_budget: 120000 HKD", "text/plain")),
            ("files", ("budget.csv", b"item,amount\nMaterials,120000\n", "text/csv")),
            ("files", ("cv.txt", b"Team lead biography.", "text/plain"))]


def _submit(client, app_id="RCPT-1", email="rcpt@example.test"):
    response = client.post("/api/cases", data={"metadata": json.dumps(_metadata(app_id, email))},
                           files=_files())
    assert response.status_code == 201, response.text
    return response.json()


def _write_program(configs_dir, timezone_name):
    """以 repo 的示範計劃為底，改寫時區後寫入暫存配置目錄。"""
    source_path = Path(__file__).resolve().parents[1] / "configs" / "program_demo.yaml"
    source = Program.load(source_path)
    text = source_path.read_text(encoding="utf-8")
    text = text.replace(f"timezone: {source.timezone}", f"timezone: {timezone_name}")
    configs_dir.mkdir(parents=True, exist_ok=True)
    (configs_dir / "program_demo.yaml").write_text(text, encoding="utf-8")
    return Program.load(configs_dir / "program_demo.yaml")


def _set_received_at(database, case_id, value):
    store = CaseStore(database)
    with store.transaction(write=True) as connection:
        case = store.get(connection, case_id)
        case["received_at"] = value
        store.update(connection, case)


def test_receipt_id_uses_plan_timezone_date_for_utc_evening(tmp_path, monkeypatch):
    """R1 的固定時鐘版本：UTC 傍晚收件（港區已跨日）時，編號日期段須用當地日期。"""
    fixed = "2026-11-23T17:30:00+00:00"          # 香港時間 2026-11-24 01:30
    monkeypatch.setattr("kkg.workspace._now", lambda: fixed)
    client = _client(tmp_path / "cases.sqlite3")
    case = _submit(client, "RCPT-TZID")
    assert case["intake"]["receipt_id"].split("-")[1] == "20261124"
    assert case["deadline"]["received_local_date"] == "2026-11-24"


def test_receipt_is_recorded_with_program_timezone(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    case = _submit(client)
    intake = case["intake"]
    assert intake["receipt_id"].startswith("GF-")
    assert len(intake["receipt_id"].split("-")) == 3 and len(intake["receipt_id"].split("-")[2]) == 8
    assert intake["channel"] == "web"
    assert intake["timezone"] == "Asia/Hong_Kong"
    assert intake["digest"] and len(intake["digest"]) == 64
    assert intake["received_at"] == case["received_at"]
    received_local = datetime.fromisoformat(intake["received_at"]).astimezone(
        ZoneInfo("Asia/Hong_Kong")).date()
    # 回執編號的日期段必須與回執自己宣示的權威收件日期一致（R1）。
    assert intake["receipt_id"].split("-")[1] == received_local.strftime("%Y%m%d")
    expected_state = "late" if received_local > date.fromisoformat("2027-01-03") else "on_time"
    assert case["deadline"] == {"due": "2027-01-03", "timezone": "Asia/Hong_Kong",
                                "received_local_date": received_local.isoformat(),
                                "state": expected_state}


def test_receipt_id_is_stable_on_replay(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    first = _submit(client)
    replay = _submit(client)                       # 同一份表單＋附件重送
    assert (replay["id"], replay["revision"]) == (first["id"], 1)
    assert replay["intake"]["receipt_id"] == first["intake"]["receipt_id"]


def test_email_receipt_records_message_id(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    mail = EmailMessage()
    mail["Subject"] = "Receipt fixture"
    mail["Message-ID"] = "<abc123@example.test>"
    mail.set_content("Application attached.")
    mail.add_attachment(json.dumps(_metadata("RCPT-MAIL")).encode(), maintype="application",
                        subtype="json", filename="application.json")
    mail.add_attachment(b"requested_budget: 120000 HKD", maintype="text", subtype="plain",
                        filename="proposal.txt")
    mail.add_attachment(b"item,amount\nMaterials,120000\n", maintype="text", subtype="csv",
                        filename="budget.csv")
    mail.add_attachment(b"Team lead biography.", maintype="text", subtype="plain", filename="cv.txt")
    response = client.post("/api/mail", files={"message": ("application.eml", mail.as_bytes(),
                                                          "message/rfc822")})
    assert response.status_code == 201, response.text
    intake = response.json()["intake"]
    assert intake["channel"] == "email"
    assert "abc123@example.test" in intake["message_id"]
    assert intake["timezone"] == "Asia/Hong_Kong"


def test_receipt_endpoint_auth_scope_and_text_format(tmp_path):
    client = _client(tmp_path / "cases.sqlite3")
    case = _submit(client, "RCPT-SCOPE")
    url = f"/api/cases/{case['id']}/receipt"
    payload = client.get(url).json()
    assert payload["receipt_id"] == case["intake"]["receipt_id"]
    assert payload["app_id"] == "RCPT-SCOPE"
    assert payload["legacy"] is False
    assert "不代表受理" in payload["note"]

    anonymous = TestClient(app.create_app(tmp_path / "cases.sqlite3"), client=("127.0.0.1", 41000))
    assert anonymous.get(url).status_code == 401
    assert client.get(url, headers=_headers("reviewer_demo")).status_code == 403   # 未指派
    detail = client.get(f"/api/cases/{case['id']}").json()
    assigned = client.post(f"/api/cases/{case['id']}/assignments", json={
        "revision": detail["revision"], "reviewer_id": "reviewer_demo"})
    assert assigned.status_code == 200
    assert client.get(url, headers=_headers("reviewer_demo")).status_code == 200

    text = client.get(url, params={"format": "text"})
    assert text.status_code == 200
    assert text.headers["content-type"].startswith("text/plain")
    assert case["intake"]["receipt_id"] in text.text          # 回執編號不被去識別化破壞
    assert "截止判定：" in text.text and "Asia/Hong_Kong" in text.text
    assert f'filename="{case["intake"]["receipt_id"]}.txt"' in text.headers["content-disposition"]


def test_deadline_uses_program_timezone_not_host(tmp_path):
    """同一收件瞬間：紐約時區仍屬截止日，香港時區已逾截止日。"""
    database = tmp_path / "cases.sqlite3"
    configs = tmp_path / "configs"
    program = _write_program(configs, "America/New_York")
    assert program.timezone == "America/New_York"
    client = _client(database, configs=configs)
    case = _submit(client, "RCPT-TZ")
    # 2027-01-04T02:00Z = 紐約 01-03 21:00（截止日當天）、香港 01-04 10:00（逾期）。
    _set_received_at(database, case["id"], "2027-01-04T02:00:00+00:00")

    detail = client.get(f"/api/cases/{case['id']}").json()
    assert detail["deadline"]["state"] == "on_time"
    assert detail["deadline"]["received_local_date"] == "2027-01-03"
    assert not [row for row in detail["findings"] if row["source"] == "deadline"]

    # 同一份資料改用香港時區的計劃（同一截止日）→ 同一瞬間變成逾期。
    _write_program(configs, "Asia/Hong_Kong")
    fresh = _client(database, configs=configs)
    detail = fresh.get(f"/api/cases/{case['id']}").json()
    assert detail["deadline"]["state"] == "late"
    assert detail["deadline"]["received_local_date"] == "2027-01-04"
    late = [row for row in detail["findings"] if row["source"] == "deadline"]
    assert late and "Asia/Hong_Kong" in late[0]["message"]


def test_legacy_case_receipt_is_derived(tmp_path):
    database = tmp_path / "cases.sqlite3"
    client = _client(database)
    case = _submit(client, "RCPT-LEGACY")
    store = CaseStore(database)
    with store.transaction(write=True) as connection:
        legacy = store.get(connection, case["id"])
        legacy.pop("intake", None)
        store.update(connection, legacy)

    payload = client.get(f"/api/cases/{case['id']}/receipt").json()
    assert payload["legacy"] is True
    assert payload["receipt_id"].startswith("LEGACY-")
    assert payload["channel"] == "web"
    text = client.get(f"/api/cases/{case['id']}/receipt", params={"format": "text"}).text
    assert "升級前個案" in text


def test_receipt_falls_back_to_program_snapshot_when_plan_removed(tmp_path):
    """計劃配置被移除後，回執仍由隨案快照回答截止日與時區（R3）。"""
    database = tmp_path / "cases.sqlite3"
    configs = tmp_path / "configs"
    configs.mkdir()
    repo_configs = Path(__file__).resolve().parents[1] / "configs"
    (configs / "program_demo.yaml").write_text(
        (repo_configs / "program_demo.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    client = _client(database, configs=configs)
    case = _submit(client, "RCPT-SNAP")

    (configs / "program_demo.yaml").unlink()
    shutil.copy(repo_configs / "campus_pilot.yaml", configs / "campus_pilot.yaml")
    fresh = _client(database, configs=configs)
    payload = fresh.get(f"/api/cases/{case['id']}/receipt").json()
    assert payload["deadline"]["due"] == "2027-01-03"
    assert payload["deadline"]["timezone"] == "Asia/Hong_Kong"
    assert payload["deadline"]["state"] in {"on_time", "late"}
    assert payload["deadline"]["received_local_date"]


def test_default_timezone_does_not_change_rule_version(tmp_path):
    """預設時區不進版本雜湊：既有香港計劃升級後不應被誤報「規則已更新」（R2）。"""
    source = Path(__file__).resolve().parents[1] / "configs" / "program_demo.yaml"
    program = Program.load(source)
    payload = asdict(program)
    payload.pop("timezone", None)
    expected = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True)
                              .encode("utf-8")).hexdigest()[:16]
    assert program.rule_version == expected
    # 釘住字面值：示範計劃定義若有意義改動，此行與規則版本必須同步更新。
    assert program.rule_version == "2d99161fbd79c211"

    configs = tmp_path / "configs"
    _write_program(configs, "America/New_York")
    assert Program.load(configs / "program_demo.yaml").rule_version != program.rule_version


def test_program_rejects_invalid_timezone(tmp_path):
    configs = tmp_path / "configs"
    configs.mkdir()
    source_path = Path(__file__).resolve().parents[1] / "configs" / "program_demo.yaml"
    text = source_path.read_text(encoding="utf-8").replace("timezone: Asia/Hong_Kong",
                                                           "timezone: Mars/Base")
    (configs / "program_demo.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="timezone"):
        Program.load(configs / "program_demo.yaml")
