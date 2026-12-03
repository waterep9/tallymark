"""定价引擎：阶梯、整量、固定费、免费额度、最低消费与校验。"""

from __future__ import annotations

import pytest

from tallymark import pricing
from tallymark.pricing import PricingError, Tier


def tiers(*pairs):
    return [Tier(up_to=cap, unit_price_micro=price) for cap, price in pairs]


def test_graduated_accumulates_per_band():
    result = pricing.quote(
        "graduated", 0, 0, tiers((100, 1_000_000), (200, 500_000), (None, 100_000)), 250
    )
    # 100 × 1 + 100 × 0.5 + 50 × 0.1 = 155
    assert result["amount_micro"] == 155_000_000
    assert [t["qty"] for t in result["tiers"]] == [100, 100, 50]


def test_graduated_ignores_empty_bands():
    result = pricing.quote("graduated", 0, 0, tiers((100, 1_000_000), (None, 500_000)), 100)
    assert len(result["tiers"]) == 1
    assert result["amount_micro"] == 100_000_000


def test_included_quota_reduces_billable():
    result = pricing.quote("graduated", 100, 0, tiers((None, 1_000_000)), 130)
    assert result["billable_qty"] == 30
    assert result["amount_micro"] == 30_000_000


def test_quantity_below_included_is_free():
    result = pricing.quote("graduated", 100, 0, tiers((None, 1_000_000)), 40)
    assert result["billable_qty"] == 0
    assert result["amount_micro"] == 0


def test_volume_prices_all_units_at_single_band():
    result = pricing.quote("volume", 0, 0, tiers((100, 1_000_000), (None, 600_000)), 250)
    # 整量 250 落在第二档：250 × 0.6 = 150
    assert result["amount_micro"] == 150_000_000
    assert len(result["tiers"]) == 1


def test_volume_exactly_on_boundary_uses_lower_band():
    result = pricing.quote("volume", 0, 0, tiers((100, 1_000_000), (None, 600_000)), 100)
    assert result["amount_micro"] == 100_000_000


def test_flat_charges_fixed_fee_even_with_zero_usage():
    result = pricing.quote("flat", 0, 9_900_000, tiers((None, 1_000_000)), 0)
    assert result["amount_micro"] == 9_900_000
    assert result["min_commit_applied"] is False


def test_flat_adds_overage_after_included():
    result = pricing.quote("flat", 1, 9_900_000, tiers((None, 1_000_000)), 4)
    # 固定 9.9 + 3 × 1 = 12.9
    assert result["amount_micro"] == 12_900_000
    labels = [item["label"] for item in result["tiers"]]
    assert labels == ["固定费", "超量部分"]


def test_min_commit_applies_when_usage_is_small():
    result = pricing.quote("graduated", 0, 5_000_000, tiers((None, 100_000)), 10)
    assert result["computed_micro"] == 5_000_000
    assert result["min_commit_applied"] is True


def test_min_commit_does_not_cap_larger_bills():
    result = pricing.quote("graduated", 0, 5_000_000, tiers((None, 100_000)), 200)
    assert result["amount_micro"] == 20_000_000
    assert result["min_commit_applied"] is False


def test_zero_quantity_non_flat_is_zero():
    result = pricing.quote("graduated", 0, 0, tiers((None, 100)), 0)
    assert result["amount_micro"] == 0
    assert result["tiers"] == []


def test_parse_tiers_from_json_string():
    parsed = pricing.parse_tiers('[{"up_to": 10, "unit_price_micro": 5}, {"up_to": null, "unit_price_micro": 1}]')
    assert [t.up_to for t in parsed] == [10, None]


def test_parse_tiers_rejects_non_increasing_caps():
    with pytest.raises(PricingError):
        pricing.parse_tiers([{"up_to": 10, "unit_price_micro": 1}, {"up_to": 5, "unit_price_micro": 1}, {"up_to": None, "unit_price_micro": 1}])


def test_parse_tiers_requires_open_ended_last_band():
    with pytest.raises(PricingError):
        pricing.parse_tiers([{"up_to": 10, "unit_price_micro": 1}])


def test_parse_tiers_rejects_negative_price():
    with pytest.raises(PricingError):
        pricing.parse_tiers([{"up_to": None, "unit_price_micro": -1}])


def test_parse_tiers_rejects_empty():
    with pytest.raises(PricingError):
        pricing.parse_tiers([])


def test_parse_tiers_rejects_bad_json():
    with pytest.raises(PricingError):
        pricing.parse_tiers("{not json")


def test_flat_rejects_multiple_bands():
    with pytest.raises(PricingError):
        pricing.validate_rule("flat", 0, 0, tiers((10, 1), (None, 1)))


def test_unknown_model_rejected():
    with pytest.raises(PricingError):
        pricing.validate_rule("auction", 0, 0, tiers((None, 1)))


def test_negative_quantity_rejected():
    with pytest.raises(PricingError):
        pricing.quote("graduated", 0, 0, tiers((None, 1)), -1)


def test_tiers_json_roundtrip():
    original = tiers((100, 1000), (None, 500))
    parsed = pricing.parse_tiers(pricing.tiers_to_json(original))
    assert parsed == original


def test_line_checksum_ignores_order():
    a = pricing.line_checksum([("api", 10), ("seats", 2)])
    b = pricing.line_checksum([("seats", 2), ("api", 10)])
    assert a == b


def test_line_checksum_changes_with_quantity():
    assert pricing.line_checksum([("api", 10)]) != pricing.line_checksum([("api", 11)])


def test_micro_str_formats_decimal():
    assert pricing.micro_str(12_345_678) == "12.345678 CNY"
    assert pricing.micro_str(100_000_000) == "100 CNY"
    assert pricing.micro_str(0) == "0 CNY"
