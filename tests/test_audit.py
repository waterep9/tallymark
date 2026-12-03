"""审计链：追加、校验与篡改检出。"""

from __future__ import annotations

from tallymark import audit


def test_empty_chain_is_valid(db):
    assert audit.verify_chain(db.connect())["ok"] is True
    assert audit.verify_chain(db.connect())["entries"] == 0


def test_chain_links_are_valid(db):
    with db.write_tx() as conn:
        audit.record(conn, "2026-12-03T08:00:00Z", "alice", "account.created", "acme", {"plan": "growth"})
        audit.record(conn, "2026-12-03T08:01:00Z", "alice", "pricebook.activated", "v1", {})
        audit.record(conn, "2026-12-03T08:02:00Z", "bob", "settlement.completed", "2026-11", {"total_micro": 1})
    result = audit.verify_chain(db.connect())
    assert result["ok"] is True
    assert result["entries"] == 3


def test_tampered_detail_breaks_chain(db):
    with db.write_tx() as conn:
        audit.record(conn, "2026-12-03T08:00:00Z", "alice", "a", "x", {"v": 1})
        audit.record(conn, "2026-12-03T08:01:00Z", "alice", "b", "y", {"v": 2})
    with db.write_tx() as conn:
        conn.execute("UPDATE audit_log SET detail='{\"v\": 99}' WHERE id=1")
    result = audit.verify_chain(db.connect())
    assert result["ok"] is False
    assert result["broken_at"] == 1


def test_deleted_entry_breaks_chain(db):
    with db.write_tx() as conn:
        audit.record(conn, "2026-12-03T08:00:00Z", "alice", "a", "x", {})
        audit.record(conn, "2026-12-03T08:01:00Z", "alice", "b", "y", {})
        audit.record(conn, "2026-12-03T08:02:00Z", "alice", "c", "z", {})
    with db.write_tx() as conn:
        conn.execute("DELETE FROM audit_log WHERE id=2")
    result = audit.verify_chain(db.connect())
    assert result["ok"] is False
    assert result["broken_at"] == 3


def test_tail_returns_latest_first(db):
    with db.write_tx() as conn:
        for index in range(5):
            audit.record(conn, "2026-12-03T08:00:00Z", "alice", f"a{index}", "x", {})
    rows = audit.tail(db.connect(), 2)
    assert len(rows) == 2
    assert rows[0]["action"] == "a4"
    assert isinstance(rows[0]["detail"], dict)
