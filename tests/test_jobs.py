"""任务队列：去重、租约、退避、死信与处理器分发。"""

from __future__ import annotations

import datetime as dt

import pytest

from tallymark import billing, jobs, metering
from tallymark.errors import JobError
from tallymark.util import iso, parse_dt

from .conftest import event

NOW = "2026-12-03T08:00:00Z"


def test_enqueue_and_dedupe(db, cfg):
    first = jobs.enqueue(db, "close_windows", {}, "close:1", NOW)
    second = jobs.enqueue(db, "close_windows", {}, "close:1", NOW)
    assert first is not None
    assert second is None
    assert db.connect().execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_enqueue_after_done_resets_same_job(db, cfg):
    job_id = jobs.enqueue(db, "settle_period", {"period": "2026-11"}, "settle:2026-11", NOW)
    claimed = jobs.claim(db, cfg, "w1", NOW)
    jobs.complete(db, job_id, "w1", NOW)
    again = jobs.enqueue(db, "settle_period", {"period": "2026-11"}, "settle:2026-11", NOW)
    assert again == job_id
    row = db.connect().execute("SELECT status, attempts FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert row["status"] == "pending"
    assert row["attempts"] == 0
    assert claimed is not None


def test_claim_sets_lease_and_attempts(db, cfg):
    jobs.enqueue(db, "close_windows", {}, None, NOW)
    claimed = jobs.claim(db, cfg, "w1", NOW)
    assert claimed["status"] == "running"
    assert claimed["attempts"] == 1
    assert claimed["worker"] == "w1"
    assert parse_dt(claimed["lease_until"]) == parse_dt(NOW) + dt.timedelta(seconds=cfg.job_lease_seconds)
    assert jobs.claim(db, cfg, "w2", NOW) is None


def test_expired_lease_is_reclaimed(db, cfg):
    jobs.enqueue(db, "close_windows", {}, None, NOW)
    claimed = jobs.claim(db, cfg, "w1", NOW)
    later = iso(parse_dt(NOW) + dt.timedelta(seconds=cfg.job_lease_seconds + 5))
    reclaimed = jobs.claim(db, cfg, "w2", later)
    assert reclaimed["id"] == claimed["id"]
    assert reclaimed["attempts"] == 2
    assert reclaimed["worker"] == "w2"


def test_fail_schedules_backoff(db, cfg):
    job_id = jobs.enqueue(db, "close_windows", {}, None, NOW)
    jobs.claim(db, cfg, "w1", NOW)
    outcome = jobs.fail(db, job_id, cfg, "boom", NOW, retryable=True)
    assert outcome == "retry"
    row = db.connect().execute("SELECT status, available_at, last_error FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert row["status"] == "pending"
    assert row["last_error"] == "boom"
    assert parse_dt(row["available_at"]) > parse_dt(NOW)
    assert jobs.claim(db, cfg, "w1", NOW) is None


def test_fail_turns_dead_after_max_attempts(db, cfg):
    job_id = jobs.enqueue(db, "close_windows", {}, None, NOW, max_attempts=2)
    now = NOW
    for _ in range(2):
        claimed = jobs.claim(db, cfg, "w1", now)
        assert claimed is not None
        jobs.fail(db, job_id, cfg, "boom", now, retryable=True)
        now = iso(parse_dt(now) + dt.timedelta(seconds=10))
    row = db.connect().execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert row["status"] == "dead"
    assert jobs.stats(db.connect())["dead"] == 1


def test_non_retryable_failure_goes_dead(db, cfg):
    job_id = jobs.enqueue(db, "close_windows", {}, None, NOW)
    jobs.claim(db, cfg, "w1", NOW)
    assert jobs.fail(db, job_id, cfg, "fatal", NOW, retryable=False) == "dead"


def test_retry_dead_resets(db, cfg):
    job_id = jobs.enqueue(db, "close_windows", {}, None, NOW)
    jobs.claim(db, cfg, "w1", NOW)
    jobs.fail(db, job_id, cfg, "fatal", NOW, retryable=False)
    assert jobs.retry_dead(db, job_id, NOW) is True
    assert jobs.retry_dead(db, job_id, NOW) is False
    row = db.connect().execute("SELECT status, attempts FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert row["status"] == "pending" and row["attempts"] == 0


def test_heartbeat_requires_owner(db, cfg):
    job_id = jobs.enqueue(db, "close_windows", {}, None, NOW)
    jobs.claim(db, cfg, "w1", NOW)
    assert jobs.heartbeat(db, job_id, "w1", cfg, NOW) is True
    assert jobs.heartbeat(db, job_id, "w2", cfg, NOW) is False


def test_run_once_close_windows(db, cfg, world):
    metering.ingest(db, cfg, event(quantity=5, at="2026-11-15T10:05:00Z"))
    jobs.enqueue(db, "close_windows", {}, "close:test", iso(cfg.now()))
    result = jobs.run_once(db, cfg, "w1")
    assert result["status"] == "done"
    assert result["result"]["closed"] == 1
    assert jobs.stats(db.connect())["done"] == 1


def test_run_once_settle_period(db, cfg, world):
    metering.ingest(db, cfg, event(quantity=500, at="2026-11-15T10:05:00Z"))
    metering.close_due_windows(db, cfg)
    jobs.enqueue(db, "settle_period", {"period": "2026-11"}, "settle:2026-11", iso(cfg.now()))
    result = jobs.run_once(db, cfg, "w1")
    assert result["status"] == "done"
    assert result["result"]["stats"]["invoices_created"] == 1
    assert billing.list_invoices(db.connect(), "2026-11")


def test_blocked_settlement_is_retried_not_dead(db, cfg, world):
    metering.ingest(db, cfg, event(quantity=5, at="2026-12-03T07:30:00Z", event_id="open-1"))
    jobs.enqueue(db, "settle_period", {"period": "2026-12"}, "settle:2026-12", iso(cfg.now()))
    result = jobs.run_once(db, cfg, "w1")
    assert result["status"] == "retry"
    row = db.connect().execute("SELECT status, attempts, last_error FROM jobs").fetchone()
    assert row["status"] == "pending"
    assert "未关闭窗口" in row["last_error"]


def test_unknown_kind_rejected(db, cfg):
    with pytest.raises(JobError):
        jobs.enqueue(db, "nuke", {}, None, NOW)


def test_run_once_returns_none_when_idle(db, cfg):
    assert jobs.run_once(db, cfg, "w1") is None


def test_list_jobs_filters(db, cfg):
    jobs.enqueue(db, "close_windows", {}, "a", NOW)
    jobs.enqueue(db, "reconcile_period", {"period": "2026-11"}, "b", NOW)
    assert len(jobs.list_jobs(db.connect())) == 2
    assert len(jobs.list_jobs(db.connect(), status="pending")) == 2
    assert jobs.list_jobs(db.connect(), status="dead") == []


def test_worker_runs_until_idle(db, cfg, world):
    metering.ingest(db, cfg, event(quantity=5, at="2026-11-15T10:05:00Z"))
    jobs.enqueue(db, "close_windows", {}, "close:x", iso(cfg.now()))
    jobs.enqueue(db, "reconcile_period", {"period": "2026-11"}, "rec:x", iso(cfg.now()))
    worker = jobs.Worker(db, cfg, name="w-test")
    assert worker.run_until_idle() == 2
    assert jobs.stats(db.connect())["done"] == 2
