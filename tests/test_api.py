"""HTTP 层：鉴权、错误码、幂等、限流与端到端计费流程。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from tallymark import billing, metering, security
from tallymark.api import create_app
from tallymark.config import Config
from tallymark.util import iso

from .conftest import event


def test_healthz_is_open(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.headers["X-Request-Id"].startswith("req_")


def test_missing_token_is_401(client):
    response = client.get("/api/v1/overview")
    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"


def test_bad_token_is_401(client):
    response = client.get("/api/v1/overview", headers={"Authorization": "Bearer tk_nope.zzz"})
    assert response.status_code == 401


def test_scope_is_enforced(db, cfg, client):
    limited = security.create_token(db, "readonly", ["usage:read"], iso(cfg.now()))
    headers = {"Authorization": f"Bearer {limited['token']}"}
    assert client.get("/api/v1/overview", headers=headers).status_code == 200
    response = client.post("/api/v1/events", json=event(), headers=headers)
    assert response.status_code == 403
    assert "events:write" in response.json()["message"]


def test_event_ingest_and_duplicate(client, auth, world):
    first = client.post("/api/v1/events", json=event(quantity=5), headers=auth.headers)
    assert first.status_code == 201
    assert first.json()["duplicate"] is False
    second = client.post("/api/v1/events", json=event(quantity=5), headers=auth.headers)
    assert second.status_code == 201
    assert second.json()["duplicate"] is True


def test_event_validation_error(client, auth, world):
    response = client.post("/api/v1/events", json=event(quantity=0), headers=auth.headers)
    assert response.status_code == 422
    assert response.json()["error"] == "validation_error"


def test_unknown_account_returns_404(client, auth, world):
    response = client.post("/api/v1/events", json=event(account="ghost"), headers=auth.headers)
    assert response.status_code == 404


def test_quota_exceeded_returns_429_with_retry_after(client, auth, world):
    client.put(
        "/api/v1/quota/acme/api_calls",
        json={"period": "month", "limit_qty": 5, "enforcement": "hard"},
        headers=auth.headers,
    )
    response = client.post("/api/v1/events", json=event(quantity=6), headers=auth.headers)
    assert response.status_code == 429
    assert response.json()["error"] == "quota_exceeded"
    assert response.headers["Retry-After"] == "30"
    assert response.json()["detail"]["limit"] == 5


def test_batch_endpoint(client, auth, world):
    payload = {"events": [event(event_id="b1"), event(event_id="b2", quantity=0)]}
    response = client.post("/api/v1/events/batch", json=payload, headers=auth.headers)
    assert response.status_code == 200
    body = response.json()
    assert body["accepted"] == 1 and body["failed"] == 1


def test_usage_endpoints(client, auth, world):
    client.post("/api/v1/events", json=event(quantity=5, at="2026-12-03T06:10:00Z", event_id="u1"), headers=auth.headers)
    series = client.get(
        "/api/v1/usage/series",
        params={"account": "acme", "meter": "api_calls", "start": "2026-12-03T00:00:00Z", "end": "2026-12-04T00:00:00Z"},
        headers=auth.headers,
    )
    assert series.status_code == 200
    assert len(series.json()["items"]) == 1
    summary = client.get(
        "/api/v1/usage/summary", params={"account": "acme", "period": "2026-12"}, headers=auth.headers
    )
    assert summary.json()["items"][0]["quantity"] == 5
    assert summary.status_code == 200


def test_quota_status_and_breaches(client, auth, world):
    client.put(
        "/api/v1/quota/acme/api_calls",
        json={"period": "month", "limit_qty": 10, "enforcement": "soft"},
        headers=auth.headers,
    )
    client.post("/api/v1/events", json=event(quantity=12, at="2026-12-03T06:10:00Z", event_id="q1"), headers=auth.headers)
    status = client.get("/api/v1/quota", params={"account": "acme"}, headers=auth.headers)
    assert status.json()["items"][0]["breached"] is True
    breaches = client.get("/api/v1/quota/breaches", headers=auth.headers)
    assert len(breaches.json()["items"]) == 1


def test_pricebook_crud_and_quote(client, auth, world):
    listing = client.get("/api/v1/pricebooks", headers=auth.headers)
    assert listing.json()["items"][0]["version"] == "v1"
    detail = client.get("/api/v1/pricebooks/v1", headers=auth.headers)
    assert len(detail.json()["rules"]) == 2
    quote = client.post(
        "/api/v1/pricebooks/v1/quote", json={"meter": "api_calls", "quantity": 2000}, headers=auth.headers
    )
    assert quote.json()["amount_micro"] == 1_450_000
    created = client.post(
        "/api/v1/pricebooks",
        json={
            "version": "v2",
            "effective_from": "2026-12-01T00:00:00Z",
            "currency": "CNY",
            "rules": [
                {
                    "meter": "api_calls",
                    "model": "volume",
                    "included_qty": 0,
                    "min_commit_micro": 0,
                    "tiers": [{"up_to": None, "unit_price_micro": 100}],
                }
            ],
        },
        headers=auth.headers,
    )
    assert created.status_code == 201
    assert created.json()["status"] == "draft"
    activated = client.post("/api/v1/pricebooks/v2/activate", headers=auth.headers)
    assert activated.json()["status"] == "active"


def test_full_billing_flow(client, auth, db, cfg, world):
    client.post("/api/v1/events", json=event(quantity=2000, at="2026-11-15T10:05:00Z", event_id="f1"), headers=auth.headers)
    metering.close_due_windows(db, cfg)
    settled = client.post("/api/v1/settlements", json={"period": "2026-11"}, headers=auth.headers)
    assert settled.status_code == 200
    assert settled.json()["stats"]["invoices_created"] == 1

    invoices = client.get("/api/v1/invoices", params={"period": "2026-11"}, headers=auth.headers)
    assert len(invoices.json()["items"]) == 1
    invoice_id = invoices.json()["items"][0]["id"]
    detail = client.get(f"/api/v1/invoices/{invoice_id}", headers=auth.headers)
    assert detail.json()["total_micro"] == 1_450_000
    assert detail.json()["lines"][0]["meter"] == "api_calls"

    voided = client.post(f"/api/v1/invoices/{invoice_id}/void", json={"reason": "录错"}, headers=auth.headers)
    assert voided.json()["status"] == "void"

    reconcile = client.get("/api/v1/reconcile", params={"period": "2026-11"}, headers=auth.headers)
    assert reconcile.status_code == 200
    assert reconcile.json()["summary"]["pairs_checked"] == 1


def test_settlement_blocked_returns_409(client, auth, world):
    client.post("/api/v1/events", json=event(quantity=5, at="2026-12-03T07:30:00Z", event_id="o1"), headers=auth.headers)
    response = client.post("/api/v1/settlements", json={"period": "2026-12"}, headers=auth.headers)
    assert response.status_code == 409
    assert response.json()["error"] == "period_blocked"


def test_invoice_not_found(client, auth, world):
    assert client.get("/api/v1/invoices/INV-nope", headers=auth.headers).status_code == 404


def test_audit_chain_and_verify(client, auth, world):
    client.post("/api/v1/accounts", json={"id": "newco", "name": "NewCo"}, headers=auth.headers)
    listing = client.get("/api/v1/audit", headers=auth.headers)
    assert listing.json()["chain"]["ok"] is True
    assert listing.json()["items"][0]["action"] == "account.created"
    verify = client.get("/api/v1/audit/verify", headers=auth.headers)
    assert verify.json()["ok"] is True


def test_jobs_endpoints(client, auth, world):
    response = client.post("/api/v1/jobs/close-windows", headers=auth.headers)
    assert response.status_code == 200
    assert response.json()["deduplicated"] is False
    listing = client.get("/api/v1/jobs", headers=auth.headers)
    assert listing.json()["stats"]["pending"] >= 1
    bad = client.post("/api/v1/jobs/999/retry", headers=auth.headers)
    assert bad.status_code == 422


def test_metrics_endpoint(client):
    client.get("/healthz")
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "tallymark_events_total_stored" in response.text
    assert "tallymark_http_total" in response.text


def test_overview_counts(client, auth, world):
    client.post("/api/v1/events", json=event(quantity=5), headers=auth.headers)
    body = client.get("/api/v1/overview", headers=auth.headers).json()
    assert body["accounts"] == 2
    assert body["events"] == 1
    assert body["audit"]["ok"] is True
    assert "job_stats" in body


def test_token_lifecycle(client, auth, db, cfg):
    created = client.post(
        "/api/v1/tokens", json={"name": "ci", "scopes": ["usage:read"]}, headers=auth.headers
    )
    assert created.status_code == 201
    token = created.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v1/overview", headers=headers).status_code == 200
    security.revoke_token(db, created.json()["id"], iso(cfg.now()))
    assert client.get("/api/v1/overview", headers=headers).status_code == 401


def test_bad_scope_name_rejected(client, auth):
    response = client.post(
        "/api/v1/tokens", json={"name": "x", "scopes": ["root:everything"]}, headers=auth.headers
    )
    assert response.status_code == 422


def test_payload_too_large_is_413(tmp_path, clock):
    cfg = Config(db_path=str(tmp_path / "big.db"), clock=clock, worker_enabled=False, max_body_bytes=200)
    with TestClient(create_app(cfg=cfg)) as small:
        payload = event(event_id="big-1")
        payload["properties"] = {"blob": "x" * 2000}
        response = small.post("/api/v1/events", json=payload)
        assert response.status_code == 413


def test_rate_limit(tmp_path, clock, db):
    cfg = Config(
        db_path=str(tmp_path / "rl.db"),
        clock=clock,
        worker_enabled=False,
        rate_limit_per_min=60,
        rate_limit_burst=1,
    )
    with TestClient(create_app(cfg=cfg, db=db)) as limited:
        token = security.create_token(db, "tight", ["usage:read"], iso(cfg.now()))
        headers = {"Authorization": f"Bearer {token['token']}"}
        first = limited.get("/api/v1/overview", headers=headers)
        second = limited.get("/api/v1/overview", headers=headers)
        assert first.status_code == 200
        assert second.status_code == 429
        assert second.json()["error"] == "rate_limited"


def test_static_console_is_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_suspended_account_blocks_ingest(client, auth, world):
    client.post("/api/v1/accounts/acme/status", json={"status": "suspended"}, headers=auth.headers)
    response = client.post("/api/v1/events", json=event(event_id="susp-1"), headers=auth.headers)
    assert response.status_code == 409


def test_api_key_header_also_works(client, auth, world):
    response = client.get("/api/v1/overview", headers={"X-API-Key": auth.token})
    assert response.status_code == 200


def test_settlement_run_appears_in_listing(client, auth, db, cfg, world):
    client.post("/api/v1/events", json=event(quantity=10, at="2026-11-15T10:05:00Z", event_id="s1"), headers=auth.headers)
    metering.close_due_windows(db, cfg)
    client.post("/api/v1/settlements", json={"period": "2026-11"}, headers=auth.headers)
    runs = client.get("/api/v1/settlements", headers=auth.headers).json()["items"]
    assert runs[0]["status"] == "completed"
    assert runs[0]["stats"]["period"] == "2026-11"
    assert billing.list_invoices(db.connect(), "2026-11")
