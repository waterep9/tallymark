"""账期结算：把窗口聚合变成不可变账单。

一致性策略：
- 结算在单个写事务内完成，账单、行项目、窗口冻结、run 状态要么全成、要么全不成；
- 结算前校验账期内没有 `open` 窗口，否则判定 blocked（数据还在流入时不开票）；
- 账单幂等键为 (账户, 账期)：重跑时若用量摘要一致则复用原账单，不一致则拒绝，
  要改必须走「作废 + 重开」，从而保证已发出的账单不可被静默改写。
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

from . import audit, catalog, metering, metrics, pricing
from .config import Config
from .db import Database
from .errors import Conflict, DomainError, NotFound, PeriodBlocked, ValidationError
from .util import iso, month_bounds, new_id, period_of


def _invoice_id(period: str, account_id: str) -> str:
    safe = "".join(ch for ch in account_id if ch.isalnum() or ch in "-_")[:40]
    return f"INV-{period}-{safe}"


def _finish_run(db: Database, run_id: str, status: str, stats: dict, error: str | None, now_iso: str) -> None:
    with db.write_tx() as conn:
        conn.execute(
            "UPDATE settlement_runs SET status=?, finished_at=?, stats=?, error=? WHERE id=?",
            (status, now_iso, json.dumps(stats, ensure_ascii=False), error, run_id),
        )


def settle_period(
    db: Database,
    cfg: Config,
    period: str,
    actor: str,
    allow_open: bool = False,
) -> dict:
    start_dt, end_dt = month_bounds(period)
    start, end = iso(start_dt), iso(end_dt)
    now_iso = iso(cfg.now())
    run_id = new_id("run")
    stats: dict = {
        "period": period,
        "accounts_invoiced": 0,
        "invoices_created": 0,
        "invoices_reused": 0,
        "lines": 0,
        "total_micro": 0,
        "unpriced_meters": [],
        "open_windows": 0,
        "frozen_windows": 0,
        "currency": cfg.currency,
    }
    with db.write_tx() as conn:
        conn.execute(
            "INSERT INTO settlement_runs(id, period, status, started_at, stats) VALUES(?,?,'running',?,?)",
            (run_id, period, now_iso, "{}"),
        )

    try:
        with db.write_tx() as conn:
            book = catalog.select_price_book(conn, end)
            if book is None:
                raise Conflict(f"账期 {period} 结束时没有生效的价格手册")
            stats["price_book_version"] = book["version"]
            stats["currency"] = book["currency"]

            open_count = metering.open_window_count(conn, start, end)
            stats["open_windows"] = open_count
            if open_count and not allow_open:
                raise PeriodBlocked(
                    f"账期 {period} 仍有 {open_count} 个未关闭窗口，结算已阻断",
                    period=period,
                    open_windows=open_count,
                )

            # allow_open 时把开放窗口也计入（这正是「提前出账」的语义），否则只算已关闭/已冻结窗口
            states = "('closed','frozen','open')" if allow_open else "('closed','frozen')"
            usage_rows = conn.execute(
                "SELECT account_id, meter, SUM(quantity) AS qty FROM usage_windows "
                f"WHERE window_start>=? AND window_start<? AND state IN {states} "
                "GROUP BY account_id, meter",
                (start, end),
            ).fetchall()
            rules = catalog.rules_of(conn, book["version"])
            by_account: dict[str, list[tuple[str, int]]] = defaultdict(list)
            for row in usage_rows:
                by_account[row["account_id"]].append((row["meter"], int(row["qty"] or 0)))

            unpriced: set[str] = set()
            conflicts: list[str] = []
            created: list[str] = []

            for account_id in sorted(by_account):
                lines = []
                checksum_rows = []
                for meter, qty in sorted(by_account[account_id]):
                    rule = rules.get(meter)
                    if rule is None:
                        unpriced.add(meter)
                        continue
                    tiers = pricing.parse_tiers(rule["tiers"])
                    quote = pricing.quote(
                        rule["model"], rule["included_qty"], rule["min_commit_micro"], tiers, qty
                    )
                    quote["meter"] = meter
                    quote["currency"] = book["currency"]
                    lines.append(
                        {
                            "meter": meter,
                            "quantity": qty,
                            "included_qty": quote["included_qty"],
                            "billable_qty": quote["billable_qty"],
                            "amount_micro": quote["amount_micro"],
                            "snapshot": quote,
                        }
                    )
                    checksum_rows.append((meter, qty))
                if not lines:
                    continue

                checksum = pricing.line_checksum(checksum_rows)
                existing = conn.execute(
                    "SELECT * FROM invoices WHERE account_id=? AND period=?", (account_id, period)
                ).fetchone()
                if existing is not None:
                    if existing["status"] == "issued" and existing["usage_checksum"] == checksum:
                        stats["invoices_reused"] += 1
                        continue
                    if existing["status"] == "issued":
                        conflicts.append(account_id)
                        continue
                    conn.execute("DELETE FROM invoice_lines WHERE invoice_id=?", (existing["id"],))
                    conn.execute("DELETE FROM invoices WHERE id=?", (existing["id"],))

                invoice_id = _invoice_id(period, account_id)
                total = sum(line["amount_micro"] for line in lines)
                conn.execute(
                    "INSERT INTO invoices(id, account_id, period, price_book_version, currency, subtotal_micro, "
                    "total_micro, usage_checksum, status, created_at) VALUES(?,?,?,?,?,?,?,?,'issued',?)",
                    (
                        invoice_id,
                        account_id,
                        period,
                        book["version"],
                        book["currency"],
                        total,
                        total,
                        checksum,
                        now_iso,
                    ),
                )
                for line in lines:
                    conn.execute(
                        "INSERT INTO invoice_lines(invoice_id, meter, quantity, included_qty, billable_qty, "
                        "amount_micro, pricing_snapshot) VALUES(?,?,?,?,?,?,?)",
                        (
                            invoice_id,
                            line["meter"],
                            line["quantity"],
                            line["included_qty"],
                            line["billable_qty"],
                            line["amount_micro"],
                            json.dumps(line["snapshot"], ensure_ascii=False, sort_keys=True),
                        ),
                    )
                    stats["lines"] += 1
                stats["accounts_invoiced"] += 1
                stats["invoices_created"] += 1
                stats["total_micro"] += total
                created.append(invoice_id)

            if conflicts:
                raise Conflict(
                    "以下账户在该账期的用量已变化，已发出的账单不可静默改写，请先作废账单："
                    + "、".join(sorted(conflicts)),
                    accounts=sorted(conflicts),
                )

            conn.execute(
                "UPDATE usage_windows SET state='frozen' WHERE state='closed' AND window_start>=? AND window_start<?",
                (start, end),
            )
            stats["frozen_windows"] = int(
                conn.execute(
                    "SELECT COUNT(*) FROM usage_windows WHERE state='frozen' AND window_start>=? AND window_start<?",
                    (start, end),
                ).fetchone()[0]
            )
            stats["unpriced_meters"] = sorted(unpriced)
            if unpriced:
                metrics.inc("tallymark_settlement_unpriced_meters_total", value=len(unpriced))
            conn.execute(
                "UPDATE settlement_runs SET status='completed', finished_at=?, stats=? WHERE id=?",
                (now_iso, json.dumps(stats, ensure_ascii=False), run_id),
            )
            audit.record(
                conn,
                now_iso,
                actor,
                "settlement.completed",
                period,
                {
                    "run_id": run_id,
                    "invoices": created,
                    "total_micro": stats["total_micro"],
                    "price_book": book["version"],
                },
            )
        metrics.inc("tallymark_settlements_total", status="completed")
    except PeriodBlocked as exc:
        _finish_run(db, run_id, "blocked", stats, exc.message, now_iso)
        metrics.inc("tallymark_settlements_total", status="blocked")
        raise
    except DomainError as exc:
        _finish_run(db, run_id, "failed", stats, exc.message, now_iso)
        metrics.inc("tallymark_settlements_total", status="failed")
        raise
    except Exception as exc:  # pragma: no cover - 非预期异常也要留痕
        _finish_run(db, run_id, "failed", stats, str(exc), now_iso)
        metrics.inc("tallymark_settlements_total", status="error")
        raise

    return {"run_id": run_id, "status": "completed", "period": period, "stats": stats}


def list_invoices(conn: sqlite3.Connection, period: str | None = None, limit: int = 100) -> list[dict]:
    if period:
        rows = conn.execute(
            "SELECT * FROM invoices WHERE period=? ORDER BY created_at DESC, id LIMIT ?",
            (period, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM invoices ORDER BY period DESC, id LIMIT ?", (limit,)
        ).fetchall()
    return [dict(row) for row in rows]


def invoice_detail(conn: sqlite3.Connection, invoice_id: str) -> dict:
    row = conn.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    if row is None:
        raise NotFound(f"账单不存在：{invoice_id}")
    lines = []
    for line in conn.execute(
        "SELECT * FROM invoice_lines WHERE invoice_id=? ORDER BY id", (invoice_id,)
    ).fetchall():
        item = dict(line)
        item["pricing_snapshot"] = json.loads(item["pricing_snapshot"])
        item["amount"] = pricing.micro_str(item["amount_micro"], row["currency"])
        lines.append(item)
    payload = dict(row)
    payload["total"] = pricing.micro_str(row["total_micro"], row["currency"])
    payload["lines"] = lines
    return payload


def void_invoice(db: Database, invoice_id: str, actor: str, reason: str, now_iso: str) -> dict:
    with db.write_tx() as conn:
        row = conn.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        if row is None:
            raise NotFound(f"账单不存在：{invoice_id}")
        if row["status"] != "issued":
            raise Conflict("只有已发出的账单可以作废")
        conn.execute("UPDATE invoices SET status='void' WHERE id=?", (invoice_id,))
        remaining = conn.execute(
            "SELECT COUNT(*) FROM invoices WHERE period=? AND status='issued'", (row["period"],)
        ).fetchone()[0]
        unfrozen = 0
        if int(remaining) == 0:
            start, end = month_bounds(row["period"])
            cur = conn.execute(
                "UPDATE usage_windows SET state='closed' WHERE state='frozen' AND window_start>=? AND window_start<?",
                (iso(start), iso(end)),
            )
            unfrozen = cur.rowcount
        audit.record(
            conn,
            now_iso,
            actor,
            "invoice.voided",
            invoice_id,
            {"period": row["period"], "reason": reason, "unfrozen_windows": unfrozen},
        )
    return {"id": invoice_id, "status": "void", "unfrozen_windows": unfrozen}


def list_runs(conn: sqlite3.Connection, limit: int = 20) -> list[dict]:
    rows = conn.execute("SELECT * FROM settlement_runs ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["stats"] = json.loads(item["stats"])
        out.append(item)
    return out


def current_period(cfg: Config) -> str:
    return period_of(cfg.now())


def validate_period(period: str) -> str:
    try:
        month_bounds(period)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    return period
