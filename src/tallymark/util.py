"""时间、哈希与 ID 工具。

平台内部统一使用 UTC；所有对外时间戳为 RFC3339（秒精度，`Z` 结尾）。
账期与计量窗口的边界计算全部集中在这里，避免各模块各自实现导致边界不一致。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import secrets
import uuid

UTC = dt.timezone.utc


def iso(value: dt.datetime) -> str:
    """把 datetime 规范化为 `2026-12-03T08:00:00Z`。"""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_dt(value: str) -> dt.datetime:
    """解析 RFC3339 时间戳，兼容 `Z` 与显式时区偏移。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("时间戳不能为空")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).replace(microsecond=0)


def floor_window(value: dt.datetime, seconds: int = 3600) -> dt.datetime:
    """把时间对齐到窗口起点（默认整点）。"""
    if seconds <= 0:
        raise ValueError("窗口长度必须为正")
    epoch = int(value.timestamp())
    return dt.datetime.fromtimestamp(epoch - (epoch % seconds), UTC)


def period_of(value: dt.datetime) -> str:
    """事件所属账期（按月），例如 `2026-12`。"""
    return value.astimezone(UTC).strftime("%Y-%m")


def month_bounds(period: str) -> tuple[dt.datetime, dt.datetime]:
    """账期 -> [起, 止)，止为下月一日零点。"""
    try:
        start = dt.datetime.strptime(period, "%Y-%m").replace(tzinfo=UTC)
    except ValueError as exc:  # pragma: no cover - 输入校验在上层
        raise ValueError(f"账期格式应为 YYYY-MM：{period}") from exc
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start, end


def quota_period_key(value: dt.datetime, period: str) -> tuple[str, dt.datetime, dt.datetime]:
    """配额周期（日/月）-> (key, 起, 止)。"""
    if period == "day":
        start = value.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + dt.timedelta(days=1)
        return start.strftime("%Y-%m-%d"), start, end
    if period == "month":
        start, end = month_bounds(period_of(value))
        return period_of(value), start, end
    raise ValueError(f"不支持的配额周期：{period}")


def sha256_hex(payload: str | bytes) -> str:
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    return hashlib.sha256(data).hexdigest()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def new_secret() -> str:
    return secrets.token_urlsafe(24)


def dumps_canonical(payload) -> str:
    import json

    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
