"""三方对账：一致、篡改检出、未开票与跨期补记。"""

from __future__ import annotations

from tallymark import billing, catalog, metering, reconcile

from .conftest import event

NOV = "2026-11"


def _settle_november(db, cfg):
    metering.ingest(db, cfg, event(quantity=800, at="2026-11-15T10:05:00Z"))
    metering.close_due_windows(db, cfg)
    billing.settle_period(db, cfg, NOV, actor="test")


def test_clean_period_reconciles(db, cfg, world):
    _settle_november(db, cfg)
    report = reconcile.reconcile(db, cfg, NOV)
    assert report["ok"] is True
    assert report["summary"]["pairs_checked"] == 1
    assert report["summary"]["mismatched"] == 0
    assert all(check["ok"] for check in report["checks"])
    assert report["rows"][0]["status"] == "ok"
    assert report["rows"][0]["events_qty"] == report["rows"][0]["windows_qty"]


def test_tampered_window_is_detected(db, cfg, world):
    _settle_november(db, cfg)
    with db.write_tx() as conn:
        conn.execute("UPDATE usage_windows SET quantity = quantity + 1")
    report = reconcile.reconcile(db, cfg, NOV)
    assert report["ok"] is False
    assert report["summary"]["mismatched"] == 1
    assert report["rows"][0]["status"] == "mismatch"
    assert "事件与窗口不一致" in report["rows"][0]["reasons"]


def test_tampered_invoice_line_is_detected(db, cfg, world):
    _settle_november(db, cfg)
    with db.write_tx() as conn:
        conn.execute("UPDATE invoice_lines SET quantity = quantity - 1")
    report = reconcile.reconcile(db, cfg, NOV)
    assert report["ok"] is False
    assert "账单与窗口不一致" in report["rows"][0]["reasons"]


def test_invoice_total_must_equal_lines(db, cfg, world):
    _settle_november(db, cfg)
    with db.write_tx() as conn:
        conn.execute("UPDATE invoices SET total_micro = total_micro + 1")
    report = reconcile.reconcile(db, cfg, NOV)
    check = next(c for c in report["checks"] if c["name"] == "账单总额等于行项目之和")
    assert check["ok"] is False
    assert report["ok"] is False


def test_unbilled_meter_is_flagged(db, cfg, world):
    catalog.create_meter(db, "egress_gb", "GB", "sum", "", "2026-12-03T08:00:00Z")
    metering.ingest(db, cfg, event(meter="egress_gb", quantity=5, at="2026-11-10T10:00:00Z", event_id="e1"))
    metering.close_due_windows(db, cfg)
    report = reconcile.reconcile(db, cfg, NOV)
    assert report["ok"] is True  # 未开票不算差异，但要暴露
    assert report["summary"]["unbilled"] == 1
    assert report["rows"][0]["status"] == "unbilled"


def test_cross_period_late_events_are_listed(db, cfg, world):
    _settle_november(db, cfg)
    metering.ingest(db, cfg, event(quantity=7, at="2026-11-15T10:45:00Z", event_id="late-frozen"))
    report = reconcile.reconcile(db, cfg, NOV)
    assert report["ok"] is True
    assert len(report["cross_period_late_events"]) == 1
    assert report["cross_period_late_events"][0]["event_id"] == "late-frozen"
    # 补记到 12 月窗口，既不影响 11 月对账，也不丢量
    dec = reconcile.reconcile(db, cfg, "2026-12")
    assert dec["rows"][0]["windows_qty"] == 7


def test_open_windows_in_settled_period_detected(db, cfg, world):
    metering.ingest(db, cfg, event(quantity=5, at="2026-12-03T07:30:00Z", event_id="open-1"))
    billing.settle_period(db, cfg, "2026-12", actor="test", allow_open=True)
    report = reconcile.reconcile(db, cfg, "2026-12")
    check = next(c for c in report["checks"] if c["name"] == "已开票账期没有未关闭窗口")
    assert check["ok"] is False
