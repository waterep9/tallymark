"""计量写入与窗口聚合。

一次事件写入要同时完成四件事，且必须原子：
1. 幂等去重（`event_id` 唯一）；
2. 配额判定（硬限拒绝时不落库）；
3. 归属窗口计算（迟到 / 已冻结窗口的补记路由）；
4. 窗口聚合累加。

`billed_qty` 与 `quantity` 分开存：计次型计量项（aggregation=count）每条事件只计 1，
保留原始 quantity 是为了可审计，`billed_qty` 才是真正进入窗口与账单的数量。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3

from . import metrics, quota
from .config import Config
from .db import Database
from .errors import Conflict, DomainError, NotFound, QuotaExceeded, ValidationError
from .util import floor_window, iso, new_id, parse_dt, period_of

MAX_EVENT_ID = 96
MAX_PROPERTIES_BYTES = 16 * 1024


def _error(status: int, code: str, message: str, **detail) -> dict:
    return {"ok": False, "status": status, "code": code, "message": message, "detail": detail}


def _raise_for(result: dict) -> None:
    status = result.get("status", 422)
    message = result.get("message", "请求不合法")
    detail = result.get("detail") or {}
    mapping: dict[int, type[DomainError]] = {
        404: NotFound,
        409: Conflict,
        422: ValidationError,
        429: QuotaExceeded,
    }
    exc = mapping.get(status, ValidationError)
    raise exc(message, **detail)


def _event_dict(row: sqlite3.Row) -> dict:
    return {
        "event_id": row["event_id"],
        "account_id": row["account_id"],
        "meter": row["meter"],
        "quantity": row["quantity"],
        "billed_qty": row["billed_qty"],
        "occurred_at": row["occurred_at"],
        "received_at": row["received_at"],
        "window_start": row["window_start"],
        "late": bool(row["late"]),
        "late_reason": row["late_reason"],
        "frozen_period": row["frozen_period"],
        "properties": json.loads(row["properties"]),
    }


def _normalize(cfg: Config, item: dict) -> dict:
    if not isinstance(item, dict):
        raise ValidationError("事件必须是对象")
    event_id = item.get("event_id") or item.get("eventId")
    if not isinstance(event_id, str) or not event_id.strip():
        raise ValidationError("event_id 必填（幂等键）")
    event_id = event_id.strip()
    if len(event_id) > MAX_EVENT_ID:
        raise ValidationError(f"event_id 长度不能超过 {MAX_EVENT_ID}")

    account_id = item.get("account_id") or item.get("accountId")
    if not isinstance(account_id, str) or not account_id.strip():
        raise ValidationError("account_id 必填")

    meter = item.get("meter")
    if not isinstance(meter, str) or not meter.strip():
        raise ValidationError("meter 必填")

    quantity = item.get("quantity")
    if isinstance(quantity, bool) or not isinstance(quantity, int):
        raise ValidationError("quantity 必须是整数（不支持浮点，避免累计误差）")
    if quantity <= 0:
        raise ValidationError("quantity 必须大于 0；冲正请走账单作废与重开流程")

    occurred_raw = item.get("occurred_at") or item.get("occurredAt")
    if not isinstance(occurred_raw, str):
        raise ValidationError("occurred_at 必填（RFC3339）")
    try:
        occurred = parse_dt(occurred_raw)
    except ValueError as exc:
        raise ValidationError(f"occurred_at 格式不合法：{exc}") from exc

    properties = item.get("properties") or {}
    if not isinstance(properties, dict):
        raise ValidationError("properties 必须是对象")
    encoded = json.dumps(properties, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > MAX_PROPERTIES_BYTES:
        raise ValidationError(f"properties 不能超过 {MAX_PROPERTIES_BYTES} 字节")

    now = cfg.now()
    if occurred > now + dt.timedelta(seconds=cfg.max_clock_skew_seconds):
        raise ValidationError("occurred_at 超前于服务端时钟，拒绝写入")

    return {
        "event_id": event_id,
        "account_id": account_id.strip(),
        "meter": meter.strip(),
        "quantity": quantity,
        "occurred_at": occurred,
        "properties": encoded,
    }


def _is_late(cfg: Config, window_start: dt.datetime, now: dt.datetime) -> bool:
    window_end = window_start + dt.timedelta(seconds=cfg.window_seconds)
    return now > window_end + dt.timedelta(seconds=cfg.late_grace_seconds)


def _ingest_one(conn: sqlite3.Connection, cfg: Config, item: dict) -> dict:
    """在调用方事务内写入单条事件；以结果字典表达业务失败，便于批量部分成功。"""
    try:
        ev = _normalize(cfg, item)
    except ValidationError as exc:
        metrics.inc("tallymark_events_rejected_total", reason="validation")
        return _error(422, "validation_error", exc.message)

    now = cfg.now()
    account = conn.execute(
        "SELECT id, status, currency FROM accounts WHERE id=?", (ev["account_id"],)
    ).fetchone()
    if account is None:
        metrics.inc("tallymark_events_rejected_total", reason="unknown_account")
        return _error(404, "not_found", f"账户不存在：{ev['account_id']}")
    if account["status"] != "active":
        metrics.inc("tallymark_events_rejected_total", reason="account_inactive")
        return _error(409, "conflict", f"账户当前状态为 {account['status']}，不接受计量写入")

    meter = conn.execute("SELECT name, aggregation FROM meters WHERE name=?", (ev["meter"],)).fetchone()
    if meter is None:
        metrics.inc("tallymark_events_rejected_total", reason="unknown_meter")
        return _error(404, "not_found", f"计量项不存在：{ev['meter']}")

    existing = conn.execute("SELECT * FROM usage_events WHERE event_id=?", (ev["event_id"],)).fetchone()
    if existing is not None:
        metrics.inc("tallymark_events_duplicate_total")
        return {"ok": True, "duplicate": True, "event": _event_dict(existing)}

    billed = 1 if meter["aggregation"] == "count" else ev["quantity"]
    now_iso = iso(now)

    try:
        gate = quota.check(
            conn,
            ev["account_id"],
            ev["meter"],
            billed,
            ev["occurred_at"],
            ev["event_id"],
            now_iso,
        )
    except QuotaExceeded as exc:
        metrics.inc("tallymark_events_rejected_total", reason="quota")
        detail = {"limit": exc.limit, "observed": exc.observed, "requested": exc.requested}
        detail.update(exc.extra or {})
        return _error(429, "quota_exceeded", exc.message, **detail)

    window_start = floor_window(ev["occurred_at"], cfg.window_seconds)
    window = conn.execute(
        "SELECT state FROM usage_windows WHERE account_id=? AND meter=? AND window_start=?",
        (ev["account_id"], ev["meter"], iso(window_start)),
    ).fetchone()

    late_reason = None
    frozen_period = None
    if window is not None and window["state"] == "frozen":
        # 已开票账期不可变：数量补记到「接收时刻」的窗口，历史窗口保持冻结。
        frozen_period = period_of(window_start)
        late_reason = "frozen_window"
        window_start = floor_window(now, cfg.window_seconds)
        metrics.inc("tallymark_events_late_total", reason="frozen")
    elif window is not None and window["state"] == "closed":
        late_reason = "late_after_close"
        metrics.inc("tallymark_events_late_total", reason="after_close")
    elif _is_late(cfg, window_start, now):
        late_reason = "grace_expired"
        metrics.inc("tallymark_events_late_total", reason="grace")

    window_iso = iso(window_start)
    conn.execute(
        "INSERT INTO usage_windows(account_id, meter, window_start, quantity, event_count, state, recomputed_at) "
        "VALUES(?,?,?,?,?,'open',NULL) ON CONFLICT(account_id, meter, window_start) DO UPDATE SET "
        "quantity = usage_windows.quantity + excluded.quantity, "
        "event_count = usage_windows.event_count + excluded.event_count, "
        "recomputed_at = CASE WHEN usage_windows.state='closed' THEN ? ELSE usage_windows.recomputed_at END",
        (ev["account_id"], ev["meter"], window_iso, billed, 1, now_iso),
    )
    conn.execute(
        "INSERT INTO usage_events(event_id, account_id, meter, quantity, billed_qty, occurred_at, received_at, "
        "window_start, properties, late, late_reason, frozen_period) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            ev["event_id"],
            ev["account_id"],
            ev["meter"],
            ev["quantity"],
            billed,
            iso(ev["occurred_at"]),
            now_iso,
            window_iso,
            ev["properties"],
            1 if late_reason else 0,
            late_reason,
            frozen_period,
        ),
    )
    row = conn.execute("SELECT * FROM usage_events WHERE event_id=?", (ev["event_id"],)).fetchone()
    metrics.inc("tallymark_events_ingested_total")
    win_row = conn.execute(
        "SELECT quantity, event_count, state FROM usage_windows WHERE account_id=? AND meter=? AND window_start=?",
        (ev["account_id"], ev["meter"], window_iso),
    ).fetchone()
    return {
        "ok": True,
        "duplicate": False,
        "event": _event_dict(row),
        "window": {
            "window_start": window_iso,
            "quantity": win_row["quantity"],
            "event_count": win_row["event_count"],
            "state": win_row["state"],
        },
        "quota": gate,
    }


def ingest(db: Database, cfg: Config, item: dict) -> dict:
    """单条写入。业务失败抛 DomainError。"""
    with db.write_tx() as conn:
        result = _ingest_one(conn, cfg, item)
    if not result["ok"]:
        _raise_for(result)
    return result


def ingest_batch(db: Database, cfg: Config, items: list[dict]) -> dict:
    """批量写入：单事务提交，逐条给出结果，允许部分成功。"""
    if not isinstance(items, list) or not items:
        raise ValidationError("events 必须是非空数组")
    if len(items) > cfg.batch_limit:
        raise ValidationError(f"单批最多 {cfg.batch_limit} 条事件")
    results: list[dict] = []
    accepted = duplicates = failed = 0
    with db.write_tx() as conn:
        for item in items:
            result = _ingest_one(conn, cfg, item)
            if not result["ok"]:
                failed += 1
                results.append(
                    {
                        "ok": False,
                        "error": {
                            "error": result["code"],
                            "message": result["message"],
                            "detail": result["detail"],
                        },
                    }
                )
                continue
            if result["duplicate"]:
                duplicates += 1
            else:
                accepted += 1
            results.append({"ok": True, "duplicate": result["duplicate"], "event": result["event"]})
    return {
        "accepted": accepted,
        "duplicates": duplicates,
        "failed": failed,
        "total": len(items),
        "results": results,
    }


def close_due_windows(db: Database, cfg: Config) -> dict:
    """关闭已过宽限期的窗口。返回本轮关闭数量与最早未关闭窗口。"""
    now = cfg.now()
    cutoff = iso(now - dt.timedelta(seconds=cfg.window_seconds + cfg.late_grace_seconds))
    now_iso = iso(now)
    with db.write_tx() as conn:
        rows = conn.execute(
            "SELECT account_id, meter, window_start FROM usage_windows "
            "WHERE state='open' AND window_start <= ?",
            (cutoff,),
        ).fetchall()
        if rows:
            conn.execute(
                "UPDATE usage_windows SET state='closed', closed_at=? WHERE state='open' AND window_start <= ?",
                (now_iso, cutoff),
            )
        remaining = conn.execute(
            "SELECT window_start FROM usage_windows WHERE state='open' ORDER BY window_start LIMIT 1"
        ).fetchone()
    if rows:
        metrics.inc("tallymark_windows_closed_total", value=len(rows))
    return {
        "closed": len(rows),
        "cutoff": cutoff,
        "next_open_window": remaining["window_start"] if remaining else None,
    }


def open_window_count(conn: sqlite3.Connection, start_iso: str, end_iso: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM usage_windows WHERE state='open' AND window_start>=? AND window_start<?",
        (start_iso, end_iso),
    ).fetchone()
    return int(row["c"])


def series(
    conn: sqlite3.Connection,
    account_id: str,
    meter: str,
    start_iso: str,
    end_iso: str,
) -> list[dict]:
    rows = conn.execute(
        "SELECT window_start, quantity, event_count, state FROM usage_windows "
        "WHERE account_id=? AND meter=? AND window_start>=? AND window_start<? ORDER BY window_start",
        (account_id, meter, start_iso, end_iso),
    ).fetchall()
    return [dict(row) for row in rows]


def summary(conn: sqlite3.Connection, account_id: str, start_iso: str, end_iso: str) -> list[dict]:
    rows = conn.execute(
        "SELECT meter, SUM(quantity) AS quantity, SUM(event_count) AS event_count, "
        "COUNT(*) AS windows, SUM(CASE WHEN state='frozen' THEN 1 ELSE 0 END) AS frozen_windows "
        "FROM usage_windows WHERE account_id=? AND window_start>=? AND window_start<? "
        "GROUP BY meter ORDER BY meter",
        (account_id, start_iso, end_iso),
    ).fetchall()
    return [dict(row) for row in rows]


def recent_events(
    conn: sqlite3.Connection,
    limit: int = 50,
    account_id: str | None = None,
    meter: str | None = None,
) -> list[dict]:
    sql = "SELECT * FROM usage_events WHERE 1=1"
    params: list = []
    if account_id:
        sql += " AND account_id=?"
        params.append(account_id)
    if meter:
        sql += " AND meter=?"
        params.append(meter)
    sql += " ORDER BY seq DESC LIMIT ?"
    params.append(max(1, min(int(limit), 500)))
    return [_event_dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]


def make_event_id() -> str:
    return new_id("evt")
