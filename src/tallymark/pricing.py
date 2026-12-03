"""定价引擎（纯函数，无 IO，便于穷举测试与幂等复算）。

金额一律用整数「微货币单位」表示（1 元 = 1_000_000 micro），避免浮点误差；
单价为每单位多少 micro。三种模型：

- `graduated` 阶梯累进：每一档只对落入该档的数量计价；
- `volume`    整量计价：按总量命中的那一档单价，对全部数量计价；
- `flat`      固定费 + 超量：`min_commit_micro` 是固定月费，超出免费额度的部分按首档单价。

`included_qty` 是免费额度，先扣减再计费；`min_commit_micro` 在非 flat 模型下是最低消费。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable

MICRO = 1_000_000
MODELS = ("graduated", "volume", "flat")
MAX_TIERS = 12


@dataclass(frozen=True)
class Tier:
    up_to: int | None
    unit_price_micro: int


class PricingError(ValueError):
    pass


def parse_tiers(raw: str | Iterable[dict] | None) -> list[Tier]:
    """解析并校验阶梯定义。"""
    if raw is None:
        raise PricingError("至少需要一个价格阶梯")
    if isinstance(raw, str):
        try:
            data: Any = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PricingError(f"阶梯定义不是合法 JSON：{exc.msg}") from exc
    else:
        data = list(raw)
    if not isinstance(data, list) or not data:
        raise PricingError("阶梯定义必须是非空数组")
    if len(data) > MAX_TIERS:
        raise PricingError(f"阶梯数量不能超过 {MAX_TIERS}")
    tiers: list[Tier] = []
    last_cap = -1
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            raise PricingError("阶梯必须是对象")
        up_to_raw = item.get("up_to", item.get("upTo"))
        if up_to_raw is None:
            cap = None
            if index != len(data) - 1:
                raise PricingError("只有最后一个阶梯的 up_to 可以为 null")
        else:
            cap = int(up_to_raw)
            if cap <= 0:
                raise PricingError("阶梯上限必须为正整数")
            if cap <= last_cap:
                raise PricingError("阶梯上限必须严格递增")
            last_cap = cap
        price = item.get("unit_price_micro", item.get("unitPriceMicro"))
        if price is None:
            raise PricingError("阶梯缺少 unit_price_micro")
        price_int = int(price)
        if price_int < 0:
            raise PricingError("单价不能为负")
        tiers.append(Tier(up_to=cap, unit_price_micro=price_int))
    if tiers[-1].up_to is not None:
        raise PricingError("最后一个阶梯必须不设上限（up_to=null）")
    return tiers


def tiers_to_json(tiers: list[Tier]) -> str:
    return json.dumps(
        [{"up_to": t.up_to, "unit_price_micro": t.unit_price_micro} for t in tiers],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def validate_rule(model: str, included_qty: int, min_commit_micro: int, tiers: list[Tier]) -> None:
    if model not in MODELS:
        raise PricingError(f"未知定价模型：{model}")
    if included_qty < 0:
        raise PricingError("免费额度不能为负")
    if min_commit_micro < 0:
        raise PricingError("最低消费不能为负")
    if model == "flat" and len(tiers) != 1:
        raise PricingError("fixed 模型（flat）只接受一个超量单价阶梯")
    if model in ("graduated", "volume") and not tiers:
        raise PricingError("阶梯模型至少需要一个阶梯")


def quote(model: str, included_qty: int, min_commit_micro: int, tiers: list[Tier], quantity: int) -> dict:
    """对单计量项计价，返回可入库的完整快照。"""
    validate_rule(model, included_qty, min_commit_micro, tiers)
    if quantity < 0:
        raise PricingError("用量不能为负")

    billable = max(0, quantity - included_qty)
    breakdown: list[dict] = []
    computed = 0
    min_commit_applied = False

    if model == "flat":
        computed = min_commit_micro
        overage = billable * tiers[0].unit_price_micro
        if billable > 0:
            breakdown.append(
                {
                    "label": "超量部分",
                    "up_to": None,
                    "unit_price_micro": tiers[0].unit_price_micro,
                    "qty": billable,
                    "amount_micro": overage,
                }
            )
        computed += overage
        if min_commit_micro > 0:
            breakdown.insert(
                0,
                {
                    "label": "固定费",
                    "up_to": None,
                    "unit_price_micro": 0,
                    "qty": 1,
                    "amount_micro": min_commit_micro,
                },
            )
    elif model == "graduated":
        previous = 0
        for tier in tiers:
            if tier.up_to is None:
                span = max(0, billable - previous)
            else:
                span = max(0, min(billable, tier.up_to) - previous)
            if span > 0:
                amount = span * tier.unit_price_micro
                computed += amount
                breakdown.append(
                    {
                        "label": f"{previous + 1}-{tier.up_to if tier.up_to is not None else '∞'}",
                        "up_to": tier.up_to,
                        "unit_price_micro": tier.unit_price_micro,
                        "qty": span,
                        "amount_micro": amount,
                    }
                )
            if tier.up_to is None or billable <= tier.up_to:
                break
            previous = tier.up_to
    else:  # volume
        chosen = tiers[-1]
        for tier in tiers:
            if tier.up_to is None or billable <= tier.up_to:
                chosen = tier
                break
        computed = billable * chosen.unit_price_micro
        if billable > 0:
            breakdown.append(
                {
                    "label": "整量计价",
                    "up_to": chosen.up_to,
                    "unit_price_micro": chosen.unit_price_micro,
                    "qty": billable,
                    "amount_micro": computed,
                }
            )

    if model != "flat" and computed < min_commit_micro:
        computed = min_commit_micro
        min_commit_applied = True

    return {
        "model": model,
        "quantity": quantity,
        "included_qty": included_qty,
        "billable_qty": billable,
        "tiers": breakdown,
        "computed_micro": computed,
        "min_commit_micro": min_commit_micro,
        "min_commit_applied": min_commit_applied,
        "amount_micro": computed,
    }


def micro_str(micro: int, currency: str = "CNY") -> str:
    """把 micro 金额格式化成人类可读字符串，例如 12345678 -> 12.345678。"""
    sign = "-" if micro < 0 else ""
    whole, frac = divmod(abs(int(micro)), MICRO)
    if frac:
        text = f"{whole}.{frac:06d}".rstrip("0")
    else:
        text = str(whole)
    return f"{sign}{text} {currency}".strip()


def line_checksum(rows: Iterable[tuple[str, int]]) -> str:
    """对 (meter, qty) 序列做稳定摘要，用于结算重跑时判断用量是否变化。"""
    from .util import sha256_hex

    payload = ";".join(f"{meter}:{qty}" for meter, qty in sorted(rows))
    return sha256_hex(payload)
