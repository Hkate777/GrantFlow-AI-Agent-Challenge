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
    def _scope(program_id: str | None, program_ids: list[str] | None) -> tuple[str, list]:
        """組出計劃範圍子句；``program_ids=[]`` 表示「不可見任何計劃」，以假條件收斂。

        計劃級授權（規格 §5）一律在 SQL 內過濾：呼叫端拿到的就是可見計劃的列，
        不必在 Python 端再篩一次（也就不會出現「先取全量再過濾」的分頁錯位）。
        空集合刻意用 ``0``（永不成立）而非省略條件——省略等於放行全部。
        """
        clauses: list[str] = []
        params: list = []
        if program_id is not None:
            clauses.append("program_id = ?")
            params.append(program_id)
        if program_ids is not None:
            plans = [plan for plan in program_ids]
            if not plans:
                clauses.append("0")
            else:
                clauses.append("program_id IN (" + ",".join("?" * len(plans)) + ")")
                params.extend(plans)
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", params

    @staticmethod
    def list(connection: sqlite3.Connection, program_id: str | None = None,
             limit: int | None = None, offset: int = 0,
             program_ids: list[str] | None = None, *, viewer: object = None,
             grants: dict | None = None) -> list[dict]:
        """列出個案。兩層過濾：計劃級（SQL WHERE）先收窄，個案級（可見性）後精篩。

        順序：計劃子句 → 排序 → 反序列化 → 可見性過濾 → 分頁。提供 ``viewer``
        時 SQL 端不帶 LIMIT（過濾後行數不可預知），由 Python 切片分頁，確保
        review 不會因被過濾掉的個案而出現空頁錯位；未提供 viewer 時維持舊的
        SQL 分頁行為。

        性能預算（審評 P2-2，文檔化不下推）：提供 ``viewer`` 時每請求都是
        O(計劃內全部個案) 的 JSON 反序列化＋``can_view_case`` 判定。實測約
        每千宗個案增加數十毫秒，建議單庫規模控制在數千宗以內；超出後應把
        白名單交集下推到 SQL（參考 ``ASSIGNED_IDS`` 的 json_extract＋json_each
        寫法改成 IN／JOIN 子查詢，LIMIT/OFFSET 留在 SQL 端），下推結果必須與
        ``can_view_case`` 完全一致並加對照測試後才可切換。
        """
        from .access import can_view_case

        where, where_params = CaseStore._scope(program_id, program_ids)
        query = "SELECT payload FROM cases" + where + " ORDER BY rowid DESC"
        if viewer is None:
            query += " LIMIT ? OFFSET ?"
            params = list(where_params)
            params.extend([-1 if limit is None else limit, offset])
            return [json.loads(row[0]) for row in connection.execute(query, params)]
        rows = [json.loads(row[0]) for row in connection.execute(query, list(where_params))]
        rows = [row for row in rows if can_view_case(row, viewer, grants)]
        if limit is not None:
            return rows[offset:offset + limit]
        return rows[offset:] if offset else rows

    @staticmethod
    def count(connection: sqlite3.Connection, program_id: str | None = None,
              program_ids: list[str] | None = None, *, viewer: object = None,
              grants: dict | None = None) -> int:
        if viewer is None:
            where, params = CaseStore._scope(program_id, program_ids)
            row = connection.execute("SELECT COUNT(*) FROM cases" + where, params).fetchone()
            return int(row[0])
        return len(CaseStore.list(connection, program_id=program_id,
                                  program_ids=program_ids, viewer=viewer, grants=grants))

    @staticmethod
    def program_of(connection: sqlite3.Connection, case_id: str) -> str:
        """個案所屬計劃編號（輕量查詢；授權判定用，不載入整份 payload）。"""
        row = connection.execute(
            "SELECT program_id FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            raise MissingCase("找不到申請個案。")
        return row[0]

    @staticmethod
    def ids_for_plans(connection: sqlite3.Connection,
                      program_ids: list[str]) -> set[str]:
        """屬於指定計劃的個案 ID 集合；空集合代表「不可見任何計劃」。"""
        plans = [plan for plan in program_ids]
        if not plans:
            return set()
        rows = connection.execute(
            "SELECT id FROM cases WHERE program_id IN ("
            + ",".join("?" * len(plans)) + ")", plans)
        return {row[0] for row in rows}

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
    def assigned_ids(connection: sqlite3.Connection, reviewer_id: str,
                     program_ids: list[str] | None = None) -> list[str]:
        """已指派給該評審且未迴避的個案 ID（排序與列表一致：由新到舊）。

        以 JSON1 在資料庫內過濾，權限判斷毋須載入整份 payload；升級前的舊個案
        沒有 assignments 鍵時自然不在結果內（等同未指派，不可讀取）。

        ``program_ids`` 由計劃級授權傳入：評審仍只見到「被指派」且在可見計劃內的
        個案；空集合代表不可見任何計劃（回空序列，而非放行全部）。
        """
        if program_ids is not None and not list(program_ids):
            return []
        query, params = CaseStore.ASSIGNED_IDS, [reviewer_id]
        if program_ids is not None:
            plans = list(program_ids)
            query = query.replace(
                " ORDER BY rowid DESC",
                " AND program_id IN (" + ",".join("?" * len(plans)) + ") ORDER BY rowid DESC")
            params.extend(plans)
        try:
            return [row[0] for row in connection.execute(query, params)]
        except sqlite3.OperationalError:
            # 極舊的 SQLite 沒有 JSON1（或 payload 非合法 JSON）：退回載入後過濾。
            plans = None if program_ids is None else set(program_ids)
            return [case["id"] for case in CaseStore.list(connection)
                    if (plans is None
                        or (case.get("application") or {}).get("program") in plans)
                    and any(item.get("reviewer_id") == reviewer_id and item.get("status") != "recused"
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
    def get(connection: sqlite3.Connection, case_id: str, *, viewer: object = None,
            grants: dict | None = None) -> dict:
        from .access import CaseNotVisible, can_view_case

        row = connection.execute("SELECT payload FROM cases WHERE id = ?", (case_id,)).fetchone()
        if row is None:
            raise MissingCase("找不到申請個案。")
        case = json.loads(row[0])
        if viewer is not None and not can_view_case(case, viewer, grants):
            # 個案存在但無權查看：回報「找不到」，避免外界枚舉個案 ID。
            raise CaseNotVisible("找不到申請個案。")
        return case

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
