"""HTTP 层：路由、鉴权、错误映射与静态控制台。"""

from __future__ import annotations

import datetime as dt
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import audit, billing, catalog, jobs, metering, metrics, quota, reconcile, security
from .config import Config
from .db import Database
from .errors import DomainError, PermissionDenied, Unauthorized, ValidationError
from .util import iso, month_bounds, new_id, parse_dt, period_of

STATIC_DIR = Path(__file__).parent / "static"


class EventIn(BaseModel):
    event_id: str = Field(min_length=1, max_length=96)
    account_id: str = Field(min_length=1, max_length=40)
    meter: str = Field(min_length=1, max_length=64)
    quantity: int = Field(gt=0)
    occurred_at: str
    properties: dict = Field(default_factory=dict)


class EventBatchIn(BaseModel):
    events: list[dict]


class AccountIn(BaseModel):
    id: str
    name: str = ""
    currency: str = "CNY"
    plan: str = "standard"


class AccountStatusIn(BaseModel):
    status: str


class MeterIn(BaseModel):
    name: str
    unit: str = "unit"
    aggregation: str = "sum"
    description: str = ""


class QuotaIn(BaseModel):
    period: str = "month"
    limit_qty: int = Field(gt=0)
    enforcement: str = "hard"
    overage_micro: int = 0


class PriceBookIn(BaseModel):
    version: str
    effective_from: str
    currency: str = "CNY"
    note: str = ""
    rules: list[dict]


class QuoteIn(BaseModel):
    meter: str
    quantity: int = Field(ge=0)


class SettlementIn(BaseModel):
    period: str | None = None
    allow_open: bool = False


class VoidIn(BaseModel):
    reason: str = ""


class TokenIn(BaseModel):
    name: str
    scopes: list[str]


def create_app(cfg: Config | None = None, db: Database | None = None) -> FastAPI:
    cfg = cfg or Config.from_env()
    database = db or Database(cfg.db_path)
    limiter = security.TokenBucketLimiter(cfg.rate_limit_per_min, cfg.rate_limit_burst)
    worker: jobs.Worker | None = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal worker
        if cfg.worker_enabled:
            worker = jobs.Worker(database, cfg)
            worker.start()
        try:
            yield
        finally:
            if worker is not None:
                worker.stop()

    app = FastAPI(
        title="Tallymark",
        description="用量计量、配额治理与计费结算平台",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.cfg = cfg
    app.state.db = database
    app.state.limiter = limiter
    app.state.started_at = cfg.now()

    @app.exception_handler(DomainError)
    async def domain_error_handler(request: Request, exc: DomainError):
        headers = {}
        if exc.status_code == 429:
            headers["Retry-After"] = "30"
        return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(
            {
                "error": "validation_error",
                "message": "请求参数不合法",
                "detail": jsonable_encoder(exc.errors()),
            },
            status_code=422,
        )

    @app.middleware("http")
    async def guard(request: Request, call_next):
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > cfg.max_body_bytes:
            return JSONResponse(
                {"error": "payload_too_large", "message": f"请求体超过 {cfg.max_body_bytes} 字节"},
                status_code=413,
            )
        started = time.perf_counter()
        response = await call_next(request)
        elapsed = time.perf_counter() - started
        route = request.scope.get("route")
        path = getattr(route, "path", "unmatched")
        metrics.observe("tallymark_http_seconds", elapsed, method=request.method, path=path)
        metrics.inc("tallymark_http_total", status=str(response.status_code))
        response.headers["X-Request-Id"] = request.headers.get("x-request-id") or new_id("req")
        return response

    def auth(scope: str):
        def dependency(
            request: Request,
            authorization: str | None = Header(default=None),
            x_api_key: str | None = Header(default=None),
        ) -> security.Principal:
            token = None
            if authorization:
                parts = authorization.split(" ", 1)
                if len(parts) == 2 and parts[0].lower() == "bearer":
                    token = parts[1].strip()
            elif x_api_key:
                token = x_api_key.strip()
            if not token:
                raise Unauthorized("缺少访问令牌")
            principal = security.authenticate(request.app.state.db, token)
            if not principal.allows(scope):
                raise PermissionDenied(f"令牌缺少作用域：{scope}")
            request.app.state.limiter.enforce(principal.token_id)
            return principal

        return dependency

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "time": iso(cfg.now())}

    @app.get("/api/v1/overview")
    def overview(request: Request, principal=Depends(auth("usage:read"))):
        conn = database.connect()
        latest = conn.execute("SELECT MAX(period) AS p FROM invoices").fetchone()["p"] or period_of(cfg.now())
        payload = catalog.overview(conn, latest)
        payload["audit"] = audit.verify_chain(conn)
        payload["job_stats"] = jobs.stats(conn)
        payload["server_time"] = iso(cfg.now())
        return payload

    # ---------- 账户与计量项 ----------

    @app.get("/api/v1/accounts")
    def get_accounts(principal=Depends(auth("usage:read"))):
        return {"items": catalog.list_accounts(database.connect())}

    @app.post("/api/v1/accounts", status_code=201)
    def post_account(body: AccountIn, principal=Depends(auth("admin"))):
        item = catalog.create_account(
            database, body.id, body.name, body.currency, body.plan, iso(cfg.now())
        )
        with database.write_tx() as conn:
            audit.record(conn, iso(cfg.now()), principal.name, "account.created", body.id, {"plan": body.plan})
        return item

    @app.post("/api/v1/accounts/{account_id}/status")
    def post_account_status(
        account_id: str, body: AccountStatusIn, principal=Depends(auth("admin"))
    ):
        item = catalog.set_account_status(database, account_id, body.status, iso(cfg.now()))
        with database.write_tx() as conn:
            audit.record(conn, iso(cfg.now()), principal.name, "account.status", account_id, {"status": body.status})
        return item

    @app.get("/api/v1/meters")
    def get_meters(principal=Depends(auth("usage:read"))):
        return {"items": catalog.list_meters(database.connect())}

    @app.post("/api/v1/meters", status_code=201)
    def post_meter(body: MeterIn, principal=Depends(auth("admin"))):
        item = catalog.create_meter(
            database, body.name, body.unit, body.aggregation, body.description, iso(cfg.now())
        )
        with database.write_tx() as conn:
            audit.record(conn, iso(cfg.now()), principal.name, "meter.created", body.name, {"unit": body.unit})
        return item

    # ---------- 事件摄入 ----------

    @app.post("/api/v1/events", status_code=201)
    def post_event(body: EventIn, principal=Depends(auth("events:write"))):
        payload = body.model_dump()
        return metering.ingest(database, cfg, payload)

    @app.post("/api/v1/events/batch")
    def post_events_batch(body: EventBatchIn, principal=Depends(auth("events:write"))):
        return metering.ingest_batch(database, cfg, body.events)

    @app.get("/api/v1/events/recent")
    def get_recent_events(
        limit: int = 50,
        account: str | None = None,
        meter: str | None = None,
        principal=Depends(auth("usage:read")),
    ):
        return {"items": metering.recent_events(database.connect(), limit, account, meter)}

    # ---------- 用量查询 ----------

    @app.get("/api/v1/usage/series")
    def get_usage_series(
        account: str,
        meter: str,
        start: str | None = None,
        end: str | None = None,
        principal=Depends(auth("usage:read")),
    ):
        now = cfg.now()
        start_iso = iso(parse_dt(start)) if start else iso(now - dt.timedelta(hours=24))
        end_iso = iso(parse_dt(end)) if end else iso(now + dt.timedelta(hours=1))
        rows = metering.series(database.connect(), account, meter, start_iso, end_iso)
        return {"account_id": account, "meter": meter, "start": start_iso, "end": end_iso, "items": rows}

    @app.get("/api/v1/usage/summary")
    def get_usage_summary(
        account: str,
        period: str | None = None,
        principal=Depends(auth("usage:read")),
    ):
        chosen = billing.validate_period(period) if period else period_of(cfg.now())
        start, end = month_bounds(chosen)
        rows = metering.summary(database.connect(), account, iso(start), iso(end))
        return {"account_id": account, "period": chosen, "items": rows}

    # ---------- 配额 ----------

    @app.get("/api/v1/quota")
    def get_quota(account: str, principal=Depends(auth("usage:read"))):
        return {
            "account_id": account,
            "items": quota.status_for(database.connect(), account, cfg.now(), iso(cfg.now())),
        }

    @app.put("/api/v1/quota/{account_id}/{meter}")
    def put_quota(
        account_id: str, meter: str, body: QuotaIn, principal=Depends(auth("admin"))
    ):
        item = quota.upsert_policy(
            database,
            account_id,
            meter,
            body.period,
            body.limit_qty,
            body.enforcement,
            body.overage_micro,
            iso(cfg.now()),
        )
        with database.write_tx() as conn:
            audit.record(conn, iso(cfg.now()), principal.name, "quota.updated", f"{account_id}/{meter}", item)
        return item

    @app.get("/api/v1/quota/breaches")
    def get_breaches(limit: int = 50, principal=Depends(auth("usage:read"))):
        return {"items": quota.breaches(database.connect(), limit)}

    # ---------- 价格手册 ----------

    @app.get("/api/v1/pricebooks")
    def get_pricebooks(principal=Depends(auth("billing:read"))):
        conn = database.connect()
        items = catalog.list_price_books(conn)
        for item in items:
            item["rule_count"] = conn.execute(
                "SELECT COUNT(*) FROM price_rules WHERE price_book_version=?", (item["version"],)
            ).fetchone()[0]
        return {"items": items}

    @app.post("/api/v1/pricebooks", status_code=201)
    def post_pricebook(body: PriceBookIn, principal=Depends(auth("billing:write"))):
        item = catalog.create_price_book(
            database,
            body.version,
            body.effective_from,
            body.currency,
            body.note,
            body.rules,
            iso(cfg.now()),
        )
        with database.write_tx() as conn:
            audit.record(
                conn,
                iso(cfg.now()),
                principal.name,
                "pricebook.created",
                body.version,
                {"rules": len(body.rules)},
            )
        return item

    @app.get("/api/v1/pricebooks/{version}")
    def get_pricebook(version: str, principal=Depends(auth("billing:read"))):
        return catalog.price_book_detail(database.connect(), version)

    @app.post("/api/v1/pricebooks/{version}/activate")
    def activate_pricebook(version: str, principal=Depends(auth("billing:write"))):
        item = catalog.activate_price_book(database, version, iso(cfg.now()))
        with database.write_tx() as conn:
            audit.record(conn, iso(cfg.now()), principal.name, "pricebook.activated", version, {})
        return item

    @app.post("/api/v1/pricebooks/{version}/archive")
    def archive_pricebook(version: str, principal=Depends(auth("billing:write"))):
        item = catalog.archive_price_book(database, version)
        with database.write_tx() as conn:
            audit.record(conn, iso(cfg.now()), principal.name, "pricebook.archived", version, {})
        return item

    @app.post("/api/v1/pricebooks/{version}/quote")
    def quote_pricebook(version: str, body: QuoteIn, principal=Depends(auth("billing:read"))):
        return catalog.quote_preview(database.connect(), version, body.meter, body.quantity)

    # ---------- 结算与账单 ----------

    @app.post("/api/v1/settlements")
    def post_settlement(body: SettlementIn, principal=Depends(auth("billing:write"))):
        period = billing.validate_period(body.period or period_of(cfg.now()))
        return billing.settle_period(
            database, cfg, period, actor=principal.name, allow_open=body.allow_open
        )

    @app.get("/api/v1/settlements")
    def get_settlements(limit: int = 20, principal=Depends(auth("billing:read"))):
        return {"items": billing.list_runs(database.connect(), limit)}

    @app.get("/api/v1/invoices")
    def get_invoices(period: str | None = None, limit: int = 100, principal=Depends(auth("billing:read"))):
        return {"items": billing.list_invoices(database.connect(), period, limit)}

    @app.get("/api/v1/invoices/{invoice_id}")
    def get_invoice(invoice_id: str, principal=Depends(auth("billing:read"))):
        return billing.invoice_detail(database.connect(), invoice_id)

    @app.post("/api/v1/invoices/{invoice_id}/void")
    def void_invoice(invoice_id: str, body: VoidIn, principal=Depends(auth("billing:write"))):
        return billing.void_invoice(database, invoice_id, principal.name, body.reason, iso(cfg.now()))

    # ---------- 对账 ----------

    @app.get("/api/v1/reconcile")
    def get_reconcile(period: str | None = None, principal=Depends(auth("billing:read"))):
        chosen = billing.validate_period(period) if period else period_of(cfg.now())
        return reconcile.reconcile(database, cfg, chosen)

    # ---------- 任务 ----------

    @app.get("/api/v1/jobs")
    def get_jobs(limit: int = 50, status: str | None = None, principal=Depends(auth("admin"))):
        return {"items": jobs.list_jobs(database.connect(), limit, status), "stats": jobs.stats(database.connect())}

    @app.post("/api/v1/jobs/{job_id}/retry")
    def retry_job(job_id: int, principal=Depends(auth("admin"))):
        ok = jobs.retry_dead(database, job_id, iso(cfg.now()))
        if not ok:
            raise ValidationError("只有死信任务可以重放")
        return {"id": job_id, "status": "pending"}

    @app.post("/api/v1/jobs/close-windows")
    def enqueue_close(principal=Depends(auth("admin"))):
        job_id = jobs.enqueue(
            database, "close_windows", {}, f"close:{int(time.time()) // 60}", iso(cfg.now())
        )
        return {"job_id": job_id, "deduplicated": job_id is None}

    @app.post("/api/v1/jobs/reconcile")
    def enqueue_reconcile(body: SettlementIn, principal=Depends(auth("admin"))):
        period = billing.validate_period(body.period or period_of(cfg.now()))
        job_id = jobs.enqueue(
            database, "reconcile_period", {"period": period}, f"reconcile:{period}", iso(cfg.now())
        )
        return {"job_id": job_id, "deduplicated": job_id is None}

    # ---------- 审计与令牌 ----------

    @app.get("/api/v1/audit")
    def get_audit(limit: int = 50, principal=Depends(auth("admin"))):
        conn = database.connect()
        return {"items": audit.tail(conn, limit), "chain": audit.verify_chain(conn)}

    @app.get("/api/v1/audit/verify")
    def verify_audit(principal=Depends(auth("admin"))):
        return audit.verify_chain(database.connect())

    @app.post("/api/v1/tokens", status_code=201)
    def post_token(body: TokenIn, principal=Depends(auth("admin"))):
        item = security.create_token(database, body.name, body.scopes, iso(cfg.now()))
        with database.write_tx() as conn:
            audit.record(conn, iso(cfg.now()), principal.name, "token.created", item["id"], {"scopes": body.scopes})
        return item

    @app.get("/metrics")
    def get_metrics():
        conn = database.connect()
        gauges = {
            "tallymark_accounts": conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0],
            "tallymark_events_total_stored": conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0],
            "tallymark_windows_open": conn.execute(
                "SELECT COUNT(*) FROM usage_windows WHERE state='open'"
            ).fetchone()[0],
            "tallymark_jobs_pending": conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status='pending'"
            ).fetchone()[0],
            "tallymark_jobs_dead": conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status='dead'"
            ).fetchone()[0],
            "tallymark_invoices_issued": conn.execute(
                "SELECT COUNT(*) FROM invoices WHERE status='issued'"
            ).fetchone()[0],
            "tallymark_uptime_seconds": (cfg.now() - app.state.started_at).total_seconds(),
        }
        return PlainTextResponse(metrics.render(gauges), media_type="text/plain; version=0.0.4")

    if STATIC_DIR.is_dir():

        @app.get("/")
        def index():
            return FileResponse(STATIC_DIR / "index.html")

        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    return app


def main() -> None:  # pragma: no cover - 入口仅用于本地调试
    import uvicorn

    uvicorn.run(create_app(), host="127.0.0.1", port=8080)
