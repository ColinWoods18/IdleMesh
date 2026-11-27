"""S7.7 (D-04 follow-up): llama-server throughput against parallel slots (-np N), on one node and over RPC.

For each N, start llama-server with N slots, send N requests at once, each generating exactly `--tokens` tokens
(ignore_eos), and record the aggregate tokens/s, each request's own tokens/s and its time to first token.

- `node`: llama-server holds the whole model (the replica path, S7.1).
- `rpc`: llama-server holds nothing and every layer is on a loopback rpc-server (-dev RPC0), the split path's
  transport with no network delay. Run it again through netem_relay.py for a link.

    python experiments/batching/np_throughput.py --bin <llama.cpp bin> --model <gguf> --np 1 2 4 8

Synthetic prompts only. Writes experiments/batching/results/np-<timestamp>.json and .md.
"""
import argparse
import asyncio
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

EXE = ".exe" if sys.platform == "win32" else ""
OUT = Path(__file__).resolve().parent / "results"
PROMPT = "Write a short story about a lighthouse keeper who finds a message in a bottle."


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


async def wait_health(base: str, timeout: float = 180) -> None:
    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient() as c:
        while time.monotonic() < deadline:
            try:
                if (await c.get(f"{base}/health")).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.5)
    raise RuntimeError("llama-server did not become ready")


async def one(c: httpx.AsyncClient, base: str, tokens: int) -> dict:
    t0 = time.perf_counter()
    first = None
    n = 0
    async with c.stream("POST", f"{base}/completion", json={
            "prompt": PROMPT, "n_predict": tokens, "ignore_eos": True, "temperature": 0, "stream": True,
            "cache_prompt": False}) as r:
        async for line in r.aiter_lines():
            if not line.startswith("data: "):
                continue
            chunk = json.loads(line[6:])
            if chunk.get("content"):
                n += 1
                first = first or time.perf_counter()
            if chunk.get("stop"):
                timings = chunk.get("timings") or {}
                break
    end = time.perf_counter()
    return {"tokens": timings.get("predicted_n", n), "ttft_ms": round((first - t0) * 1000, 1) if first else None,
            "seconds": round(end - t0, 3), "decode_tps": round(timings.get("predicted_per_second", 0), 2)}


async def round_(base: str, n: int, tokens: int) -> dict:
    async with httpx.AsyncClient(timeout=600) as c:
        await one(c, base, 8)  # warm up
        t0 = time.perf_counter()
        runs = await asyncio.gather(*(one(c, base, tokens) for _ in range(n)))
        wall = time.perf_counter() - t0
    total = sum(r["tokens"] for r in runs)
    return {"np": n, "requests": n, "tokens_each": tokens, "wall_s": round(wall, 3),
            "aggregate_tokens_per_s": round(total / wall, 2),
            "per_request_tokens_per_s_median": round(statistics.median(r["decode_tps"] for r in runs), 2),
            "ttft_ms_median": statistics.median(r["ttft_ms"] for r in runs if r["ttft_ms"] is not None),
            "runs": runs}


def start(cmd: list[str], log: Path) -> subprocess.Popen:
    return subprocess.Popen(cmd, stdout=open(log, "w"), stderr=subprocess.STDOUT)


def run_mode(mode: str, a, n: int, logs: Path) -> dict:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    procs = []
    try:
        server = [str(Path(a.bin) / f"llama-server{EXE}"), "-m", a.model, "--host", "127.0.0.1", "--port", str(port),
                  "-c", str(a.ctx * n), "-np", str(n), "--no-webui", "-fit", "off"]
        if mode == "node":
            server += ["-t", str(a.threads), "-ngl", "999"]
        else:
            rpc_port = free_port()
            procs.append(start([str(Path(a.bin) / f"ggml-rpc-server{EXE}"), "-H", "127.0.0.1", "-p", str(rpc_port),
                                "-d", "CPU", "-t", str(a.threads)], logs / f"rpc-{n}.log"))
            time.sleep(2)
            server += ["--rpc", f"127.0.0.1:{rpc_port}", "-dev", "RPC0", "-ngl", "999", "-t", "1"]
        procs.append(start(server, logs / f"{mode}-{n}.log"))
        asyncio.run(wait_health(base))
        out = asyncio.run(round_(base, n, a.tokens))
        out["mode"] = mode
        return out
    finally:
        for p in reversed(procs):
            p.terminate()
            try:
                p.wait(15)
            except subprocess.TimeoutExpired:
                p.kill()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=os.environ.get("IDLEMESH_LLAMACPP_BIN"))
    ap.add_argument("--model", required=True)
    ap.add_argument("--np", type=int, nargs="+", default=[1, 2, 4, 8])
    ap.add_argument("--modes", nargs="+", default=["node", "rpc"], choices=["node", "rpc"])
    ap.add_argument("--tokens", type=int, default=64)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--ctx", type=int, default=1024, help="context per slot")
    ap.add_argument("--machine", default=platform.node() and "dev PC", help="how to name this machine in results")
    a = ap.parse_args()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    logs = OUT / f"np-{stamp}-logs"
    logs.mkdir(parents=True, exist_ok=True)
    rows = []
    for mode in a.modes:
        for n in a.np:
            r = run_mode(mode, a, n, logs)
            rows.append(r)
            print(f"{mode:<4} np={n:<2} aggregate {r['aggregate_tokens_per_s']:7.2f} tokens/s  per request "
                  f"{r['per_request_tokens_per_s_median']:6.2f} tokens/s  ttft {r['ttft_ms_median']:7.1f} ms",
                  flush=True)
    meta = {"machine": a.machine, "os": platform.platform(), "cpu": platform.processor(), "threads": a.threads,
            "model": Path(a.model).name, "tokens_each": a.tokens, "ctx_per_slot": a.ctx, "utc": stamp}
    (OUT / f"np-{stamp}.json").write_text(json.dumps({"meta": meta, "rounds": rows}, indent=2), encoding="utf-8")
    base = {m: next((r["aggregate_tokens_per_s"] for r in rows if r["mode"] == m and r["np"] == 1), None)
            for m in a.modes}
    md = [f"# -np throughput, {meta['machine']} ({stamp})", "",
          f"{meta['os']}; {a.threads} threads; {meta['model']}; {a.tokens} tokens per request (ignore_eos); "
          f"{a.ctx} context per slot. N requests sent at once to N slots.", "",
          "| Mode | N | Aggregate tokens/s | vs N=1 | Per-request tokens/s | TTFT median (ms) |", "|---|---|---|---|---|---|"]
    for r in rows:
        b = base[r["mode"]]
        md.append(f"| {r['mode']} | {r['np']} | {r['aggregate_tokens_per_s']} | "
                  f"{r['aggregate_tokens_per_s'] / b:.2f}x | {r['per_request_tokens_per_s_median']} | "
                  f"{r['ttft_ms_median']} |" if b else "")
    (OUT / f"np-{stamp}.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"wrote {OUT / f'np-{stamp}.json'}")


if __name__ == "__main__":
    main()
