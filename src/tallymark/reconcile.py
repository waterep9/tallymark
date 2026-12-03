"""三方对账：事件 → 窗口 → 账单行。

对账是计费系统唯一能证明「钱算对了」的手段。这里按「计费窗口」而非事件时间归属，
因为迟到事件可能被补记到后面的窗口；跨期补记单独列出，不参与差异判定。
"""

from __future__ import annotations

import sqlite3

from . import metrics
from .config import Config
from .db import Database
from .util import iso, month_bounds

MAX_ROWS = 200


def _aggregate_events(conn: sqlite3.Connection, start: str, end: str) -> dict[tuple[str, str], int]:
    rows = conn.execute(
        "SELECT account_id, meter, SUM(billed_qty) AS qty FROM usage_events "
        "WHERE window_start>=? AND window_start<? GROUP BY account_id, meter",
        (start, end),
    ).fetchall()
    return {(r["account_id"], r["meter"]): int(r["qty"] or 0) for r in rows}


def _aggregate_windows(conn: sqlite3.Connection, start: str, end: str) -> dict[tuple[str, str], int]:
    rows = conn.execute(
        "SELECT account_id, meter, SUM(quantity) AS qty FROM usage_windows "
        "WHERE window_start>=? AND window_start<? GROUP BY account_id, meter",
        (start, end),
    ).fetchall()
    return {(r["account_id"], r["meter"]): int(r["qty"] or 0) for r in rows}


def _aggregate_invoices(conn: sqlite3.Connection, period: str) -> dict[tuple[str, str], int]:
    rows = conn.execute(
        "SELECT i.account_id, l.meter, SUM(l.quantity) AS qty FROM invoice_lines l "
        "JOIN invoices i ON i.id=l.invoice_id WHERE i.period=? AND i.status='issued' "
        "GROUP BY i.account_id, l.meter",
        (period,),
    ).fetchall()
    return {(r["account_id"], r["meter"]): int(r["qty"] or 0) for r in rows}


def reconcile(db: Database, cfg: Config, period: str) -> dict:
    start_dt, end_dt = month_bounds(period)
    start, end = iso(start_dt), iso(end_dt)
    conn = db.connect()

    events = _aggregate_events(conn, start, end)
    windows = _aggregate_windows(conn, start, end)
    invoiced = _aggregate_invoices(conn, period)

    keys = sorted(set(events) | set(windows) | set(invoiced))
    rows: list[dict] = []
    mismatched = 0
    for account_id, meter in keys:
        ev = events.get((account_id, meter), 0)
        win = windows.get((account_id, meter), 0)
        inv = invoiced.get((account_id, meter))
        status = "ok"
        reasons = []
        if ev != win:
            status = "mismatch"
            reasons.append("事件与窗口不一致")
        if inv is not None and inv != win:
            status = "mismatch"
            reasons.append("账单与窗口不一致")
        if inv is None and win > 0:
            reasons.append("未开票")
            if status == "ok":
                status = "unbilled"
        if status == "mismatch":
            mismatched += 1
        rows.append(
            {
                "account_id": account_id,
                "meter": meter,
                "events_qty": ev,
                "windows_qty": win,
                "invoiced_qty": inv,
                "delta": win - ev,
                "status": status,
                "reasons": reasons,
            }
        )

    checks: list[dict] = []

    bad_totals = conn.execute(
        "SELECT i.id, i.total_micro, COALESCE(SUM(l.amount_micro),0) AS line_sum FROM invoices i "
        "LEFT JOIN invoice_lines l ON l.invoice_id=i.id WHERE i.period=? AND i.status='issued' "
        "GROUP BY i.id HAVING i.total_micro != COALESCE(SUM(l.amount_micro),0)",
        (period,),
    ).fetchall()
    checks.append(
        {
            "name": "账单总额等于行项目之和",
            "ok": not bad_totals,
            "violations": [dict(r) for r in bad_totals],
        }
    )

    mutated = conn.execute(
        "SELECT account_id, meter, window_start, closed_at, recomputed_at FROM usage_windows "
        "WHERE state='frozen' AND window_start>=? AND window_start<? "
        "AND recomputed_at IS NOT NULL AND closed_at IS NOT NULL AND recomputed_at > closed_at",
        (start, end),
    ).fetchall()
    checks.append(
        {
            "name": "冻结窗口未被改写",
            "ok": not mutated,
            "violations": [dict(r) for r in mutated],
        }
    )

    invoice_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM invoices WHERE period=? AND status='issued'", (period,)
        ).fetchone()[0]
    )
    open_windows = int(
        conn.execute(
            "SELECT COUNT(*) FROM usage_windows WHERE state='open' AND window_start>=? AND window_start<?",
            (start, end),
        ).fetchone()[0]
    )
    checks.append(
        {
            "name": "已开票账期没有未关闭窗口",
            "ok": not (invoice_count > 0 and open_windows > 0),
            "invoice_count": invoice_count,
            "open_windows": open_windows,
        }
    )

    empty_windows = conn.execute(
        "SELECT account_id, meter, window_start, quantity FROM usage_windows "
        "WHERE window_start>=? AND window_start<? AND quantity <= 0",
        (start, end),
    ).fetchall()
    checks.append(
        {
            "name": "窗口用量为正",
            "ok": not empty_windows,
            "violations": [dict(r) for r in empty_windows],
        }
    )

    late_rows = conn.execute(
        "SELECT event_id, account_id, meter, occurred_at, window_start, frozen_period FROM usage_events "
        "WHERE frozen_period=? LIMIT 100",
        (period,),
    ).fetchall()

    ok = mismatched == 0 and all(check["ok"] for check in checks)
    metrics.inc("tallymark_reconcile_total", result="ok" if ok else "mismatch")
    return {
        "period": period,
        "ok": ok,
        "summary": {
            "pairs_checked": len(rows),
            "mismatched": mismatched,
            "unbilled": sum(1 for r in rows if r["status"] == "unbilled"),
            "invoices": invoice_count,
            "open_windows": open_windows,
            "cross_period_late_events": len(late_rows),
        },
        "rows": rows[:MAX_ROWS],
        "truncated": len(rows) > MAX_ROWS,
        "checks": checks,
        "cross_period_late_events": [
            dict(r) for r in late_rows
        ],
    }
