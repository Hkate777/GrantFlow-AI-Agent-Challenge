"""審計哈希鏈：追加、篡改檢測、seal 與導出。

企業信任階段的核心承諾是「事後能自證記錄未被改動」。本檔以真實 SQLite
（經 ``CaseStore.transaction``，與正式寫入路徑相同）固定審計鏈的行為：

- 創世行的 ``prev_hash`` 是 64 個 ``0``，其後每行接前一行 hash；
- ``seq`` 由 1 嚴格遞增，同一時刻的多筆事件也必須遞增（故 hash 含 seq）；
- 竄改任一行任一欄位（含 ``prev_hash``、``hash``）都會讓 ``verify`` 回
  ``ok=False`` 並指出第一個出錯的 ``seq``；
- ``seal`` 記錄當下前綴的 seq/hash/count，事後可證明該前綴當時已存在；
- 同一 seq 重複 seal 不會產生重複列（重跑安全）；
- 業務事務回滾時審計列一併消失，不留半條鏈。
"""
import hashlib
import json
from datetime import datetime

import pytest

from kkg.audit import (append, ensure_schema, event_hash, export_rows, last_hash, seal,
                       verify)
from kkg.storage import CaseStore

GENESIS = "0" * 64
EVENT_KEYS = {"seq", "at", "actor_id", "actor_name", "action", "subject", "detail",
              "request_id", "prev_hash", "hash"}
# 固定的 UTC ISO 時刻：同一秒內多筆事件也要能區分，證明 seq 參與了哈希。
AT = "2026-12-02T00:00:00+00:00"


@pytest.fixture
def store(tmp_path):
    return CaseStore(tmp_path / "workspace.sqlite")


def _seed(store, count, *, action_prefix="action"):
    """在單一寫入事務內建立 count 條事件；預設全部使用同一 at。"""
    rows = []
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
        for index in range(1, count + 1):
            rows.append(append(connection, actor_id="u-1", actor_name="Alice",
                               action=f"{action_prefix}_{index}",
                               subject=f"case-{index}", detail=f"摘要 {index}",
                               request_id=f"req-{index}", at=AT))
    return rows


def _verify(store):
    with store.transaction() as connection:
        return verify(connection)


def _last_hash(store):
    with store.transaction() as connection:
        return last_hash(connection)


def _canonical_hash(row):
    """以規格定義重算：JSON 規範化（UTF-8、鍵排序、無多餘空白）後 SHA-256。"""
    payload = {key: row[key] for key in
               ("seq", "at", "actor_id", "actor_name", "action", "subject", "detail",
                "request_id", "prev_hash")}
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _tamper(store, statement):
    """以原始 SQL 模擬「有資料庫寫權限的人直接改寫」——只追加 API 不提供此路徑。"""
    with store.transaction(write=True) as connection:
        connection.execute(statement)


# ---------------------------------------------------------------- 鏈的形狀

def test_genesis_row_uses_zero_prev_hash(store):
    row = _seed(store, 1)[0]
    assert row["seq"] == 1
    assert row["prev_hash"] == GENESIS
    assert set(row) == EVENT_KEYS
    assert len(row["hash"]) == 64
    assert row["at"] == AT


def test_hash_matches_canonical_json_definition(store):
    row = _seed(store, 1)[0]
    assert row["hash"] == _canonical_hash(row)
    assert event_hash(row) == row["hash"]  # 對外重算入口與寫入時一致


def test_append_generates_utc_timestamp_and_empty_defaults(store):
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
        row = append(connection, actor_id=None, actor_name="system", action="system_started")
    assert row["subject"] == "" and row["detail"] == "" and row["request_id"] == ""
    assert row["actor_id"] == ""  # 系統事件沒有賬號時存空字串，不存 NULL
    assert row["at"].endswith("+00:00")
    assert datetime.fromisoformat(row["at"]).tzinfo is not None


def test_sequence_increments_within_one_second_and_links_hashes(store):
    first, second, third = _seed(store, 3)
    assert [first["seq"], second["seq"], third["seq"]] == [1, 2, 3]
    assert second["prev_hash"] == first["hash"]
    assert third["prev_hash"] == second["hash"]
    # 同一 at 下仍須產生不同 hash：seq 參與規範化輸入。
    assert len({first["hash"], second["hash"], third["hash"]}) == 3
    assert _last_hash(store) == (3, third["hash"])


def test_last_hash_on_empty_chain_returns_genesis(store):
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
    assert _last_hash(store) == (0, GENESIS)


# ---------------------------------------------------------------- 校驗

def test_verify_intact_chain(store):
    _seed(store, 3)
    result = _verify(store)
    assert result["ok"] is True
    assert result["count"] == 3
    assert result["last_seq"] == 3
    assert result["first_bad"] is None
    assert result["seals_checked"] == 0


def test_verify_empty_chain_is_ok(store):
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
    result = _verify(store)
    assert result == {"ok": True, "count": 0, "last_seq": 0,
                      "first_bad": None, "seals_checked": 0}


TAMPER_CASES = {
    "action": "UPDATE audit_events SET action = 'tampered' WHERE seq = 2",
    "detail": "UPDATE audit_events SET detail = 'tampered' WHERE seq = 2",
    "actor_name": "UPDATE audit_events SET actor_name = 'Mallory' WHERE seq = 2",
    "at": "UPDATE audit_events SET at = '2027-01-01T00:00:00+00:00' WHERE seq = 2",
    "subject": "UPDATE audit_events SET subject = 'case-9' WHERE seq = 2",
    "prev_hash": f"UPDATE audit_events SET prev_hash = '{'f' * 64}' WHERE seq = 2",
    "hash": f"UPDATE audit_events SET hash = '{'f' * 64}' WHERE seq = 2",
}


@pytest.mark.parametrize("field", sorted(TAMPER_CASES))
def test_verify_detects_field_tamper_at_correct_seq(store, field):
    _seed(store, 3)
    _tamper(store, TAMPER_CASES[field])
    result = _verify(store)
    assert result["ok"] is False
    assert result["first_bad"] == 2
    assert result["count"] == 3
    assert result["last_seq"] == 3


def test_verify_detects_tamper_after_a_valid_prefix(store):
    _seed(store, 4)
    _tamper(store, "UPDATE audit_events SET detail = 'tampered' WHERE seq = 4")
    result = _verify(store)
    assert result["first_bad"] == 4
    assert result["ok"] is False


def test_verify_detects_deleted_event_as_gap(store):
    _seed(store, 3)
    _tamper(store, "DELETE FROM audit_events WHERE seq = 2")
    result = _verify(store)
    assert result["ok"] is False
    assert result["first_bad"] == 2


# ---------------------------------------------------------------- seal

def test_seal_records_current_prefix_then_verify_ok(store):
    first, second, third = _seed(store, 3)
    with store.transaction(write=True) as connection:
        sealed = seal(connection, at="2026-12-02T01:00:00+00:00")
    assert sealed["seq"] == 3
    assert sealed["hash"] == third["hash"]
    assert sealed["count"] == 3
    assert sealed["sealed_at"] == "2026-12-02T01:00:00+00:00"

    result = _verify(store)
    assert result["ok"] is True
    assert result["seals_checked"] == 1
    assert result["count"] == 3


def test_tampering_a_sealed_prefix_is_detected(store):
    _seed(store, 3)
    with store.transaction(write=True) as connection:
        seal(connection)
    _tamper(store, "UPDATE audit_events SET detail = 'rewritten' WHERE seq = 1")
    result = _verify(store)
    assert result["ok"] is False
    assert result["first_bad"] == 1
    # 鏈已斷，seal 無從核對，故 seals_checked 為 0（不是「seal 通過」）。
    assert result["seals_checked"] == 0


def test_resealing_same_seq_does_not_duplicate(store):
    _seed(store, 2)
    with store.transaction(write=True) as connection:
        first_seal = seal(connection)
        second_seal = seal(connection)
    assert first_seal["seq"] == second_seal["seq"] == 2
    assert first_seal["hash"] == second_seal["hash"]
    assert first_seal["count"] == second_seal["count"]
    with store.transaction() as connection:
        rows = connection.execute("SELECT seq, hash, count FROM audit_seals").fetchall()
    assert len(rows) == 1
    assert _verify(store)["seals_checked"] == 1


def test_seal_after_new_events_creates_second_seal(store):
    _seed(store, 2)
    with store.transaction(write=True) as connection:
        seal(connection)
    _seed(store, 3)  # seq 3..5
    with store.transaction(write=True) as connection:
        sealed = seal(connection)
    assert sealed["seq"] == 5
    assert sealed["count"] == 5
    result = _verify(store)
    assert result["ok"] is True
    assert result["seals_checked"] == 2


@pytest.mark.parametrize("statement", [
    f"UPDATE audit_seals SET hash = '{'a' * 64}' WHERE seq = 2",
    "UPDATE audit_seals SET count = 1 WHERE seq = 2",
])
def test_tampering_only_the_seal_is_detected(store, statement):
    _seed(store, 2)
    with store.transaction(write=True) as connection:
        seal(connection)
    _tamper(store, statement)
    result = _verify(store)
    assert result["ok"] is False
    assert result["first_bad"] == 2
    assert result["seals_checked"] == 1


def test_removing_events_after_a_seal_is_detected(store):
    _seed(store, 3)
    with store.transaction(write=True) as connection:
        seal(connection)
    # 只刪掉最後一格：1..2 本身仍連續且自洽，唯一破口是 seal 聲稱的 seq 3。
    _tamper(store, "DELETE FROM audit_events WHERE seq = 3")
    result = _verify(store)
    assert result["ok"] is False
    assert result["first_bad"] == 3
    assert result["count"] == 2
    assert result["seals_checked"] == 1


def test_seal_on_empty_chain_is_genesis_and_verifies(store):
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
        sealed = seal(connection, at="2026-12-02T01:00:00+00:00")
    assert sealed["seq"] == 0
    assert sealed["hash"] == GENESIS
    assert sealed["count"] == 0
    result = _verify(store)
    assert result["ok"] is True
    assert result["count"] == 0
    assert result["seals_checked"] == 1


# ---------------------------------------------------------------- 導出

def test_export_rows_orders_and_pages(store):
    rows = _seed(store, 5)
    with store.transaction() as connection:
        everything = export_rows(connection)
        after = export_rows(connection, after_seq=2)
        limited = export_rows(connection, limit=2)
        window = export_rows(connection, after_seq=3, limit=1)
        # limit 0 與負數都不得變成「無上限」（SQLite 的 LIMIT -1 是無限制）。
        no_rows = export_rows(connection, limit=0)
        negative = export_rows(connection, limit=-1)
    assert [row["seq"] for row in everything] == [1, 2, 3, 4, 5]
    assert everything[0] == rows[0]
    assert [row["seq"] for row in after] == [3, 4, 5]
    assert [row["seq"] for row in limited] == [1, 2]
    assert [row["seq"] for row in window] == [4]
    assert set(everything[0]) == EVENT_KEYS
    assert no_rows == [] and negative == []


def test_export_rows_on_empty_chain_is_empty(store):
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
    with store.transaction() as connection:
        assert export_rows(connection) == []


# ---------------------------------------------------------------- 事務語義

def test_rollback_leaves_no_partial_row(store):
    _seed(store, 1)

    class Boom(RuntimeError):
        pass

    with pytest.raises(Boom):
        with store.transaction(write=True) as connection:
            append(connection, actor_id="u-2", actor_name="Bob", action="will_rollback",
                   subject="case-2", detail="不應留存", at=AT)
            raise Boom()

    result = _verify(store)
    assert result["ok"] is True
    assert result["count"] == 1
    assert result["last_seq"] == 1
    with store.transaction() as connection:
        actions = [row["action"] for row in export_rows(connection)]
    assert actions == ["action_1"]


def test_ensure_schema_is_idempotent_and_does_not_commit_caller(store):
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
        ensure_schema(connection)
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
        append(connection, actor_id="u-1", actor_name="Alice", action="only_one", at=AT)
        ensure_schema(connection)
    with store.transaction() as connection:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"audit_events", "audit_seals"} <= tables
    assert _verify(store)["count"] == 1


def test_append_rejects_empty_action(store):
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
        with pytest.raises(ValueError):
            append(connection, actor_id="u-1", actor_name="Alice", action="")
