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
import sqlite3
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
# 篡改用的替換值（皆為合法格式但不同的 64 位十六進位）。
FAKE_HASH = "f" * 64
FAKE_SEAL_HASH = "a" * 64
FAKE_ROW_HASH = "b" * 64

# 黃金向量：把「規範化編碼」釘死——鍵排序、無多餘空白、seq 為 JSON 整數、
# UTF-8 不轉義。日後若有人改動欄位集合或把 seq 存成字串，這裡會立刻失敗。
GOLDEN_ROW = {
    "seq": 1,
    "at": AT,
    "actor_id": "u-1",
    "actor_name": "Alice",
    "action": "case_received",
    "subject": "case-1",
    "detail": "received budget 120000",
    "request_id": "req-1",
    "prev_hash": GENESIS,
}
GOLDEN_HASH = "66fd7a846e2edc2fa74db33adb80f3067a50d7b5d053196c4851726408e55fc1"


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


def test_golden_vector_pins_the_normalized_encoding():
    assert event_hash(GOLDEN_ROW) == GOLDEN_HASH


def test_golden_vector_is_what_append_writes(store):
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
        row = append(connection, actor_id="u-1", actor_name="Alice", action="case_received",
                     subject="case-1", detail="received budget 120000", request_id="req-1",
                     at=AT)
    assert {key: row[key] for key in GOLDEN_ROW} == GOLDEN_ROW
    assert row["hash"] == GOLDEN_HASH


def test_append_generates_utc_timestamp_and_empty_defaults(store):
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
        row = append(connection, actor_id=None, actor_name="system", action="system_started")
    assert row["subject"] == "" and row["detail"] == "" and row["request_id"] == ""
    assert row["actor_id"] == ""  # 系統事件沒有賬號時存空字串，不存 NULL
    assert row["at"].endswith("+00:00")
    assert datetime.fromisoformat(row["at"]).tzinfo is not None


def test_timestamp_is_normalized_to_utc(store):
    """同一瞬間的不同寫法入庫後必須是同一個字串（規格：at 為 UTC ISO）。"""
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
        first = append(connection, actor_id="u-1", actor_name="Alice", action="a1",
                       at="2026-12-02T08:00:00+08:00")
        second = append(connection, actor_id="u-1", actor_name="Alice", action="a2",
                        at="2026-12-02T00:00:00Z")
        third = append(connection, actor_id="u-1", actor_name="Alice", action="a3", at=AT)
    assert first["at"] == second["at"] == third["at"] == AT
    assert len({first["hash"], second["hash"], third["hash"]}) == 3  # seq 不同 → hash 仍互異


@pytest.mark.parametrize("bad_at", [
    "2026-12-02T00:00:00",           # 無時區：本地時間混進哈希，跨機器重算會不符
    "2026-12-02",                    # 只有日期，仍是裸時間
    "2026-13-02T00:00:00+00:00",     # 月份 13
    "02/12/2026 00:00",
    "not-a-time",
    "",
])
def test_append_rejects_malformed_or_naive_timestamp(store, bad_at):
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
        with pytest.raises(ValueError):
            append(connection, actor_id="u-1", actor_name="Alice", action="a", at=bad_at)
    assert _verify(store)["count"] == 0  # 拒絕發生在寫入之前


def test_seal_rejects_a_naive_timestamp(store):
    _seed(store, 1)
    with store.transaction(write=True) as connection:
        with pytest.raises(ValueError):
            seal(connection, at="2026-12-02T00:00:00")
    assert _verify(store)["seals_checked"] == 0  # 沒有蓋出半個章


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
    "prev_hash": f"UPDATE audit_events SET prev_hash = '{FAKE_HASH}' WHERE seq = 2",
    "hash": f"UPDATE audit_events SET hash = '{FAKE_HASH}' WHERE seq = 2",
}


@pytest.mark.parametrize("field", sorted(TAMPER_CASES))
def test_verify_detects_field_tamper_at_correct_seq(store, field):
    _seed(store, 3)
    _tamper(store, TAMPER_CASES[field])
    result = _verify(store)
    assert result["ok"] is False
    assert result["first_bad"] == 2
    assert result["first_bad"] >= 1  # 消費者只可比較，不可當真假值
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


def test_non_positive_seq_is_reported_as_first_bad_one(store):
    """first_bad 只回 None 或 ≥ 1；插入 seq 0 這種非法序號時收斂為 1。"""
    _seed(store, 2)
    _tamper(store, "INSERT INTO audit_events (seq, at, actor_id, actor_name, action, subject,"
                   " detail, request_id, prev_hash, hash)"
                   f" VALUES (0, '{AT}', 'x', 'x', 'x', '', '', '', '{GENESIS}',"
                   f" '{FAKE_ROW_HASH}')")
    result = _verify(store)
    assert result["ok"] is False
    assert result["first_bad"] == 1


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
    f"UPDATE audit_seals SET hash = '{FAKE_SEAL_HASH}' WHERE seq = 2",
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


def test_tampered_genesis_seal_reports_first_bad_one(store):
    """創世 seal（seq 0，空鏈起點）被改時不能回 first_bad=0。"""
    with store.transaction(write=True) as connection:
        ensure_schema(connection)
        seal(connection)
    _tamper(store, f"UPDATE audit_seals SET count = 5 WHERE seq = 0")
    result = _verify(store)
    assert result["ok"] is False
    assert result["first_bad"] == 1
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


# ---------------------------------------------------------------- 併發（規格 11）

def test_second_writer_is_locked_out_and_chain_stays_contiguous(store, tmp_path):
    """兩位寫者：後到者必須明確失敗，不得排隊後寫成亂序。

    第一位持寫事務（``BEGIN IMMEDIATE``）時，另一個連線的追加取不到寫鎖。這裡
    給它 0.2 秒短逾時（``CaseStore`` 固定 10 秒），讓測試快速確認錯誤類型。
    先提交一筆事件，令兩邊都看得到表，失敗才會落在寫入而不是建表。
    """
    _seed(store, 1)
    path = tmp_path / "workspace.sqlite"
    with store.transaction(write=True) as first:
        append(first, actor_id="u-1", actor_name="Alice", action="action_2", at=AT)
        second = sqlite3.connect(path, timeout=0.2, isolation_level=None)
        try:
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                append(second, actor_id="u-2", actor_name="Bob", action="action_3", at=AT)
        finally:
            second.close()

    result = _verify(store)
    assert result["ok"] is True
    assert result["count"] == 2
    assert result["last_seq"] == 2  # 失敗的一方沒有留下半條事件
    with store.transaction() as connection:
        actions = [row["action"] for row in export_rows(connection)]
    assert actions == ["action_1", "action_2"]  # seq 連續，無亂序或跳號


def test_append_inside_a_read_transaction_fails_loudly(store):
    """讀事務（deferred ``BEGIN``）內追加：有併發寫者時立即 database is locked。

    SQLite 的延後事務一旦讀過資料就持有共享鎖，升級成寫入鎖而寫鎖已被佔用時
    會立刻回 ``SQLITE_BUSY``（不等待，避免死鎖）。模組因此「寧可失敗，不要亂序」。
    """
    _seed(store, 1)
    with store.transaction(write=True) as writer:
        append(writer, actor_id="u-1", actor_name="Alice", action="action_2", at=AT)
        with store.transaction() as reader:  # 讀事務：deferred BEGIN
            reader.execute("SELECT seq FROM audit_events").fetchall()  # 先讀，持有共享鎖
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                append(reader, actor_id="u-2", actor_name="Bob", action="action_3", at=AT)

    result = _verify(store)
    assert result["ok"] is True
    assert result["count"] == 2
    assert result["last_seq"] == 2
