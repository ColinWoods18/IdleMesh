"""Split models after a loss (S8.4): a standby takes over at once, or the model is re-planned and reloaded.

A split deployment needs every one of its stages, so losing a node loses the deployment. Two things limit the
outage:

- **A standby** (`standby: true` when deploying): a second split of the same model on other nodes, loaded and
  ready, that takes no new work while the primary serves. When the primary goes, the standby is promoted at
  once, requests in flight move to it (S8.3), and a new standby is planned on whatever nodes are left.
- **A reload** when there is no standby (`split_reload`, on by default): the model is planned again over the
  nodes still available and loaded. Each node keeps llama.cpp's weight cache (the agent starts rpc-server with
  `-c`), so layers a node already held are not sent again, and a partition prefetch (FR 30) leaves only the
  new ranges to fetch. Requests in flight wait for it (up to `recovery_wait_s`) and continue there.

Every promotion and reload is a `reloads` row with its outcome and its recovery time: from the loss to a ready
replacement.
"""
import asyncio
import json
import logging
import time

from .. import obs
from ..domain.placement import PlacementPolicy, plan
from ..runtime.base import RuntimeFailure
from ..security import new_id
from ..store import iso, now

log = logging.getLogger("idlemesh_coord.standby")

RELOAD_TRIES, RELOAD_RETRY_S = 3, 5.0


def track(app, group_id: str, task: asyncio.Task) -> None:
    """Keep a background split load of a group until it ends, so a new deployment can withdraw it."""
    app.state.reload_tasks.add(task)
    app.state.split_loads.setdefault(group_id, set()).add(task)
    task.add_done_callback(app.state.reload_tasks.discard)
    task.add_done_callback(app.state.split_loads[group_id].discard)


async def cancel_loads(app, group_id: str) -> None:
    """Withdraw the group's background split loads. llama.cpp workers take one connection each, so a load left
    running would keep the new deployment waiting for ever (seen on the machines, 2026-12-10)."""
    tasks = [t for t in app.state.split_loads.get(group_id, ()) if not t.done()]
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def on_loss(app, group_id: str, served, reason: str) -> None:
    """From mark_unavailable: replace a lost split deployment in the background."""
    if not app.state.settings.split_reload:
        return
    app.state.scheduler.group(group_id).reloading.add(served.model)  # no gap in which a waiting request gives up
    task = asyncio.get_running_loop().create_task(_replace(app, group_id, served, reason, time.perf_counter()))
    # Here too: a task cancelled before its first step never reaches its own clean-up.
    task.add_done_callback(lambda _: app.state.scheduler.group(group_id).reloading.discard(served.model))
    track(app, group_id, task)


def _record(app, group_id, model, lost, new, kind, outcome, t0, reason, excluded=()) -> None:
    with app.state.store.tx() as c:
        c.execute("INSERT INTO reloads (ts, group_id, model, lost_deployment, new_deployment, kind, outcome,"
                  " recovery_ms, reason, excluded) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (iso(now()), group_id, model, lost, new, kind, outcome, round((time.perf_counter() - t0) * 1000, 1),
                   reason[:200], json.dumps(sorted(excluded))))


async def _replace(app, group_id: str, lost, reason: str, t0: float) -> None:
    sched = app.state.scheduler
    g = sched.group(group_id)
    model = lost.model
    g.reloading.add(model)
    try:
        from . import fleet
        await fleet.withdraw_restore(app, group_id, model)  # its load would wait for the same workers as ours
        standbys = [s for s in g.serving_model(model) if s.placement.get("standby")]
        if standbys:
            s = standbys[0]
            s.placement["standby"] = False
            with app.state.store.tx() as c:
                c.execute("UPDATE deployments SET placement = ? WHERE id = ?", (json.dumps(
                    {k: v for k, v in s.placement.items() if not k.startswith("_")}), s.deployment_id))
                app.state.store.audit(c, group_id, None, "deployment.promoted", s.deployment_id, reason)
            _record(app, group_id, model, lost.deployment_id, s.deployment_id, "promoted", "ready", t0, reason)
            obs.log(log, logging.INFO, "standby promoted", model=model, lost=lost.deployment_id,
                    deployment_id=s.deployment_id)
            sched._wake.set()
            if lost.placement.get("request", {}).get("standby"):  # keep a standby: plan one on what is left
                await deploy_split(app, group_id, model, lost.placement.get("request", {}), standby=True,
                                   kind="standby", t0=time.perf_counter(), reason="new standby after a promotion",
                                   lost=lost.deployment_id)
            return
        if lost.placement.get("standby"):  # a broken standby is replaced by a standby, not a second primary
            await deploy_split(app, group_id, model, lost.placement.get("request", {}), standby=True,
                               kind="standby", t0=t0, reason=f"replacing a standby: {reason}",
                               lost=lost.deployment_id)
            return
        for again in range(RELOAD_TRIES):
            if await deploy_split(app, group_id, model, lost.placement.get("request", {}), standby=False,
                                  kind="reload", t0=t0, reason=reason, lost=lost.deployment_id):
                break
            row = app.state.store.one("SELECT outcome FROM reloads WHERE group_id = ? AND model = ? ORDER BY rowid DESC",
                                      (group_id, model))
            if not row or row["outcome"] != "failed" or again == RELOAD_TRIES - 1:
                break  # no placement: the fleet pass keeps trying; requests in flight stop waiting
            await asyncio.sleep(RELOAD_RETRY_S)  # a load failed, perhaps as another node left: plan again (D-47)
    except Exception:  # noqa: BLE001 - a background replacement must never take the coordinator down
        log.exception("cannot replace the lost deployment", extra={"error_code": "INTERNAL"})
    finally:
        g.reloading.discard(model)
        sched._wake.set()


def last_order(store, group_id: str, model_name: str) -> list[str]:
    """The devices of the model's last split, in execution order: they have its layers on disk. Standbys do not
    count, being on other nodes on purpose."""
    for row in store.all("SELECT placement FROM deployments WHERE group_id = ? AND model = ? ORDER BY rowid DESC LIMIT 20",
                         (group_id, model_name)):
        placement = json.loads(row["placement"])
        if placement.get("route") == "split" and not placement.get("standby"):
            return [s["device_id"] for s in placement.get("stages", [])]
    return []


async def deploy_split(app, group_id: str, model_name: str, request: dict, standby: bool, kind: str, t0: float,
                       reason: str, lost: str | None = None, exclude: set | None = None) -> str | None:
    """Plan and load one split deployment of `model_name` on the group's ready nodes, leaving out `exclude` and
    the nodes of the model's other deployments when this is a standby. Returns its ID, or None."""
    from . import netprobe, replicas
    from .app import _availability, _profiles, load_now
    store, settings, sched = app.state.store, app.state.settings, app.state.scheduler
    entry = replicas.model_entry(app, group_id, model_name)
    if not entry:
        return None
    model, meta = entry
    g = sched.group(group_id)
    exclude = set(exclude or ())
    if standby:  # a standby must not share a node with what it stands in for
        exclude |= {st["device_id"] for s in g.serving_model(model_name) for st in s.placement.get("stages", [])}
    local = getattr(app.state.runtime, "local_device", None)
    profiles = [p for p in _profiles(store, group_id, settings, app.state.path_rtt, netprobe.figures(app),
                                     _availability(app), app.state.lost_devices, app.state.switching)
                if p.device_id not in exclude]
    # A replacement keeps the spread it was deployed with (D-45): over every eligible node left. A standby does not:
    # it would leave none for the next one.
    spread = bool(request.get("require_all")) and not standby
    policy = PlacementPolicy(backend_digest=app.state.runtime.backend_digest, require_all=spread, local_device=local,
                             active_sequences=settings.active_generations)
    explanation = plan(profiles, model, policy, last_order(store, group_id, model_name))
    if not explanation["feasible"]:
        _record(app, group_id, model_name, lost, None, kind, "infeasible", t0,
                f"{reason}; {explanation.get('reason', 'no feasible placement')}", exclude)
        obs.log(log, logging.WARNING, "no placement for a replacement", error_code="PLACEMENT_INFEASIBLE",
                model=model_name, kind=kind, reason=explanation.get("reason"))
        return None
    explanation.update({"route": "split", "route_reason": f"{kind}: {reason}"[:200], "standby": standby,
                        "request": request, "model_file": replicas.pinned_file(meta)})
    dep_id = new_id("dep")
    with store.tx() as c:
        c.execute("INSERT INTO deployments VALUES (?,?,?,?,?,?,?)",
                  (dep_id, group_id, model_name, policy.backend_digest, json.dumps(explanation), "loading", iso(now())))
    try:
        await load_now(app, group_id, dep_id, explanation, None)
    except RuntimeFailure as e:
        _record(app, group_id, model_name, lost, dep_id, kind, "failed", t0, f"{reason}; {e.code}", exclude)
        return None
    _record(app, group_id, model_name, lost, dep_id, kind, "ready", t0, reason, exclude)
    obs.log(log, logging.INFO, "replacement ready" if kind == "reload" else "standby ready", model=model_name,
            deployment_id=dep_id, kind=kind, recovery_ms=round((time.perf_counter() - t0) * 1000))
    return dep_id
