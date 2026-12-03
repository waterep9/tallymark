"""配额：硬限不超卖、软限告警去重、周期切换与并发安全。"""

from __future__ import annotations

import threading

import pytest

from tallymark import metering, quota
from tallymark.errors import QuotaExceeded, ValidationError

from .conftest import event

NOW = "2026-12-03T08:00:00Z"


def test_no_policy_means_unlimited(db, cfg, world):
    result = metering.ingest(db, cfg, event(quantity=10_000))
    assert result["quota"]["status"] == "unlimited"


def test_hard_limit_allows_exact_limit(db, cfg, world):
    quota.upsert_policy(db, "acme", "api_calls", "month", 10, "hard", 0, NOW)
    result = metering.ingest(db, cfg, event(quantity=10))
    assert result["quota"]["status"] == "ok"
    assert result["quota"]["remaining"] == 0


def test_hard_limit_blocks_the_next_event(db, cfg, world):
    quota.upsert_policy(db, "acme", "api_calls", "month", 10, "hard", 0, NOW)
    metering.ingest(db, cfg, event(quantity=8, event_id="ok-1"))
    with pytest.raises(QuotaExceeded) as exc:
        metering.ingest(db, cfg, event(quantity=3, event_id="over-1"))
    assert exc.value.limit == 10
    assert exc.value.observed == 8
    assert exc.value.requested == 3


def test_rejection_is_persisted_as_breach(db, cfg, world):
    quota.upsert_policy(db, "acme", "api_calls", "month", 10, "hard", 0, NOW)
    with pytest.raises(QuotaExceeded):
        metering.ingest(db, cfg, event(quantity=50))
    rows = quota.breaches(db.connect())
    assert len(rows) == 1
    assert rows[0]["enforcement"] == "hard"
    assert rows[0]["observed_qty"] == 0


def test_soft_limit_allows_and_records_once(db, cfg, world):
    quota.upsert_policy(db, "acme", "api_calls", "month", 10, "soft", 100, NOW)
    first = metering.ingest(db, cfg, event(quantity=8, event_id="s1"))
    assert first["quota"]["status"] == "ok"
    second = metering.ingest(db, cfg, event(quantity=5, event_id="s2"))
    assert second["quota"]["status"] == "soft_breach"
    third = metering.ingest(db, cfg, event(quantity=5, event_id="s3"))
    assert third["quota"]["status"] == "soft_breach"
    rows = quota.breaches(db.connect())
    assert len(rows) == 1
    assert rows[0]["observed_qty"] == 13


def test_daily_quota_resets_per_day(db, cfg, world):
    quota.upsert_policy(db, "acme", "api_calls", "day", 10, "hard", 0, NOW)
    metering.ingest(db, cfg, event(quantity=10, at="2026-12-01T10:00:00Z", event_id="d1"))
    metering.ingest(db, cfg, event(quantity=10, at="2026-12-02T10:00:00Z", event_id="d2"))
    with pytest.raises(QuotaExceeded):
        metering.ingest(db, cfg, event(quantity=1, at="2026-12-02T11:00:00Z", event_id="d3"))


def test_policy_upsert_replaces_and_validates(db, cfg, world):
    quota.upsert_policy(db, "acme", "api_calls", "month", 10, "hard", 0, NOW)
    quota.upsert_policy(db, "acme", "api_calls", "month", 20, "soft", 5, NOW)
    rows = quota.list_policies(db.connect(), "acme")
    assert rows[0]["limit_qty"] == 20
    assert rows[0]["enforcement"] == "soft"
    with pytest.raises(ValidationError):
        quota.upsert_policy(db, "acme", "api_calls", "week", 1, "hard", 0, NOW)
    with pytest.raises(ValidationError):
        quota.upsert_policy(db, "acme", "api_calls", "month", 0, "hard", 0, NOW)
    with pytest.raises(ValidationError):
        quota.upsert_policy(db, "ghost", "api_calls", "month", 1, "hard", 0, NOW)


def test_status_reports_water_level(db, cfg, world):
    quota.upsert_policy(db, "acme", "api_calls", "month", 100, "hard", 0, NOW)
    metering.ingest(db, cfg, event(quantity=25, at="2026-12-03T07:00:00Z", event_id="w1"))
    items = quota.status_for(db.connect(), "acme", cfg.now(), NOW)
    assert items[0]["used_qty"] == 25
    assert items[0]["remaining_qty"] == 75
    assert items[0]["utilization"] == 0.25
    assert items[0]["breached"] is False


def test_concurrent_hard_limit_never_oversells(db, cfg, world):
    quota.upsert_policy(db, "acme", "api_calls", "month", 100, "hard", 0, NOW)
    accepted: list[int] = []
    rejected: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(20)

    def worker(index: int) -> None:
        barrier.wait()
        try:
            metering.ingest(
                db,
                cfg,
                event(quantity=10, at="2026-12-03T07:30:00Z", event_id=f"c-{index}"),
            )
            with lock:
                accepted.append(index)
        except QuotaExceeded:
            with lock:
                rejected.append(index)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(accepted) == 10
    assert len(rejected) == 10
    total = db.connect().execute("SELECT COALESCE(SUM(quantity),0) FROM usage_windows").fetchone()[0]
    assert total == 100


def test_quota_period_ignores_other_months(db, cfg, world):
    quota.upsert_policy(db, "acme", "api_calls", "month", 10, "hard", 0, NOW)
    metering.ingest(db, cfg, event(quantity=10, at="2026-11-15T10:00:00Z", event_id="nov-1"))
    # 11 月用量不占用 12 月配额
    result = metering.ingest(db, cfg, event(quantity=10, at="2026-12-02T10:00:00Z", event_id="dec-1"))
    assert result["quota"]["status"] == "ok"
