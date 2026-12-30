"""Fleet scaling (S8.9, D-12): as many nodes active as demand needs, between a minimum and a maximum, with warm
standbys, more of them overnight, and active node-hours tracked.

The unit that scales is a **replica**: a model that fits one node, deployed with `autoscale: true`. A split model
needs all its stages at once, so it does not grow node by node; its recovery capacity is a standby split (S8.4).

Every `fleet_every_s` the scaler works out, for each autoscaled model of a group:

    need = ceil((waiting + running requests for the model) / slots per replica) + warm_standbys, at least 1

and then fits the total into the fleet's bounds: the minimum active nodes (raised by a fleet window, such as
overnight) is shared out among the models, busiest first, and the maximum caps it. Missing replicas are started
at once on the best eligible nodes that serve nothing yet. Replicas beyond the need are released one at a time,
only once the need has stayed lower for `fleet_scale_down_s`, and only a replica that is generating nothing: a
release is a `departures` row of kind `scale_down`, and the node goes back to plain contribution.

**Copies kept (D-43).** Every deployed model also keeps a number of copies: what the administrator deployed
(`kept_copies`: the replicas, or a split and its standby), raised to the fleet's `min_copies` (2 in the busy waking
hours window, 1 otherwise). A copy lost to a departure is restored on the next pass (a loss brings the pass
forward): a replica on another eligible node, a split as a standby on other nodes, or the split itself when none
is left. A split is restored only while no other split of it is loading (deploy, prefetch or reload), and a
reload after a loss withdraws a restore still loading. A failed restore waits before trying again (1 minute,
doubling to 10). Copies above what is kept now (the busy window ended) are released one at a time after
`fleet_scale_down_s`, only when idle: a replica, or a split's standby.

An **active node** is one that a ready deployment of the group runs on (any route). Each pass adds the active
nodes times the time since the last pass to `fleet_usage`, by hour: the node-hours the fleet cost its owners.
"""
import json
import logging
import math
import time
from datetime import datetime

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool

from .. import obs
from ..domain.placement import PlacementPolicy
from ..store import iso, now
from .auth import current, require_admin, require_group, require_metrics
from .errors import ApiError

log = logging.getLogger("idlemesh_coord.fleet")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def init(app) -> None:
    app.state.fleet = {"next": time.monotonic() + app.state.settings.fleet_every_s, "task": None, "last_tick": None,
                       "low_since": {}, "clock": datetime.now, "restoring": {}, "retry_at": {}}


def retry_now(app) -> None:
    """A node came back (D-43): restores that found no room may find it now, so retry them at the next pass."""
    st = getattr(app.state, "fleet", None)
    if st is not None and st["retry_at"]:
        st["retry_at"].clear()
        soon(app)


def soon(app) -> None:
    """Bring the next pass forward to about a second from now: a copy was just lost (D-43)."""
    st = getattr(app.state, "fleet", None)
    if st is not None:
        st["next"] = min(st["next"], time.monotonic() + 1)


def keep(app, group_id: str, model: str, route: str, copies: int, slots: int, member_id: str | None) -> None:
    """Record how many copies of `model` the administrator deployed (D-43)."""
    with app.state.store.tx() as c:
        c.execute("INSERT INTO kept_copies (group_id, model, route, copies, slots, created_by, created_at)"
                  " VALUES (?,?,?,?,?,?,?) ON CONFLICT (group_id, model) DO UPDATE SET route = excluded.route,"
                  " copies = excluded.copies, slots = excluded.slots", (group_id, model, route, copies, slots,
                                                                         member_id, iso(now())))


def maybe_scale(app) -> None:
    """Called from the liveness monitor every second: one pass every fleet_every_s, never two at once."""
    import asyncio
    st = app.state.fleet
    if time.monotonic() < st["next"] or (st["task"] and not st["task"].done()):
        return
    st["next"] = time.monotonic() + app.state.settings.fleet_every_s

    async def guarded():
        try:
            await scale_pass(app)
        except Exception:  # noqa: BLE001 - scaling must never stop the coordinator
            log.exception("fleet scaling pass failed", extra={"error_code": "INTERNAL"})
    st["task"] = asyncio.get_running_loop().create_task(guarded())


# --- bounds -------------------------------------------------------------------------------------------------
def _in_window(w: dict, t: datetime) -> bool:
    """Whether local time `t` falls in a window; an end before the start runs past midnight into the next day."""
    day, hhmm = DAYS[t.weekday()], t.strftime("%H:%M")
    if w["start"] <= w["end"]:
        return day in w["days"] and w["start"] <= hhmm < w["end"]
    if hhmm >= w["start"]:
        return day in w["days"]
    return DAYS[(t.weekday() - 1) % 7] in w["days"] and hhmm < w["end"]


def bounds(app) -> dict:
    """The fleet's minimum and maximum active nodes now, and the window that set them, if any."""
    s = app.state.settings
    lo, hi, window = s.fleet_min_active_nodes, s.fleet_max_active_nodes, None
    copies = s.fleet_min_copies
    t = app.state.fleet["clock"]()
    for w in s.fleet_windows:
        if _in_window(w, t):
            lo = max(lo, w.get("min_active_nodes") or 0)
            hi = min(hi, w["max_active_nodes"]) if w.get("max_active_nodes") else hi
            copies = max(copies, w.get("min_copies") or 0)
            window = w["name"]
    return {"min": min(lo, hi), "max": hi, "warm_standbys": s.fleet_warm_standbys, "window": window,
            "min_copies": copies}


def autoscaled(app, group_id: str) -> dict[str, dict]:
    return {r["model"]: dict(r) for r in app.state.store.all(
        "SELECT * FROM autoscale WHERE group_id = ? ORDER BY created_at", (group_id,))}


def plan_counts(app, group_id: str) -> dict:
    """What each autoscaled model needs and has, fitted into the fleet's bounds."""
    g = app.state.scheduler.group(group_id)
    b = bounds(app)
    models = autoscaled(app, group_id)
    pending = app.state.replica_pending
    rows = {}
    for m, cfg in models.items():
        demand = sum(1 for model in g.models.values() if model == m)
        have = [s for s in g.deployments.values() if s.model == m and s.route == "replica"]
        loading = [d for d, p in pending.items() if p["group_id"] == group_id and p["model"] == m]
        rows[m] = {"model": m, "slots": cfg["slots"], "demand": demand, "ready": len(have), "loading": len(loading),
                   "need": max(1, b["min_copies"], math.ceil(demand / max(1, cfg["slots"])) + b["warm_standbys"])}
    # Other deployments' nodes count towards the fleet but are not scaled here.
    fixed = len({st["device_id"] for s in g.deployments.values() if s.model not in models
                 for st in s.placement.get("stages", [])})
    total = sum(r["need"] for r in rows.values()) + fixed
    busiest = sorted(rows.values(), key=lambda r: -r["demand"])
    i = 0
    while busiest and total < b["min"]:  # the minimum is shared out in turn, busiest models first
        busiest[i % len(busiest)]["need"] += 1
        total += 1
        i += 1
    over = total - b["max"]
    for r in sorted(rows.values(), key=lambda r: r["demand"]):  # the maximum takes from the quietest first
        while over > 0 and r["need"] > 1:
            r["need"] -= 1
            over -= 1
    if over > 0:  # even one replica each is over the maximum: drop the quietest models' last replica
        for r in sorted(rows.values(), key=lambda r: r["demand"]):
            if over > 0 and r["need"] == 1 and not r["demand"]:
                r["need"], over = 0, over - 1
    return {"bounds": b, "fixed_nodes": fixed, "models": list(rows.values())}


# --- the pass -----------------------------------------------------------------------------------------------
async def scale_pass(app) -> list[dict]:
    """One pass over every group: track node-hours, start what is missing, release one surplus replica."""
    actions = []
    _track(app)
    for gid in list(app.state.scheduler.groups):
        actions += await _keep_copies(app, gid)
        if not autoscaled(app, gid):
            continue
        counts = plan_counts(app, gid)
        for r in counts["models"]:
            have = r["ready"] + r["loading"]
            key = (gid, r["model"])
            if r["need"] > have:
                app.state.fleet["low_since"].pop(key, None)
                actions += _scale_up(app, gid, r, r["need"] - have, counts["bounds"])
            elif r["need"] < have:
                since = app.state.fleet["low_since"].setdefault(key, time.monotonic())
                if time.monotonic() - since >= app.state.settings.fleet_scale_down_s:
                    a = await _scale_down(app, gid, r, counts["bounds"])
                    if a:
                        actions.append(a)
                        app.state.fleet["low_since"][key] = time.monotonic()  # one at a time, then wait again
            else:
                app.state.fleet["low_since"].pop(key, None)
    return actions


def kept(app, group_id: str) -> dict[str, dict]:
    return {r["model"]: dict(r) for r in app.state.store.all(
        "SELECT * FROM kept_copies WHERE group_id = ?", (group_id,))}


async def _keep_copies(app, gid: str) -> list[dict]:
    """Restore lost copies of each deployed model, and release copies above what is kept now (D-43). Autoscaled
    models are left to the scaler, which applies min_copies itself."""
    import asyncio
    g = app.state.scheduler.group(gid)
    b = bounds(app)
    scaled = autoscaled(app, gid)
    st = app.state.fleet
    actions = []
    for model, row in kept(app, gid).items():
        if model in scaled:
            continue
        key = (gid, model)
        want = max(row["copies"], b["min_copies"])
        task = st["restoring"].get(key)
        if task is not None and not task.done():
            continue
        if row["route"] == "replica":
            ready = [s for s in g.deployments.values() if s.model == model and s.route == "replica"]
            loading = [d for d, p in app.state.replica_pending.items() if p["group_id"] == gid and p["model"] == model]
            have = len(ready) + len(loading)
        else:
            splits = [s for s in g.deployments.values() if s.model == model and s.route == "split"]
            pending = app.state.prefetch.get(gid)
            have = (len(splits) + (1 if model in g.reloading else 0) + (1 if model in g.deploying else 0)
                    + (1 if pending else 0))
            if have < want and split_loading(app, gid, model):
                continue  # one split load of a model at a time; the next pass restores what is still missing
        r = {"model": model, "slots": row["slots"], "demand": sum(1 for m in g.models.values() if m == model),
             "need": want}
        if have < want:
            st["low_since"].pop(key, None)
            if time.monotonic() < st["retry_at"].get(key, (0, 0))[0]:
                continue
            if row["route"] == "replica":
                started = _scale_up(app, gid, r, want - have, b, action="restore")
                actions += started
                if len(started) < want - have:
                    _backoff(st, key)
                else:
                    st["retry_at"].pop(key, None)
            else:
                primary = [s for s in g.deployments.values() if s.model == model and s.route == "split"]
                from . import standby as standby_mod
                st["restoring"][key] = asyncio.get_running_loop().create_task(
                    _restore_split(app, gid, model, standby=bool(primary), key=key, b=b, r=r))
                standby_mod.track(app, gid, st["restoring"][key])
        elif have > want:
            since = st["low_since"].setdefault(key, time.monotonic())
            if time.monotonic() - since >= app.state.settings.fleet_scale_down_s:
                a = await _release_extra(app, gid, row["route"], r, b)
                if a:
                    actions.append(a)
                    st["low_since"][key] = time.monotonic()
        else:
            st["low_since"].pop(key, None)
    return actions


def split_loading(app, gid: str, model: str) -> bool:
    """Whether a split of `model` is loading now: deployed, prefetched, or reloaded after a loss. A restore must
    wait for it. llama.cpp workers take one connection each, and with no copy ready yet the restore was planned
    as a second primary on the same nodes, so the two loads waited for each other for ever (sim, 2026-12-21)."""
    g = app.state.scheduler.group(gid)
    pending = app.state.prefetch.get(gid)
    return (model in g.reloading or model in g.deploying
            or bool(pending and pending["explanation"]["model"]["name"] == model))


async def withdraw_restore(app, gid: str, model: str) -> None:
    """Cancel the fleet's restore of `model` still loading, so a reload after a loss does not load beside it.
    The next pass restores the copy again, once the reload is done."""
    import asyncio
    st = getattr(app.state, "fleet", None)
    task = st["restoring"].get((gid, model)) if st else None
    if task is None or task.done() or task is asyncio.current_task():
        return
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    obs.log(log, logging.INFO, "restore withdrawn for a reload", model=model)


def _backoff(st: dict, key) -> None:
    wait = min(600.0, 2 * st["retry_at"].get(key, (0, 15.0))[1])  # 30 s, then 60 s, ... up to 10 minutes
    st["retry_at"][key] = (time.monotonic() + wait, wait)


def _last_request(app, gid: str, model: str) -> dict:
    """The options of this model's newest split, so a restored copy is spread over nodes the same way (D-45)."""
    row = app.state.store.one("SELECT placement FROM deployments WHERE group_id = ? AND model = ?"
                              " AND json_extract(placement, '$.route') = 'split'"
                              " ORDER BY created_at DESC, rowid DESC", (gid, model))
    return (json.loads(row["placement"]).get("request") if row else None) or {"model": model}


async def _restore_split(app, gid: str, model: str, standby: bool, key, b: dict, r: dict) -> None:
    from . import standby as standby_mod
    st = app.state.fleet
    try:
        dep = await standby_mod.deploy_split(app, gid, model, _last_request(app, gid, model), standby=standby,
                                             kind="standby" if standby else "restore", t0=time.perf_counter(),
                                             reason=f"keeping {r['need']} copies (window {b['window'] or 'none'})")
    except Exception:  # noqa: BLE001 - a restore must never take the coordinator down
        log.exception("cannot restore a copy", extra={"error_code": "INTERNAL"})
        dep = None
    if dep:
        st["retry_at"].pop(key, None)
        _event(app, gid, model, "restore", dep, None, r, b)
    else:
        _backoff(st, key)


async def _release_extra(app, gid: str, route: str, r: dict, b: dict) -> dict | None:
    """Release one idle copy above what is kept now: a replica, or a split's standby (never the primary)."""
    if route == "replica":
        return await _scale_down(app, gid, r, b)
    from .app import mark_unavailable
    g = app.state.scheduler.group(gid)
    idle = [s for s in g.deployments.values() if s.model == r["model"] and s.placement.get("standby")
            and not s.running]
    if not idle:
        return None
    s = idle[-1]
    ev = _event(app, gid, r["model"], "down", s.deployment_id, None, r, b)
    await mark_unavailable(app, gid, s.deployment_id, f"copies kept: {r['need']} (window {b['window'] or 'none'})",
                           kind="scale_down", state="released")
    return ev


def _busy_nodes(app, group_id: str) -> set[str]:
    g = app.state.scheduler.group(group_id)
    used = {st["device_id"] for s in g.deployments.values() for st in s.placement.get("stages", [])}
    used |= {p["device_id"] for p in app.state.replica_pending.values()}
    return used


def _scale_up(app, gid: str, r: dict, count: int, b: dict, action: str = "up") -> list[dict]:
    from . import netprobe, replicas
    from .app import _availability, _profiles
    store, settings = app.state.store, app.state.settings
    entry = replicas.model_entry(app, gid, r["model"])
    if not entry:
        return []
    model, meta = entry
    room = b["max"] - len(_active_nodes(app, gid, include_loading=True))
    count = min(count, room)
    if count <= 0 or not meta.get("sha256"):
        return []
    busy = _busy_nodes(app, gid)
    profiles = [p for p in _profiles(store, gid, settings, app.state.path_rtt, netprobe.figures(app),
                                     _availability(app), app.state.lost_devices, app.state.switching)
                if p.device_id not in busy]
    caps = {d["id"]: json.loads(d["capabilities"]) for d in store.all(
        "SELECT id, capabilities FROM devices WHERE group_id = ?", (gid,))}
    local = getattr(app.state.runtime, "local_device", None)
    policy = PlacementPolicy(backend_digest=app.state.replica_runtime.backend_digest, local_device=local)

    class Want:  # what the router reads from a deployment request
        route, replicas, require_all, prefetch = "replica", count, False, False
    try:
        _, why, nodes = replicas.route(profiles, caps, model, policy, Want, local)
    except ApiError:
        nodes = []
    out = []
    for node in nodes[:count]:
        try:
            plan_ = replicas.replica_plan(node, model, policy, f"fleet scale-up: {r['demand']} request(s) for "
                                          f"{r['need']} replica(s) of {r['slots']} slot(s)", r["slots"], meta)
        except ApiError:
            continue
        dep = replicas.start(app, gid, model.name, plan_, meta, None)
        out.append(_event(app, gid, r["model"], action, dep, node.device_id, r, b))
    if len(out) < count:
        obs.log(log, logging.INFO, "fleet cannot grow further", model=r["model"], wanted=count, started=len(out),
                reason="no other eligible node" if room > len(out) else "at max_active_nodes")
    return out


async def _scale_down(app, gid: str, r: dict, b: dict) -> dict | None:
    from .app import mark_unavailable
    g = app.state.scheduler.group(gid)
    idle = [s for s in g.deployments.values() if s.model == r["model"] and s.route == "replica" and not s.running
            and s.yielding is None]
    if not idle:
        return None
    s = max(idle, key=lambda s: s.since)  # the newest: the oldest has the warmest caches and the longest record
    node = s.placement["stages"][0]["device_id"]
    ev = _event(app, gid, r["model"], "down", s.deployment_id, node, r, b)
    await mark_unavailable(app, gid, s.deployment_id, f"fleet scale-down: {r['demand']} request(s) need "
                           f"{r['need']} replica(s)", kind="scale_down", state="released")
    return ev


def _event(app, gid, model, action, dep, node, r, b) -> dict:
    row = {"ts": iso(now()), "group_id": gid, "model": model, "action": action, "deployment_id": dep, "node": node,
           "demand": r["demand"], "need": r["need"], "window": b["window"],
           "active_after": len(_active_nodes(app, gid, include_loading=True)) + (-1 if action == "down" else 0)}
    with app.state.store.tx() as c:
        c.execute(f"INSERT INTO fleet_events ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                  tuple(row.values()))
    obs.log(log, logging.INFO, f"fleet scale-{action}", model=model, deployment_id=dep, device=node,
            demand=r["demand"], need=r["need"], window=b["window"])
    return row


def _active_nodes(app, gid: str, include_loading: bool = False) -> set[str]:
    g = app.state.scheduler.group(gid)
    nodes = {st["device_id"] for s in g.deployments.values() for st in s.placement.get("stages", [])}
    if include_loading:
        nodes |= {p["device_id"] for p in app.state.replica_pending.values() if p["group_id"] == gid}
    return nodes


def _track(app) -> None:
    """Add active node-seconds since the last pass to this hour's row, per group."""
    st, t = app.state.fleet, time.monotonic()
    last, st["last_tick"] = st["last_tick"], t
    if last is None:
        return
    dt = min(t - last, 3 * app.state.settings.fleet_every_s)  # a stalled loop does not bill a long gap
    hour = iso(now())[:13] + ":00:00+00:00"
    with app.state.store.tx() as c:
        for gid in list(app.state.scheduler.groups):
            n = len(_active_nodes(app, gid))
            c.execute("INSERT INTO fleet_usage (group_id, hour, node_seconds, peak_active) VALUES (?,?,?,?)"
                      " ON CONFLICT (group_id, hour) DO UPDATE SET node_seconds = node_seconds + excluded.node_seconds,"
                      " peak_active = MAX(peak_active, excluded.peak_active)", (gid, hour, n * dt, n))


# --- API ----------------------------------------------------------------------------------------------------
def enable(app, group_id: str, model: str, slots: int, member_id: str | None) -> None:
    with app.state.store.tx() as c:
        c.execute("INSERT INTO autoscale (group_id, model, slots, created_by, created_at) VALUES (?,?,?,?,?)"
                  " ON CONFLICT (group_id, model) DO UPDATE SET slots = excluded.slots", (group_id, model, slots,
                                                                                         member_id, iso(now())))
        app.state.store.audit(c, group_id, member_id, "fleet.autoscale_on", model)


def status(app, group_id: str) -> dict:
    counts = plan_counts(app, group_id)
    used = app.state.store.one("SELECT SUM(node_seconds) / 3600.0 AS h FROM fleet_usage WHERE group_id = ? AND"
                               " hour >= ?", (group_id, iso(now())[:10] + "T00:00:00+00:00"))
    return {**counts, "active_nodes": len(_active_nodes(app, group_id)),
            "node_hours_today": round(used["h"] or 0, 3)}


def register(app: FastAPI) -> None:
    from .metrics import _range

    @app.get("/api/v1/groups/{group_id}/fleet", tags=["deployments"])
    async def fleet_status(group_id: str, request: Request, p=Depends(current)):
        """Fleet bounds now (with the window that set them), each autoscaled model's demand, need and replicas,
        the active nodes, and node-hours today (UTC). Group administrators only."""
        require_group(p, group_id)
        require_admin(p)
        return await run_in_threadpool(status, request.app, group_id)

    @app.delete("/api/v1/groups/{group_id}/fleet/autoscale/{model}", tags=["deployments"])
    async def autoscale_off(group_id: str, model: str, request: Request, p=Depends(current)):
        """Stop scaling a model: its replicas stay as they are."""
        require_group(p, group_id)
        require_admin(p)
        with request.app.state.store.tx() as c:
            n = c.execute("DELETE FROM autoscale WHERE group_id = ? AND model = ?", (group_id, model)).rowcount
            request.app.state.store.audit(c, group_id, p.member_id, "fleet.autoscale_off", model)
        return {"model": model, "autoscale": False, "removed": n}

    @app.get("/api/v1/metrics/fleet", tags=["metrics"])
    async def metrics_fleet(request: Request, p=Depends(current), from_ms: int | None = None,
                            to_ms: int | None = None, hours: float = 24 * 7):
        """Active node-hours and the peak number of active nodes, per hour (S8.9)."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        rows = await run_in_threadpool(request.app.state.store.all, (
            "SELECT hour, node_seconds, peak_active FROM fleet_usage WHERE group_id = ? AND hour >= ? AND hour <= ?"
            " ORDER BY hour"), (p.group_id, start[:13] + ":00:00+00:00", end))
        return [{"ts": r["hour"], "node_hours": round(r["node_seconds"] / 3600, 3), "peak_active": r["peak_active"]}
                for r in rows]

    @app.get("/api/v1/metrics/fleet-events", tags=["metrics"])
    async def metrics_fleet_events(request: Request, p=Depends(current), from_ms: int | None = None,
                                   to_ms: int | None = None, hours: float = 24 * 7):
        """Scale-ups and scale-downs, newest first (S8.9)."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        names = {d["id"]: d["name"] for d in request.app.state.store.all(
            "SELECT id, name FROM devices WHERE group_id = ?", (p.group_id,))}
        rows = await run_in_threadpool(request.app.state.store.all, (
            "SELECT * FROM fleet_events WHERE group_id = ? AND ts >= ? AND ts <= ? ORDER BY id DESC LIMIT 500"),
            (p.group_id, start, end))
        return [{k: r[k] for k in ("ts", "model", "action", "deployment_id", "demand", "need", "window",
                                   "active_after")} | {"node": names.get(r["node"], r["node"])} for r in rows]
