"""Simulated users against a coordinator (S8.1): is the fair queue fair under load?

Heavy users keep `--heavy-inflight` requests going at all times; light users send one request every
`--light-every` seconds. Each request streams /v1/chat/completions with the user's application key; its wait is
the time until the first chunk (sent when the request starts), its total the time to [DONE]. Afterwards it
prints, per user and per kind: completed requests, refusals (429), failures, and wait p50/p95; and Jain's
fairness index of completed requests among the heavy users (1 is perfectly even).

    python experiments/load/simulate_users.py --base https://127.0.0.1:8765 --keys keys.txt --heavy 2 --seconds 60

`keys.txt` has one application key per line (one per user). Synthetic prompts only.
"""
import argparse
import asyncio
import json
import math
import statistics
import time

import httpx


def pct(values: list[float], q: float) -> float | None:
    v = sorted(values)
    return round(v[min(len(v) - 1, max(0, math.ceil(q / 100 * len(v)) - 1))], 3) if v else None


def jain(xs: list[float]) -> float | None:
    """Jain's fairness index: 1 when every value is equal, 1/n when one gets everything."""
    if not xs or not any(xs):
        return None
    return round(sum(xs) ** 2 / (len(xs) * sum(x * x for x in xs)), 3)


async def one(c: httpx.AsyncClient, key: str, tokens: int, out: dict) -> None:
    t0 = time.perf_counter()
    body = {"model": "group-default", "stream": True, "max_tokens": tokens,
            "messages": [{"role": "user", "content": "Count to twenty."}]}
    try:
        async with c.stream("POST", "/v1/chat/completions", json=body,
                            headers={"Authorization": f"Bearer {key}"}) as r:
            if r.status_code == 429:
                out["refused"] += 1
                await r.aread()
                return
            if r.status_code != 200:
                out["failed"] += 1
                await r.aread()
                return
            started = None
            async for line in r.aiter_lines():
                if not line.startswith("data: "):
                    continue
                if line == "data: [DONE]":
                    out["completed"] += 1
                    out["waits"].append(started - t0 if started else time.perf_counter() - t0)
                    out["totals"].append(time.perf_counter() - t0)
                    return
                chunk = json.loads(line[6:])
                if "error" in chunk:
                    out["failed"] += 1
                    return
                started = started or time.perf_counter()
    except httpx.HTTPError:
        out["failed"] += 1


async def heavy(c, key, seconds, inflight, tokens, out):
    deadline = time.monotonic() + seconds

    async def lane():
        while time.monotonic() < deadline:
            await one(c, key, tokens, out)
    await asyncio.gather(*(lane() for _ in range(inflight)))


async def light(c, key, seconds, every, tokens, out, offset):
    await asyncio.sleep(offset)
    deadline = time.monotonic() + seconds
    tasks = []
    while time.monotonic() < deadline:
        tasks.append(asyncio.create_task(one(c, key, tokens, out)))
        await asyncio.sleep(every)
    await asyncio.gather(*tasks)


async def simulate(base: str, keys: list[str], n_heavy: int, seconds: float, heavy_inflight: int = 2,
                   light_every: float = 1.5, tokens: int = 16, verify=True) -> dict:
    users = [{"kind": "heavy" if i < n_heavy else "light", "completed": 0, "refused": 0, "failed": 0,
              "waits": [], "totals": []} for i in range(len(keys))]
    async with httpx.AsyncClient(base_url=base, timeout=300, verify=verify,
                                 limits=httpx.Limits(max_connections=200)) as c:
        n_light = max(1, len(keys) - n_heavy)
        await asyncio.gather(*(
            heavy(c, k, seconds, heavy_inflight, tokens, u) if u["kind"] == "heavy"
            else light(c, k, seconds, light_every, tokens, u, offset=light_every * i / n_light)
            for i, (k, u) in enumerate(zip(keys, users))))
    report = {"users": []}
    for kind in ("heavy", "light"):
        us = [u for u in users if u["kind"] == kind]
        waits = [w for u in us for w in u["waits"]]
        report[kind] = {"users": len(us), "completed": sum(u["completed"] for u in us),
                        "refused": sum(u["refused"] for u in us), "failed": sum(u["failed"] for u in us),
                        "wait_p50_s": pct(waits, 50), "wait_p95_s": pct(waits, 95),
                        "wait_median_per_user_s": [round(statistics.median(u["waits"]), 3) if u["waits"] else None
                                                   for u in us]}
    report["jain_heavy"] = jain([u["completed"] for u in users if u["kind"] == "heavy"])
    report["users"] = [{k: v for k, v in u.items() if k not in ("waits", "totals")} for u in users]
    return report


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--keys", required=True, help="file with one application key per line")
    ap.add_argument("--heavy", type=int, default=2)
    ap.add_argument("--seconds", type=float, default=60)
    ap.add_argument("--heavy-inflight", type=int, default=2)
    ap.add_argument("--light-every", type=float, default=3)
    ap.add_argument("--tokens", type=int, default=32)
    ap.add_argument("--cert", help="the coordinator's certificate, to verify TLS")
    a = ap.parse_args()
    keys = [k.strip() for k in open(a.keys, encoding="utf-8") if k.strip()]
    print(json.dumps(asyncio.run(simulate(a.base, keys, a.heavy, a.seconds, a.heavy_inflight, a.light_every,
                                          a.tokens, verify=a.cert or True)), indent=2))


if __name__ == "__main__":
    main()
