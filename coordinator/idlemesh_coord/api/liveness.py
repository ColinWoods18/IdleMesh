"""A node gone without a word (D-43, docs/design/sudden-departure.md, part A).

A node powered off, frozen or cut off sends nothing: no error, no goodbye. Before this, only the heartbeat timeout
(`heartbeat_unassign_s`, 15 s) noticed it, and a reply on it stood still that long. Here the coordinator checks for
itself:

- **A silent reply** (the scheduler's stall watchdog) has the nodes of its deployment probed at once.
- **A late heartbeat**: a node serving a deployment whose heartbeat is 1.5 intervals late is probed too, so the
  next request is not placed on a dead node.

A probe is a TLS handshake with the node's tunnel (`TunnelManager.alive`): the TCP connect may take
`probe_timeout_s` × (`probe_tries` + 1), and the handshake then gets three times what the connect took (at least
`probe_timeout_s`, `probe_tries` times), so a node behind a slow link is not taken for dead. The agent's own
process must answer it, so a frozen machine fails it even though its kernel still answers TCP. A node that answers
is alive, only slow, and keeps its work. A node that does not is **lost**: every deployment on it goes out of
service now (their replies move, S8.3), and placement leaves it out until it sends a heartbeat again.

- **A split with no other copy waits a little (D-51)**: losing one of its nodes means loading the model again, minutes
  for a large one, so a silent node gets a share of that time (`patience`) to answer again. On 2026-12-21 one
  missed probe during a 9 s hiccup cost a 13 minute reload of gpt-oss-120b.

- **A dropped stage connection**: llama.cpp never reconnects a stage, so when the device's side of a tunnel
  connection ends (TCP keepalive gave up during a cut, or the worker exited), that deployment is broken even if
  the node is back a moment later. It goes out of service at once (`tunnel_dropped`) and is replaced. Before
  this, a standby whose node was cut while idle stayed "ready" with a dead connection, and the reply moved to it
  failed.

The coordinator's own machine (D-42) is never probed: if it is gone, so is the coordinator.
"""
import asyncio
import json
import logging
import time

from fastapi.concurrency import run_in_threadpool

from .. import obs
from ..store import now, parse

log = logging.getLogger("idlemesh_coord.liveness")


def init(app) -> None:
    app.state.lost_devices = {}     # device id -> when it failed a probe (datetime): left out until it beats again
    app.state.probing = set()       # device ids with a probe under way
    app.state.probed_at = {}        # device id -> monotonic time of its last late-heartbeat probe


def is_lost(lost: dict, device_id: str, last_seen: str | None) -> bool:
    """Whether a device failed a probe and has not sent a heartbeat since (`lost`: app.state.lost_devices)."""
    lost_at = lost.get(device_id)
    if lost_at is None:
        return False
    if last_seen and parse(last_seen) > lost_at:
        lost.pop(device_id, None)  # it is back
        return False
    return True


def _remote_devices(app, served) -> list[str]:
    local = getattr(app.state.runtime, "local_device", None)
    return [st["device_id"] for st in served.placement.get("stages", []) if not local or st.get("name") != local]


async def node_answers(app, device_id: str) -> bool:
    """Probe one node through its tunnel. True when it answers, or when it cannot be probed at all (no tunnel
    endpoint known): only a node that fails a probe is condemned."""
    s = app.state.settings
    d = app.state.store.one("SELECT capabilities, public_key FROM devices WHERE id = ?", (device_id,))
    worker = (json.loads(d["capabilities"]).get("worker") or {}) if d else {}
    endpoint = worker.get("endpoint")
    if not endpoint:
        return True
    if worker.get("transport") == "mtls":
        alive = getattr(app.state.tunnels, "alive", None)
        if alive is None:
            return True
        return await run_in_threadpool(alive, endpoint, d["public_key"], s.probe_timeout_s, s.probe_tries)
    host, _, port = endpoint.rpartition(":")  # plaintext worker (tests, a lab without tunnels): a TCP connect
    for _ in range(s.probe_tries):
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection(host.strip("[]"), int(port)), s.probe_timeout_s)
            w.close()
            return True
        except (OSError, asyncio.TimeoutError, ValueError):
            continue
    return False


def patience(app, g, served) -> float:
    """Seconds a silent node of this deployment may take to answer again (D-51). None for a replica, or when another
    copy can take the replies over: then moving at once is best. A split with nothing beside it must be loaded again
    without the node, which took minutes for a large model, so a short cut is worth waiting out."""
    s = app.state.settings
    if served.route != "split" or any(o is not served for o in g.serving_model(served.model)):
        return 0.0
    return min(s.split_wait_s, s.split_wait_share * (served.placement.get("load_s") or 0))


async def _unanswered(app, devices: list[str], wait_s: float, deployments: list) -> list[str]:
    """The devices that do not answer: probed once, then about every second for up to `wait_s`. A heartbeat, or a
    piece of a reply from one of `deployments` (every node of it worked), counts as an answer too."""
    began, t0 = now(), time.perf_counter()
    gone, waited = devices, False
    while True:
        answers = await asyncio.gather(*(node_answers(app, d) for d in gone))
        gone = [d for d, ok in zip(gone, answers) if not ok]
        if wait_s > 0 and gone:
            seen = {d: app.state.store.one("SELECT last_seen FROM devices WHERE id = ?", (d,)) for d in gone}
            gone = [d for d in gone if not (seen[d] and seen[d]["last_seen"] and parse(seen[d]["last_seen"]) > began)]
            if any(x.last_piece > t0 for x in deployments):
                gone = []
        spent = time.perf_counter() - t0
        if not gone or spent >= wait_s:
            if waited and not gone:
                obs.log(log, logging.INFO, "silent node answered again: its deployment goes on",
                        waited_s=round(spent, 1), deployment_ids=[x.deployment_id for x in deployments])
            return gone
        if not waited:
            waited = True
            obs.log(log, logging.WARNING, "node did not answer: waiting for it", devices=gone, wait_s=round(wait_s, 1),
                    deployment_ids=[x.deployment_id for x in deployments])
        await asyncio.sleep(min(1.0, wait_s - spent))


async def check_deployment(app, group_id: str, served, silent_s: float) -> bool:
    """The scheduler's watchdog (D-43): probe every remote node of a deployment whose reply went silent. True
    when all answer, at once or within the deployment's `patience`. Otherwise each node that did not is lost (its
    deployments go out of service) and False."""
    devices = _remote_devices(app, served)
    if not devices:
        return True
    t0 = time.perf_counter()
    gone = await _unanswered(app, devices, patience(app, app.state.scheduler.group(group_id), served), [served])
    for d in gone:
        await device_gone(app, d, f"device {d} did not answer a probe after {silent_s:.1f} s of silence "
                                  f"(probe {1000 * (time.perf_counter() - t0):.0f} ms)", silent_s=silent_s)
    return not gone


async def device_gone(app, device_id: str, reason: str, silent_s: float | None = None) -> None:
    """A node failed a probe: take every deployment on it out of service now. Its replies move (S8.3), a lost
    split is replaced (S8.4), and the fleet pass restores missing copies soon after (part B)."""
    from . import fleet, replicas
    from .app import mark_unavailable
    if device_id in app.state.lost_devices:
        return
    app.state.lost_devices[device_id] = now()
    obs.log(log, logging.WARNING, "node did not answer: lost", error_code="WORKER_LOST", device=device_id,
            silent_s=round(silent_s, 2) if silent_s is not None else None, reason=reason)
    for gid, g in list(app.state.scheduler.groups.items()):
        for served in list(g.deployments.values()):
            if device_id in {st["device_id"] for st in served.placement.get("stages", [])}:
                await mark_unavailable(app, gid, served.deployment_id, reason, kind="lost")
    for dep_id, p in list(app.state.replica_pending.items()):
        if p["device_id"] == device_id:
            replicas.fail(app, dep_id, "WORKER_LOST", reason)
    fleet.soon(app)


def watch_tunnels(app, loop) -> None:
    """Have the tunnel manager report dropped stage connections to `tunnel_dropped`, on the coordinator's loop."""
    def report(owner: str, remote: str) -> None:
        loop.call_soon_threadsafe(lambda: loop.create_task(tunnel_dropped(app, owner, remote)))
    try:
        app.state.tunnels.on_drop = report
    except AttributeError:  # a stand-in without the hook (tests)
        pass


async def tunnel_dropped(app, deployment_id: str, remote: str) -> None:
    """A stage connection of a loaded deployment was dropped by the device's side: take the deployment out of
    service (its replies move; a split is replaced, a standby by a standby). Ignored once it is gone already."""
    from .app import mark_unavailable
    for gid, g in list(app.state.scheduler.groups.items()):
        if deployment_id in g.deployments:
            reason = f"its stage connection to {remote} was dropped by the device"
            obs.log(log, logging.WARNING, "stage connection dropped", error_code="WORKER_LOST",
                    deployment_id=deployment_id, remote=remote)
            try:
                await mark_unavailable(app, gid, deployment_id, reason, kind="lost")
            except Exception:  # noqa: BLE001 - must never stop the coordinator's loop
                log.exception("cannot take a broken deployment out of service", extra={"error_code": "INTERNAL"})
            return


def maybe_probe_late(app) -> None:
    """From the liveness monitor every second: probe each node that serves a deployment and whose heartbeat is
    1.5 intervals late (but not yet past the heartbeat timeout, which handles it anyway). At most one probe per
    node at a time, and one every heartbeat interval."""
    s, store = app.state.settings, app.state.store
    late_after = 1.5 * s.heartbeat_interval_s
    serving: set[str] = set()
    for g in app.state.scheduler.groups.values():
        for served in g.deployments.values():
            serving.update(_remote_devices(app, served))
    serving.update(p["device_id"] for p in app.state.replica_pending.values())
    t = time.monotonic()
    for device_id in serving - app.state.probing:
        if device_id in app.state.lost_devices or t - app.state.probed_at.get(device_id, 0) < s.heartbeat_interval_s:
            continue
        d = store.one("SELECT last_seen FROM devices WHERE id = ?", (device_id,))
        if not d or not d["last_seen"]:
            continue
        late = (now() - parse(d["last_seen"])).total_seconds()
        if not late_after < late <= s.heartbeat_unassign_s:
            continue
        app.state.probing.add(device_id)
        app.state.probed_at[device_id] = t

        async def go(device_id=device_id, late=late):
            try:
                on_it = [(g, x) for g in app.state.scheduler.groups.values() for x in g.deployments.values()
                         if device_id in _remote_devices(app, x)]
                wait_s = min((patience(app, g, x) for g, x in on_it), default=0.0)
                if await _unanswered(app, [device_id], wait_s, [x for _, x in on_it]):
                    await device_gone(app, device_id, f"device {device_id} sent no heartbeat for {late:.1f} s and "
                                                      "did not answer a probe")
            except Exception:  # noqa: BLE001 - a probe must never stop the liveness monitor
                log.exception("cannot probe a late node", extra={"error_code": "INTERNAL"})
            finally:
                app.state.probing.discard(device_id)
        asyncio.get_running_loop().create_task(go())
