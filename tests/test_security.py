"""令牌与限流：摘要存储、吊销、作用域与令牌桶。"""

from __future__ import annotations

import time

import pytest

from tallymark import security
from tallymark.errors import TooManyRequests, Unauthorized

NOW = "2026-12-03T08:00:00Z"


def test_token_is_stored_as_digest(db):
    item = security.create_token(db, "ci", ["usage:read"], NOW)
    token = item["token"]
    assert token.startswith("tk_")
    assert "." in token
    row = db.connect().execute("SELECT digest FROM api_tokens").fetchone()
    assert token.split(".", 1)[1] not in row["digest"]
    assert row["digest"] == security.sha256_hex(token.replace(".", ":", 1))


def test_authenticate_returns_scopes(db):
    item = security.create_token(db, "ci", ["usage:read", "billing:read"], NOW)
    principal = security.authenticate(db, item["token"])
    assert principal.name == "ci"
    assert principal.allows("usage:read")
    assert not principal.allows("admin")
    assert not principal.allows("billing:write")


def test_admin_scope_allows_everything(db):
    item = security.create_token(db, "root", ["admin"], NOW)
    principal = security.authenticate(db, item["token"])
    assert principal.allows("billing:write")
    assert principal.allows("events:write")


def test_revoked_token_rejected(db):
    item = security.create_token(db, "ci", ["usage:read"], NOW)
    assert security.revoke_token(db, item["id"], NOW) is True
    with pytest.raises(Unauthorized):
        security.authenticate(db, item["token"])


def test_malformed_token_rejected(db):
    for token in ["", "nope", "tk_onlyid", "xx.secret", "tk_.secret"]:
        with pytest.raises(Unauthorized):
            security.authenticate(db, token)


def test_unknown_scope_rejected(db):
    with pytest.raises(Exception):
        security.create_token(db, "bad", ["root"], NOW)


def test_limiter_allows_burst_then_blocks():
    limiter = security.TokenBucketLimiter(rate_per_min=60, burst=2)
    assert limiter.allow("k") is True
    assert limiter.allow("k") is True
    assert limiter.allow("k") is False
    # 独立主体互不影响
    assert limiter.allow("other") is True


def test_limiter_enforce_raises():
    limiter = security.TokenBucketLimiter(rate_per_min=60, burst=1)
    limiter.enforce("k")
    with pytest.raises(TooManyRequests):
        limiter.enforce("k")


def test_limiter_refills_over_time():
    limiter = security.TokenBucketLimiter(rate_per_min=60_000, burst=1)  # 1000/s
    assert limiter.allow("k") is True
    assert limiter.allow("k") is False
    time.sleep(0.02)
    assert limiter.allow("k") is True


def test_revoke_unknown_token_returns_false(db):
    assert security.revoke_token(db, "tk_missing", NOW) is False
