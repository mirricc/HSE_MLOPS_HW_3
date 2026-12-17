from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from pathlib import Path

import httpx

import os
APP_URL = os.getenv("APP_URL", "http://localhost:8000")
CONFIG_NAME = os.getenv("CONFIG") or "candidate"
ARTIFACTS = Path("artifacts")
ARTIFACTS.mkdir(exist_ok=True)

PROMPTS = [
    "Можно загрузить 800 МиБ на Team?",
    "Сколько дней хранится корзина?",
    "Что с сервисом upload в eu?",
    "Какой у меня тариф?",
    "Можно ли делиться публичными ссылками в Aurora?",
]


async def one_request(client: httpx.AsyncClient, prompt: str, user_id: str) -> dict:
    t0 = time.perf_counter()
    try:
        r = await client.post(
            f"{APP_URL}/chat",
            json={"user_id": user_id, "session": f"load-{time.time_ns()}",
                  "text": prompt},
            timeout=120.0,
        )
        dt = time.perf_counter() - t0
        return {"ok": r.status_code == 200, "latency": dt, "status": r.status_code}
    except Exception as e:
        dt = time.perf_counter() - t0
        return {"ok": False, "latency": dt, "error": str(e)}


async def run_level(concurrency: int, total: int) -> dict:
    users = ["alice", "anton", "olga", "boris"]
    sem = asyncio.Semaphore(concurrency)
    results: list[dict] = []

    async with httpx.AsyncClient() as client:
        async def worker(i: int):
            async with sem:
                prompt = PROMPTS[i % len(PROMPTS)]
                user = users[i % len(users)]
                r = await one_request(client, prompt, user)
                results.append(r)

        t0 = time.perf_counter()
        await asyncio.gather(*(worker(i) for i in range(total)))
        duration = time.perf_counter() - t0

    latencies = [r["latency"] for r in results if r["ok"]]
    errors = sum(1 for r in results if not r["ok"])
    latencies.sort()
    p50 = latencies[len(latencies) // 2] if latencies else 0
    p95 = latencies[int(len(latencies) * 0.95)] if latencies else 0
    return {
        "config": CONFIG_NAME,
        "concurrency": concurrency,
        "total": total,
        "duration_s": round(duration, 2),
        "rps": round(total / duration, 3) if duration else 0,
        "ok": len(latencies),
        "errors": errors,
        "error_rate": round(errors / total, 4),
        "latency_p50_s": round(p50, 3),
        "latency_p95_s": round(p95, 3),
    }


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--total", type=int, default=12,
                    help="запросов на уровень (по умолчанию 12)")
    ap.add_argument("--concurrency", type=int, default=None,
                    help="уровень параллелизма (по умолчанию 1,4,8)")
    args = ap.parse_args()

    levels = (args.concurrency,) if args.concurrency else (1, 4, 8)
    summary = []
    for c in levels:
        print(f"\n=== concurrency={c}, total={args.total} ===")
        r = await run_level(c, args.total)
        print(json.dumps(r, indent=2))
        summary.append(r)

    out_name = os.getenv("OUT_NAME") or "load_test.json"
    (ARTIFACTS / out_name).write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\nsaved -> {ARTIFACTS / out_name}")


if __name__ == "__main__":
    asyncio.run(main())