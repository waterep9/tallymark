"""审计日志：哈希链 + 链校验。

每条记录把前一条的 hash 纳入自身摘要，任何中间记录的删改都会让后续链路断裂。
这不是防篡改的终极方案（需要外部锚定），但足以让「悄悄改一行」在巡检中暴露。
"""

from __future__ import annotations

import json
import sqlite3

from .util import dumps_canonical, sha256_hex

GENESIS = "0" * 64


def record(conn: sqlite3.Connection, ts: str, actor: str, action: str, subject: str, detail: dict) -> str:
    """在调用方的写事务内追加一条审计记录，返回本条 hash。"""
    row = conn.execute("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    prev_hash = row["hash"] if row else GENESIS
    body = dumps_canonical(detail)
    digest = sha256_hex(f"{prev_hash}|{ts}|{actor}|{action}|{subject}|{body}")
    conn.execute(
        "INSERT INTO audit_log(ts, actor, action, subject, detail, prev_hash, hash) VALUES(?,?,?,?,?,?,?)",
        (ts, actor, action, subject, body, prev_hash, digest),
    )
    return digest


def verify_chain(conn: sqlite3.Connection) -> dict:
    """全量校验审计链，返回首个断裂位置。"""
    prev_hash = GENESIS
    count = 0
    broken_at: int | None = None
    for row in conn.execute("SELECT id, ts, actor, action, subject, detail, prev_hash, hash FROM audit_log ORDER BY id"):
        count += 1
        expected = sha256_hex(
            f"{prev_hash}|{row['ts']}|{row['actor']}|{row['action']}|{row['subject']}|{row['detail']}"
        )
        if row["prev_hash"] != prev_hash or row["hash"] != expected:
            broken_at = int(row["id"])
            break
        prev_hash = row["hash"]
    return {"ok": broken_at is None, "entries": count, "broken_at": broken_at}


def tail(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        "SELECT id, ts, actor, action, subject, detail, hash FROM audit_log ORDER BY id DESC LIMIT ?",
        (max(1, min(limit, 500)),),
    ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            item["detail"] = json.loads(item["detail"])
        except json.JSONDecodeError:  # pragma: no cover - 数据损坏时保持原样
            pass
        out.append(item)
    return out
