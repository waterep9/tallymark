"""令牌鉴权、作用域校验与令牌桶限流。

令牌形如 `tk_<id>.<secret>`：数据库只存摘要，泄露库文件无法还原令牌。
使用 `.` 作为分隔符（历史上 `_` 分隔 + 自带下划线的 id 曾导致解析错位）。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from .db import Database
from .errors import TooManyRequests, Unauthorized, ValidationError
from .util import new_id, new_secret, sha256_hex

SCOPES = {
    "events:write",
    "usage:read",
    "billing:read",
    "billing:write",
    "admin",
}


@dataclass
class Principal:
    token_id: str
    name: str
    scopes: set[str] = field(default_factory=set)

    def allows(self, scope: str) -> bool:
        return "admin" in self.scopes or scope in self.scopes


def issue_token(conn, name: str, scopes: list[str], now_iso: str) -> tuple[str, str]:
    """创建令牌，返回 (token_id, 明文令牌)。明文只在此刻出现一次。"""
    unknown = set(scopes) - SCOPES
    if unknown:
        raise ValueError(f"未知作用域：{sorted(unknown)}")
    if not scopes:
        raise ValueError("至少需要一个作用域")
    token_id = new_id("tk")
    secret = new_secret()
    conn.execute(
        "INSERT INTO api_tokens(id, name, digest, scopes, created_at) VALUES(?,?,?,?,?)",
        (token_id, name, sha256_hex(f"{token_id}:{secret}"), " ".join(sorted(scopes)), now_iso),
    )
    return token_id, f"{token_id}.{secret}"


def _split(token: str) -> tuple[str, str]:
    # token 形如 tk_xxxx.<secret>，只按第一个 "." 切分
    if "." not in token:
        raise Unauthorized("令牌格式不合法")
    token_id, secret = token.split(".", 1)
    if not token_id.startswith("tk_") or not secret:
        raise Unauthorized("令牌格式不合法")
    return token_id, secret


def authenticate(db: Database, token: str) -> Principal:
    token_id, secret = _split(token)
    row = db.connect().execute(
        "SELECT id, name, digest, scopes, revoked_at FROM api_tokens WHERE id=?", (token_id,)
    ).fetchone()
    if row is None or row["revoked_at"] is not None:
        raise Unauthorized("令牌无效或已吊销")
    if sha256_hex(f"{token_id}:{secret}") != row["digest"]:
        raise Unauthorized("令牌无效或已吊销")
    return Principal(token_id=row["id"], name=row["name"], scopes=set(row["scopes"].split()))


class TokenBucketLimiter:
    """按主体限流，容量与速率可配；线程安全。"""

    def __init__(self, rate_per_min: int, burst: int):
        self.rate_per_second = max(rate_per_min, 1) / 60.0
        self.burst = max(burst, 1)
        self._state: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, cost: float = 1.0) -> bool:
        now = time.monotonic()
        with self._lock:
            tokens, last = self._state.get(key, (float(self.burst), now))
            tokens = min(float(self.burst), tokens + (now - last) * self.rate_per_second)
            if tokens < cost:
                self._state[key] = (tokens, now)
                return False
            self._state[key] = (tokens - cost, now)
            return True

    def enforce(self, key: str, cost: float = 1.0) -> None:
        if not self.allow(key, cost):
            raise TooManyRequests("请求过于频繁，请稍后重试")


def create_token(
    db: Database,
    name: str,
    scopes: list[str],
    now_iso: str,
) -> dict:
    try:
        with db.write_tx() as conn:
            token_id, token = issue_token(conn, name, scopes, now_iso)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    return {"id": token_id, "name": name, "scopes": sorted(scopes), "token": token}


def revoke_token(db: Database, token_id: str, now_iso: str) -> bool:
    with db.write_tx() as conn:
        row = conn.execute("SELECT id FROM api_tokens WHERE id=?", (token_id,)).fetchone()
        if row is None:
            return False
        conn.execute("UPDATE api_tokens SET revoked_at=? WHERE id=?", (now_iso, token_id))
    return True
