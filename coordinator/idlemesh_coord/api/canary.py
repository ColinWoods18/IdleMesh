"""Scheduled benchmark canaries (S8.6): fixed synthetic prompts run against every ready deployment on a schedule,
recording speed, whether the answer is still right, and whether it still matches its reference.

Each prompt has a known right answer and a check for it (the twenty number words in order, "Paris", a `def` with a
`return`). An empty answer fails its check: a reasoning model can spend a short budget thinking and show
nothing, which once made a canary pass while testing nothing. The budgets leave room for that thinking.

Requests are greedy (temperature 0), yet the exact text still moves over time on a split model: gpt-oss-120b gave
three different right answers to `code` in three days on the same nodes (D-52). So a changed text is recorded,
not alerted; a wrong answer is. A canary runs only on a deployment with nothing else generating: it never takes a
slot from a student, and llama.cpp's output can change slightly when other sequences share the batch.

A **reference** is kept per setup: model, prompt, route, backend digest and the nodes serving it. The first run
on a new setup becomes its reference, so a deliberate llama.cpp upgrade or a move to other nodes starts afresh
instead of alerting; an administrator can also reset the references. Only a right answer becomes a reference, and
a stored reference that fails its prompt's check is replaced. Later runs are compared with it:

- `wrong`: the answer fails its check.
- `drift`: the answer passes its check but its text differs from the reference. Recorded, with the text, not alerted.
- `slow`: tokens per second below `canary_slow_ratio` of the median of the setup's recent good runs (needs
  `canary_min_runs` of them first).
- `ok`, `failed` (the deployment errored), `skipped` (busy all pass).

`wrong` and `slow` are regressions: logged with CANARY_REGRESSION and raised as alerts (S8.7). Prompts are
synthetic, so the text of a `wrong` or `drift` run is stored for diagnosis.
"""
import asyncio
import hashlib
import json
import logging
import re
import statistics
import time

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool

from .. import obs
from ..runtime.base import Generation, RuntimeFailure
from ..security import new_id
from ..store import iso, now
from .auth import current, require_admin, require_group, require_metrics
from .errors import ApiError

log = logging.getLogger("idlemesh_coord.canary")

NUMBER_WORDS = ("one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen"
                " seventeen eighteen nineteen twenty").split()


def counts_to_twenty(text: str) -> bool:
    words = iter(re.findall(r"[a-z]+", text.lower()))
    return all(n in words for n in NUMBER_WORDS)  # in order: `in` on an iterator consumes it


def names_paris(text: str) -> bool:
    return "paris" in text.lower()


def defines_square(text: str) -> bool:
    return bool(re.search(r"\bdef\s+square\s*\(", text)) and "return" in text


# Fixed, synthetic, and short, each with a check of its answer. Budgets: gpt-oss-120b used 127, 47 and 59 tokens
# in all, thinking included (2026-12-24); a model without hidden thinking stops early and pays nothing for them.
GOLDEN = (
    {"id": "count", "max_tokens": 256, "check": counts_to_twenty,
     "messages": [{"role": "user", "content": "Count from one to twenty in words, separated by commas."}]},
    {"id": "capital", "max_tokens": 128, "check": names_paris,
     "messages": [{"role": "user", "content": "What is the capital of France? Answer in one sentence."}]},
    {"id": "code", "max_tokens": 192, "check": defines_square,
     "messages": [{"role": "user", "content": "Write a Python function named square that returns the square of a"
                                              " number. Reply with only the code."}]},
)
REGRESSIONS = ("wrong", "slow")


def init(app) -> None:
    app.state.canary = {"task": None, "next_run": time.monotonic() + app.state.settings.canary_every_s}


def maybe_run(app) -> None:
    """Called from the liveness monitor every second: start a pass when one is due, never two at once."""
    state, every = app.state.canary, app.state.settings.canary_every_s
    if every <= 0 or time.monotonic() < state["next_run"] or (state["task"] and not state["task"].done()):
        return
    state["next_run"] = time.monotonic() + every
    start(app, None)


def start(app, group_id: str | None):
    async def guarded():
        try:
            return await run_pass(app, group_id)
        except Exception:  # noqa: BLE001 - a canary pass must never stop the coordinator
            log.exception("canary pass failed", extra={"error_code": "INTERNAL"})
            return []
    task = asyncio.get_running_loop().create_task(guarded())
    app.state.canary["task"] = task
    return task


def setup_key(app, served) -> str:
    nodes = sorted(st["device_id"] for st in served.placement.get("stages", []))
    digest = getattr(app.state.scheduler.runtime_for(served.placement), "backend_digest", None)
    return json.dumps([served.model, served.route, digest, nodes])


async def run_pass(app, group_id: str | None) -> list[dict]:
    """One canary of each golden prompt on every ready deployment (of one group, or all). Returns the rows."""
    sched = app.state.scheduler
    out = []
    for gid, g in list(sched.groups.items()):
        if group_id and gid != group_id:
            continue
        for served in list(g.deployments.values()):
            for prompt in GOLDEN:
                out.append(await _one(app, gid, g, served, prompt))
    return out


async def _one(app, gid: str, g, served, prompt: dict) -> dict:
    sched, settings = app.state.scheduler, app.state.settings
    cid = new_id("canary")
    # Wait briefly for the deployment to be idle; skip it this pass if it stays busy.
    until = time.perf_counter() + settings.canary_wait_s
    while (served.running or served.yielding is not None) and time.perf_counter() < until:
        await asyncio.sleep(0.2)
    if served.deployment_id not in g.deployments:
        return _record(app, gid, served, prompt, "failed", error="the deployment went away")
    if served.running or served.yielding is not None:
        return _record(app, gid, served, prompt, "skipped", error="busy")
    try:
        served.ledger.reserve(cid, {d: b // served.slots for d, b in served.placement["reservation_bytes"].items()})
    except Exception:  # noqa: BLE001 - no room right now: same as busy
        return _record(app, gid, served, prompt, "skipped", error="no reserved memory free")
    served.running.add(cid)  # holds a slot, so the scheduler starts nothing else here meanwhile
    runtime = sched.runtime_for(served.placement)
    result, pieces = Generation(), []
    t0 = time.perf_counter()
    stamps: list[float] = []

    async def generate():  # never reuses a cache: the same work each run, or neither text nor speed compares
        async for piece in runtime.generate_stream(served.deployment_id, prompt["messages"], prompt["max_tokens"],
                                                   0, asyncio.Event(), result, reuse=False):
            stamps.append(time.perf_counter())
            pieces.append(piece)
    try:
        await asyncio.wait_for(generate(), timeout=settings.canary_timeout_s)
    except asyncio.TimeoutError:
        return _record(app, gid, served, prompt, "failed", error=f"no reply within {settings.canary_timeout_s:g} s")
    except RuntimeFailure as e:
        return _record(app, gid, served, prompt, "failed", error=f"{e.code}: {e.message}")
    except Exception as e:  # noqa: BLE001 - recorded, never raised into the monitor
        return _record(app, gid, served, prompt, "failed", error=f"{type(e).__name__}: {e}")
    finally:
        served.running.discard(cid)
        served.ledger.release(cid)
        sched._wake.set()
    first, last = (stamps[0], stamps[-1]) if stamps else (None, None)
    timings = result.timings or {}
    tps = timings.get("predicted_per_second")
    if not tps and first is not None and last > first and len(pieces) > 1:
        tps = (len(pieces) - 1) / (last - first)
    return _record(app, gid, served, prompt, None, text="".join(pieces), tokens=len(pieces),
                   ttft_ms=round((first - t0) * 1000, 1) if first else None, tps=round(tps, 2) if tps else None)


def _record(app, gid: str, served, prompt: dict, outcome: str | None, text: str = "", tokens: int = 0,
            ttft_ms: float | None = None, tps: float | None = None, error: str | None = None) -> dict:
    store, settings = app.state.store, app.state.settings
    key = setup_key(app, served)
    digest = hashlib.sha256(text.encode()).hexdigest() if outcome is None else None
    ref_hash = ref_tps = None
    with store.tx() as c:
        ref = c.execute("SELECT * FROM canary_refs WHERE group_id = ? AND setup = ? AND prompt_id = ?",
                        (gid, key, prompt["id"])).fetchone()
        if ref is not None and not prompt["check"](ref["output"] or ""):  # taken before its prompt had a check
            c.execute("DELETE FROM canary_refs WHERE group_id = ? AND setup = ? AND prompt_id = ?",
                      (gid, key, prompt["id"]))
            ref = None
        if outcome is None and not prompt["check"](text):
            outcome = "wrong"
        elif outcome is None and ref is None:
            outcome = "reference"
            c.execute("INSERT INTO canary_refs (group_id, setup, prompt_id, model, output_hash, output, ts)"
                      " VALUES (?,?,?,?,?,?,?)", (gid, key, prompt["id"], served.model, digest, text[:2000], iso(now())))
        if outcome is None:
            ref_hash = ref["output_hash"]
            recent = [r[0] for r in c.execute(
                "SELECT tokens_per_s FROM canary_runs WHERE group_id = ? AND setup = ? AND prompt_id = ?"
                " AND outcome IN ('reference', 'ok', 'drift') AND tokens_per_s IS NOT NULL AND ts >= ?"
                " ORDER BY rowid DESC LIMIT ?", (gid, key, prompt["id"], ref["ts"], settings.canary_baseline_runs))]
            ref_tps = statistics.median(recent) if len(recent) >= settings.canary_min_runs else None
            if ref_tps and tps is not None and tps < settings.canary_slow_ratio * ref_tps:
                outcome = "slow"
            elif digest != ref_hash:
                outcome = "drift"
            else:
                outcome = "ok"
        row = {"id": new_id("cnr"), "ts": iso(now()), "group_id": gid, "deployment_id": served.deployment_id,
               "model": served.model, "route": served.route, "setup": key, "prompt_id": prompt["id"],
               "nodes": json.dumps([st["device_id"] for st in served.placement.get("stages", [])]),
               "outcome": outcome, "tokens": tokens, "ttft_ms": ttft_ms, "tokens_per_s": tps,
               "baseline_tokens_per_s": round(ref_tps, 2) if ref_tps else None,
               "output_hash": digest, "matches": None if digest is None or ref_hash is None else int(digest == ref_hash),
               "output": text[:2000] if outcome in ("drift", "wrong") else None, "error": (error or "")[:300] or None}
        c.execute(f"INSERT INTO canary_runs ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                  tuple(row.values()))
    if outcome == "drift":
        obs.log(log, logging.INFO, "canary answer still right, in other words than its reference", model=served.model,
                deployment_id=served.deployment_id, prompt_id=prompt["id"])
    if outcome in REGRESSIONS:
        why = (f"wrong or empty answer to prompt {prompt['id']}" if outcome == "wrong" else
               f"{tps:.1f} tokens/s against a usual {ref_tps:.1f} on prompt {prompt['id']}")
        obs.log(log, logging.WARNING, "canary regression", error_code="CANARY_REGRESSION", outcome=outcome,
                model=served.model, deployment_id=served.deployment_id, prompt_id=prompt["id"], detail=why)
        hook = getattr(app.state, "on_canary_regression", None)
        if hook:
            hook(gid, row, why)
    return row


def summary(app, group_id: str) -> list[dict]:
    """The newest run of each prompt on each ready deployment, with its reference speed."""
    store = app.state.store
    names = {d["id"]: d["name"] for d in store.all("SELECT id, name FROM devices WHERE group_id = ?", (group_id,))}
    # The newest by insertion order: timestamps are to the second, and two passes can share one.
    rows = store.all("SELECT * FROM canary_runs r WHERE group_id = ? AND rowid = (SELECT MAX(rowid) FROM canary_runs"
                     " WHERE group_id = r.group_id AND deployment_id = r.deployment_id AND prompt_id = r.prompt_id)"
                     " ORDER BY model, deployment_id, prompt_id", (group_id,))
    return [{"ts": r["ts"], "model": r["model"], "route": r["route"], "deployment_id": r["deployment_id"],
             "prompt_id": r["prompt_id"], "outcome": r["outcome"], "tokens_per_s": r["tokens_per_s"],
             "baseline_tokens_per_s": r["baseline_tokens_per_s"], "ttft_ms": r["ttft_ms"],
             "nodes": ", ".join(names.get(n, n) for n in json.loads(r["nodes"] or "[]")), "error": r["error"]}
            for r in rows]


def runs(app, group_id: str, start: str, end: str, limit: int) -> list[dict]:
    return [{k: r[k] for k in ("ts", "model", "route", "deployment_id", "prompt_id", "outcome", "tokens",
                               "ttft_ms", "tokens_per_s", "baseline_tokens_per_s", "matches", "output", "error")}
            for r in app.state.store.all("SELECT * FROM canary_runs WHERE group_id = ? AND ts >= ? AND ts <= ?"
                                         " ORDER BY ts DESC LIMIT ?", (group_id, start, end, limit))]


def register(app: FastAPI) -> None:
    from .metrics import _range

    @app.post("/api/v1/groups/{group_id}/canaries/run", tags=["metrics"])
    async def canary_run(group_id: str, request: Request, p=Depends(current)):
        """Run the canaries on this group's deployments now and return the results (S8.6). Administrators only."""
        require_group(p, group_id)
        require_admin(p)
        task = request.app.state.canary["task"]
        if task and not task.done():
            raise ApiError(409, "CANARY_BUSY", "A canary pass is already running. Try again when it ends.", True)
        return {"runs": await start(request.app, group_id)}

    @app.delete("/api/v1/groups/{group_id}/canaries/references", tags=["metrics"])
    async def canary_reset(group_id: str, request: Request, model: str | None = None, p=Depends(current)):
        """Forget the reference outputs (all, or one model's): the next run of each setup becomes its reference.
        For after a deliberate change that alters output, such as a new llama.cpp build with the same digest."""
        require_group(p, group_id)
        require_admin(p)
        with request.app.state.store.tx() as c:
            n = c.execute("DELETE FROM canary_refs WHERE group_id = ?" + (" AND model = ?" if model else ""),
                          (group_id, model) if model else (group_id,)).rowcount
            request.app.state.store.audit(c, group_id, p.member_id, "canary.references_reset", model or "*", str(n))
        return {"removed": n}

    @app.get("/api/v1/metrics/canaries", tags=["metrics"])
    async def metrics_canaries(request: Request, p=Depends(current)):
        """The newest canary of each prompt on each deployment (S8.6)."""
        require_metrics(p)
        return await run_in_threadpool(summary, request.app, p.group_id)

    @app.get("/api/v1/metrics/canary-runs", tags=["metrics"])
    async def metrics_canary_runs(request: Request, p=Depends(current), from_ms: int | None = None,
                                  to_ms: int | None = None, hours: float = 24 * 7, limit: int = 500):
        """Canary runs, newest first, with drifted output kept for diagnosis (S8.6)."""
        require_metrics(p)
        start_, end = _range(from_ms, to_ms, hours)
        return await run_in_threadpool(runs, request.app, p.group_id, start_, end, min(max(limit, 1), 5000))
