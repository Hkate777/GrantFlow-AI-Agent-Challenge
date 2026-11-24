"""通知佇列：schema、冪等、CAS 領取與狀態轉移。"""
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from kkg import delivery
from kkg.notice import FakeTransport
from kkg.storage import CaseStore


def _store(tmp_path):
    return CaseStore(tmp_path / "cases.sqlite3")


def _insert(store, key="k1"):
    with store.transaction(write=True) as connection:
        delivery.ensure_schema(connection)
        row, created = delivery.insert_notification(
            connection, case_id="case-1", decision_at="2026-11-24T02:00:00+00:00",
            rule_version="abc", recipients=json.dumps([{"kind": "applicant",
            "address": "a@example.test", "source": "x"}]), subject="s", body="b",
            body_hash="h", idempotency_key=key)
    return row


def test_insert_is_idempotent_by_key(tmp_path):
    store = _store(tmp_path)
    first = _insert(store, "k1")
    with store.transaction(write=True) as connection:
        second, created = delivery.insert_notification(
            connection, case_id="case-1", decision_at="x", rule_version="abc",
            recipients="[]", subject="s2", body="b2", body_hash="h2", idempotency_key="k1")
    assert first["id"] == second["id"]
    assert created is False
    assert second["subject"] == "s" and second["body"] == "b"   # 既有列不被第二次插入覆寫


def test_due_and_claim_only_once(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction() as connection:
        due = delivery.due_notifications(connection, "2099-01-01T00:00:00+00:00")
        assert [item["id"] for item in due] == [row["id"]]
    with store.transaction(write=True) as connection:
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is True
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is False
        assert delivery.get_notification(connection, row["id"])["state"] == "sending"


def test_list_count_and_find_projection(tmp_path):
    store = _store(tmp_path)
    row = _insert(store, "k1")
    with store.transaction() as connection:
        assert delivery.find_notification(connection, "k1")["id"] == row["id"]
        assert delivery.find_notification(connection, "k2") is None
        assert delivery.get_notification(connection, "no-such-id") is None
        assert delivery.count_notifications(connection) == 1
        assert delivery.count_notifications(connection, states=["queued"]) == 1
        assert delivery.count_notifications(connection, case_id="case-1") == 1
        assert delivery.count_notifications(connection, case_id="case-2") == 0
        assert [item["id"] for item in delivery.list_notifications(connection, case_id="case-1")] == [row["id"]]
        assert delivery.list_notifications(connection, states=["sent"]) == []
        assert delivery.list_notifications(connection, limit=1, offset=1) == []
        assert delivery.count_notifications(connection, case_id="") == 0   # 空字串照常篩選
        assert delivery.list_notifications(connection, case_id="") == []


def test_mark_retry_then_sent_records_attempts(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction(write=True) as connection:
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is True
        assert delivery.record_attempt(connection, row["id"], attempt_no=1, transport="fake",
                                        started_at="t0", finished_at="t1",
                                        outcome="retryable", detail="x",
                                        remote_ref="mid-1") is None
        assert delivery.mark_retry(connection, row["id"], attempts=1,
                                   next_attempt_at="2099-01-01T00:01:00+00:00", error="x") is True
        assert delivery.get_notification(connection, row["id"])["state"] == "retry_wait"
    with store.transaction(write=True) as connection:
        remaining = delivery.due_notifications(connection, "2099-01-01T00:02:00+00:00")
        assert [item["id"] for item in remaining] == [row["id"]]
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:02:00+00:00") is True
        delivery.record_attempt(connection, row["id"], attempt_no=2, transport="fake",
                                started_at="t2", finished_at="t3", outcome="sent",
                                detail="", remote_ref="mid-2")
        assert delivery.mark_sent(connection, row["id"], sent_at="2099-01-01T00:02:05+00:00",
                                  attempts=2, remote_ref="mid-2") is True
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "sent" and saved["attempts"] == 2
        assert saved["sent_at"] == "2099-01-01T00:02:05+00:00" and saved["last_error"] is None
        attempts = connection.execute(
            "SELECT attempt_no, transport, outcome, remote_ref FROM notification_attempts "
            "WHERE notification_id=? ORDER BY attempt_no", (row["id"],)).fetchall()
        assert attempts == [(1, "fake", "retryable", "mid-1"), (2, "fake", "sent", "mid-2")]


def test_terminal_transitions_are_state_guarded(tmp_path):
    """狀態守衛：worker 遲到的結果不得覆寫操作員已作的決定。"""
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction(write=True) as connection:
        # 未領取（queued）：只有取消合法，寄出／重試／判死／退信都被拒
        assert delivery.mark_sent(connection, row["id"], sent_at="t", attempts=1) is False
        assert delivery.mark_retry(connection, row["id"], attempts=1,
                                   next_attempt_at="t", error="x") is False
        assert delivery.mark_dead(connection, row["id"], attempts=1, error="x") is False
        assert delivery.mark_bounced(connection, row["id"], note="退信") is False
        assert delivery.mark_cancelled(connection, row["id"], reason="操作員取消") is True
        # 已取消後，遲到的領取與寄出結果都不得覆寫狀態
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is False
        assert delivery.mark_sent(connection, row["id"], sent_at="t", attempts=1) is False
        assert delivery.get_notification(connection, row["id"])["state"] == "cancelled"
    sent = _insert(store, "k2")
    with store.transaction(write=True) as connection:
        # 已寄出：僅退信可轉；不得再取消或重試
        assert delivery.claim_notification(connection, sent["id"], "2099-01-01T00:00:00+00:00") is True
        assert delivery.mark_sent(connection, sent["id"], sent_at="t", attempts=1) is True
        assert delivery.mark_cancelled(connection, sent["id"], reason="x") is False
        assert delivery.mark_retry(connection, sent["id"], attempts=2,
                                   next_attempt_at="t", error="x") is False
        assert delivery.mark_bounced(connection, sent["id"], note="收件人不存在") is True
        assert delivery.get_notification(connection, sent["id"])["state"] == "bounced"


def test_requeue_resets_attempts_and_error(tmp_path):
    """人工重排：計數歸零、清除錯誤與下次時間；已寄出者不可重排。"""
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction(write=True) as connection:
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is True
        assert delivery.mark_dead(connection, row["id"], attempts=3, error="永久失敗") is True
        assert delivery.get_notification(connection, row["id"])["attempts"] == 3
        assert delivery.requeue_notification(connection, row["id"], "2099-01-02T00:00:00+00:00") is True
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "queued" and saved["attempts"] == 0
        assert saved["last_error"] is None
        assert saved["next_attempt_at"] == "2099-01-02T00:00:00+00:00"
        # 已寄出者不可重排
        assert delivery.claim_notification(connection, row["id"], "2099-01-02T00:00:00+00:00") is True
        assert delivery.mark_sent(connection, row["id"], sent_at="t", attempts=1) is True
        assert delivery.requeue_notification(connection, row["id"], "2099-01-03T00:00:00+00:00") is False


def test_requeue_recovers_a_bounced_notification(tmp_path):
    """退信可復原：人工登記的退信必須能重排（更正收件人後重寄），計數與錯誤一併重設。"""
    store = _store(tmp_path)
    row = _insert(store, "bounced")
    with store.transaction(write=True) as connection:
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is True
        assert delivery.mark_sent(connection, row["id"], sent_at="t", attempts=2) is True
        assert delivery.mark_bounced(connection, row["id"], note="收件人不存在") is True
        assert delivery.requeue_notification(
            connection, row["id"], "2099-01-04T00:00:00+00:00") is True
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "queued" and saved["attempts"] == 0
        assert saved["last_error"] is None
        assert saved["next_attempt_at"] == "2099-01-04T00:00:00+00:00"


def test_requeue_still_refuses_a_sent_notification(tmp_path):
    """已寄出仍不可重排：重寄會令收件人重複收信（退信才是可復原的終態）。"""
    store = _store(tmp_path)
    row = _insert(store, "sent")
    with store.transaction(write=True) as connection:
        assert delivery.claim_notification(connection, row["id"], "2099-01-01T00:00:00+00:00") is True
        assert delivery.mark_sent(connection, row["id"], sent_at="t", attempts=1) is True
        assert delivery.requeue_notification(
            connection, row["id"], "2099-01-04T00:00:00+00:00") is False


def test_schema_and_insert_roll_back_with_caller(tmp_path):
    """建表與寫入必須加入呼叫端的交易：區塊內失敗時不得留下任何通知。"""
    store = _store(tmp_path)
    with pytest.raises(RuntimeError):
        with store.transaction(write=True) as connection:
            delivery.ensure_schema(connection)
            delivery.insert_notification(
                connection, case_id="case-1", decision_at="d", rule_version="abc",
                recipients="[]", subject="s", body="b", body_hash="h",
                idempotency_key="rollback")
            raise RuntimeError("交易內失敗，驗證未提交")
    with store.transaction() as connection:
        assert delivery.count_notifications(connection) == 0


def test_ensure_schema_is_read_only_when_tables_exist(tmp_path):
    """既有資料表不得在讀取路徑重跑 DDL：deferred 交易升級為寫入會撞上 database is locked。"""
    store = _store(tmp_path)
    with store.transaction(write=True) as connection:
        delivery.ensure_schema(connection)
    with store.transaction(write=True) as holder:          # 另一條連線持有 RESERVED 鎖
        assert holder.execute("SELECT 1").fetchone() == (1,)
        with store.transaction() as reader:                # deferred 讀取交易
            executed = []
            reader.set_trace_callback(executed.append)
            before = reader.total_changes
            delivery.ensure_schema(reader)
            assert delivery.list_notifications(reader) == []
            reader.set_trace_callback(None)
            assert reader.total_changes == before          # 讀取路徑沒有任何列寫入
    statements = [statement.strip() for statement in executed if statement.strip()]
    ddl = [statement for statement in statements
           if statement.upper().startswith(("CREATE", "ALTER", "DROP"))]
    assert not ddl, f"讀取路徑不得執行 DDL：{ddl}"
    assert statements, "ensure_schema 應先查 sqlite_master 判斷資料表是否齊備"


def test_stale_sending_is_reported(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction(write=True) as connection:
        delivery.claim_notification(connection, row["id"], "2000-01-01T00:00:00+00:00")
        stale = delivery.stale_sending(connection, "2000-01-01T00:01:00+00:00")
        assert [item["id"] for item in stale] == [row["id"]]


# Task 4：worker 單輪處理、退避與死信

def _iso(offset_seconds=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).isoformat()


def _attempts(store, notification_id):
    """嘗試表實際落地內容：序號、transport、結果。"""
    with store.transaction() as connection:
        return connection.execute(
            "SELECT attempt_no, transport, outcome FROM notification_attempts "
            "WHERE notification_id=? ORDER BY attempt_no", (notification_id,)).fetchall()


def test_process_due_sends_and_records_attempt(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    events = []
    results = delivery.process_due(tmp_path / "cases.sqlite3", FakeTransport(),
                                   now=_iso(), on_event=lambda *args: events.append(args))
    assert [item["outcome"] for item in results] == ["sent"]
    assert results[0]["notification_id"] == row["id"]
    assert results[0]["state"]["state"] == "sent"
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "sent" and saved["attempts"] == 1
        attempts = connection.execute(
            "SELECT outcome FROM notification_attempts WHERE notification_id=?", (row["id"],)).fetchall()
    assert attempts == [("sent",)]
    # on_event 契約（Task 6 的審計掛勾）：(case_id, action, detail, notification_id)
    assert len(events) == 1
    case_id, action, detail, notification_id = events[0]
    assert (case_id, action, notification_id) == ("case-1", "notice_sent", row["id"])
    assert "已寄出" in detail


def test_process_due_retries_then_sends(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    transport = FakeTransport(["retryable", "sent"])
    first = delivery.process_due(tmp_path / "cases.sqlite3", transport, now=_iso())
    assert first[0]["outcome"] == "retryable"
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "retry_wait" and saved["attempts"] == 1
        assert saved["next_attempt_at"] and saved["last_error"] == "fake:retryable"
    second = delivery.process_due(tmp_path / "cases.sqlite3", transport,
                                  now=_iso(3600))
    assert second[0]["outcome"] == "sent"
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "sent" and saved["attempts"] == 2
    assert _attempts(store, row["id"]) == [(1, "fake", "retryable"), (2, "fake", "sent")]


def test_permanent_error_goes_dead_and_can_requeue(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    results = delivery.process_due(tmp_path / "cases.sqlite3", FakeTransport(["permanent"]),
                                   now=_iso())
    assert results[0]["outcome"] == "permanent"
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "dead" and saved["attempts"] == 1
        assert saved["last_error"] == "fake:permanent"
    with store.transaction(write=True) as connection:
        assert delivery.requeue_notification(connection, row["id"], _iso()) is True
        assert delivery.get_notification(connection, row["id"])["state"] == "queued"


def test_max_attempts_marks_dead(tmp_path):
    store = _store(tmp_path)
    row = _insert(store)
    transport = FakeTransport(["retryable"] * 2)
    delivery.process_due(tmp_path / "cases.sqlite3", transport, now=_iso(),
                         max_attempts=2)
    delivery.process_due(tmp_path / "cases.sqlite3", transport, now=_iso(7200),
                         max_attempts=2)
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "dead" and saved["attempts"] == 2
    assert _attempts(store, row["id"]) == [(1, "fake", "retryable"), (2, "fake", "retryable")]


def test_process_due_reclaims_stale_sending(tmp_path):
    """sending 逾時（worker 中途消失）先記一次中斷嘗試並回收，再由同一輪重新領取寄出。"""
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction(write=True) as connection:
        assert delivery.claim_notification(connection, row["id"], "2000-01-01T00:00:00+00:00") is True
        assert delivery.get_notification(connection, row["id"])["state"] == "sending"
    events = []
    results = delivery.process_due(tmp_path / "cases.sqlite3", FakeTransport(), now=_iso(),
                                   send_timeout=60, on_event=lambda *args: events.append(args))
    assert [item["outcome"] for item in results] == ["sent"]
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "sent" and saved["attempts"] == 2   # 中斷算一次 ＋ 本次成功
        assert saved["last_error"] is None
        reclaim = connection.execute(
            "SELECT detail FROM notification_attempts WHERE notification_id=? "
            "AND transport='reclaim'", (row["id"],)).fetchone()
    assert reclaim == ("傳送中斷，可能已寄出",)
    assert _attempts(store, row["id"]) == [(1, "reclaim", "retryable"), (2, "fake", "sent")]
    assert [args[1] for args in events] == ["notice_failed", "notice_sent"]


def test_reclaim_counts_towards_max_attempts(tmp_path):
    """中斷也耗用重試次數：達到上限即判死，這一輪不再重寄。"""
    store = _store(tmp_path)
    row = _insert(store)
    with store.transaction(write=True) as connection:
        assert delivery.claim_notification(connection, row["id"], "2000-01-01T00:00:00+00:00") is True
    transport = FakeTransport()
    results = delivery.process_due(tmp_path / "cases.sqlite3", transport, now=_iso(),
                                   send_timeout=60, max_attempts=1)
    assert results == [] and transport.messages == []
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "dead" and saved["attempts"] == 1
        assert "可能已寄出" in saved["last_error"]
    assert _attempts(store, row["id"]) == [(1, "reclaim", "retryable")]


def test_on_event_failure_does_not_abort_round(tmp_path):
    """審計掛勾拋例外不得拖累同輪其他通知：兩列都要處理，第二列照樣寄出。"""
    store = _store(tmp_path)
    first = _insert(store, "k1")
    second = _insert(store, "k2")
    calls = []

    def flaky(*args):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("審計寫入失敗")

    transport = FakeTransport()
    results = delivery.process_due(tmp_path / "cases.sqlite3", transport, now=_iso(),
                                   on_event=flaky)
    assert len(results) == 2 and len(transport.messages) == 2
    assert len(calls) == 2
    with store.transaction() as connection:
        assert delivery.get_notification(connection, first["id"])["state"] == "sent"
        assert delivery.get_notification(connection, second["id"])["state"] == "sent"


def test_unknown_outcome_is_permanent(tmp_path):
    """transport 回報規格外的結果時大聲失敗（判死待人工），不默默重試。"""
    store = _store(tmp_path)
    row = _insert(store)
    results = delivery.process_due(tmp_path / "cases.sqlite3", FakeTransport(["weird"]),
                                   now=_iso())
    assert [item["outcome"] for item in results] == ["permanent"]
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "dead" and saved["attempts"] == 1
        assert "weird" in saved["last_error"]
    assert _attempts(store, row["id"]) == [(1, "fake", "permanent")]


def test_backoff_schedule_and_cap(tmp_path):
    """退避自本輪的 now 起算：預設 30 秒，超過上限則以 cap 為準。"""
    store = _store(tmp_path)
    row = _insert(store)
    moment = _iso()
    delivery.process_due(tmp_path / "cases.sqlite3", FakeTransport(["retryable"]), now=moment)
    with store.transaction() as connection:
        first = delivery.get_notification(connection, row["id"])["next_attempt_at"]
    assert first == (datetime.fromisoformat(moment) + timedelta(seconds=30)).isoformat()
    later = _iso(3600)
    delivery.process_due(tmp_path / "cases.sqlite3", FakeTransport(["retryable"]), now=later,
                         backoff_base=10, backoff_cap=15)
    with store.transaction() as connection:
        second = delivery.get_notification(connection, row["id"])["next_attempt_at"]
    assert second == (datetime.fromisoformat(later) + timedelta(seconds=15)).isoformat()


def test_process_due_skips_rows_that_cannot_be_claimed(monkeypatch, tmp_path):
    """領取失敗（已被他人領走或已取消）時不得寄送、不得留下嘗試紀錄。"""
    store = _store(tmp_path)
    row = _insert(store)
    transport = FakeTransport()
    monkeypatch.setattr(delivery, "claim_notification", lambda *args, **kwargs: False)
    results = delivery.process_due(tmp_path / "cases.sqlite3", transport, now=_iso())
    assert results == [] and transport.messages == []
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "queued" and saved["attempts"] == 0
    assert _attempts(store, row["id"]) == []


def test_transport_exception_becomes_retryable(tmp_path):
    """transport 若意外拋出，保守視為可重試，不讓例外中斷整輪。"""
    store = _store(tmp_path)
    row = _insert(store)

    class Exploding:
        name = "boom"

        def send(self, notification, from_address):
            raise OSError("連線中斷")

    results = delivery.process_due(tmp_path / "cases.sqlite3", Exploding(), now=_iso())
    assert [item["outcome"] for item in results] == ["retryable"]
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "retry_wait" and saved["attempts"] == 1
        assert "transport 例外" in saved["last_error"]


def test_worker_starts_and_stops_cleanly(tmp_path):
    """真實執行緒生命週期：start → stop → join；停止旗標不得覆寫 Thread._stop。"""
    worker = delivery.DeliveryWorker(tmp_path / "cases.sqlite3", FakeTransport(), interval=0.01)
    worker.start()
    worker.stop()
    worker.join(timeout=10)
    assert not worker.is_alive()


def test_worker_thread_sends_queued_notification(tmp_path):
    """背景執行緒實際跑一輪：排隊中的通知只寄一次並轉為 sent。"""
    store = _store(tmp_path)
    row = _insert(store)
    transport = FakeTransport()
    worker = delivery.DeliveryWorker(tmp_path / "cases.sqlite3", transport, interval=0.05)
    worker.start()
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with store.transaction() as connection:
                if delivery.get_notification(connection, row["id"])["state"] == "sent":
                    break
            time.sleep(0.02)
    finally:
        worker.stop()
        worker.join(timeout=10)
    assert not worker.is_alive()
    assert len(transport.messages) == 1
    with store.transaction() as connection:
        saved = delivery.get_notification(connection, row["id"])
        assert saved["state"] == "sent" and saved["attempts"] == 1


def test_worker_loop_survives_round_failure_and_stops(monkeypatch, tmp_path):
    """run() 不得讓例外穿出迴圈：單輪失敗後仍持續下一輪，stop() 能結束執行緒。"""
    rounds = []

    def boom(*args, **kwargs):
        rounds.append(1)
        raise RuntimeError("模擬 worker 單輪失敗")

    monkeypatch.setattr(delivery, "process_due", boom)
    worker = delivery.DeliveryWorker(tmp_path / "cases.sqlite3", FakeTransport(), interval=0.01)
    worker.start()
    try:
        deadline = time.monotonic() + 10
        while len(rounds) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        worker.stop()
        worker.join(timeout=10)
    assert not worker.is_alive()
    assert len(rounds) >= 3
