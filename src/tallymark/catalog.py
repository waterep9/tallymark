"""账户、计量项与价格手册的管理接口。

价格手册是不可变的版本化对象：草稿可改不可用，激活后参与结算选择，历史版本保留以便复算。
"""

from __future__ import annotations

import json
import sqlite3

from . import pricing
from .db import Database
from .errors import Conflict, NotFound, ValidationError
from .util import iso, parse_dt


def create_account(db: Database, account_id: str, name: str, currency: str, plan: str, now_iso: str) -> dict:
    account_id = (account_id or "").strip()
    if not account_id or len(account_id) > 40:
        raise ValidationError("account_id 必填且不超过 40 字符")
    with db.write_tx() as conn:
        if conn.execute("SELECT 1 FROM accounts WHERE id=?", (account_id,)).fetchone():
            raise Conflict(f"账户已存在：{account_id}")
        conn.execute(
            "INSERT INTO accounts(id, name, currency, status, plan, created_at) VALUES(?,?,?,'active',?,?)",
            (account_id, name or account_id, currency, plan, now_iso),
        )
    return {"id": account_id, "name": name or account_id, "currency": currency, "plan": plan, "status": "active"}


def list_accounts(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM accounts ORDER BY id").fetchall()
    return [dict(row) for row in rows]


def set_account_status(db: Database, account_id: str, status: str, now_iso: str) -> dict:
    if status not in ("active", "suspended", "closed"):
        raise ValidationError("状态只能是 active / suspended / closed")
    with db.write_tx() as conn:
        row = conn.execute("SELECT id FROM accounts WHERE id=?", (account_id,)).fetchone()
        if row is None:
            raise NotFound(f"账户不存在：{account_id}")
        conn.execute("UPDATE accounts SET status=? WHERE id=?", (status, account_id))
    return {"id": account_id, "status": status}


def create_meter(db: Database, name: str, unit: str, aggregation: str, description: str, now_iso: str) -> dict:
    name = (name or "").strip()
    if not name or len(name) > 64:
        raise ValidationError("计量项名称必填且不超过 64 字符")
    if aggregation not in ("sum", "count"):
        raise ValidationError("aggregation 只能是 sum 或 count")
    with db.write_tx() as conn:
        if conn.execute("SELECT 1 FROM meters WHERE name=?", (name,)).fetchone():
            raise Conflict(f"计量项已存在：{name}")
        conn.execute(
            "INSERT INTO meters(name, unit, aggregation, description, created_at) VALUES(?,?,?,?,?)",
            (name, unit or "unit", aggregation, description or "", now_iso),
        )
    return {"name": name, "unit": unit or "unit", "aggregation": aggregation}


def list_meters(conn: sqlite3.Connection) -> list[dict]:
    return [dict(row) for row in conn.execute("SELECT * FROM meters ORDER BY name").fetchall()]


def create_price_book(
    db: Database,
    version: str,
    effective_from: str,
    currency: str,
    note: str,
    rules: list[dict],
    now_iso: str,
) -> dict:
    version = (version or "").strip()
    if not version:
        raise ValidationError("version 必填，例如 2026-12-v1")
    if not rules:
        raise ValidationError("价格手册至少包含一条价格规则")
    try:
        effective = parse_dt(effective_from if "T" in effective_from else f"{effective_from}T00:00:00Z")
    except ValueError as exc:
        raise ValidationError(f"effective_from 不合法：{exc}") from exc

    prepared = []
    seen: set[str] = set()
    for rule in rules:
        meter = (rule.get("meter") or "").strip()
        if not meter:
            raise ValidationError("价格规则缺少 meter")
        if meter in seen:
            raise ValidationError(f"同一价格手册内计量项重复：{meter}")
        seen.add(meter)
        model = rule.get("model", "graduated")
        included = int(rule.get("included_qty", 0) or 0)
        min_commit = int(rule.get("min_commit_micro", 0) or 0)
        try:
            tiers = pricing.parse_tiers(rule.get("tiers"))
            pricing.validate_rule(model, included, min_commit, tiers)
        except pricing.PricingError as exc:
            raise ValidationError(f"{meter}: {exc}") from exc
        prepared.append((meter, model, included, min_commit, pricing.tiers_to_json(tiers)))

    with db.write_tx() as conn:
        if conn.execute("SELECT 1 FROM price_books WHERE version=?", (version,)).fetchone():
            raise Conflict(f"价格手册版本已存在：{version}")
        for meter, *_ in prepared:
            if conn.execute("SELECT 1 FROM meters WHERE name=?", (meter,)).fetchone() is None:
                raise ValidationError(f"计量项不存在：{meter}")
        conn.execute(
            "INSERT INTO price_books(version, currency, effective_from, status, note, created_at) "
            "VALUES(?,?,?,'draft',?,?)",
            (version, currency, iso(effective), note or "", now_iso),
        )
        for meter, model, included, min_commit, tiers_json in prepared:
            conn.execute(
                "INSERT INTO price_rules(price_book_version, meter, model, included_qty, min_commit_micro, tiers) "
                "VALUES(?,?,?,?,?,?)",
                (version, meter, model, included, min_commit, tiers_json),
            )
    return price_book_detail(db.connect(), version)


def activate_price_book(db: Database, version: str, now_iso: str) -> dict:
    with db.write_tx() as conn:
        row = conn.execute("SELECT version, status FROM price_books WHERE version=?", (version,)).fetchone()
        if row is None:
            raise NotFound(f"价格手册不存在：{version}")
        if row["status"] == "archived":
            raise Conflict("已归档的价格手册不能重新激活，请复制为新版本")
        conn.execute("UPDATE price_books SET status='active' WHERE version=?", (version,))
    return price_book_detail(db.connect(), version)


def archive_price_book(db: Database, version: str) -> dict:
    with db.write_tx() as conn:
        row = conn.execute("SELECT version FROM price_books WHERE version=?", (version,)).fetchone()
        if row is None:
            raise NotFound(f"价格手册不存在：{version}")
        conn.execute("UPDATE price_books SET status='archived' WHERE version=?", (version,))
    return {"version": version, "status": "archived"}


def price_book_detail(conn: sqlite3.Connection, version: str) -> dict:
    book = conn.execute("SELECT * FROM price_books WHERE version=?", (version,)).fetchone()
    if book is None:
        raise NotFound(f"价格手册不存在：{version}")
    rules = []
    for row in conn.execute(
        "SELECT * FROM price_rules WHERE price_book_version=? ORDER BY meter", (version,)
    ).fetchall():
        item = dict(row)
        item["tiers"] = json.loads(item["tiers"])
        rules.append(item)
    payload = dict(book)
    payload["rules"] = rules
    return payload


def list_price_books(conn: sqlite3.Connection) -> list[dict]:
    return [dict(row) for row in conn.execute("SELECT * FROM price_books ORDER BY effective_from DESC").fetchall()]


def select_price_book(conn: sqlite3.Connection, at_iso: str):
    """选择在 `at_iso` 之前已生效的版本。

    用严格小于：账期末（下月一日零点）生效的价目表属于下个账期，不能回溯套用到本期。
    """
    return conn.execute(
        "SELECT * FROM price_books WHERE status='active' AND effective_from < ? "
        "ORDER BY effective_from DESC, version DESC LIMIT 1",
        (at_iso,),
    ).fetchone()


def rules_of(conn: sqlite3.Connection, version: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for row in conn.execute("SELECT * FROM price_rules WHERE price_book_version=?", (version,)).fetchall():
        item = dict(row)
        item["tiers"] = json.loads(item["tiers"])
        out[item["meter"]] = item
    return out


def quote_preview(conn: sqlite3.Connection, version: str, meter: str, quantity: int) -> dict:
    if quantity < 0:
        raise ValidationError("quantity 不能为负")
    rule = conn.execute(
        "SELECT * FROM price_rules WHERE price_book_version=? AND meter=?", (version, meter)
    ).fetchone()
    if rule is None:
        raise NotFound(f"价格手册 {version} 未配置计量项 {meter}")
    tiers = pricing.parse_tiers(rule["tiers"])
    result = pricing.quote(rule["model"], rule["included_qty"], rule["min_commit_micro"], tiers, quantity)
    result["meter"] = meter
    result["price_book_version"] = version
    return result


def overview(conn: sqlite3.Connection, latest_period: str) -> dict:
    def one(sql: str, params: tuple = ()) -> int:
        row = conn.execute(sql, params).fetchone()
        return int(row[0] or 0) if row else 0

    start = f"{latest_period}-01T00:00:00Z"
    billed = conn.execute(
        "SELECT COALESCE(SUM(total_micro), 0) FROM invoices WHERE period=? AND status='issued'", (latest_period,)
    ).fetchone()[0]
    by_meter = conn.execute(
        "SELECT l.meter, SUM(l.quantity) AS quantity, SUM(l.amount_micro) AS amount_micro "
        "FROM invoice_lines l JOIN invoices i ON i.id=l.invoice_id "
        "WHERE i.period=? AND i.status='issued' GROUP BY l.meter ORDER BY amount_micro DESC",
        (latest_period,),
    ).fetchall()
    return {
        "accounts": one("SELECT COUNT(*) FROM accounts"),
        "active_accounts": one("SELECT COUNT(*) FROM accounts WHERE status='active'"),
        "meters": one("SELECT COUNT(*) FROM meters"),
        "events": one("SELECT COUNT(*) FROM usage_events"),
        "events_late": one("SELECT COUNT(*) FROM usage_events WHERE late=1"),
        "windows_open": one("SELECT COUNT(*) FROM usage_windows WHERE state='open'"),
        "windows_closed": one("SELECT COUNT(*) FROM usage_windows WHERE state='closed'"),
        "windows_frozen": one("SELECT COUNT(*) FROM usage_windows WHERE state='frozen'"),
        "price_books": one("SELECT COUNT(*) FROM price_books"),
        "invoices": one("SELECT COUNT(*) FROM invoices WHERE status='issued'"),
        "billed_micro": int(billed or 0),
        "breaches": one("SELECT COUNT(*) FROM quota_breaches"),
        "jobs_pending": one("SELECT COUNT(*) FROM jobs WHERE status='pending'"),
        "jobs_running": one("SELECT COUNT(*) FROM jobs WHERE status='running'"),
        "jobs_dead": one("SELECT COUNT(*) FROM jobs WHERE status='dead'"),
        "latest_period": latest_period,
        "period_start": start,
        "revenue_by_meter": [dict(row) for row in by_meter],
        "latest_run": (
            dict(conn.execute("SELECT * FROM settlement_runs ORDER BY started_at DESC LIMIT 1").fetchone() or {})
            if conn.execute("SELECT 1 FROM settlement_runs LIMIT 1").fetchone()
            else None
        ),
    }
