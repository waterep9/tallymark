"""配额治理：日/月限额、硬限拦截与软限告警。

硬限在写入事件前于同一写事务内判定，因此不会超卖；软限放行但记录越限，
并按 (账户, 计量项, 周期) 去重，避免把告警表刷成事件流。
"""

from __future__ import annotations

import sqlite3

from .errors import QuotaExceeded, ValidationError
from .util import iso, quota_period_key

ENFORCEMENTS = ("hard", "soft")
PERIODS = ("day", "month")


def get_policy(conn: sqlite3.Connection, account_id: str, meter: str):
    return conn.execute(
        "SELECT * FROM quota_policies WHERE account_id=? AND meter=?", (account_id, meter)
    ).fetchone()


def list_policies(conn: sqlite3.Connection, account_id: str | None = None) -> list[dict]:
    if account_id:
        rows = conn.execute(
            "SELECT * FROM quota_policies WHERE account_id=? ORDER BY meter", (account_id,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM quota_policies ORDER BY account_id, meter").fetchall()
    return [dict(row) for row in rows]


def upsert_policy(
    db,
    account_id: str,
    meter: str,
    period: str,
    limit_qty: int,
    enforcement: str,
    overage_micro: int,
    now_iso: str,
) -> dict:
    if period not in PERIODS:
        raise ValidationError(f"不支持的配额周期：{period}")
    if enforcement not in ENFORCEMENTS:
        raise ValidationError(f"不支持的执行方式：{enforcement}")
    if limit_qty <= 0:
        raise ValidationError("配额上限必须大于 0")
    if overage_micro < 0:
        raise ValidationError("超额单价不能为负")
    with db.write_tx() as conn:
        if conn.execute("SELECT 1 FROM accounts WHERE id=?", (account_id,)).fetchone() is None:
            raise ValidationError(f"账户不存在：{account_id}")
        if conn.execute("SELECT 1 FROM meters WHERE name=?", (meter,)).fetchone() is None:
            raise ValidationError(f"计量项不存在：{meter}")
        conn.execute(
            "INSERT INTO quota_policies(account_id, meter, period, limit_qty, enforcement, overage_micro, updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(account_id, meter) DO UPDATE SET "
            "period=excluded.period, limit_qty=excluded.limit_qty, enforcement=excluded.enforcement, "
            "overage_micro=excluded.overage_micro, updated_at=excluded.updated_at",
            (account_id, meter, period, int(limit_qty), enforcement, int(overage_micro), now_iso),
        )
    return {
        "account_id": account_id,
        "meter": meter,
        "period": period,
        "limit_qty": int(limit_qty),
        "enforcement": enforcement,
        "overage_micro": int(overage_micro),
    }


def period_usage(conn: sqlite3.Connection, account_id: str, meter: str, start_iso: str, end_iso: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) AS qty FROM usage_windows "
        "WHERE account_id=? AND meter=? AND window_start>=? AND window_start<?",
        (account_id, meter, start_iso, end_iso),
    ).fetchone()
    return int(row["qty"] or 0)


def _record_breach(
    conn: sqlite3.Connection,
    account_id: str,
    meter: str,
    period: str,
    period_key: str,
    limit_qty: int,
    observed: int,
    requested: int,
    enforcement: str,
    event_id: str | None,
    now_iso: str,
) -> None:
    conn.execute(
        "INSERT INTO quota_breaches(account_id, meter, period_key, period, limit_qty, observed_qty, "
        "requested, enforcement, event_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(account_id, meter, period_key) DO UPDATE SET "
        "observed_qty=excluded.observed_qty, requested=excluded.requested, limit_qty=excluded.limit_qty",
        (account_id, meter, period_key, period, limit_qty, observed, requested, enforcement, event_id, now_iso),
    )


def check(
    conn: sqlite3.Connection,
    account_id: str,
    meter: str,
    quantity: int,
    occurred_at,
    event_id: str | None,
    now_iso: str,
) -> dict:
    """在写事务内判定配额。硬限超限抛 `QuotaExceeded`（调用方回滚，事件不落库）。"""
    policy = get_policy(conn, account_id, meter)
    if policy is None:
        return {"status": "unlimited"}

    key, start, end = quota_period_key(occurred_at, policy["period"])
    observed = period_usage(conn, account_id, meter, iso(start), iso(end))
    prospective = observed + quantity
    limit = int(policy["limit_qty"])
    if prospective <= limit:
        return {
            "status": "ok",
            "period": policy["period"],
            "period_key": key,
            "limit": limit,
            "observed": observed,
            "remaining": limit - prospective,
        }

    _record_breach(
        conn,
        account_id,
        meter,
        policy["period"],
        key,
        limit,
        observed,
        quantity,
        policy["enforcement"],
        event_id,
        now_iso,
    )
    if policy["enforcement"] == "hard":
        raise QuotaExceeded(
            f"配额超限：{meter} 在 {policy['period']} 周期已用 {observed}/{limit}，本次请求 {quantity}",
            limit=limit,
            observed=observed,
            requested=quantity,
            period=policy["period"],
            period_key=key,
        )
    return {
        "status": "soft_breach",
        "period": policy["period"],
        "period_key": key,
        "limit": limit,
        "observed": observed,
        "remaining": max(0, limit - observed),
    }


def status_for(conn: sqlite3.Connection, account_id: str, now, now_iso: str) -> list[dict]:
    """账户所有配额的实时水位。"""
    rows = conn.execute(
        "SELECT * FROM quota_policies WHERE account_id=? ORDER BY meter", (account_id,)
    ).fetchall()
    out = []
    for row in rows:
        key, start, end = quota_period_key(now, row["period"])
        used = period_usage(conn, account_id, row["meter"], iso(start), iso(end))
        limit = int(row["limit_qty"])
        out.append(
            {
                "meter": row["meter"],
                "period": row["period"],
                "period_key": key,
                "limit_qty": limit,
                "used_qty": used,
                "remaining_qty": max(0, limit - used),
                "utilization": round(min(used / limit, 9.99), 4),
                "enforcement": row["enforcement"],
                "breached": used >= limit,
                "period_start": iso(start),
                "period_end": iso(end),
            }
        )
    return out


def breaches(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM quota_breaches ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(row) for row in rows]
