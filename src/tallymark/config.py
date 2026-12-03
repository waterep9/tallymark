"""运行时配置。全部通过 `TALLYMARK_` 前缀的环境变量注入，便于容器化部署。"""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass, field
from typing import Callable


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须是整数：{raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"环境变量 {name} 必须是数字：{raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Config:
    """平台配置。

    `clock` 可注入，测试用它固定「现在」，从而稳定验证迟到事件与窗口关闭。
    """

    db_path: str = "data/tallymark.db"
    window_seconds: int = 3600
    late_grace_seconds: int = 7200
    max_clock_skew_seconds: int = 600
    batch_limit: int = 500
    max_body_bytes: int = 512 * 1024
    rate_limit_per_min: int = 600
    rate_limit_burst: int = 120
    worker_enabled: bool = True
    worker_interval: float = 1.0
    job_lease_seconds: int = 60
    job_max_attempts: int = 5
    currency: str = "CNY"
    clock: Callable[[], dt.datetime] | None = field(default=None, repr=False)

    def now(self) -> dt.datetime:
        if self.clock is not None:
            return self.clock().astimezone(dt.timezone.utc).replace(microsecond=0)
        return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            db_path=os.environ.get("TALLYMARK_DB", "data/tallymark.db"),
            window_seconds=_env_int("TALLYMARK_WINDOW_SECONDS", 3600),
            late_grace_seconds=_env_int("TALLYMARK_LATE_GRACE_SECONDS", 7200),
            max_clock_skew_seconds=_env_int("TALLYMARK_MAX_CLOCK_SKEW_SECONDS", 600),
            batch_limit=_env_int("TALLYMARK_BATCH_LIMIT", 500),
            max_body_bytes=_env_int("TALLYMARK_MAX_BODY_BYTES", 512 * 1024),
            rate_limit_per_min=_env_int("TALLYMARK_RATE_LIMIT_PER_MIN", 600),
            rate_limit_burst=_env_int("TALLYMARK_RATE_LIMIT_BURST", 120),
            worker_enabled=_env_bool("TALLYMARK_WORKER_ENABLED", True),
            worker_interval=_env_float("TALLYMARK_WORKER_INTERVAL", 1.0),
            job_lease_seconds=_env_int("TALLYMARK_JOB_LEASE_SECONDS", 60),
            job_max_attempts=_env_int("TALLYMARK_JOB_MAX_ATTEMPTS", 5),
            currency=os.environ.get("TALLYMARK_CURRENCY", "CNY"),
        )
