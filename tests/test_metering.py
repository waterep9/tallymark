"""计量写入、幂等、窗口聚合、迟到与批量部分成功。"""

from __future__ import annotations

import pytest

from tallymark import metering
from tallymark.errors import Conflict, NotFound, QuotaExceeded, ValidationError

from .conftest import event


def test_ingest_creates_event_and_window(db, cfg, world):
    result = metering.ingest(db, cfg, event(quantity=40))
    assert result["duplicate"] is False
    assert result["event"]["quantity"] == 40
    assert result["event"]["billed_qty"] == 40
    assert result["event"]["window_start"] == "2026-11-15T10:00:00Z"
    assert result["window"]["quantity"] == 40
    assert result["window"]["state"] == "open"


def test_duplicate_event_id_is_idempotent(db, cfg, world):
    first = metering.ingest(db, cfg, event(event_id="dup-1"))
    second = metering.ingest(db, cfg, event(event_id="dup-1"))
    assert second["duplicate"] is True
    assert second["event"]["event_id"] == first["event"]["event_id"]
    row = db.connect().execute("SELECT COUNT(*) FROM usage_events").fetchone()
    assert row[0] == 1
    win = db.connect().execute("SELECT quantity FROM usage_windows").fetchone()
    assert win["quantity"] == 10


def test_events_in_same_window_accumulate(db, cfg, world):
    metering.ingest(db, cfg, event(quantity=5, at="2026-11-15T10:01:00Z"))
    metering.ingest(db, cfg, event(quantity=7, at="2026-11-15T10:59:00Z"))
    win = db.connect().execute("SELECT quantity, event_count FROM usage_windows").fetchone()
    assert win["quantity"] == 12
    assert win["event_count"] == 2


def test_events_in_different_windows_split(db, cfg, world):
    metering.ingest(db, cfg, event(quantity=5, at="2026-11-15T10:59:00Z"))
    metering.ingest(db, cfg, event(quantity=7, at="2026-11-15T11:00:00Z"))
    rows = db.connect().execute("SELECT window_start, quantity FROM usage_windows ORDER BY window_start").fetchall()
    assert [(r["window_start"], r["quantity"]) for r in rows] == [
        ("2026-11-15T10:00:00Z", 5),
        ("2026-11-15T11:00:00Z", 7),
    ]


def test_count_meter_bills_one_per_event(db, cfg, world):
    metering.ingest(db, cfg, event(meter="seats", quantity=9, event_id="seat-1"))
    metering.ingest(db, cfg, event(meter="seats", quantity=9, event_id="seat-2"))
    row = db.connect().execute("SELECT quantity, billed_qty FROM usage_events LIMIT 1").fetchone()
    assert row["quantity"] == 9
    assert row["billed_qty"] == 1
    win = db.connect().execute("SELECT quantity FROM usage_windows").fetchone()
    assert win["quantity"] == 2


def test_unknown_account_rejected(db, cfg, world):
    with pytest.raises(NotFound):
        metering.ingest(db, cfg, event(account="nobody"))


def test_unknown_meter_rejected(db, cfg, world):
    with pytest.raises(NotFound):
        metering.ingest(db, cfg, event(meter="ghost"))


def test_suspended_account_rejected(db, cfg, world):
    with db.write_tx() as conn:
        conn.execute("UPDATE accounts SET status='suspended' WHERE id='acme'")
    with pytest.raises(Conflict):
        metering.ingest(db, cfg, event())


def test_zero_quantity_rejected(db, cfg, world):
    with pytest.raises(ValidationError):
        metering.ingest(db, cfg, event(quantity=0))


def test_float_quantity_rejected(db, cfg, world):
    payload = event()
    payload["quantity"] = 1.5
    with pytest.raises(ValidationError):
        metering.ingest(db, cfg, payload)


def test_future_event_rejected(db, cfg, world):
    with pytest.raises(ValidationError):
        metering.ingest(db, cfg, event(at="2026-12-03T09:00:00Z"))


def test_event_id_required(db, cfg, world):
    payload = event()
    payload["event_id"] = ""
    with pytest.raises(ValidationError):
        metering.ingest(db, cfg, payload)


def test_properties_size_limited(db, cfg, world):
    payload = event()
    payload["properties"] = {"blob": "x" * 20_000}
    with pytest.raises(ValidationError):
        metering.ingest(db, cfg, payload)


def test_bad_timestamp_rejected(db, cfg, world):
    with pytest.raises(ValidationError):
        metering.ingest(db, cfg, event(at="not-a-date"))


def test_close_due_windows_only_closes_past_grace(db, cfg, world):
    metering.ingest(db, cfg, event(quantity=5, at="2026-11-30T23:30:00Z"))
    metering.ingest(db, cfg, event(quantity=6, at="2026-12-03T07:30:00Z"))
    result = metering.close_due_windows(db, cfg)
    assert result["closed"] == 1
    states = {
        row["window_start"]: row["state"]
        for row in db.connect().execute("SELECT window_start, state FROM usage_windows")
    }
    assert states["2026-11-30T23:00:00Z"] == "closed"
    assert states["2026-12-03T07:00:00Z"] == "open"


def test_late_event_recomputes_closed_window(db, cfg, world):
    metering.ingest(db, cfg, event(quantity=5, at="2026-11-15T10:05:00Z"))
    metering.close_due_windows(db, cfg)
    late = metering.ingest(db, cfg, event(quantity=3, at="2026-11-15T10:45:00Z", event_id="late-1"))
    assert late["event"]["late"] is True
    assert late["event"]["late_reason"] == "late_after_close"
    assert late["window"]["quantity"] == 8
    win = db.connect().execute("SELECT recomputed_at, state FROM usage_windows").fetchone()
    assert win["recomputed_at"] is not None
    assert win["state"] == "closed"


def test_late_event_beyond_grace_without_window_is_flagged(db, cfg, world):
    # 窗口行尚不存在（关闭任务没跑过），但已过宽限期
    result = metering.ingest(db, cfg, event(quantity=2, at="2026-11-15T10:05:00Z"))
    assert result["event"]["late"] is True
    assert result["event"]["late_reason"] == "grace_expired"


def test_frozen_window_routes_late_event_to_current_window(db, cfg, world):
    from tallymark import billing

    metering.ingest(db, cfg, event(quantity=100, at="2026-11-15T10:05:00Z"))
    metering.close_due_windows(db, cfg)
    billing.settle_period(db, cfg, "2026-11", actor="test")
    late = metering.ingest(db, cfg, event(quantity=7, at="2026-11-15T10:45:00Z", event_id="late-frozen"))
    assert late["event"]["frozen_period"] == "2026-11"
    assert late["event"]["window_start"] == "2026-12-03T08:00:00Z"
    assert late["event"]["late_reason"] == "frozen_window"
    frozen = db.connect().execute(
        "SELECT quantity, state FROM usage_windows WHERE window_start='2026-11-15T10:00:00Z'"
    ).fetchone()
    assert frozen["quantity"] == 100
    assert frozen["state"] == "frozen"


def test_batch_partial_success(db, cfg, world):
    payload = [
        event(event_id="b1", quantity=1),
        event(event_id="b2", quantity=0),
        event(event_id="b3", account="nobody"),
        event(event_id="b4", quantity=4),
    ]
    result = metering.ingest_batch(db, cfg, payload)
    assert result["accepted"] == 2
    assert result["failed"] == 2
    assert [item["ok"] for item in result["results"]] == [True, False, False, True]
    assert result["results"][1]["error"]["error"] == "validation_error"


def test_batch_counts_duplicates(db, cfg, world):
    metering.ingest(db, cfg, event(event_id="once", quantity=3))
    result = metering.ingest_batch(db, cfg, [event(event_id="once", quantity=3), event(event_id="twice", quantity=3)])
    assert result["duplicates"] == 1
    assert result["accepted"] == 1


def test_batch_limit_enforced(db, cfg, world):
    with pytest.raises(ValidationError):
        metering.ingest_batch(db, cfg, [event(event_id=f"x{i}") for i in range(cfg.batch_limit + 1)])


def test_batch_quota_rejection_does_not_abort_others(db, cfg, world):
    from tallymark import quota

    quota.upsert_policy(db, "globex", "api_calls", "month", 10, "hard", 0, "2026-12-03T08:00:00Z")
    payload = [
        event(event_id="q1", account="globex", quantity=10),
        event(event_id="q2", account="globex", quantity=1),
        event(event_id="q3", account="acme", quantity=1),
    ]
    result = metering.ingest_batch(db, cfg, payload)
    assert result["accepted"] == 2
    assert result["failed"] == 1
    assert result["results"][1]["error"]["error"] == "quota_exceeded"


def test_summary_and_series(db, cfg, world):
    metering.ingest(db, cfg, event(quantity=5, at="2026-11-15T10:05:00Z"))
    metering.ingest(db, cfg, event(quantity=7, at="2026-11-15T11:05:00Z"))
    conn = db.connect()
    summary = metering.summary(conn, "acme", "2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z")
    assert summary[0]["meter"] == "api_calls"
    assert summary[0]["quantity"] == 12
    assert summary[0]["windows"] == 2
    series = metering.series(conn, "acme", "api_calls", "2026-11-01T00:00:00Z", "2026-12-01T00:00:00Z")
    assert len(series) == 2


def test_recent_events_filter(db, cfg, world):
    metering.ingest(db, cfg, event(event_id="r1", quantity=1))
    metering.ingest(db, cfg, event(event_id="r2", account="globex", quantity=2))
    rows = metering.recent_events(db.connect(), 10, account_id="globex")
    assert len(rows) == 1
    assert rows[0]["event_id"] == "r2"


def test_quota_exceeded_leaves_no_event_behind(db, cfg, world):
    from tallymark import quota

    quota.upsert_policy(db, "acme", "api_calls", "month", 5, "hard", 0, "2026-12-03T08:00:00Z")
    with pytest.raises(QuotaExceeded):
        metering.ingest(db, cfg, event(quantity=6))
    assert db.connect().execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 0
    assert db.connect().execute("SELECT COUNT(*) FROM usage_windows").fetchone()[0] == 0
