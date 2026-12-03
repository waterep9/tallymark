"""后台任务：租约、心跳、指数退避与死信。

任务表的 `dedupe_key` 表达「同一件事」：处于 pending/running 时重复入队会被丢弃，
executed/dead 后再次入队则重置为待执行——这让「按账期结算」这类任务可以安全重试。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
import time

from . import billing, metering, metrics, reconcile
from .config import Config
from .db import Database
from .errors import JobError, PeriodBlocked
from .util import iso, new_id, parse_dt

KINDS = ("close_windows", "settle_period", "reconcile_period")


def enqueue(
    db: Database,
    kind: str,
    payload: dict | None,
    dedupe_key: str | None,
    now_iso: str,
    delay_seconds: int = 0,
    max_attempts: int | None = None,
) -> int | None:
    """入队；返回 job id。被去重时返回 None。"""
    if kind not in KINDS:
        raise JobError(f"未知任务类型：{kind}")
    available = iso(parse_dt(now_iso) + dt.timedelta(seconds=max(0, delay_seconds)))
    body = json.dumps(payload or {}, ensure_ascii=False)
    attempts = max_attempts or 5
    with db.write_tx() as conn:
        if dedupe_key:
            existing = conn.execute(
                "SELECT id, status FROM jobs WHERE dedupe_key=?", (dedupe_key,)
            ).fetchone()
            if existing is not None:
                if existing["status"] in ("pending", "running"):
                    return None
                conn.execute(
                    "UPDATE jobs SET status='pending', attempts=0, available_at=?, payload=?, "
                    "worker=NULL, lease_until=NULL, last_error=NULL, updated_at=? WHERE id=?",
                    (available, body, now_iso, existing["id"]),
                )
                return int(existing["id"])
        cur = conn.execute(
            "INSERT INTO jobs(kind, payload, dedupe_key, status, attempts, max_attempts, available_at, "
            "created_at, updated_at) VALUES(?,?,?,'pending',0,?,?,?,?)",
            (kind, body, dedupe_key, attempts, available, now_iso, now_iso),
        )
        return int(cur.lastrowid)


def claim(db: Database, cfg: Config, worker: str, now_iso: str) -> dict | None:
    now = parse_dt(now_iso)
    with db.write_tx() as conn:
        # 回收崩溃 worker 的过期租约（attempts 已在领取时计数，避免无限重试）
        conn.execute(
            "UPDATE jobs SET status='pending', worker=NULL, lease_until=NULL, updated_at=? "
            "WHERE status='running' AND lease_until IS NOT NULL AND lease_until < ?",
            (now_iso, now_iso),
        )
        row = conn.execute(
            "SELECT * FROM jobs WHERE status='pending' AND available_at<=? ORDER BY id LIMIT 1",
            (now_iso,),
        ).fetchone()
        if row is None:
            return None
        lease_until = iso(now + dt.timedelta(seconds=cfg.job_lease_seconds))
        conn.execute(
            "UPDATE jobs SET status='running', attempts=attempts+1, worker=?, lease_until=?, updated_at=? "
            "WHERE id=?",
            (worker, lease_until, now_iso, row["id"]),
        )
        claimed = dict(row)
    claimed["status"] = "running"
    claimed["attempts"] = int(claimed["attempts"]) + 1
    claimed["lease_until"] = lease_until
    claimed["worker"] = worker
    claimed["payload"] = json.loads(claimed["payload"])
    return claimed


def heartbeat(db: Database, job_id: int, worker: str, cfg: Config, now_iso: str) -> bool:
    lease_until = iso(parse_dt(now_iso) + dt.timedelta(seconds=cfg.job_lease_seconds))
    with db.write_tx() as conn:
        cur = conn.execute(
            "UPDATE jobs SET lease_until=?, updated_at=? WHERE id=? AND status='running' AND worker=?",
            (lease_until, now_iso, job_id, worker),
        )
        return cur.rowcount == 1


def complete(db: Database, job_id: int, worker: str, now_iso: str) -> bool:
    with db.write_tx() as conn:
        cur = conn.execute(
            "UPDATE jobs SET status='done', lease_until=NULL, updated_at=? WHERE id=? AND worker=?",
            (now_iso, job_id, worker),
        )
        return cur.rowcount == 1


def fail(db: Database, job_id: int, cfg: Config, error: str, now_iso: str, retryable: bool = True) -> str:
    """失败处理：可重试则指数退避（1,2,4,8…上限 300s），超过上限或不可重试转死信。"""
    with db.write_tx() as conn:
        row = conn.execute("SELECT attempts, max_attempts FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return "missing"
        attempts = int(row["attempts"])
        if not retryable or attempts >= int(row["max_attempts"]):
            conn.execute(
                "UPDATE jobs SET status='dead', last_error=?, lease_until=NULL, updated_at=? WHERE id=?",
                (error[:500], now_iso, job_id),
            )
            metrics.inc("tallymark_jobs_total", result="dead")
            return "dead"
        delay = min(300, 2 ** max(0, attempts - 1))
        available = iso(parse_dt(now_iso) + dt.timedelta(seconds=delay))
        conn.execute(
            "UPDATE jobs SET status='pending', available_at=?, last_error=?, lease_until=NULL, "
            "worker=NULL, updated_at=? WHERE id=?",
            (available, error[:500], now_iso, job_id),
        )
        metrics.inc("tallymark_jobs_total", result="retry")
        return "retry"


def retry_dead(db: Database, job_id: int, now_iso: str) -> bool:
    with db.write_tx() as conn:
        row = conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None or row["status"] != "dead":
            return False
        conn.execute(
            "UPDATE jobs SET status='pending', attempts=0, available_at=?, last_error=NULL, updated_at=? WHERE id=?",
            (now_iso, now_iso, job_id),
        )
    return True


def list_jobs(conn: sqlite3.Connection, limit: int = 50, status: str | None = None) -> list[dict]:
    sql = "SELECT * FROM jobs"
    params: list = []
    if status:
        sql += " WHERE status=?"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(limit, 200)))
    out = []
    for row in conn.execute(sql, tuple(params)).fetchall():
        item = dict(row)
        item["payload"] = json.loads(item["payload"])
        out.append(item)
    return out


def stats(conn: sqlite3.Connection) -> dict:
    rows = conn.execute("SELECT status, COUNT(*) AS c FROM jobs GROUP BY status").fetchall()
    counts = {row["status"]: int(row["c"]) for row in rows}
    return {
        "pending": counts.get("pending", 0),
        "running": counts.get("running", 0),
        "done": counts.get("done", 0),
        "dead": counts.get("dead", 0),
    }


def handle(db: Database, cfg: Config, kind: str, payload: dict) -> dict:
    if kind == "close_windows":
        return metering.close_due_windows(db, cfg)
    if kind == "settle_period":
        period = payload.get("period") or billing.current_period(cfg)
        return billing.settle_period(db, cfg, period, actor="worker", allow_open=bool(payload.get("allow_open")))
    if kind == "reconcile_period":
        period = payload.get("period") or billing.current_period(cfg)
        return reconcile.reconcile(db, cfg, period)
    raise JobError(f"未知任务类型：{kind}")


def run_once(db: Database, cfg: Config, worker: str = "worker") -> dict | None:
    now_iso = iso(cfg.now())
    job = claim(db, cfg, worker, now_iso)
    if job is None:
        return None
    try:
        result = handle(db, cfg, job["kind"], job["payload"])
        complete(db, job["id"], worker, iso(cfg.now()))
        metrics.inc("tallymark_jobs_total", result="done")
        return {"id": job["id"], "kind": job["kind"], "status": "done", "result": result}
    except PeriodBlocked as exc:
        outcome = fail(db, job["id"], cfg, exc.message, iso(cfg.now()), retryable=True)
        return {"id": job["id"], "kind": job["kind"], "status": outcome, "error": exc.message}
    except Exception as exc:  # noqa: BLE001 - 后台任务必须兜住所有异常
        outcome = fail(db, job["id"], cfg, str(exc), iso(cfg.now()), retryable=True)
        return {"id": job["id"], "kind": job["kind"], "status": outcome, "error": str(exc)}


class Worker(threading.Thread):
    """单线程轮询 worker。多副本部署时靠租约互斥，不需要额外的分布式锁。"""

    def __init__(self, db: Database, cfg: Config, name: str | None = None):
        super().__init__(name=name or f"tallymark-worker-{new_id('w')[-6:]}", daemon=True)
        self.db = db
        self.cfg = cfg
        self._stop = threading.Event()
        self.last_result: dict | None = None

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:  # pragma: no cover - 由集成测试覆盖
        last_sweep = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            # worker 自己维护「关闭到期窗口」的节拍，避免额外引入调度组件
            if now - last_sweep >= 30:
                try:
                    enqueue(
                        self.db,
                        "close_windows",
                        {},
                        f"close:{int(time.time()) // 60}",
                        iso(self.cfg.now()),
                    )
                except Exception:  # noqa: BLE001 - 入队失败不应打断 worker
                    pass
                last_sweep = now
            try:
                result = run_once(self.db, self.cfg, self.name)
                self.last_result = result
            except Exception:  # noqa: BLE001 - worker 不应因单次异常退出
                self.last_result = None
            self._stop.wait(self.cfg.worker_interval)

    def run_until_idle(self, max_jobs: int = 50) -> int:
        """测试/CLI 用：把当前可执行任务跑完。"""
        processed = 0
        while processed < max_jobs:
            if run_once(self.db, self.cfg, self.name) is None:
                break
            processed += 1
        return processed
