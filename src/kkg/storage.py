"""個案儲存層：串行化寫入、版本衝突檢查與分頁查詢。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


class MissingCase(LookupError):
    pass


class WorkspaceConflict(RuntimeError):
    pass


class CaseStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    @contextmanager
    def transaction(self, *, write: bool = False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            connection.execute("""CREATE TABLE IF NOT EXISTS cases (
                id TEXT PRIMARY KEY,
                program_id TEXT NOT NULL,
                application_key TEXT NOT NULL,
                payload TEXT NOT NULL,
                UNIQUE (program_id, application_key)
            )""")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        finally:
            connection.close()

    @staticmethod
    def list(connection: sqlite3.Connection, program_id: str | None = None,
             limit: int | None = None, offset: int = 0) -> list[dict]:
        query = "SELECT payload FROM cases"
        params: list = []
        if program_id is not None:
            query += " WHERE program_id = ?"
            params.append(program_id)
        query += " ORDER BY rowid DESC LIMIT ? OFFSET ?"
        params.extend([-1 if limit is None else limit, offset])
        return [json.loads(row[0]) for row in connection.execute(query, params)]

    @staticmethod
    def count(connection: sqlite3.Connection, program_id: str | None = None) -> int:
        if program_id is None:
            row = connection.execute("SELECT COUNT(*) FROM cases").fetchone()
        else:
            row = connection.execute("SELECT COUNT(*) FROM cases WHERE program_id = ?", (program_id,)).fetchone()
        return int(row[0])

    @staticmethod
    def find(connection: sqlite3.Connection, program_id: str, app_id: str) -> dict | None:
        row = connection.execute("SELECT payload FROM cases WHERE program_id = ? AND application_key = ?",
                                 (program_id, app_id.casefold())).fetchone()
        return json.loads(row[0]) if row else None

    ASSIGNED_IDS = (
        "SELECT id FROM cases WHERE json_type(payload, '$.assignments') = 'array' "
        "AND EXISTS (SELECT 1 FROM json_each(payload, '$.assignments') AS a "
        "WHERE json_extract(a.value, '$.reviewer_id') = ? "
        "AND json_extract(a.value, '$.status') <> 'recused') ORDER BY rowid DESC")

    @staticmethod
    def assigned_ids(connection: sqlite3.Connection, reviewer_id: str) -> list[str]:
        """已指派給該評審且未迴避的個案 ID（排序與列表一致：由新到舊）。

        以 JSON1 在資料庫內過濾，權限判斷毋須載入整份 payload；升級前的舊個案
        沒有 assignments 鍵時自然不在結果內（等同未指派，不可讀取）。
        """
        try:
            return [row[0] for row in connection.execute(CaseStore.ASSIGNED_IDS, (reviewer_id,))]
        except sqlite3.OperationalError:
            # 極舊的 SQLite 沒有 JSON1（或 payload 非合法 JSON）：退回載入後過濾。
            return [case["id"] for case in CaseStore.list(connection)
                    if any(item.get("reviewer_id") == reviewer_id and item.get("status") != "recused"
                           for item in case.get("assignments") or [])]

    BRIEF_COLUMNS = ("id", "program_id", "app_id", "title", "applicant", "email", "budget")

    @staticmethod
    def briefs(connection: sqlite3.Connection, program_id: str | None = None) -> list[dict]:
        """批次檢查用的輕量投影：只取查重與離羣所需欄位。

        P0-10：分頁列表若只對當前頁做批次檢查，同一案在不同頁、詳情與評審包會
        得出不同狀態。此處以 JSON 投影一次讀出整個計劃的鍵值（不載入全文與
        證據），讓列表、詳情與匯出共用同一份批次發現。
        """
        query = ("SELECT id, program_id, "
                 "json_extract(payload, '$.application.app_id'), "
                 "json_extract(payload, '$.application.title'), "
                 "json_extract(payload, '$.application.applicant'), "
                 "json_extract(payload, '$.application.email'), "
                 "json_extract(payload, '$.application.fields.budget') FROM cases")
        params: list = []
        if program_id is not None:
            query += " WHERE program_id = ?"
            params.append(program_id)
        query += " ORDER BY rowid DESC"
        try:
            rows = connection.execute(query, params).fetchall()
        except sqlite3.OperationalError:
            # 沒有 JSON1 的環境：退回完整 payload 再投影（少量資料時成本可接受）。
            rows = [CaseStore._brief_row(case) for case in CaseStore.list(connection, program_id)]
        return [{key: value for key, value in zip(CaseStore.BRIEF_COLUMNS, row)} for row in rows]

    @staticmethod
    def _brief_row(case: dict) -> tuple:
        app = case.get("application") or {}
        return (case.get("id"), app.get("program"), app.get("app_id"), app.get("title"),
                app.get("applicant"), app.get("email"), (app.get("fields") or {}).get("budget"))

    @staticmethod
    def get(connection: sqlite3.Connection, case_id: str) -> dict:
        row = connection.execute("SELECT payload FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            raise MissingCase("找不到申請個案。")
        return json.loads(row[0])

    @staticmethod
    def snapshot(connection: sqlite3.Connection, case_id: str) -> dict | None:
        """讀取個案內保存的計劃配置快照（不要求當前計劃設定仍存在）。"""
        row = connection.execute("SELECT payload FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            raise MissingCase("找不到申請個案。")
        return json.loads(row[0]).get("program_snapshot")

    @staticmethod
    def insert(connection: sqlite3.Connection, case: dict) -> None:
        app = case["application"]
        connection.execute("INSERT INTO cases VALUES (?, ?, ?, ?)",
                           (case["id"], app["program"], app["app_id"].casefold(), _encode(case)))

    @staticmethod
    def update(connection: sqlite3.Connection, case: dict) -> None:
        connection.execute("UPDATE cases SET payload = ? WHERE id = ?", (_encode(case), case["id"]))


def _encode(case: dict) -> str:
    return json.dumps(case, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
