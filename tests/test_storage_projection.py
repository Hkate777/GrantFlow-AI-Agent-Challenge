"""儲存層投影與降級路徑：JSON1 可用時的輕量查詢，以及極舊 SQLite 的退回路徑。

P0-03 的權限過濾與 P0-10 的批次發現都改為以 SQLite JSON 投影讀取，
避免為每個請求載入整份 payload；環境沒有 JSON1（或 payload 非合法 JSON）
時必須退回載入後過濾，否則列表會整批失敗。本檔固定兩條路徑的行為一致。
"""
import json
import sqlite3


class _Rows:
    """模擬 sqlite3.Cursor：支援迭代與 fetchall。"""

    def __init__(self, rows):
        self._rows = list(rows)

    def __iter__(self):
        return iter(self._rows)

    def fetchall(self):
        return list(self._rows)


class _NoJsonConnection:
    """模擬沒有 JSON1 的極舊 SQLite：JSON 查詢拋 OperationalError，其餘照常。"""

    def __init__(self, payloads):
        self.payloads = list(payloads)

    def execute(self, query, params=()):
        if "json_" in query:
            raise sqlite3.OperationalError("no such function: json_extract")
        if "COUNT(*)" in query:
            return _Rows([(len(self.payloads),)])
        return _Rows([(payload,) for payload in self.payloads])


def _payload(case_id, app_id, *, assignments=None, budget=120000, program="HK-ACC-2027"):
    case = {"id": case_id,
            "application": {"app_id": app_id, "program": program, "title": f"Project {app_id}",
                            "applicant": f"Team {app_id}", "email": "shared@example.test",
                            "fields": {"budget": budget}}}
    if assignments is not None:
        case["assignments"] = assignments
    return json.dumps(case, ensure_ascii=False)


def test_assigned_ids_fallback_matches_json_path():
    from kkg.storage import CaseStore

    payloads = [
        _payload("a", "A1", assignments=[{"reviewer_id": "r1", "status": "assigned"}]),
        _payload("b", "A2", assignments=[{"reviewer_id": "r1", "status": "recused"}]),
        _payload("c", "A3", assignments=[]),                      # 未指派
        _payload("d", "A4"),                                     # 舊個案：無 assignments 鍵
    ]
    assert CaseStore.assigned_ids(_NoJsonConnection(payloads), "r1") == ["a"]


def test_briefs_fallback_matches_json_path():
    from kkg.storage import CaseStore

    payloads = [_payload("a", "A1", assignments=[], budget="50,000"),
                _payload("b", "A2", assignments=[])]
    briefs = CaseStore.briefs(_NoJsonConnection(payloads), None)
    assert [brief["id"] for brief in briefs] == ["a", "b"]
    assert briefs[0] == {"id": "a", "program_id": "HK-ACC-2027", "app_id": "A1",
                         "title": "Project A1", "applicant": "Team A1",
                         "email": "shared@example.test", "budget": "50,000"}


def test_briefs_filters_by_program(tmp_path):
    """計劃過濾必須在 SQL 內完成（降級路徑由 CaseStore.list 的 program_id 參數負責）。"""
    from kkg.storage import CaseStore

    database = tmp_path / "cases.sqlite3"
    store = CaseStore(database)
    with store.transaction(write=True) as connection:
        for case_id, program in (("a", "P1"), ("b", "P2")):
            connection.execute("INSERT INTO cases VALUES (?, ?, ?, ?)",
                               (case_id, program, case_id.casefold(),
                                _payload(case_id, case_id.upper(), program=program)))
    with store.transaction() as connection:
        assert [brief["id"] for brief in store.briefs(connection, "P1")] == ["a"]
        assert {brief["id"] for brief in store.briefs(connection)} == {"a", "b"}
