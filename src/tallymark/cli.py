"""命令行入口：初始化、种子数据、服务、结算与对账。

示例：
    python -m tallymark.cli seed
    python -m tallymark.cli serve --port 8080
    python -m tallymark.cli close-windows
    python -m tallymark.cli settle --period 2026-11
    python -m tallymark.cli reconcile --period 2026-11
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import sys

from . import billing, catalog, jobs, metering, quota, reconcile, security
from .config import Config
from .db import Database
from .util import iso, month_bounds, period_of

ACCOUNTS = [
    ("acme", "Acme 智能", "CNY", "growth"),
    ("globex", "Globex 物流", "CNY", "scale"),
    ("initech", "Initech 数据", "CNY", "starter"),
]

METERS = [
    ("api_calls", "次", "sum", "API 调用次数（按次计量）"),
    ("storage_gb_hour", "GB·h", "sum", "对象存储占用（GB·小时）"),
    ("egress_gb", "GB", "sum", "公网下行流量"),
    ("support_seat", "席", "count", "支持席位（按事件计次，每条事件计 1）"),
]

PRICE_BOOK_2026_11 = [
    {
        "meter": "api_calls",
        "model": "graduated",
        "included_qty": 100000,
        "min_commit_micro": 0,
        "tiers": [
            {"up_to": 1000000, "unit_price_micro": 2000},
            {"up_to": 10000000, "unit_price_micro": 1200},
            {"up_to": None, "unit_price_micro": 800},
        ],
    },
    {
        "meter": "storage_gb_hour",
        "model": "volume",
        "included_qty": 0,
        "min_commit_micro": 0,
        "tiers": [
            {"up_to": 200000, "unit_price_micro": 30000},
            {"up_to": None, "unit_price_micro": 22000},
        ],
    },
    {
        "meter": "egress_gb",
        "model": "graduated",
        "included_qty": 100,
        "min_commit_micro": 0,
        "tiers": [
            {"up_to": 1000, "unit_price_micro": 50000},
            {"up_to": None, "unit_price_micro": 30000},
        ],
    },
    {
        "meter": "support_seat",
        "model": "flat",
        "included_qty": 1,
        "min_commit_micro": 49000000,
        "tiers": [{"up_to": None, "unit_price_micro": 15000000}],
    },
]

PRICE_BOOK_2026_12 = [
    {
        "meter": "api_calls",
        "model": "graduated",
        "included_qty": 200000,
        "min_commit_micro": 0,
        "tiers": [
            {"up_to": 1000000, "unit_price_micro": 1800},
            {"up_to": 10000000, "unit_price_micro": 1000},
            {"up_to": None, "unit_price_micro": 700},
        ],
    },
    {
        "meter": "storage_gb_hour",
        "model": "volume",
        "included_qty": 0,
        "min_commit_micro": 0,
        "tiers": [
            {"up_to": 200000, "unit_price_micro": 28000},
            {"up_to": None, "unit_price_micro": 20000},
        ],
    },
    {
        "meter": "egress_gb",
        "model": "graduated",
        "included_qty": 200,
        "min_commit_micro": 0,
        "tiers": [
            {"up_to": 1000, "unit_price_micro": 45000},
            {"up_to": None, "unit_price_micro": 28000},
        ],
    },
    {
        "meter": "support_seat",
        "model": "flat",
        "included_qty": 2,
        "min_commit_micro": 59000000,
        "tiers": [{"up_to": None, "unit_price_micro": 14000000}],
    },
]


def _open(args) -> tuple[Config, Database]:
    cfg = Config.from_env()
    if getattr(args, "db", None):
        cfg.db_path = args.db
    return cfg, Database(cfg.db_path)


def _ensure_accounts(db: Database, cfg: Config) -> None:
    now_iso = iso(cfg.now())
    for account_id, name, currency, plan in ACCOUNTS:
        try:
            catalog.create_account(db, account_id, name, currency, plan, now_iso)
        except Exception:  # noqa: BLE001 - 已存在则跳过
            pass


def _ensure_meters(db: Database, cfg: Config) -> None:
    now_iso = iso(cfg.now())
    for name, unit, aggregation, description in METERS:
        try:
            catalog.create_meter(db, name, unit, aggregation, description, now_iso)
        except Exception:  # noqa: BLE001
            pass


def _ensure_pricebooks(db: Database, cfg: Config) -> None:
    now_iso = iso(cfg.now())
    for version, effective, rules in (
        ("2026-11-v1", "2026-11-01T00:00:00Z", PRICE_BOOK_2026_11),
        ("2026-12-v1", "2026-12-01T00:00:00Z", PRICE_BOOK_2026_12),
    ):
        try:
            catalog.create_price_book(db, version, effective, "CNY", f"{version} 价目表", rules, now_iso)
        except Exception:  # noqa: BLE001
            continue
        try:
            catalog.activate_price_book(db, version, now_iso)
        except Exception:  # noqa: BLE001
            pass


def _ensure_quotas(db: Database, cfg: Config) -> None:
    now_iso = iso(cfg.now())
    policies = [
        ("acme", "api_calls", "month", 120_000, "soft", 0),
        ("globex", "api_calls", "month", 6_000_000, "hard", 900),
        ("initech", "storage_gb_hour", "month", 2_000_000, "hard", 0),
    ]
    for account_id, meter, period, limit, enforcement, overage in policies:
        try:
            quota.upsert_policy(
                db, account_id, meter, period, limit, enforcement, overage, now_iso
            )
        except Exception:  # noqa: BLE001
            pass


def _generate_events(db: Database, cfg: Config) -> tuple[int, int]:
    rng = random.Random(20261203)
    now = cfg.now()
    current_start, _ = month_bounds(period_of(now))
    prev_start, _ = month_bounds(period_of(current_start - dt.timedelta(days=1)))
    plan: list[dict] = []

    def add_series(account_id: str, start: dt.datetime, days: int, per_day: int) -> None:
        for day in range(days):
            day_base = start + dt.timedelta(days=day)
            # 席位按天快照上报（计次型计量项：每条事件计 1）
            seat_stamp = day_base + dt.timedelta(hours=10)
            if seat_stamp <= now - dt.timedelta(minutes=5):
                plan.append(
                    {
                        "event_id": f"seed-{account_id}-support_seat-{iso(seat_stamp)}",
                        "account_id": account_id,
                        "meter": "support_seat",
                        "quantity": 1,
                        "occurred_at": iso(seat_stamp),
                        "properties": {"source": "seed", "seat": 1},
                    }
                )
            for _ in range(per_day):
                stamp = day_base + dt.timedelta(
                    hours=rng.randint(0, 23), minutes=rng.randint(0, 59)
                )
                if stamp > now - dt.timedelta(minutes=5):
                    continue
                for meter, low, high in (
                    ("api_calls", 2_000, 12_000),
                    ("storage_gb_hour", 5, 60),
                    ("egress_gb", 1, 12),
                ):
                    qty = rng.randint(low, high)
                    plan.append(
                        {
                            "event_id": f"seed-{account_id}-{meter}-{iso(stamp)}",
                            "account_id": account_id,
                            "meter": meter,
                            "quantity": qty,
                            "occurred_at": iso(stamp),
                            "properties": {"source": "seed"},
                        }
                    )

    for account_id, *_ in ACCOUNTS:
        add_series(account_id, prev_start, 30, 5)
        add_series(account_id, current_start, 3, 4)

    accepted = duplicates = 0
    for index in range(0, len(plan), cfg.batch_limit):
        result = metering.ingest_batch(db, cfg, plan[index : index + cfg.batch_limit])
        accepted += result["accepted"]
        duplicates += result["duplicates"]
    return accepted, duplicates


def cmd_seed(args) -> int:
    cfg, db = _open(args)
    _ensure_accounts(db, cfg)
    _ensure_meters(db, cfg)
    _ensure_pricebooks(db, cfg)
    accepted, duplicates = _generate_events(db, cfg)
    # 配额在历史数据回填之后再配置：否则回填会被当期配额拦成大量拒绝
    _ensure_quotas(db, cfg)
    now_iso = iso(cfg.now())
    with db.write_tx() as conn:
        row = conn.execute("SELECT COUNT(*) FROM api_tokens").fetchone()
        token_path = os.path.join(os.path.dirname(os.path.abspath(cfg.db_path)), "demo.token")
        token = None
        if int(row[0]) == 0:
            _, token = security.issue_token(
                conn, "demo", ["events:write", "usage:read", "billing:read", "billing:write", "admin"], now_iso
            )
    if token:
        with open(token_path, "w", encoding="utf-8") as fh:
            fh.write(token)
    jobs.enqueue(db, "close_windows", {}, f"close:bootstrap:{int(cfg.now().timestamp()) // 60}", now_iso)
    print(f"账户 {len(ACCOUNTS)} 个，计量项 {len(METERS)} 个，价格手册 2 个")
    print(f"事件写入：新增 {accepted} 条，重复 {duplicates} 条")
    if token:
        print(f"演示令牌已写入 {token_path}")
    return 0


def cmd_token(args) -> int:
    cfg, db = _open(args)
    scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
    item = security.create_token(db, args.name, scopes, iso(cfg.now()))
    print(json.dumps(item, ensure_ascii=False, indent=2))
    return 0


def cmd_close(args) -> int:
    cfg, db = _open(args)
    result = metering.close_due_windows(db, cfg)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_settle(args) -> int:
    cfg, db = _open(args)
    period = args.period or period_of(cfg.now())
    try:
        result = billing.settle_period(db, cfg, period, actor="cli", allow_open=args.allow_open)
    except Exception as exc:  # noqa: BLE001
        print(f"结算失败：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_reconcile(args) -> int:
    cfg, db = _open(args)
    period = args.period or period_of(cfg.now())
    result = reconcile.reconcile(db, cfg, period)
    print(json.dumps({k: v for k, v in result.items() if k != "rows"}, ensure_ascii=False, indent=2))
    print(f"对账明细 {len(result['rows'])} 行，结论：{'一致' if result['ok'] else '存在差异'}")
    return 0 if result["ok"] else 2


def cmd_worker(args) -> int:
    cfg, db = _open(args)
    worker = jobs.Worker(db, cfg)
    print(f"worker 启动：{worker.name}")
    try:
        worker.run()
    except KeyboardInterrupt:
        worker.stop()
    return 0


def cmd_serve(args) -> int:
    import uvicorn

    from .api import create_app

    cfg, db = _open(args)
    app = create_app(cfg=cfg, db=db)
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tallymark", description="用量计量与计费结算平台")
    parser.add_argument("--db", help="SQLite 数据库路径", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    p_seed = sub.add_parser("seed", help="写入演示账户、计量项、价目表与事件")
    p_seed.set_defaults(func=cmd_seed)

    p_token = sub.add_parser("token", help="签发访问令牌")
    p_token.add_argument("--name", default="demo")
    p_token.add_argument("--scopes", default="events:write,usage:read,billing:read,billing:write,admin")
    p_token.set_defaults(func=cmd_token)

    p_close = sub.add_parser("close-windows", help="关闭已过宽限期的窗口")
    p_close.set_defaults(func=cmd_close)

    p_settle = sub.add_parser("settle", help="结算某个账期")
    p_settle.add_argument("--period", help="YYYY-MM，默认当前账期")
    p_settle.add_argument("--allow-open", action="store_true", help="允许存在未关闭窗口时结算")
    p_settle.set_defaults(func=cmd_settle)

    p_rec = sub.add_parser("reconcile", help="三方对账")
    p_rec.add_argument("--period", help="YYYY-MM，默认当前账期")
    p_rec.set_defaults(func=cmd_reconcile)

    p_worker = sub.add_parser("worker", help="前台运行任务 worker")
    p_worker.set_defaults(func=cmd_worker)

    p_serve = sub.add_parser("serve", help="启动 HTTP 服务")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8080)
    p_serve.add_argument("--log-level", default="info")
    p_serve.set_defaults(func=cmd_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
