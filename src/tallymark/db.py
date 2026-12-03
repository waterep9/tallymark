"""SQLite 持久层：连接复用、写事务串行化与 schema 定义。

设计要点：
- 每线程一个连接，`check_same_thread=False` 以便后台 worker 与请求线程共享池；
- 写操作统一 `BEGIN IMMEDIATE` + 进程内写锁串行化。SQLite 的 busy handler 会指数
  退避，写冲突下 p99 会劣化到接近 1s，串行化把写路径的尾延迟压回个位数毫秒；
- 读操作走 WAL 快照，不加锁。
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    currency    TEXT NOT NULL DEFAULT 'CNY',
    status      TEXT NOT NULL DEFAULT 'active',
    plan        TEXT NOT NULL DEFAULT 'standard',
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meters (
    name        TEXT PRIMARY KEY,
    unit        TEXT NOT NULL,
    aggregation TEXT NOT NULL DEFAULT 'sum',
    description TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS price_books (
    version        TEXT PRIMARY KEY,
    currency       TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'draft',
    note           TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS price_rules (
    price_book_version TEXT NOT NULL,
    meter              TEXT NOT NULL,
    model              TEXT NOT NULL,
    included_qty       INTEGER NOT NULL DEFAULT 0,
    min_commit_micro   INTEGER NOT NULL DEFAULT 0,
    tiers              TEXT NOT NULL,
    PRIMARY KEY (price_book_version, meter)
);

CREATE TABLE IF NOT EXISTS usage_events (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id      TEXT NOT NULL UNIQUE,
    account_id    TEXT NOT NULL,
    meter         TEXT NOT NULL,
    quantity      INTEGER NOT NULL,
    billed_qty    INTEGER NOT NULL DEFAULT 0,
    occurred_at   TEXT NOT NULL,
    received_at   TEXT NOT NULL,
    window_start  TEXT NOT NULL,
    properties    TEXT NOT NULL DEFAULT '{}',
    late          INTEGER NOT NULL DEFAULT 0,
    late_reason   TEXT,
    frozen_period TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_window ON usage_events(account_id, meter, window_start);
CREATE INDEX IF NOT EXISTS idx_events_received ON usage_events(received_at);

CREATE TABLE IF NOT EXISTS usage_windows (
    account_id    TEXT NOT NULL,
    meter         TEXT NOT NULL,
    window_start  TEXT NOT NULL,
    quantity      INTEGER NOT NULL DEFAULT 0,
    event_count   INTEGER NOT NULL DEFAULT 0,
    state         TEXT NOT NULL DEFAULT 'open',
    closed_at     TEXT,
    recomputed_at TEXT,
    PRIMARY KEY (account_id, meter, window_start)
);
CREATE INDEX IF NOT EXISTS idx_windows_state ON usage_windows(state, window_start);

CREATE TABLE IF NOT EXISTS quota_policies (
    account_id      TEXT NOT NULL,
    meter           TEXT NOT NULL,
    period          TEXT NOT NULL,
    limit_qty       INTEGER NOT NULL,
    enforcement     TEXT NOT NULL DEFAULT 'hard',
    overage_micro   INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (account_id, meter)
);

CREATE TABLE IF NOT EXISTS quota_breaches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id   TEXT NOT NULL,
    meter        TEXT NOT NULL,
    period_key   TEXT NOT NULL,
    period       TEXT NOT NULL,
    limit_qty    INTEGER NOT NULL,
    observed_qty INTEGER NOT NULL,
    requested    INTEGER NOT NULL,
    enforcement  TEXT NOT NULL,
    event_id     TEXT,
    created_at   TEXT NOT NULL,
    UNIQUE (account_id, meter, period_key)
);

CREATE TABLE IF NOT EXISTS invoices (
    id                 TEXT PRIMARY KEY,
    account_id         TEXT NOT NULL,
    period             TEXT NOT NULL,
    price_book_version TEXT NOT NULL,
    currency           TEXT NOT NULL,
    subtotal_micro     INTEGER NOT NULL,
    total_micro        INTEGER NOT NULL,
    usage_checksum     TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'issued',
    created_at         TEXT NOT NULL,
    UNIQUE (account_id, period)
);

CREATE TABLE IF NOT EXISTS invoice_lines (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id       TEXT NOT NULL,
    meter            TEXT NOT NULL,
    quantity         INTEGER NOT NULL,
    included_qty     INTEGER NOT NULL,
    billable_qty     INTEGER NOT NULL,
    amount_micro     INTEGER NOT NULL,
    pricing_snapshot TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lines_invoice ON invoice_lines(invoice_id);

CREATE TABLE IF NOT EXISTS settlement_runs (
    id              TEXT PRIMARY KEY,
    period          TEXT NOT NULL,
    status          TEXT NOT NULL,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    stats           TEXT NOT NULL DEFAULT '{}',
    error           TEXT,
    idempotency_key TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS jobs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,
    payload      TEXT NOT NULL DEFAULT '{}',
    dedupe_key   TEXT UNIQUE,
    status       TEXT NOT NULL DEFAULT 'pending',
    attempts     INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    available_at TEXT NOT NULL,
    lease_until  TEXT,
    worker       TEXT,
    last_error   TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_ready ON jobs(status, available_at);

CREATE TABLE IF NOT EXISTS audit_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    actor     TEXT NOT NULL,
    action    TEXT NOT NULL,
    subject   TEXT NOT NULL,
    detail    TEXT NOT NULL DEFAULT '{}',
    prev_hash TEXT NOT NULL,
    hash      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_tokens (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    digest     TEXT NOT NULL UNIQUE,
    scopes     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Database:
    """线程内连接复用 + 写事务串行化的轻量封装。"""

    def __init__(self, path: str):
        self.path = path
        self._local = threading.local()
        self._init_lock = threading.Lock()
        self._write_lock = threading.RLock()
        self._schema_ready = False
        if path != ":memory:":
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        self.connect()

    def connect(self) -> sqlite3.Connection:
        cached = getattr(self._local, "conn", None)
        if cached is not None and getattr(self._local, "path", None) == self.path:
            return cached
        conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        self._local.conn = conn
        self._local.path = self.path
        self._ensure_schema(conn)
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if self._schema_ready:
            return
        with self._init_lock:
            if self._schema_ready:
                return
            if self.path != ":memory:":
                # WAL 只需在建库时设置一次：每次连接都设会触发元数据写。
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA)
            conn.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )
            self._schema_ready = True

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """占用进程级写锁后开启 IMMEDIATE 事务，提交或回滚后释放。"""
        conn = self.connect()
        with self._write_lock:
            if conn.in_transaction:  # pragma: no cover - 防御性检查
                raise RuntimeError("检测到嵌套写事务，请把写操作收敛到同一事务内")
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def scalar(self, sql: str, params: tuple = ()) -> int:
        row = self.connect().execute(sql, params).fetchone()
        if row is None:
            return 0
        value = row[0]
        return int(value) if value is not None else 0
