"""基础压测：单条摄入、批量摄入、用量查询与定价试算。

用法：
    python scripts/bench.py --base-url http://127.0.0.1:8080 --token-file data/demo.token --total 2000 --concurrency 8

注意：压测前把服务端限流阈值调高，否则会被自身令牌桶打成 429。
"""

from __future__ import annotations

import argparse
import datetime as dt
import statistics
import threading
import time
import uuid
from pathlib import Path

import httpx

UTC = dt.timezone.utc


def percentile(samples: list[float], q: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return ordered[index]


def run_load(name: str, base_url: str, token: str, total: int, concurrency: int, make_request) -> dict:
    clients = [httpx.Client(base_url=base_url, timeout=30, headers={"Authorization": f"Bearer {token}"}) for _ in range(concurrency)]
    latencies: list[float] = []
    errors: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(concurrency)
    per_thread = total // concurrency

    def worker(index: int) -> None:
        client = clients[index]
        local: list[float] = []
        local_errors: list[str] = []
        barrier.wait()
        for item in range(per_thread):
            started = time.perf_counter()
            try:
                response = make_request(client, index, item)
                if response.status_code >= 400:
                    local_errors.append(f"{response.status_code}: {response.text[:120]}")
            except Exception as exc:  # noqa: BLE001
                local_errors.append(str(exc))
            local.append((time.perf_counter() - started) * 1000)
        with lock:
            latencies.extend(local)
            errors.extend(local_errors)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(concurrency)]
    started = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    elapsed = time.perf_counter() - started
    ok = len(latencies) - len(errors)
    result = {
        "name": name,
        "requests": len(latencies),
        "ok": ok,
        "errors": len(errors),
        "rps": round(len(latencies) / elapsed, 1) if elapsed else 0,
        "p50_ms": round(statistics.median(latencies), 2) if latencies else 0,
        "p95_ms": round(percentile(latencies, 0.95), 2),
        "p99_ms": round(percentile(latencies, 0.99), 2),
        "sample_error": errors[0] if errors else None,
    }
    for client in clients:
        client.close()
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--token-file", default="data/demo.token")
    parser.add_argument("--account", default="acme")
    parser.add_argument("--total", type=int, default=2000)
    parser.add_argument("--concurrency", type=int, default=8)
    args = parser.parse_args()

    token = Path(args.token_file).read_text(encoding="utf-8").strip()
    tag = uuid.uuid4().hex[:6]
    now = dt.datetime.now(UTC).replace(microsecond=0)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    def single(client: httpx.Client, thread: int, item: int):
        return client.post(
            "/api/v1/events",
            json={
                "event_id": f"bench-{tag}-{thread}-{item}",
                "account_id": args.account,
                "meter": "storage_gb_hour",
                "quantity": 1 + (item % 30),
                "occurred_at": stamp,
            },
        )

    def batch(client: httpx.Client, thread: int, item: int):
        payload = {
            "events": [
                {
                    "event_id": f"benchb-{tag}-{thread}-{item}-{n}",
                    "account_id": args.account,
                    "meter": "storage_gb_hour",
                    "quantity": 1 + (n % 20),
                    "occurred_at": stamp,
                }
                for n in range(100)
            ]
        }
        return client.post("/api/v1/events/batch", json=payload)

    def series(client: httpx.Client, thread: int, item: int):
        return client.get(
            "/api/v1/usage/series",
            params={
                "account": args.account,
                "meter": "storage_gb_hour",
                "start": (now - dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end": (now + dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )

    def quote(client: httpx.Client, thread: int, item: int):
        return client.post(
            "/api/v1/pricebooks/2026-11-v1/quote",
            json={"meter": "api_calls", "quantity": 100_000 + item},
        )

    def overview(client: httpx.Client, thread: int, item: int):
        return client.get("/api/v1/overview")

    scenarios = [
        ("单条事件摄入", args.total, args.concurrency, single),
        ("批量摄入（100 条/请求）", max(20, args.total // 20), max(2, args.concurrency // 2), batch),
        ("用量序列查询", max(100, args.total // 4), args.concurrency, series),
        ("定价试算", max(200, args.total // 2), args.concurrency, quote),
        ("总览聚合", max(100, args.total // 4), args.concurrency, overview),
    ]

    rows = []
    for name, total, concurrency, factory in scenarios:
        print(f"运行：{name}（{total} 请求，并发 {concurrency}）...")
        rows.append(run_load(name, args.base_url, token, total, concurrency, factory))

    print("\n场景                     请求    成功   RPS     p50      p95      p99")
    print("-" * 78)
    for row in rows:
        print(
            f"{row['name']:<22}{row['requests']:>7}{row['ok']:>8}{row['rps']:>8}"
            f"{row['p50_ms']:>9}{row['p95_ms']:>9}{row['p99_ms']:>9}"
        )
        if row["sample_error"]:
            print(f"  样本错误：{row['sample_error']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
