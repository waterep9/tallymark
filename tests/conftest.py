"""共享夹具：固定时钟、临时库、演示账户/计量项/价目表与鉴权头。"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tallymark import catalog, security
from tallymark.api import create_app
from tallymark.config import Config
from tallymark.db import Database
from tallymark.util import iso

UTC = dt.timezone.utc

RULES = [
    {
        "meter": "api_calls",
        "model": "graduated",
        "included_qty": 100,
        "min_commit_micro": 0,
        "tiers": [
            {"up_to": 1000, "unit_price_micro": 1000},
            {"up_to": None, "unit_price_micro": 500},
        ],
    },
    {
        "meter": "seats",
        "model": "flat",
        "included_qty": 1,
        "min_commit_micro": 10_000_000,
        "tiers": [{"up_to": None, "unit_price_micro": 5_000_000}],
    },
]


class Clock:
    """可推进的假时钟，让迟到与窗口关闭行为可复现。"""

    def __init__(self, moment: dt.datetime):
        self.moment = moment

    def __call__(self) -> dt.datetime:
        return self.moment

    def advance(self, **kwargs) -> dt.datetime:
        self.moment = self.moment + dt.timedelta(**kwargs)
        return self.moment

    def set(self, moment: dt.datetime) -> None:
        self.moment = moment


@pytest.fixture
def clock() -> Clock:
    return Clock(dt.datetime(2026, 12, 3, 8, 0, tzinfo=UTC))


@pytest.fixture
def cfg(tmp_path, clock) -> Config:
    return Config(
        db_path=str(tmp_path / "tally.db"),
        clock=clock,
        worker_enabled=False,
        rate_limit_per_min=200000,
        rate_limit_burst=100000,
    )


@pytest.fixture
def db(cfg) -> Database:
    return Database(cfg.db_path)


@pytest.fixture
def client(cfg, db):
    with TestClient(create_app(cfg=cfg, db=db)) as test_client:
        yield test_client


@pytest.fixture
def auth(db, cfg) -> SimpleNamespace:
    item = security.create_token(db, "test", sorted(security.SCOPES), iso(cfg.now()))
    return SimpleNamespace(
        headers={"Authorization": f"Bearer {item['token']}"},
        token=item["token"],
        id=item["id"],
        name="test",
    )


@pytest.fixture
def world(db, cfg) -> Database:
    now = iso(cfg.now())
    catalog.create_account(db, "acme", "Acme", "CNY", "growth", now)
    catalog.create_account(db, "globex", "Globex", "CNY", "scale", now)
    catalog.create_meter(db, "api_calls", "次", "sum", "API 调用", now)
    catalog.create_meter(db, "seats", "席", "count", "席位", now)
    catalog.create_price_book(db, "v1", "2026-11-01T00:00:00Z", "CNY", "测试价目表", RULES, now)
    catalog.activate_price_book(db, "v1", now)
    return db


def event(
    account: str = "acme",
    meter: str = "api_calls",
    quantity: int = 10,
    at: str = "2026-11-15T10:05:00Z",
    event_id: str | None = None,
) -> dict:
    return {
        "event_id": event_id or f"e-{account}-{meter}-{quantity}-{at}",
        "account_id": account,
        "meter": meter,
        "quantity": quantity,
        "occurred_at": at,
        "properties": {"suite": "test"},
    }
