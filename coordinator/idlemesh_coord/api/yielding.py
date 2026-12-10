"""Yield, don't leave (S8.2, D-12, C2).

When a node's owner comes back, its agent drops to the yield level within about a second (the governor), runs
its worker at that small share of the time (S7.8 throttle), and reports at once. The coordinator then:

1. stops starting work on every deployment that uses the node (`Served.yielding`);
2. for each reply it is still generating, compares finishing there slowly (remaining tokens at the throttled
   speed) with moving it to another ready deployment of the model (a fixed cost for re-reading the prompt
   plus the remaining tokens at that deployment's speed), and hands it off when moving is faster (S8.3 path);
3. once nothing runs on it, releases the deployment, so the node's agent stops serving it and frees its
   memory. The memory-pressure kill stays the backstop.

Replies with nowhere to go run on, throttled, for at most `yield_finish_s`. Then a deployment is taken off the owner's
machine anyway: a split is re-planned without it and its replies continue there (D-47; with answers that may take
hours, "finish slowly" would otherwise hold the machine for hours).

If the owner leaves again before the release, the deployment simply takes work again.

**The owner first (D-43, part E).** A returning owner is also a sign the machine may soon be switched off, so a
reply moves whenever another deployment of the model has room, and finishes slowly on the throttled node only when
there is nowhere else. (Until D-43 it moved only when the estimate said moving was faster.)

**Leaving (D-43, part C).** A node that must stop for its power policy (unplugged, or its battery running low)
reports `leaving` and keeps serving for at most `battery_handoff_s` (15 s): every reply on it moves at once, and
nothing new starts there. Replies with nowhere to go yet are tried again at each heartbeat while it leaves.
"""
import logging
import time

from .. import obs

log = logging.getLogger("idlemesh_coord.yielding")

YIELD_REASON = "user_activity"
LEAVING = "leaving"         # D-43: the node stops within leaving_s, whatever happens
MOVE_OVERHEAD_MS = 1500.0     # re-reading the prompt and the streamed text on another deployment
DEFAULT_TOKEN_MS = 50.0
DUTY_BELOW, MIN_DUTY = 0.5, 0.02  # as the agent's throttle (agent/src/throttle.rs)


def duty(level: float) -> float:
    return 1.0 if level >= DUTY_BELOW else max(level, MIN_DUTY)


def _token_ms(served) -> float:
    return float((served.placement.get("latency_budget") or {}).get("per_token_ms") or DEFAULT_TOKEN_MS)


def observe(app, device_id: str, contribution: dict | None) -> None:
    """From each heartbeat: start or end yielding for every deployment that uses this device."""
    reason = (contribution or {}).get("reason")
    yielding = reason in (YIELD_REASON, LEAVING)
    level = float(contribution["level"]) if contribution else 1.0
    sched = app.state.scheduler
    for gid, g in sched.groups.items():
        for served in list(g.deployments.values()):
            if not any(st["device_id"] == device_id for st in served.placement.get("stages", [])):
                continue
            if yielding and served.yielding is None:
                served.yielding, served.yield_level = time.perf_counter(), level
                obs.log(log, logging.INFO, "deployment leaving: its node must stop" if reason == LEAVING
                        else "deployment yielding to a node's owner", deployment_id=served.deployment_id,
                        device=device_id, contribution_level=level, running=len(served.running),
                        leaving_s=(contribution or {}).get("leaving_s"))
                decide(app, gid, g, served)
            elif yielding:
                decide(app, gid, g, served)  # a reply with nowhere to go before may have somewhere now
            elif not yielding and served.yielding is not None:
                obs.log(log, logging.INFO, "yield over: the owner left before the release",
                        deployment_id=served.deployment_id, device=device_id,
                        yielded_s=round(time.perf_counter() - served.yielding, 1))
                served.yielding = None
                sched._wake.set()


def decide(app, gid: str, g, served) -> list[str]:
    """Hand off each running reply that another deployment of the model has room for (D-43: the owner first).
    Returns the requests moved."""
    sched, store = app.state.scheduler, app.state.store
    moved = []
    for rid in list(served.running):
        if rid in g.moving:
            continue
        req = store.one("SELECT max_output_tokens FROM requests WHERE id = ?", (rid,))
        ch = sched.channels.get(rid)
        streamed = sum(e["type"] == "token" for e in ch.events) if ch else 0
        remaining = max(0, (req["max_output_tokens"] if req else 0) - streamed)
        slow_ms = remaining * _token_ms(served) / duty(served.yield_level)
        targets = [s for s in g.serving_model(served.model) if s is not served and s.free()]
        if not targets:
            obs.log(log, logging.INFO, "finishing here: no other deployment is free", request_id=rid,
                    deployment_id=served.deployment_id, est_s=round(slow_ms / 1000, 1))
            continue
        best = min(targets, key=_token_ms)
        move_ms = MOVE_OVERHEAD_MS + remaining * _token_ms(best)
        if sched.handoff(gid, rid, f"yielding (leaving, or its owner back): here about {slow_ms / 1000:.0f} s, "
                                   f"elsewhere about {move_ms / 1000:.0f} s"):
            moved.append(rid)
    return moved


async def advance(app) -> None:
    """From the liveness monitor: release each yielding deployment once nothing runs on it, or once its replies have
    had `yield_finish_s` (D-47)."""
    from .app import mark_unavailable  # local import avoids a cycle
    for gid, g in list(app.state.scheduler.groups.items()):
        for served in list(g.deployments.values()):
            if served.yielding is not None and not served.running:
                waited = time.perf_counter() - served.yielding
                await mark_unavailable(app, gid, served.deployment_id, "released: its node is yielding to its owner",
                                       kind="yield", state="released", yield_ms=waited * 1000)
                obs.log(log, logging.INFO, "deployment released to its node's owner",
                        deployment_id=served.deployment_id, after_s=round(waited, 2))
            elif served.yielding is not None:
                waited = time.perf_counter() - served.yielding
                if waited >= app.state.settings.yield_finish_s:
                    obs.log(log, logging.WARNING, "taking a deployment off its owner's machine mid-reply",
                            deployment_id=served.deployment_id, after_s=round(waited, 1), running=len(served.running))
                    await mark_unavailable(app, gid, served.deployment_id,
                                           "drained: its node's owner is back and its replies had nowhere to go",
                                           kind="drained")
