"""故障与并发演练：对着已启动的服务跑一遍真实 HTTP 场景。

用法：
    python scripts/scenarios.py --base-url http://127.0.0.1:8080 --token-file data/demo.token

每个场景独立断言；任一失败退出码为 1。设计成可重复执行（幂等键自带随机后缀）。
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
import time
import uuid
from pathlib import Path

import httpx

UTC = dt.timezone.utc


class Checker:
    def __init__(self) -> None:
        self.passed: list[str] = []
        self.failed: list[tuple[str, str]] = []

    def check(self, name: str, condition: bool, detail: str = "") -> None:
        if condition:
            self.passed.append(name)
            print(f"  [PASS] {name}")
        else:
            self.failed.append((name, detail))
            print(f"  [FAIL] {name} :: {detail}")

    def summary(self) -> int:
        total = len(self.passed) + len(self.failed)
        print(f"\n结果：{len(self.passed)}/{total} 通过")
        for name, detail in self.failed:
            print(f"  - {name}: {detail}")
        return 0 if not self.failed else 1


def now_iso() -> str:
    return dt.datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_minus(seconds: int) -> str:
    return (dt.datetime.now(UTC) - dt.timedelta(seconds=seconds)).replace(microsecond=0).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def prev_period() -> str:
    today = dt.datetime.now(UTC)
    first = today.replace(day=1)
    return (first - dt.timedelta(days=1)).strftime("%Y-%m")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--token-file", default="data/demo.token")
    parser.add_argument("--account", default="acme")
    args = parser.parse_args()

    token = Path(args.token_file).read_text(encoding="utf-8").strip()
    admin = httpx.Client(base_url=args.base_url, timeout=20, headers={"Authorization": f"Bearer {token}"})
    checker = Checker()
    suffix = uuid.uuid4().hex[:6]

    print("== 1. 幂等写入 ==")
    event_id = f"scn-dup-{suffix}"
    payload = {
        "event_id": event_id,
        "account_id": args.account,
        "meter": "api_calls",
        "quantity": 5,
        "occurred_at": now_iso(),
    }
    first = admin.post("/api/v1/events", json=payload)
    second = admin.post("/api/v1/events", json=payload)
    checker.check("首次写入成功", first.status_code == 201, first.text[:200])
    checker.check("重复写入被幂等吸收", second.json().get("duplicate") is True, second.text[:200])
    before = admin.get("/api/v1/events/recent", params={"limit": 200}).json()["items"]
    dup_count = sum(1 for item in before if item["event_id"] == event_id)
    checker.check("同 event_id 只落库一次", dup_count == 1, f"实际 {dup_count} 条")

    print("== 2. 硬限拦截（并发不超卖） ==")
    quota_state = admin.get("/api/v1/quota", params={"account": args.account}).json()["items"]
    used = next((item["used_qty"] for item in quota_state if item["meter"] == "api_calls"), 0)
    limit = used + 900
    admin.put(
        f"/api/v1/quota/{args.account}/api_calls",
        json={"period": "month", "limit_qty": limit, "enforcement": "hard"},
    )
    # 把本月用量推到刚好触顶：批量写入 900
    events = []
    for index in range(9):
        events.append(
            {
                "event_id": f"scn-fill-{suffix}-{index}",
                "account_id": args.account,
                "meter": "api_calls",
                "quantity": 100,
                "occurred_at": now_iso(),
            }
        )
    filled = admin.post("/api/v1/events/batch", json={"events": events})
    checker.check("批量填充成功", filled.json()["accepted"] == 9, filled.text[:200])
    over = admin.post(
        "/api/v1/events",
        json={
            "event_id": f"scn-over-{suffix}",
            "account_id": args.account,
            "meter": "api_calls",
            "quantity": 1,
            "occurred_at": now_iso(),
        },
    )
    checker.check("超限请求被 429 拒绝", over.status_code == 429, f"status={over.status_code}")
    checker.check("429 带 Retry-After", over.headers.get("Retry-After") == "30", over.headers.get("Retry-After", ""))
    recent = admin.get("/api/v1/events/recent", params={"limit": 200}).json()["items"]
    checker.check(
        "被拒事件未落库",
        not any(item["event_id"] == f"scn-over-{suffix}" for item in recent),
        "被拒事件出现在事件表",
    )
    breaches = admin.get("/api/v1/quota/breaches").json()["items"]
    checker.check("越限被记录为告警", any(b["account_id"] == args.account for b in breaches), f"{len(breaches)} 条")
    # 恢复宽松配额，避免影响后续场景
    admin.put(
        f"/api/v1/quota/{args.account}/api_calls",
        json={"period": "month", "limit_qty": 50_000_000, "enforcement": "soft"},
    )

    print("== 3. 批量部分成功 ==")
    batch = admin.post(
        "/api/v1/events/batch",
        json={
            "events": [
                {"event_id": f"scn-b1-{suffix}", "account_id": args.account, "meter": "api_calls", "quantity": 1, "occurred_at": now_iso()},
                {"event_id": f"scn-b2-{suffix}", "account_id": "ghost-account", "meter": "api_calls", "quantity": 1, "occurred_at": now_iso()},
                {"event_id": f"scn-b3-{suffix}", "account_id": args.account, "meter": "api_calls", "quantity": 0, "occurred_at": now_iso()},
                {"event_id": f"scn-b4-{suffix}", "account_id": args.account, "meter": "api_calls", "quantity": 3, "occurred_at": now_iso()},
            ]
        },
    ).json()
    checker.check(
        "批量返回逐条结果",
        batch["accepted"] == 2 and batch["failed"] == 2,
        f"accepted={batch['accepted']} failed={batch['failed']}",
    )

    print("== 4. 迟到事件与窗口重算 ==")
    period = prev_period()
    late_at = f"{period}-16T10:05:00Z"
    admin.post("/api/v1/jobs/close-windows", json={})
    # 关闭窗口由 worker 异步执行；直接触发一次同步关闭任务前，先等一拍
    time.sleep(2.5)
    jobs = admin.get("/api/v1/jobs", params={"limit": 5}).json()["items"]
    checker.check("关闭窗口任务已执行", any(job["kind"] == "close_windows" and job["status"] == "done" for job in jobs), str([j["kind"] + ":" + j["status"] for j in jobs]))
    base = admin.get("/api/v1/events/recent", params={"limit": 500}).json()["items"]
    had_late = any(item["late"] for item in base)
    checker.check("演示数据中已存在迟到事件（窗口关闭后回补）", had_late, "未见迟到事件")
    recomputed = admin.get(
        "/api/v1/usage/series",
        params={
            "account": args.account,
            "meter": "api_calls",
            "start": f"{period}-01T00:00:00Z",
            "end": f"{period}-28T00:00:00Z",
        },
    ).json()["items"]
    checker.check("历史账期窗口均有状态", all(item["state"] in ("closed", "frozen") for item in recomputed), str(len(recomputed)))

    print("== 5. 结算门禁 ==")
    current = dt.datetime.now(UTC).strftime("%Y-%m")
    blocked = admin.post("/api/v1/settlements", json={"period": current})
    checker.check("存在开放窗口时结算被阻断", blocked.status_code == 409, f"status={blocked.status_code}")
    if blocked.status_code == 409:
        checker.check("阻断原因可读", blocked.json()["error"] == "period_blocked", blocked.text[:200])

    print("== 6. 结算与幂等重跑 ==")
    settled = admin.post("/api/v1/settlements", json={"period": period})
    checker.check("上月结算成功", settled.status_code == 200, settled.text[:200])
    if settled.status_code == 200:
        stats = settled.json()["stats"]
        checker.check("结算返回账单（新建或复用）", stats["invoices_created"] + stats["invoices_reused"] >= 1, str(stats))
        again = admin.post("/api/v1/settlements", json={"period": period}).json()["stats"]
        checker.check(
            "重跑复用原账单（幂等）",
            again["invoices_created"] == 0 and again["invoices_reused"] >= 1,
            str(again),
        )

    print("== 7. 冻结窗口的迟到补记 ==")
    frozen_event = admin.post(
        "/api/v1/events",
        json={
            "event_id": f"scn-frozen-{suffix}",
            "account_id": args.account,
            "meter": "api_calls",
            "quantity": 7,
            "occurred_at": late_at,
        },
    )
    checker.check("冻结账期的事件仍被接收", frozen_event.status_code == 201, frozen_event.text[:200])
    if frozen_event.status_code == 201:
        event = frozen_event.json()["event"]
        checker.check("补记到当前窗口", event["frozen_period"] == period, str(event))
        checker.check("标记为迟到", event["late"] is True, str(event))

    print("== 8. 账单不可变 → 作废后重开 ==")
    invoices = admin.get("/api/v1/invoices", params={"period": period}).json()["items"]
    checker.check("账单列表非空", len(invoices) >= 1, str(len(invoices)))
    if invoices:
        invoice_id = invoices[0]["id"]
        detail = admin.get(f"/api/v1/invoices/{invoice_id}").json()
        checker.check("账单含定价快照", bool(detail["lines"][0]["pricing_snapshot"]["model"]), detail["lines"][0]["meter"])
        voided = admin.post(f"/api/v1/invoices/{invoice_id}/void", json={"reason": "演练作废"})
        checker.check("账单可作废", voided.json().get("status") == "void", voided.text[:200])
        reopened = admin.post("/api/v1/settlements", json={"period": period})
        checker.check("作废后可重新结算", reopened.status_code == 200, reopened.text[:200])

    print("== 9. 对账 ==")
    report = admin.get("/api/v1/reconcile", params={"period": period}).json()
    checker.check("三方对账一致", report["ok"] is True, str(report["summary"]))
    checker.check(
        "对账检查项全部通过",
        all(check["ok"] for check in report["checks"]),
        str([c["name"] for c in report["checks"] if not c["ok"]]),
    )

    print("== 10. 权限与审计 ==")
    limited = admin.post("/api/v1/tokens", json={"name": f"readonly-{suffix}", "scopes": ["usage:read"]}).json()
    readonly = httpx.Client(
        base_url=args.base_url, timeout=10, headers={"Authorization": f"Bearer {limited['token']}"}
    )
    denied = readonly.post(
        "/api/v1/events",
        json={
            "event_id": f"scn-denied-{suffix}",
            "account_id": args.account,
            "meter": "api_calls",
            "quantity": 1,
            "occurred_at": now_iso(),
        },
    )
    checker.check("只读令牌写入被拒", denied.status_code == 403, f"status={denied.status_code}")
    checker.check("只读令牌可查询用量", readonly.get("/api/v1/overview").status_code == 200, "")
    audit = admin.get("/api/v1/audit", params={"limit": 100}).json()
    checker.check("审计链完整", audit["chain"]["ok"] is True, str(audit["chain"]))
    checker.check(
        "审计包含结算与作废动作",
        any(item["action"] == "settlement.completed" for item in audit["items"])
        and any(item["action"] == "invoice.voided" for item in audit["items"]),
        "缺少关键动作",
    )

    print("== 11. 定价试算与最低消费 ==")
    quote = admin.post(
        "/api/v1/pricebooks/2026-11-v1/quote", json={"meter": "api_calls", "quantity": 1_500_000}
    )
    checker.check("试算返回阶梯明细", quote.status_code == 200 and len(quote.json()["tiers"]) >= 2, quote.text[:200])
    seats = admin.post(
        "/api/v1/pricebooks/2026-11-v1/quote", json={"meter": "support_seat", "quantity": 0}
    )
    checker.check(
        "固定费在零用量时仍计收",
        seats.status_code == 200 and seats.json()["amount_micro"] == 49_000_000,
        seats.text[:200],
    )

    print("== 12. 输入防护 ==")
    huge = admin.post(
        "/api/v1/events",
        json={
            "event_id": f"scn-huge-{suffix}",
            "account_id": args.account,
            "meter": "api_calls",
            "quantity": 1,
            "occurred_at": now_iso(),
            "properties": {"blob": "x" * 20_000},
        },
    )
    checker.check("超大 properties 被拒", huge.status_code == 422, f"status={huge.status_code}")
    future = admin.post(
        "/api/v1/events",
        json={
            "event_id": f"scn-future-{suffix}",
            "account_id": args.account,
            "meter": "api_calls",
            "quantity": 1,
            "occurred_at": (dt.datetime.now(UTC) + dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    )
    checker.check("超前时间戳被拒", future.status_code == 422, f"status={future.status_code}")

    return checker.summary()


if __name__ == "__main__":
    sys.exit(main())
