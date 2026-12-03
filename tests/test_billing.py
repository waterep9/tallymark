"""结算：账期门禁、幂等重跑、不可变账单、作废重开与版本选择。"""

from __future__ import annotations

import pytest

from tallymark import billing, catalog, metering
from tallymark.errors import Conflict, NotFound, PeriodBlocked, ValidationError

from .conftest import RULES, event

BOOK = "v1"


def _month_usage(db, cfg, account="acme", quantity=2000, at="2026-11-15T10:05:00Z"):
    metering.ingest(db, cfg, event(account=account, quantity=quantity, at=at, event_id=f"u-{account}-{quantity}-{at}"))


def test_settlement_creates_invoice_with_graduated_amounts(db, cfg, world):
    _month_usage(db, cfg)
    metering.close_due_windows(db, cfg)
    result = billing.settle_period(db, cfg, "2026-11", actor="test")
    assert result["status"] == "completed"
    assert result["stats"]["invoices_created"] == 1

    detail = billing.invoice_detail(db.connect(), "INV-2026-11-acme")
    # billable = 2000 - 100 = 1900: 1000×0.001 + 900×0.0005 = 1.45
    assert detail["total_micro"] == 1_450_000
    assert detail["total"] == "1.45 CNY"
    assert detail["price_book_version"] == BOOK
    assert detail["lines"][0]["quantity"] == 2000
    assert detail["lines"][0]["billable_qty"] == 1900
    assert len(detail["lines"][0]["pricing_snapshot"]["tiers"]) == 2


def test_settlement_freezes_windows(db, cfg, world):
    _month_usage(db, cfg)
    metering.close_due_windows(db, cfg)
    billing.settle_period(db, cfg, "2026-11", actor="test")
    states = {row[0] for row in db.connect().execute("SELECT DISTINCT state FROM usage_windows")}
    assert states == {"frozen"}


def test_settlement_blocked_while_windows_open(db, cfg, world):
    metering.ingest(db, cfg, event(quantity=5, at="2026-12-03T07:30:00Z", event_id="open-1"))
    with pytest.raises(PeriodBlocked):
        billing.settle_period(db, cfg, "2026-12", actor="test")
    runs = billing.list_runs(db.connect())
    assert runs[0]["status"] == "blocked"
    assert runs[0]["stats"]["open_windows"] == 1
    assert db.connect().execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0


def test_allow_open_bypasses_gate_and_warns_about_rerun(db, cfg, world):
    metering.ingest(db, cfg, event(quantity=500, at="2026-12-03T07:30:00Z", event_id="open-1"))
    billing.settle_period(db, cfg, "2026-12", actor="test", allow_open=True)
    # 开放窗口未被冻结，继续写入会让用量摘要变化
    metering.ingest(db, cfg, event(quantity=100, at="2026-12-03T07:55:00Z", event_id="open-2"))
    with pytest.raises(Conflict) as exc:
        billing.settle_period(db, cfg, "2026-12", actor="test", allow_open=True)
    assert "acme" in str(exc.value)


def test_rerun_is_idempotent(db, cfg, world):
    _month_usage(db, cfg)
    metering.close_due_windows(db, cfg)
    billing.settle_period(db, cfg, "2026-11", actor="test")
    second = billing.settle_period(db, cfg, "2026-11", actor="test")
    assert second["stats"]["invoices_reused"] == 1
    assert second["stats"]["invoices_created"] == 0
    assert db.connect().execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 1
    assert db.connect().execute("SELECT COUNT(*) FROM invoice_lines").fetchone()[0] == 1


def test_void_unfreezes_and_allows_reissue(db, cfg, world):
    _month_usage(db, cfg)
    metering.close_due_windows(db, cfg)
    billing.settle_period(db, cfg, "2026-11", actor="test")
    void = billing.void_invoice(db, "INV-2026-11-acme", "tester", "价目表录错", "2026-12-03T08:30:00Z")
    assert void["status"] == "void"
    assert void["unfrozen_windows"] == 1
    state = db.connect().execute("SELECT state FROM usage_windows").fetchone()[0]
    assert state == "closed"
    again = billing.settle_period(db, cfg, "2026-11", actor="test")
    assert again["stats"]["invoices_created"] == 1
    rows = db.connect().execute("SELECT id, status FROM invoices").fetchall()
    assert len(rows) == 1 and rows[0]["status"] == "issued"


def test_void_requires_issued_status(db, cfg, world):
    _month_usage(db, cfg)
    metering.close_due_windows(db, cfg)
    billing.settle_period(db, cfg, "2026-11", actor="test")
    billing.void_invoice(db, "INV-2026-11-acme", "tester", "dup", "2026-12-03T08:30:00Z")
    with pytest.raises(Conflict):
        billing.void_invoice(db, "INV-2026-11-acme", "tester", "dup again", "2026-12-03T08:30:00Z")
    with pytest.raises(NotFound):
        billing.void_invoice(db, "INV-2026-11-ghost", "tester", "", "2026-12-03T08:30:00Z")


def test_flat_fee_and_included_quota(db, cfg, world):
    metering.ingest(db, cfg, event(meter="seats", quantity=1, at="2026-11-10T10:00:00Z", event_id="s1"))
    metering.ingest(db, cfg, event(meter="seats", quantity=1, at="2026-11-10T11:00:00Z", event_id="s2"))
    metering.ingest(db, cfg, event(meter="seats", quantity=1, at="2026-11-10T12:00:00Z", event_id="s3"))
    metering.close_due_windows(db, cfg)
    billing.settle_period(db, cfg, "2026-11", actor="test")
    detail = billing.invoice_detail(db.connect(), "INV-2026-11-acme")
    # 3 席位，含 1 席：固定 10 + 2 × 5 = 20
    assert detail["total_micro"] == 20_000_000
    snapshot = detail["lines"][0]["pricing_snapshot"]
    assert [item["label"] for item in snapshot["tiers"]] == ["固定费", "超量部分"]


def test_unpriced_meter_is_reported_not_billed(db, cfg, world):
    catalog.create_meter(db, "egress_gb", "GB", "sum", "", "2026-12-03T08:00:00Z")
    metering.ingest(db, cfg, event(meter="egress_gb", quantity=5, at="2026-11-10T10:00:00Z", event_id="e1"))
    metering.ingest(db, cfg, event(quantity=50, at="2026-11-10T10:00:00Z", event_id="a1"))
    metering.close_due_windows(db, cfg)
    result = billing.settle_period(db, cfg, "2026-11", actor="test")
    assert result["stats"]["unpriced_meters"] == ["egress_gb"]
    detail = billing.invoice_detail(db.connect(), "INV-2026-11-acme")
    assert [line["meter"] for line in detail["lines"]] == ["api_calls"]


def test_no_active_price_book_blocks(db, cfg):
    now = "2026-12-03T08:00:00Z"
    catalog.create_account(db, "acme", "Acme", "CNY", "growth", now)
    catalog.create_meter(db, "api_calls", "次", "sum", "", now)
    catalog.create_meter(db, "seats", "席", "count", "", now)
    catalog.create_price_book(db, "draft-v1", "2026-11-01T00:00:00Z", "CNY", "", RULES, now)
    with pytest.raises(Conflict):
        billing.settle_period(db, cfg, "2026-11", actor="test")
    runs = billing.list_runs(db.connect())
    assert runs[0]["status"] == "failed"


def test_price_book_selection_uses_latest_effective(db, cfg, world):
    now = "2026-12-03T08:00:00Z"
    catalog.create_price_book(db, "2026-11-v2", "2026-11-20T00:00:00Z", "CNY", "", RULES, now)
    catalog.activate_price_book(db, "2026-11-v2", now)
    _month_usage(db, cfg)
    metering.close_due_windows(db, cfg)
    billing.settle_period(db, cfg, "2026-11", actor="test")
    detail = billing.invoice_detail(db.connect(), "INV-2026-11-acme")
    assert detail["price_book_version"] == "2026-11-v2"


def test_price_book_not_effective_yet_is_ignored(db, cfg):
    now = "2026-12-03T08:00:00Z"
    catalog.create_account(db, "acme", "Acme", "CNY", "growth", now)
    catalog.create_meter(db, "api_calls", "次", "sum", "", now)
    catalog.create_meter(db, "seats", "席", "count", "", now)
    catalog.create_price_book(db, "future", "2026-12-01T00:00:00Z", "CNY", "", RULES, now)
    catalog.activate_price_book(db, "future", now)
    with pytest.raises(Conflict):
        billing.settle_period(db, cfg, "2026-11", actor="test")


def test_create_price_book_validates(db, cfg, world):
    now = "2026-12-03T08:00:00Z"
    with pytest.raises(Conflict):
        catalog.create_price_book(db, BOOK, "2026-11-01T00:00:00Z", "CNY", "", RULES, now)
    with pytest.raises(ValidationError):
        catalog.create_price_book(db, "bad-meter", "2026-11-01T00:00:00Z", "CNY", "", [RULES[0] | {"meter": "ghost"}], now)
    with pytest.raises(ValidationError):
        catalog.create_price_book(db, "bad-tiers", "2026-11-01T00:00:00Z", "CNY", "", [{"meter": "api_calls", "model": "graduated", "tiers": [{"up_to": None}]}], now)
    with pytest.raises(ValidationError):
        catalog.create_price_book(db, "no-rules", "2026-11-01T00:00:00Z", "CNY", "", [], now)


def test_quote_preview(db, cfg, world):
    quote = catalog.quote_preview(db.connect(), BOOK, "api_calls", 2000)
    assert quote["amount_micro"] == 1_450_000
    assert quote["meter"] == "api_calls"
    with pytest.raises(NotFound):
        catalog.quote_preview(db.connect(), BOOK, "egress_gb", 1)


def test_list_invoices_by_period(db, cfg, world):
    _month_usage(db, cfg)
    metering.close_due_windows(db, cfg)
    billing.settle_period(db, cfg, "2026-11", actor="test")
    assert len(billing.list_invoices(db.connect(), "2026-11")) == 1
    assert billing.list_invoices(db.connect(), "2026-10") == []


def test_invoice_id_is_deterministic_per_period(db, cfg, world):
    _month_usage(db, cfg, account="acme")
    _month_usage(db, cfg, account="globex")
    metering.close_due_windows(db, cfg)
    result = billing.settle_period(db, cfg, "2026-11", actor="test")
    assert result["stats"]["accounts_invoiced"] == 2
    ids = {row[0] for row in db.connect().execute("SELECT id FROM invoices")}
    assert ids == {"INV-2026-11-acme", "INV-2026-11-globex"}


def test_period_validation(db, cfg, world):
    with pytest.raises(ValidationError):
        billing.validate_period("2026-13")
    assert billing.validate_period("2026-11") == "2026-11"


def test_micro_precision_is_exact(db, cfg, world):
    # 单价 0.0001，数量 3 → 300 micro，不允许浮点误差
    catalog.create_price_book(
        db,
        "cheap",
        "2026-11-25T00:00:00Z",
        "CNY",
        "",
        [{"meter": "api_calls", "model": "volume", "included_qty": 0, "min_commit_micro": 0, "tiers": [{"up_to": None, "unit_price_micro": 100}]}],
        "2026-12-03T08:00:00Z",
    )
    catalog.activate_price_book(db, "cheap", "2026-12-03T08:00:00Z")
    metering.ingest(db, cfg, event(quantity=3, at="2026-11-05T10:00:00Z", event_id="p1"))
    metering.close_due_windows(db, cfg)
    billing.settle_period(db, cfg, "2026-11", actor="test")
    detail = billing.invoice_detail(db.connect(), "INV-2026-11-acme")
    assert detail["total_micro"] == 300
    assert detail["price_book_version"] == "cheap"
