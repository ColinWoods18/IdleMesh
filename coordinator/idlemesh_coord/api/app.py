"""Group gateway and coordinator HTTP application (spec 6.1, 9.2)."""
import asyncio
from collections import deque
import hashlib
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from .. import graph, obs, partition, predictor, telemetry
from ..catalog import CATALOG, MODEL_FILES, PROBE_MODEL
from ..config import Settings
from ..domain.access import Branch, ForkError, Principal, Role, Scope, Visibility, can_create_with_visibility, \
    can_delete_branch, can_read_branch, can_write_branch, plan_fork
from ..domain.fairqueue import QueueFull
from ..domain.lifecycle import TERMINAL, RequestState
from ..domain.placement import DeviceProfile, PlacementPolicy, plan, reestimate_with_path_rtt
from ..runtime.base import RuntimeFailure
from ..runtime.fake import FakeRuntime
from ..scheduler import DEFAULT_MODEL, Scheduler
from ..security import Passwords, fingerprint, matches, new_id, new_secret, verifier
from ..store import Store, iso, now, parse
from ..tokens import context_tokens
from ..transport import CoordinatorIdentity, TunnelError, TunnelManager, cert_fingerprint, is_certificate
from . import alerts, canary, chat, compat, people, support, updates, node_config, federation, fleet, diagnostics, errors, liveness, metrics, models, netprobe, ollama, replicas, standby, yielding
from .auth import SESSION_COOKIE, bearer, current, device_by_token, require_admin, require_group, require_session
from .errors import ApiError, not_found
from .schemas import (CodeIn, ConversationIn, CreateGroupIn, CredentialIn, DeploymentIn, EnrollIn,
                      EnrollmentCodeIn, ForkIn, RegisterCodeIn,
                      HeartbeatIn, InviteIn, LoginIn, OS_NOTICES, PolicyPatch, RecoverIn, RedeemIn, RequestIn,
                      TelemetryBatchIn)

LOOPBACK = {"127.0.0.1", "::1", "localhost", "testclient"}
_GOING = {"shutdown": "its operating system is shutting down", "sleep": "its operating system is going to sleep",
          "logoff": "its owner is logging off", "stopped": "its agent is stopping"}

log = logging.getLogger("idlemesh_coord.api")
access_log = logging.getLogger("idlemesh_coord.access")


def create_app(settings: Settings | None = None, runtime=None, replica_runtime=None) -> FastAPI:
    """`runtime` serves split models through this coordinator's llama-server; `replica_runtime` serves
    whole-model replicas on nodes (S7.1)."""
    settings = settings or Settings()
    if runtime is None:
        if os.environ.get("IDLEMESH_RUNTIME") == "llamacpp":
            from ..runtime.llamacpp import LlamaCppRuntime
            runtime = LlamaCppRuntime.from_env()
        else:
            runtime = FakeRuntime(settings.fake_token_delay_s)
    if replica_runtime is None:
        from ..runtime.replica import ReplicaRuntime
        # Replicas run on nodes with the same llama.cpp as this coordinator's split runtime.
        replica_runtime = (ReplicaRuntime(backend_digest=runtime.backend_digest)
                           if os.environ.get("IDLEMESH_RUNTIME") == "llamacpp" else ReplicaRuntime())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.scheduler = Scheduler(app.state.store, runtime, settings, app.state.replica_runtime)
        app.state.scheduler.start()
        # A silent reply has its nodes probed, and a node that does not answer is lost at once (D-43).
        app.state.scheduler.watchdog = lambda gid, served, silent_s: liveness.check_deployment(app, gid, served,
                                                                                              silent_s)
        from ..federation import PeerRuntime
        app.state.scheduler.peer_runtime = PeerRuntime(app)
        _restore_deployments(app)
        liveness.watch_tunnels(app, asyncio.get_running_loop())
        if settings.node_listen:  # nodes that dial out (D-46)
            host, _, port = settings.node_listen.rpartition(":")

            def cert_for(device_id: str) -> str | None:
                row = app.state.store.one("SELECT public_key FROM devices WHERE id = ? AND status != 'revoked'",
                                          (device_id,))
                return row["public_key"] if row else None
            app.state.node_port = app.state.tunnels.listen(host.strip("[]"), int(port), cert_for)
        monitor = asyncio.get_running_loop().create_task(_liveness_monitor(app))
        yield
        monitor.cancel()
        await app.state.scheduler.stop()
        for g in list(app.state.scheduler.groups.values()):
            for dep_id in list(g.deployments):
                await unload(app, dep_id)
        app.state.tunnels.close_all()

    app = FastAPI(title="DIFA Coordinator", version="0.1.0", lifespan=lifespan,
                  description="Distributed Inference For All coordinator prototype. Fake runtime only.")
    app.state.settings, app.state.runtime = settings, runtime
    app.state.replica_runtime = replica_runtime
    app.state.site = None  # the parsed site config, when the coordinator was started with one (S1.12)
    app.state.store = Store(settings.db_path, settings.db_sync)
    tunnel_dir = settings.tunnel_dir or os.path.dirname(os.path.abspath(settings.db_path))
    app.state.tunnels = TunnelManager(CoordinatorIdentity(tunnel_dir))
    # Per-tensor hashes of model files (partition.py), beside the database: always writable, unlike a model folder.
    app.state.tensor_hash_dir = Path(os.path.dirname(os.path.abspath(settings.db_path))) / "tensor-hashes"
    app.state.prefetch = {}  # group_id -> pending partition download before a deployment loads (FR 30)
    app.state.prefetch_errors = {}
    app.state.control_fingerprint = (cert_fingerprint(open(settings.control_cert).read())
                                     if settings.control_cert else None)
    app.state.path_rtt = {}  # device_id -> (mean ms through the worker tunnel, monotonic time measured)
    netprobe.init(app)  # bandwidth tests through node tunnels (S5.2)
    replicas.init(app)  # whole-model replicas on nodes (S7.1)
    liveness.init(app)  # nodes gone without a word (D-43)
    models.init(app)    # a group's own models (S7.5)
    app.state.passwords = Passwords(settings.argon2_fast)
    app.state.node_keys = telemetry.NodeKeys(os.path.dirname(os.path.abspath(settings.db_path)),
                                             settings.pseudonymize_nodes)
    app.state.predictor = predictor.Predictor.from_store(app.state.store, predictor_policy(settings))
    app.state.login_attempts = {}
    app.state.request_times = {}  # (group, member) -> admission times in the last minute (S8.1)
    canary.init(app)  # scheduled benchmark canaries (S8.6)
    updates.init(app)  # pushed updates (D-53)
    alerts.init(app)  # alerts for administrators (S8.7); after canary.init, whose regressions it receives
    fleet.init(app)  # fleet scaling (S8.9)
    federation.init(app)  # other networks' coordinators (S8.10)
    app.state.split_loads = {}  # group_id -> background split loads in progress
    app.state.reload_tasks = set()  # replacements of lost split deployments in progress (S8.4)
    obs.install_error_counter()
    errors.install(app)

    @app.middleware("http")
    async def observe(request: Request, call_next):
        """Trace ID, body limit, access log and the last-resort error handler for every exchange (D-11)."""
        tid = obs.accept_trace_id(request.headers.get("x-trace-id"))
        request.state.trace_id = tid
        with obs.bound(trace_id=tid):
            started = time.perf_counter()
            length = request.headers.get("content-length")
            if length and int(length) > settings.max_body_bytes and not _RELEASE_FILE.match(request.url.path):
                response = errors.respond(request, 413, "BODY_TOO_LARGE", "Request body exceeds 1 MiB.")
            else:
                try:
                    response = await call_next(request)
                except Exception:  # noqa: BLE001 - anything unhandled becomes a catalogued, traceable 500
                    log.exception("unhandled error", extra={"error_code": "INTERNAL"})
                    ref = errors.issue(request.app.state.store, "INTERNAL", 500, path=request.url.path)
                    response = errors.respond(request, 500, "INTERNAL",
                                              f"Something went wrong. Quote reference {ref} when reporting it.",
                                              True, reference=ref, trace_id=tid)
            elapsed_ms = (time.perf_counter() - started) * 1000
            if request.url.path.endswith("/heartbeat"):
                # Agents subtract this from their measured round trip, so the RTT they report is the network's,
                # not the coordinator's database write (spec 7.2 fallback input when no tunnel RTT is known).
                response.headers["Server-Timing"] = f"app;dur={elapsed_ms:.2f}"
            response.headers["X-Trace-Id"] = tid
            _access_log(request, response.status_code, elapsed_ms)
            return response

    register(app)
    compat.register(app)
    metrics.register(app)
    diagnostics.register(app)
    netprobe.register(app)
    canary.register(app)
    support.register(app)
    updates.register(app)
    node_config.register(app)  # remote node configuration and the kill switch (S10.8)
    alerts.register(app)
    fleet.register(app)
    federation.register(app)
    replicas.register(app, device_by_token)
    models.register(app)
    ollama.register(app)
    people.register(app)  # roles and priority levels (S9.2)
    chat.register(app)  # the web chat at /chat/ (S9.3, S9.5); last, as it mounts the page
    return app


def S(request: Request) -> Store:
    return request.app.state.store


# Routine node traffic (every node calls these every few seconds) is logged at debug level.
_ROUTINE = ("/heartbeat", "/model-file")


_RELEASE_FILE = re.compile(r"^/api/v1/releases/[^/]+/[^/]+/files/[^/]+$")  # D-53: up to 2 GiB each


def _access_log(request: Request, status: int, elapsed_ms: float) -> None:
    """One line per HTTP exchange. The path is logged without its query string, which can carry secrets."""
    code = getattr(request.state, "error_code", None)
    if status >= 500:
        level = logging.ERROR
    elif status >= 400:
        level = logging.INFO
    else:
        level = logging.DEBUG if request.url.path.endswith(_ROUTINE) else logging.INFO
    # The node is identified inside the endpoint, after this middleware's context was copied, so bind it here.
    with obs.bound(node_id=getattr(request.state, "node_id", None)):
        obs.log(access_log, level, f"{request.method} {request.url.path} {status}", error_code=code,
                method=request.method, path=request.url.path, status=status, duration_ms=round(elapsed_ms, 2),
                **({"reference": r} if (r := getattr(request.state, "error_reference", None)) else {}))


def _restore_deployments(app) -> None:
    """On restart, mark interrupted attempts and require deployments to be reloaded (spec 10)."""
    store = app.state.store
    with store.tx() as c:
        c.execute("UPDATE requests SET status = 'failed', error_code = 'COORDINATOR_RESTART', updated_at = ? "
                  "WHERE status NOT IN ('completed','cancelled','failed','expired')", (iso(now()),))
        c.execute("UPDATE deployments SET state = 'unavailable' WHERE state IN ('ready', 'loading')")


_UNSET = object()


def probe_offer(app) -> dict | None:
    """The decode-probe model this coordinator can serve (S5.6), or None. Worked out once: the runtime
    verifies the file's SHA-256 the first time, which takes a moment for a large file."""
    offer = getattr(app.state, "probe_offer", _UNSET)
    if offer is _UNSET:
        offer = None
        meta, model_path = MODEL_FILES.get(PROBE_MODEL), getattr(app.state.runtime, "model_path", None)
        if meta and model_path:
            try:
                path = model_path(PROBE_MODEL)
                offer = {"catalog": PROBE_MODEL, "file": meta["file"], "sha256": meta["sha256"],
                         "nbytes": path.stat().st_size, "license": meta["license"],
                         "url": "/api/v1/devices/{device_id}/probe-model"}
            except RuntimeFailure as e:
                obs.log(log, logging.WARNING, "decode-probe model unavailable; workers keep the memory-copy figure",
                        error_code="PROBE_FAILED", reason=e.code)
        app.state.probe_offer = offer
    return offer


def cluster_policy(settings: Settings) -> graph.ClusterPolicy:
    return graph.ClusterPolicy(max_rtt_ms=settings.cluster_max_rtt_ms, min_mbps=settings.cluster_min_mbps)


def recompute_clusters(app) -> dict:
    """Recompute the network clusters over every enrolled, unrevoked device (S5.4)."""
    store, settings, keys = app.state.store, app.state.settings, app.state.node_keys
    nodes = [keys.key(r["id"]) for r in store.all("SELECT id FROM devices WHERE status != 'revoked'")]
    return graph.recompute(store, nodes, cluster_policy(settings), settings.cluster_max_age_h)


def predictor_policy(settings: Settings) -> predictor.PredictorPolicy:
    return predictor.PredictorPolicy(window_days=settings.predictor_window_days,
                                     horizons_min=tuple(settings.predictor_horizons_min),
                                     default_horizon_min=settings.predictor_default_horizon_min,
                                     prior_strength=settings.predictor_prior_strength,
                                     interval_s=settings.telemetry_interval_s)


def refit_predictor(app) -> dict:
    """Refit the availability predictor over every enrolled, unrevoked device and swap it in (S6.1)."""
    store, settings, keys = app.state.store, app.state.settings, app.state.node_keys
    nodes = [keys.key(r["id"]) for r in store.all("SELECT id FROM devices WHERE status != 'revoked'")]
    policy = predictor_policy(settings)
    summary = predictor.recompute(store, nodes, policy)
    app.state.predictor = predictor.Predictor.from_store(store, policy)
    return summary


def record_predictor_accuracy(app) -> dict:
    """Score the predictor on the last day, against a fit made without it (S6.4)."""
    store, settings, keys = app.state.store, app.state.settings, app.state.node_keys
    nodes = [keys.key(r["id"]) for r in store.all("SELECT id FROM devices WHERE status != 'revoked'")]
    return predictor.record_accuracy(store, nodes, predictor_policy(settings))


async def _liveness_monitor(app) -> None:
    """Stop using a deployment as soon as a required device misses heartbeats (FR 04, spec 10)."""
    store, sched, settings = app.state.store, app.state.scheduler, app.state.settings
    next_prune = 0.0
    next_error_flush = time.monotonic() + 60
    next_clusters = time.monotonic() + 5
    next_predictor = time.monotonic() + 10
    next_accuracy = time.monotonic() + 120
    while True:
        await asyncio.sleep(1)
        if time.monotonic() >= next_error_flush:  # the coordinator's own error counts, once a minute (S3.6)
            next_error_flush = time.monotonic() + 60
            try:
                await run_in_threadpool(telemetry.record_coordinator_errors, store, obs.take_error_counts(),
                                        settings.org_id, settings.site_id)
            except Exception:  # noqa: BLE001 - never let metrics stop the liveness monitor
                log.exception("cannot record error counts", extra={"error_code": "INTERNAL"})
        if time.monotonic() >= next_clusters:  # network clusters (S5.4)
            next_clusters = time.monotonic() + settings.cluster_every_s
            try:
                await run_in_threadpool(recompute_clusters, app)
            except Exception:  # noqa: BLE001 - clustering must never stop the liveness monitor
                log.exception("cannot recompute clusters", extra={"error_code": "INTERNAL"})
        if time.monotonic() >= next_predictor:  # availability predictor (S6.1)
            next_predictor = time.monotonic() + settings.predictor_every_s
            try:
                await run_in_threadpool(refit_predictor, app)
            except Exception:  # noqa: BLE001 - the predictor must never stop the liveness monitor
                log.exception("cannot refit the availability predictor", extra={"error_code": "INTERNAL"})
        if time.monotonic() >= next_accuracy:  # predictor accuracy, the drift metric (S6.4)
            next_accuracy = time.monotonic() + settings.predictor_accuracy_every_h * 3600
            try:
                await run_in_threadpool(record_predictor_accuracy, app)
            except Exception:  # noqa: BLE001 - metrics must never stop the liveness monitor
                log.exception("cannot record predictor accuracy", extra={"error_code": "INTERNAL"})
        try:  # federation summaries (S8.10), on their own task
            federation.maybe_refresh(app)
        except Exception:  # noqa: BLE001 - never let federation stop the liveness monitor
            log.exception("cannot start the federation refresh", extra={"error_code": "INTERNAL"})
        try:  # fleet scaling (S8.9), on its own task
            fleet.maybe_scale(app)
        except Exception:  # noqa: BLE001 - never let scaling stop the liveness monitor
            log.exception("cannot start the fleet pass", extra={"error_code": "INTERNAL"})
        try:  # alerts (S8.7), once a minute
            await run_in_threadpool(alerts.maybe_evaluate, app)
        except Exception:  # noqa: BLE001 - never let alerts stop the liveness monitor
            log.exception("cannot check the alert rules", extra={"error_code": "INTERNAL"})
        try:  # pushed updates (D-53): switches, reloads after them, canary stage, on their own task
            updates.maybe_tick(app)
        except Exception:  # noqa: BLE001 - never let updates stop the liveness monitor
            log.exception("cannot start the update tick", extra={"error_code": "INTERNAL"})
        try:  # scheduled benchmark canaries (S8.6), on their own task
            canary.maybe_run(app)
        except Exception:  # noqa: BLE001 - never let canaries stop the liveness monitor
            log.exception("cannot start the canary pass", extra={"error_code": "INTERNAL"})
        try:  # bandwidth tests through node tunnels (S5.2): starts at most one a minute, on its own task
            netprobe.maybe_sweep(app)
        except Exception:  # noqa: BLE001 - never let probes stop the liveness monitor
            log.exception("cannot start the bandwidth sweep", extra={"error_code": "INTERNAL"})
        try:  # chat retention (S9.5): idle guests, temporary chats and expired conversations, once a minute
            await chat.tick(app)
        except Exception:  # noqa: BLE001 - retention must never stop the liveness monitor
            log.exception("chat retention failed", extra={"error_code": "INTERNAL"})
        if time.monotonic() >= next_prune:  # telemetry retention (S2.3), hourly
            next_prune = time.monotonic() + 3600
            try:
                await run_in_threadpool(telemetry.prune, store, settings.telemetry_retention_days)
                await run_in_threadpool(diagnostics.prune, store, settings.telemetry_retention_days)
            except Exception:  # noqa: BLE001 - retention must never stop the liveness monitor
                log.exception("telemetry retention failed", extra={"error_code": "INTERNAL"})
        for gid in list(app.state.prefetch):
            try:
                await _advance_prefetch(app, gid)
            except Exception as e:  # noqa: BLE001 - never let one group stop the monitor
                pending = app.state.prefetch.pop(gid, None)
                if pending:
                    _fail_deployment(store, gid, pending["deployment_id"], "PREFETCH_ERROR", str(e)[:200])
        try:  # nodes serving work whose heartbeat is late are probed now, not at the timeout (D-43)
            liveness.maybe_probe_late(app)
        except Exception:  # noqa: BLE001 - never let probes stop the liveness monitor
            log.exception("cannot probe late nodes", extra={"error_code": "INTERNAL"})
        try:
            await replicas.advance(app)  # replicas whose node now serves them (S7.1)
            await yielding.advance(app)  # deployments drained after their node yielded (S8.2)
        except Exception:  # noqa: BLE001 - never let one replica stop the monitor
            log.exception("cannot advance replica loading", extra={"error_code": "INTERNAL"})
        for gid, g in list(sched.groups.items()):
            for served in list(g.deployments.values()):
                problem = _stage_problem(store, settings, served, liveness.patience(app, g, served))
                if problem:
                    await mark_unavailable(app, gid, served.deployment_id, problem[1], kind=problem[0])


def _stage_problem(store: Store, settings: Settings, served, wait_s: float = 0) -> tuple[str, str] | None:
    """(kind, why) a ready deployment can no longer be used, or None. Every stage's device must be heartbeating,
    not paused, and running the worker the deployment needs (a replica: llama-server for this deployment).
    `wait_s`: how much longer than usual a silent device may take (D-51)."""
    for stage in served.placement["stages"]:
        d = store.one("SELECT last_seen, status, capabilities, policy FROM devices WHERE id = ?",
                      (stage["device_id"],))
        stale = (not d or d["status"] != "active" or not d["last_seen"]
                 or (now() - parse(d["last_seen"])).total_seconds() > settings.heartbeat_unassign_s + wait_s)
        if stale:
            return "lost", f"device {stage['device_id']} unavailable"
        # Owner pause, a lowered cap, or a stopped worker is a capacity change: drain (FR 09).
        worker = json.loads(d["capabilities"]).get("worker")
        pol = json.loads(d["policy"])
        if pol.get("paused") or pol.get("reported_paused") or bool(worker and worker["state"] != "running"):
            capped = "memory cap" in ((worker or {}).get("last_stop_reason") or "")
            return ("cap_kill" if capped else "drained",
                    f"device {stage['device_id']} drained by owner policy or worker stop")
        if served.route == "replica" and (not worker or worker.get("mode") != "replica"
                                          or worker.get("deployment_id") != served.deployment_id):
            return "stopped", f"device {stage['device_id']} stopped serving the replica"
    return None


async def mark_unavailable(app, group_id: str, deployment_id: str, reason: str, kind: str = "lost",
                           state: str = "unavailable", yield_ms: float | None = None) -> None:
    """Take a deployment out of service: its running requests move or fail (S8.3), its backend stops, and the
    departure is recorded by kind (S8.5)."""
    store, sched = app.state.store, app.state.scheduler
    served = sched.group(group_id).deployments.get(deployment_id)
    with store.tx() as c:
        c.execute("UPDATE deployments SET state = ? WHERE id = ?", (state, deployment_id))
        store.audit(c, group_id, None, f"deployment.{state}", deployment_id, reason)
        if served:
            c.execute("INSERT INTO departures (ts, group_id, deployment_id, model, route, kind, reason, nodes, served_s,"
                      " running, yield_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (iso(now()), group_id, deployment_id, served.model, served.route, kind, reason[:200],
                       json.dumps([s["device_id"] for s in served.placement.get("stages", [])]),
                       round(time.perf_counter() - served.since, 1), len(served.running),
                       round(yield_ms, 1) if yield_ms is not None else None))
    if served and served.route == "split" and kind not in ("yield", "update"):
        sched.group(group_id).reloading.add(served.model)  # requests in flight wait for the replacement (S8.4)
    sched.device_lost(group_id, deployment_id)
    sched.remove_deployment(group_id, deployment_id)
    await unload(app, deployment_id, worker_lost=reason)
    if served and served.route == "split" and kind not in ("yield", "update"):
        sched.group(group_id).reloading.discard(served.model)
        standby.on_loss(app, group_id, served, reason)
    if served and kind not in ("scale_down", "yield", "update"):  # an update loads it back itself (D-53)
        fleet.soon(app)  # restore the copy soon (D-43), not at the next regular pass


def _fail_deployment(store: Store, group_id: str, dep_id: str, code: str, detail: str | None = None) -> None:
    with store.tx() as c:
        c.execute("UPDATE deployments SET state = 'failed' WHERE id = ?", (dep_id,))
        store.audit(c, group_id, None, "deployment.failed", dep_id, f"{code}: {detail}" if detail else code)


async def load_now(app, group_id: str, dep_id: str, explanation: dict, member_id: str | None) -> dict:
    """Open tunnels, load the backend, and make the deployment current. Marks it failed on error."""
    store = app.state.store
    stage_ids = {s["device_id"] for s in explanation["stages"]}
    t0 = time.perf_counter()
    app.state.loading_devices |= stage_ids  # no bandwidth test may share these links while weights load
    try:
        await netprobe.wait_idle(app, stage_ids)
        await open_tunnels(app, store, dep_id, explanation)
        loaded = await app.state.runtime.load_deployment(dep_id, explanation)
    except RuntimeFailure as e:
        await run_in_threadpool(app.state.tunnels.close, dep_id)
        _fail_deployment(store, group_id, dep_id, e.code)
        raise
    except asyncio.CancelledError:  # withdrawn by a newer deployment
        await run_in_threadpool(app.state.tunnels.close, dep_id)
        _fail_deployment(store, group_id, dep_id, "CANCELLED")
        raise
    finally:
        app.state.loading_devices -= stage_ids
    explanation["load_s"] = round(time.perf_counter() - t0, 1)  # what losing it would cost (D-51)
    with store.tx() as c:
        # Store the plan as loaded (transport and loopback forwarder per stage), not as first planned.
        c.execute("UPDATE deployments SET state = 'ready', placement = ? WHERE id = ?", (json.dumps(explanation), dep_id))
        store.audit(c, group_id, member_id, "deployment.ready", dep_id)
    app.state.scheduler.add_deployment(group_id, dep_id, explanation)
    return loaded


def _prefetch_progress(store: Store, pending: dict) -> list[dict]:
    out = []
    for device_id, man in pending["manifests"].items():
        d = store.one("SELECT name, capabilities FROM devices WHERE id = ?", (device_id,))
        rep_ = json.loads(d["capabilities"]).get("prefetch") if d else None
        if rep_ and rep_["deployment_id"] != pending["deployment_id"]:
            rep_ = None
        state = "ready" if not man["tensors"] else (rep_["state"] if rep_ else "waiting")
        out.append({"device_id": device_id, "name": d["name"] if d else None, "state": state,
                    "bytes_done": rep_["bytes_done"] if rep_ else 0, "bytes_total": man["bytes_prefetch"],
                    "bytes_stage": man["bytes_stage"], "error": rep_.get("error") if rep_ else None})
    return out


async def _advance_prefetch(app, group_id: str) -> None:
    """Load once every device reports its partition verified; fail on a device error or timeout."""
    store, pending = app.state.store, app.state.prefetch[group_id]
    progress = _prefetch_progress(store, pending)
    failed = [p for p in progress if p["state"] == "failed"]
    timed_out = time.monotonic() - pending["started"] > app.state.settings.prefetch_timeout_s
    if failed or timed_out:
        del app.state.prefetch[group_id]
        detail = (f"{failed[0]['name']}: {failed[0]['error']}" if failed else "prefetch timed out")
        code = "LICENSE_NOT_ACCEPTED" if failed and "license" in (failed[0]["error"] or "") else "PREFETCH_FAILED"
        _fail_deployment(store, group_id, pending["deployment_id"], code, detail)
        pending["error"] = {"code": code, "message": detail}
        app.state.prefetch_errors[group_id] = pending["error"]
        return
    if all(p["state"] == "ready" for p in progress):
        # Load on its own task: it can take many minutes, and the liveness monitor that called this must go on.
        app.state.scheduler.group(group_id).deploying.add(pending["explanation"]["model"]["name"])
        del app.state.prefetch[group_id]
        task = asyncio.get_running_loop().create_task(_load_prefetched(app, group_id, pending))
        standby.track(app, group_id, task)


async def _load_prefetched(app, group_id: str, pending: dict) -> None:
    dep_id, model = pending["deployment_id"], pending["explanation"]["model"]["name"]
    try:
        await load_now(app, group_id, dep_id, pending["explanation"], pending["member_id"])
    except RuntimeFailure as e:
        app.state.prefetch_errors[group_id] = {"code": e.code, "message": e.message}
    except Exception as e:  # noqa: BLE001 - a background load must never take the coordinator down
        log.exception("cannot load the prefetched deployment", extra={"error_code": "INTERNAL"})
        _fail_deployment(app.state.store, group_id, dep_id, "PREFETCH_ERROR", str(e)[:200])
    finally:
        app.state.scheduler.group(group_id).deploying.discard(model)


async def unload(app, deployment_id: str, worker_lost: str | None = None) -> None:
    """Stop the backend first, then its tunnels, so no stage is left half connected."""
    row = app.state.store.one("SELECT placement FROM deployments WHERE id = ?", (deployment_id,))
    runtime = app.state.scheduler.runtime_for(json.loads(row["placement"]) if row else {})
    await runtime.unload_deployment(deployment_id, worker_lost=worker_lost)
    await run_in_threadpool(app.state.tunnels.close, deployment_id)


async def open_tunnels(app, store: Store, deployment_id: str, explanation: dict) -> None:
    """Route every remote stage whose agent runs the mTLS tunnel through a loopback forwarder."""
    local = getattr(app.state.runtime, "local_device", None)
    measured: dict[str, dict] = {}
    tested: dict[str, dict] = {}
    for st in explanation["stages"]:
        if st["name"] == local or not st.get("endpoint"):
            continue
        d = store.one("SELECT * FROM devices WHERE id = ?", (st["device_id"],))
        worker = json.loads(d["capabilities"]).get("worker") or {}
        st["transport"] = worker.get("transport", "plaintext")
        if st["transport"] != "mtls":
            continue
        try:
            await run_in_threadpool(app.state.tunnels.probe, st["endpoint"], d["public_key"])
        except TunnelError as e:
            await run_in_threadpool(app.state.tunnels.close, deployment_id)
            raise RuntimeFailure("TUNNEL_FAILED", f"{st['name']}: {e}") from None
        try:  # time the token path while the worker is still idle; heartbeat RTT stays as the fallback
            measured[st["device_id"]] = await run_in_threadpool(app.state.tunnels.measure_rtt, st["endpoint"],
                                                                d["public_key"])
            app.state.path_rtt[st["device_id"]] = (measured[st["device_id"]]["mean_ms"], time.monotonic())
        except TunnelError as e:
            st["rtt_measurement_error"] = str(e)
        if st.get("link_mbps") is None:  # no figure for this link yet (S5.3): time it before the weights load
            hit = await netprobe.test_at_load(app, d)
            if hit:
                tested[st["device_id"]] = hit
            else:
                st["link_measurement_error"] = "bandwidth test failed or unavailable; see NET_PROBE_FAILED"
        try:
            st["rpc_endpoint"] = await run_in_threadpool(app.state.tunnels.open, deployment_id, st["endpoint"],
                                                         d["public_key"])
        except TunnelError as e:
            await run_in_threadpool(app.state.tunnels.close, deployment_id)
            raise RuntimeFailure("TUNNEL_FAILED", f"{st['name']}: {e}") from None
    reestimate_with_path_rtt(explanation, measured, links=tested)


def _branch(row) -> Branch:
    return Branch(row["id"], row["group_id"], row["owner_id"], Visibility(row["visibility"]))


def _load_branch(store: Store, p: Principal, branch_id: str):
    row = store.one("SELECT * FROM branches WHERE id = ? AND deleted_at IS NULL", (branch_id,))
    if not row or not can_read_branch(p, _branch(row)):
        raise not_found()
    return row


PATH_RTT_MAX_AGE_S = 900


def _planning_rtt(path_rtt: dict | None, device_id: str, heartbeat_rtt: float) -> tuple[float, str]:
    """Prefer a recent round trip timed through the worker tunnel over the heartbeat's HTTP round trip."""
    hit = (path_rtt or {}).get(device_id)
    if hit and time.monotonic() - hit[1] <= PATH_RTT_MAX_AGE_S:
        return hit[0], "tunnel"
    return heartbeat_rtt, "heartbeat"


def _profiles(store: Store, group_id: str, settings: Settings, path_rtt: dict | None = None,
              links: dict | None = None, availability=None, lost: dict | None = None,
              switching: dict | None = None) -> list[DeviceProfile]:
    """Placement inputs per device. `links` is {device_id: (mbps, source)} from bandwidth tests (S5.3).
    `availability(device_id, node_state)` returns the predictor's (term, estimate) for a device (S6.3). `lost`
    is liveness's devices that failed a probe (D-43): not ready until they send a heartbeat again."""
    out = []
    for d in store.all("SELECT * FROM devices WHERE group_id = ?", (group_id,)):
        cap, pol = json.loads(d["capabilities"]), json.loads(d["policy"])
        fresh = bool(d["last_seen"]) and (now() - parse(d["last_seen"])).total_seconds() <= settings.heartbeat_unassign_s
        worker = cap.get("worker")
        reason = None if fresh else "device not ready (no valid heartbeat)"
        if fresh and lost and liveness.is_lost(lost, d["id"], d["last_seen"]):
            reason = "device did not answer a probe (D-43); waiting for its next heartbeat"
        if fresh and switching and d["id"] in switching:
            reason = "device is restarting into an update (D-53)"
        if fresh and worker and worker["state"] != "running":
            reason = f"inference worker stopped: {worker.get('last_stop_reason') or 'not started'}"
        bandwidth, source = cap["mem_bandwidth_gbps"], "reported"
        rtt, rtt_source = _planning_rtt(path_rtt, d["id"], cap["rtt_ms"])
        state = cap.get("node_state") if fresh else None
        level = cap.get("contribution") or {}
        avail = availability(d["id"], state) if availability else None
        probe = cap.get("decode_probe")
        if probe and probe["model"] in CATALOG:  # convert timed decoding into streamed bytes per second
            ref = CATALOG[probe["model"]]
            bandwidth = round((ref.layers * ref.bytes_per_layer + ref.head_bytes) * probe["tokens_per_s"] / 1e9, 1)
            source = "decode_probe"
        out.append(DeviceProfile(
            device_id=d["id"], name=d["name"], os=cap["os"], arch=cap["arch"], backend_digest=cap["backend_digest"],
            formats=tuple(cap["formats"]), budget_bytes=min(pol["memory_cap_bytes"], cap["allocatable_bytes"]),
            mem_bandwidth_gbps=bandwidth, rtt_ms=rtt, rtt_source=rtt_source, power=cap["power"],
            allow_battery=pol["allow_battery"], ready=reason is None, authorized=d["status"] == "active",
            paused=pol["paused"] or pol.get("reported_paused", False), stability=1.0,
            endpoint=worker["endpoint"] if worker and worker["state"] == "running" else None,
            bandwidth_source=source, not_ready_reason=reason, node_state=state,
            link_mbps=(links or {}).get(d["id"], (None, None))[0],
            link_source=(links or {}).get(d["id"], (None, None))[1],
            availability=round(avail[0], 4) if avail else None, availability_basis=avail[1].basis if avail else None,
            contribution_level=level.get("level") if fresh else None,
            contribution_reason=level.get("reason") if fresh else None))
    return out


def _availability(app):
    """The predictor's placement term for a device, keyed by device ID (S6.3)."""
    pred, keys = app.state.predictor, app.state.node_keys
    return lambda device_id, node_state: pred.availability(keys.key(device_id), node_state)


def _sse(event: dict) -> str:
    return f"id: {event['sequence']}\nevent: {event['type']}\ndata: {json.dumps(event)}\n\n"


def register(app: FastAPI) -> None:
    settings: Settings = app.state.settings

    # --- Groups and authentication ---------------------------------------------------------
    @app.post("/api/v1/groups", status_code=201, tags=["groups"])
    async def create_group(body: CreateGroupIn, request: Request):
        """Local bootstrap only: the coordinator host creates the group (FR 01)."""
        if (request.client.host if request.client else "") not in LOOPBACK:
            raise ApiError(403, "BOOTSTRAP_LOCAL_ONLY", "Create groups from the coordinator computer.")
        store = S(request)
        gid, mid, recovery = new_id("grp"), new_id("mem"), new_secret(18)
        fp = fingerprint(os.urandom(32))
        pw = await run_in_threadpool(request.app.state.passwords.hash, body.passphrase)
        with store.tx() as c:
            c.execute("INSERT INTO groups (id, display_name, fingerprint, created_at) VALUES (?,?,?,?)",
                      (gid, body.name, fp, iso(now())))
            c.execute("INSERT INTO members VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (mid, gid, body.owner_login, body.owner_display_name, pw, verifier(recovery), "admin", "active",
                       iso(now()), None))
            store.audit(c, gid, mid, "group.create", gid)
        return {"group_id": gid, "member_id": mid, "fingerprint": fp, "recovery_code": recovery}

    @app.post("/api/v1/auth/login", tags=["auth"])
    async def login(body: LoginIn, request: Request, response: Response):
        store, key = S(request), (body.group_id, body.login)
        attempts = [t for t in request.app.state.login_attempts.get(key, []) if t > time.time() - settings.login_window_s]
        if len(attempts) >= settings.login_attempts_per_window:
            raise ApiError(429, "RATE_LIMITED", "Too many sign-in attempts. Try again later.", True,
                           headers={"Retry-After": str(settings.login_window_s)})
        m = store.one("SELECT * FROM members WHERE group_id = ? AND login = ? AND status = 'active'", key)
        ok = await run_in_threadpool(request.app.state.passwords.verify, m["pass_hash"] if m else None, body.passphrase)
        if not ok:
            request.app.state.login_attempts[key] = attempts + [time.time()]
            raise ApiError(401, "INVALID_LOGIN", "The group, login, or passphrase is incorrect.")
        request.app.state.login_attempts.pop(key, None)
        sid, csrf = new_secret(), new_secret(16)
        with store.tx() as c:
            c.execute("INSERT INTO sessions VALUES (?,?,?,?,?)", (verifier(sid), m["id"], csrf, iso(now()), iso(now())))
            store.audit(c, m["group_id"], m["id"], "auth.login")
        response.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="strict", secure=settings.cookie_secure,
                            max_age=settings.session_absolute_s, path="/")
        return {"member_id": m["id"], "group_id": m["group_id"], "role": m["role"], "csrf_token": csrf}

    @app.post("/api/v1/auth/logout", status_code=204, tags=["auth"])
    async def logout(request: Request, response: Response, p: Principal = Depends(current)):
        sid = request.cookies.get(SESSION_COOKIE)
        if sid:
            with S(request).tx() as c:
                c.execute("DELETE FROM sessions WHERE verifier = ?", (verifier(sid),))
        if chat.is_guest(S(request), p.member_id):  # a guest's chats go when it signs out (D-26)
            chat.end_guest(request.app, p.member_id, "signed out")
        response.delete_cookie(SESSION_COOKIE, path="/")

    @app.get("/api/v1/auth/session", tags=["auth"])
    async def session(request: Request, p: Principal = Depends(current)):
        m = S(request).one("SELECT display_name, login FROM members WHERE id = ?", (p.member_id,))
        g = S(request).one("SELECT display_name, fingerprint FROM groups WHERE id = ?", (p.group_id,))
        out = {"member_id": p.member_id, "group_id": p.group_id, "role": p.role.value, "via": p.via,
               "priority": people.priority_of(S(request), p.member_id),
               "display_name": m["display_name"], "login": m["login"], "group_name": g["display_name"],
               "group_fingerprint": g["fingerprint"], "guest": chat.is_guest(S(request), p.member_id)}
        sid = request.cookies.get(SESSION_COOKIE)
        if p.via == "session" and sid:
            # The page reloads with only its cookie; it reads the CSRF token here. Other sites cannot read this
            # answer (same-origin rules, no CORS), so the token still proves the request came from the page.
            s = S(request).one("SELECT csrf FROM sessions WHERE verifier = ?", (verifier(sid),))
            out["csrf_token"] = s["csrf"] if s else None
        return out

    @app.post("/api/v1/auth/recover", tags=["auth"])
    async def recover(body: RecoverIn, request: Request):
        """Rotates credentials and revokes sessions and API keys; issues a new recovery code (spec 6.5)."""
        store = S(request)
        m = store.one("SELECT * FROM members WHERE group_id = ? AND login = ? AND status = 'active'",
                      (body.group_id, body.login))
        if not m or not matches(body.recovery_code, m["recovery_verifier"]):
            raise ApiError(401, "INVALID_RECOVERY", "The recovery details are incorrect.")
        pw, new_code = await run_in_threadpool(request.app.state.passwords.hash, body.new_passphrase), new_secret(18)
        with store.tx() as c:
            c.execute("UPDATE members SET pass_hash = ?, recovery_verifier = ? WHERE id = ?", (pw, verifier(new_code), m["id"]))
            c.execute("DELETE FROM sessions WHERE member_id = ?", (m["id"],))
            c.execute("UPDATE credentials SET revoked_at = ? WHERE member_id = ? AND revoked_at IS NULL", (iso(now()), m["id"]))
            store.audit(c, m["group_id"], m["id"], "auth.recover")
        return {"recovery_code": new_code}

    # --- Invitations and membership ---------------------------------------------------------
    @app.post("/api/v1/groups/{group_id}/invites", status_code=201, tags=["groups"])
    async def create_invite(group_id: str, body: InviteIn, request: Request, p: Principal = Depends(current)):
        require_group(p, group_id)
        require_admin(p)
        iid, secret = new_id("inv"), new_secret()
        expires = now() + timedelta(hours=body.ttl_hours)
        with S(request).tx() as c:
            c.execute("INSERT INTO invitations (id, group_id, verifier, role, issuer_id, expires_at) VALUES (?,?,?,?,?,?)",
                      (iid, group_id, verifier(secret), body.role, p.member_id, iso(expires)))
            S(request).audit(c, group_id, p.member_id, "invite.create", iid)
        return {"invitation_id": iid, "code": f"{iid}.{secret}", "expires_at": iso(expires)}

    @app.delete("/api/v1/groups/{group_id}/invites/{invitation_id}", status_code=204, tags=["groups"])
    async def revoke_invite(group_id: str, invitation_id: str, request: Request, p: Principal = Depends(current)):
        require_group(p, group_id)
        require_admin(p)
        with S(request).tx() as c:
            c.execute("UPDATE invitations SET revoked_at = ? WHERE id = ? AND group_id = ? AND revoked_at IS NULL",
                      (iso(now()), invitation_id, group_id))

    def _valid_invite(store: Store, code: str):
        iid, _, secret = code.partition(".")
        inv = store.one("SELECT * FROM invitations WHERE id = ?", (iid,))
        if (not inv or not secret or not matches(secret, inv["verifier"]) or inv["redeemed_at"] or inv["revoked_at"]
                or parse(inv["expires_at"]) <= now()):
            raise ApiError(404, "INVITATION_INVALID", "This invitation is invalid, expired, or already used.")
        return inv

    @app.post("/api/v1/invitations/inspect", tags=["groups"])
    async def inspect_invite(body: CodeIn, request: Request):
        """Shows the group name and fingerprint before joining (FR 03). Discloses no content."""
        inv = _valid_invite(S(request), body.code)
        g = S(request).one("SELECT display_name, fingerprint FROM groups WHERE id = ?", (inv["group_id"],))
        return {"group_name": g["display_name"], "group_fingerprint": g["fingerprint"], "role": inv["role"],
                "expires_at": inv["expires_at"],
                "privacy_notice": "Private conversations are hidden from other members in the app, but the "
                                  "computers that run the model, and their administrators, can see what they process."}

    @app.post("/api/v1/invitations/redeem", status_code=201, tags=["groups"])
    async def redeem(body: RedeemIn, request: Request):
        store = S(request)
        inv = _valid_invite(store, body.code)
        pw, recovery, mid = await run_in_threadpool(request.app.state.passwords.hash, body.passphrase), new_secret(18), new_id("mem")
        with store.tx() as c:
            # Transactional single use: only one redemption can flip redeemed_at (FR 02).
            cur = c.execute("UPDATE invitations SET redeemed_at = ?, redeemed_by = ? WHERE id = ? AND redeemed_at IS NULL "
                            "AND revoked_at IS NULL AND expires_at > ?", (iso(now()), mid, inv["id"], iso(now())))
            if cur.rowcount != 1:
                raise ApiError(404, "INVITATION_INVALID", "This invitation is invalid, expired, or already used.")
            if c.execute("SELECT 1 FROM members WHERE group_id = ? AND login = ?", (inv["group_id"], body.login)).fetchone():
                raise ApiError(409, "LOGIN_TAKEN", "That login is already used in this group.")
            c.execute("INSERT INTO members VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (mid, inv["group_id"], body.login, body.display_name, pw, verifier(recovery), inv["role"],
                       "active", iso(now()), None))
            store.audit(c, inv["group_id"], mid, "invite.redeem", inv["id"])
        g = store.one("SELECT fingerprint FROM groups WHERE id = ?", (inv["group_id"],))
        return {"group_id": inv["group_id"], "member_id": mid, "group_fingerprint": g["fingerprint"],
                "recovery_code": recovery}

    @app.get("/api/v1/groups/{group_id}/members", tags=["groups"])
    async def list_members(group_id: str, request: Request, p: Principal = Depends(current)):
        require_group(p, group_id)
        rows = S(request).all("SELECT m.id, m.display_name, m.login, m.role, p.level FROM members m LEFT JOIN priorities p "
                              "ON p.member_id = m.id WHERE m.group_id = ? AND m.status = 'active' AND m.id NOT IN "
                              "(SELECT member_id FROM guests) ORDER BY m.display_name", (group_id,))

        def out(r):
            m = {"member_id": r["id"], "display_name": r["display_name"], "role": Role(r["role"]).value}
            if p.is_admin:  # logins and priority levels are for administrators (S9.2)
                m.update(login=r["login"], priority=r["level"])
            return m
        return {"members": [out(r) for r in rows]}

    @app.delete("/api/v1/groups/{group_id}/members/{member_id}", status_code=204, tags=["groups"])
    async def remove_member(group_id: str, member_id: str, request: Request, p: Principal = Depends(current)):
        """Revokes sessions, credentials, and devices and cancels queued and running work (FR 04)."""
        require_group(p, group_id)
        require_admin(p)
        store = S(request)
        m = store.one("SELECT * FROM members WHERE id = ? AND group_id = ? AND status = 'active'", (member_id, group_id))
        if not m:
            raise not_found()
        with store.tx() as c:
            if Role(m["role"]) is Role.ADMIN and people.admins_left(c, group_id, member_id) == 0:
                raise ApiError(409, "LAST_ADMIN", "This is the group's last administrator. Make someone else an "
                               "administrator first.")
            c.execute("UPDATE members SET status = 'revoked', revoked_at = ? WHERE id = ?", (iso(now()), member_id))
            c.execute("DELETE FROM sessions WHERE member_id = ?", (member_id,))
            c.execute("UPDATE credentials SET revoked_at = ? WHERE member_id = ? AND revoked_at IS NULL", (iso(now()), member_id))
            c.execute("UPDATE devices SET status = 'revoked' WHERE owner_id = ?", (member_id,))
            store.audit(c, group_id, p.member_id, "member.remove", member_id)
        request.app.state.scheduler.cancel_member(group_id, member_id)

    # --- Application credentials -------------------------------------------------------------
    @app.post("/api/v1/credentials", status_code=201, tags=["credentials"])
    async def create_credential(body: CredentialIn, request: Request, p: Principal = Depends(current)):
        require_session(p)  # fresh, interactive authentication path (spec 6.5)
        if chat.is_guest(S(request), p.member_id):
            raise ApiError(403, "FORBIDDEN", "Sign in to make an API key.")
        cid, secret = new_id("key"), "difa_" + new_secret(32)
        expires = now() + timedelta(days=body.expires_days)
        if "metrics" in body.scopes:  # a dashboard key: read-only metrics, nothing else (S3.6)
            require_admin(p)
            if set(body.scopes) != {"metrics"}:
                raise ApiError(400, "INVALID_FIELDS", "A metrics key carries the metrics scope only.")
            scopes = ["metrics"]
        else:
            scopes = sorted(set(body.scopes) | {"inference"})
        with S(request).tx() as c:
            c.execute("INSERT INTO credentials VALUES (?,?,?,?,?,?,?,?,?)",
                      (cid, p.member_id, p.group_id, body.name, verifier(secret), ",".join(scopes), iso(expires), None,
                       iso(now())))
            S(request).audit(c, p.group_id, p.member_id, "credential.create", cid)
        return {"credential_id": cid, "secret": secret, "scopes": scopes, "expires_at": iso(expires)}

    @app.get("/api/v1/credentials", tags=["credentials"])
    async def list_credentials(request: Request, p: Principal = Depends(current)):
        rows = S(request).all("SELECT id, name, scopes, expires_at, revoked_at FROM credentials WHERE member_id = ?",
                              (p.member_id,))
        return {"credentials": [{"credential_id": r["id"], "name": r["name"], "scopes": r["scopes"].split(","),
                                 "expires_at": r["expires_at"], "revoked": bool(r["revoked_at"])} for r in rows]}

    @app.delete("/api/v1/credentials/{credential_id}", status_code=204, tags=["credentials"])
    async def revoke_credential(credential_id: str, request: Request, p: Principal = Depends(current)):
        row = S(request).one("SELECT member_id, group_id FROM credentials WHERE id = ?", (credential_id,))
        if not row or row["group_id"] != p.group_id or (row["member_id"] != p.member_id and not p.is_admin):
            raise not_found()
        with S(request).tx() as c:
            c.execute("UPDATE credentials SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (iso(now()), credential_id))

    # --- Devices ------------------------------------------------------------------------------
    @app.post("/api/v1/devices/enrollment-codes", status_code=201, tags=["devices"])
    async def enrollment_code(request: Request, body: EnrollmentCodeIn | None = None, p: Principal = Depends(current)):
        """One-time code a member gives to the agent on their own device (spec 6.3 headless flow). An administrator
        may ask for one that covers several machines or lasts longer, for an installer (D-48)."""
        require_session(p)
        body = body or EnrollmentCodeIn()
        if body.uses > 1 or body.valid_minutes > 10:
            require_admin(p)
        eid, secret = new_id("enr"), new_secret()
        expires = now() + timedelta(minutes=body.valid_minutes)
        with S(request).tx() as c:
            c.execute("INSERT INTO enrollment_codes (id, group_id, member_id, verifier, expires_at, uses_left)"
                      " VALUES (?,?,?,?,?,?)", (eid, p.group_id, p.member_id, verifier(secret), iso(expires), body.uses))
            S(request).audit(c, p.group_id, p.member_id, "enrollment_code.create", eid)
        out = {"code": f"{eid}.{secret}", "code_id": eid, "uses": body.uses, "expires_at": iso(expires)}
        if request.app.state.control_fingerprint:
            out["coordinator_fingerprint"] = request.app.state.control_fingerprint
        return out

    @app.post("/api/v1/devices/enrollment-codes/register", status_code=201, tags=["devices"])
    async def register_enrollment_code(body: RegisterCodeIn, request: Request, p: Principal = Depends(current)):
        """Accept a setup code an administrator made offline for an installer; the coordinator gets only its hash."""
        require_session(p)
        require_admin(p)
        expires = body.expires_at
        if not now() < expires <= now() + timedelta(days=366):
            raise ApiError(400, "INVALID_FIELDS", "expires_at must be in the future and at most a year away.")
        if S(request).one("SELECT 1 FROM enrollment_codes WHERE id = ?", (body.code_id,)):
            raise ApiError(409, "INVALID_FIELDS", "This code is registered already.")
        with S(request).tx() as c:
            c.execute("INSERT INTO enrollment_codes (id, group_id, member_id, verifier, expires_at, uses_left)"
                      " VALUES (?,?,?,?,?,?)", (body.code_id, p.group_id, p.member_id, body.verifier, iso(expires),
                                                body.uses))
            S(request).audit(c, p.group_id, p.member_id, "enrollment_code.register", body.code_id)
        out = {"code_id": body.code_id, "uses": body.uses, "expires_at": iso(expires)}
        if request.app.state.control_fingerprint:
            out["coordinator_fingerprint"] = request.app.state.control_fingerprint
        return out

    @app.delete("/api/v1/devices/enrollment-codes/{code_id}", status_code=204, tags=["devices"])
    async def revoke_enrollment_code(code_id: str, request: Request, p: Principal = Depends(current)):
        """Stop a code from enrolling any more machines; those already enrolled stay."""
        row = S(request).one("SELECT member_id, group_id FROM enrollment_codes WHERE id = ?", (code_id,))
        if not row or row["group_id"] != p.group_id or (row["member_id"] != p.member_id and not p.is_admin):
            raise not_found()
        with S(request).tx() as c:
            c.execute("UPDATE enrollment_codes SET used_at = ?, uses_left = 0 WHERE id = ? AND used_at IS NULL",
                      (iso(now()), code_id))
            S(request).audit(c, p.group_id, p.member_id, "enrollment_code.revoke", code_id)

    @app.post("/api/v1/devices/enroll", status_code=201, tags=["devices"])
    async def enroll(body: EnrollIn, request: Request):
        store = S(request)
        eid, _, secret = body.code.partition(".")
        row = store.one("SELECT * FROM enrollment_codes WHERE id = ?", (eid,))
        if not row or not secret or not matches(secret, row["verifier"]) or row["used_at"] or parse(row["expires_at"]) <= now():
            raise ApiError(404, "ENROLLMENT_INVALID", "This enrollment code is invalid, expired, or already used.")
        did, token = new_id("dev"), new_secret(32)
        policy = body.policy.model_dump()
        has_cert = is_certificate(body.public_key)
        if body.public_key.startswith("-----BEGIN") and not has_cert:
            raise ApiError(400, "INVALID_DEVICE_KEY", "The device certificate could not be parsed.")
        with store.tx() as c:
            cur = c.execute("UPDATE enrollment_codes SET uses_left = uses_left - 1,"
                            " used_at = CASE WHEN uses_left <= 1 THEN ? END WHERE id = ? AND used_at IS NULL",
                            (iso(now()), eid))
            if cur.rowcount != 1:
                raise ApiError(404, "ENROLLMENT_INVALID", "This enrollment code is invalid, expired, or already used.")
            c.execute("INSERT INTO devices (id, group_id, owner_id, name, public_key, token_verifier, capabilities, policy,"
                      " status, enrolled_at, last_seen, consent) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (did, row["group_id"], row["member_id"], body.name, body.public_key, verifier(token),
                       body.capabilities.model_dump_json(), json.dumps(policy), "active", iso(now()), iso(now()),
                       body.consent.model_dump_json() if body.consent else None))
            store.audit(c, row["group_id"], row["member_id"], "device.enroll", did)
        with obs.bound(node_id=did):
            obs.log(log, logging.INFO, "node enrolled", os=body.capabilities.os, arch=body.capabilities.arch,
                    tunnel_certificate=has_cert)
        return {"device_id": did, "device_token": token, "group_id": row["group_id"],
                "heartbeat_interval_s": settings.heartbeat_interval_s, "lease_s": settings.lease_s,
                "coordinator_cert_pem": request.app.state.tunnels.identity.cert_pem,
                "device_cert_sha256": cert_fingerprint(body.public_key) if has_cert else None}

    _device_by_token = device_by_token

    @app.post("/api/v1/devices/{device_id}/heartbeat", tags=["devices"])
    async def heartbeat(device_id: str, body: HeartbeatIn, request: Request):
        """Agents report capabilities and their locally enforced state; the response renews the lease."""
        d = _device_by_token(request, device_id)
        policy = json.loads(d["policy"])
        policy["reported_paused"] = body.paused
        caps = body.capabilities.model_dump()
        if body.worker:
            caps["worker"] = body.worker.model_dump()
        if body.prefetch:
            caps["prefetch"] = body.prefetch.model_dump()
        if body.replica:
            caps["replica"] = body.replica.model_dump()
        if body.node_state:
            caps["node_state"] = body.node_state
        if body.telemetry:
            caps["telemetry"] = body.telemetry.model_dump()
        if body.contribution:
            caps["contribution"] = body.contribution.model_dump(exclude_none=True)
        yielding.observe(request.app, device_id, caps.get("contribution"))  # S8.2: the owner is back, or left
        if body.log_level:
            caps["log_level"] = body.log_level
        if body.update:
            caps["update"] = body.update.model_dump(exclude_none=True)
        if body.config_version is not None:
            caps["config_version"] = body.config_version
        consent = body.consent.model_dump_json() if body.consent else d["consent"]
        if body.consent and consent != d["consent"]:
            obs.log(log, logging.INFO, "consent changed", idle_data=body.consent.idle_data,
                    diagnostics=body.consent.diagnostics, policy_version=body.consent.policy_version)
        # A heartbeat is proof of life: a lost node is back (last_seen is kept to the second, too coarse to tell).
        was_lost = request.app.state.lost_devices.pop(device_id, None) is not None
        with S(request).tx() as c:
            c.execute("UPDATE devices SET capabilities = ?, policy = ?, last_seen = ?, consent = ? WHERE id = ?",
                      (json.dumps(caps), json.dumps(policy), iso(now()), consent, device_id))
        if was_lost:
            fleet.retry_now(request.app)  # back after being lost: a restore waiting for room may have it now
        if body.contribution and body.contribution.leaving_for in OS_NOTICES:
            # Its operating system is shutting down, sleeping or logging off, or its agent is stopping (D-43 part
            # D): it stops within a second or two, so it is gone now, as if it had failed a probe. Its next
            # heartbeat brings it back.
            await liveness.device_gone(request.app, device_id, _GOING[body.contribution.leaving_for])
        if telemetry.has_consent(json.loads(consent) if consent else None, {"net_edge"}):
            # The node's network and RTT to this coordinator (S5.1): diagnostics, recorded only on change.
            await run_in_threadpool(
                graph.observe, S(request), request.app.state.node_keys.key(device_id),
                body.capabilities.network.subnet if body.capabilities.network else None, body.capabilities.rtt_ms,
                graph.RttRule(refresh_h=settings.rtt_refresh_h, change_frac=settings.rtt_change_pct / 100),
                settings.org_id, settings.site_id)
        g = request.app.state.scheduler.group(d["group_id"])
        served, stage = next(((sv, st) for sv, st in g.stages() if st["device_id"] == device_id), (None, None))
        assignment = replicas.assignment_for(request.app, device_id)
        if assignment is None and stage:
            assignment = {"deployment_id": served.deployment_id, "layers": stage["layers"]}
        on_it = sorted(r for r, dep in g.serving.items() if assignment and dep == assignment["deployment_id"])
        public_policy = {k: v for k, v in policy.items() if k != "reported_paused"}
        # A worker without a decode probe yet is told where to get the reference model (S5.6).
        offer = None
        if body.worker and body.capabilities.decode_probe is None:
            offer = await run_in_threadpool(probe_offer, request.app)
            offer = offer and {**offer, "url": offer["url"].format(device_id=device_id)}
        pending = request.app.state.prefetch.get(d["group_id"])
        manifest = pending["manifests"].get(device_id) if pending else None
        reply = {"policy": public_policy, "policy_rev": d["policy_rev"], "lease_s": settings.lease_s,
                "assignment": assignment, "update": updates.offer(request.app, device_id, caps),
                # Lets the agent tag its own and its worker's log lines with the requests it is serving (D-11).
                "active_request_ids": on_it,
                "prefetch": {"deployment_id": pending["deployment_id"], **manifest} if manifest else None,
                "decode_probe_model": offer,
                "telemetry": {"interval_s": settings.telemetry_interval_s, "idle_after_s": settings.idle_after_s},
                # Contribution governor settings (S4.9): the agent applies them locally, under its owner's ceiling.
                "contribution": {"idle_after_s": settings.idle_after_s, "ramp_s": settings.ramp_s,
                                 "yield_level": settings.yield_level, "max_cpu_fraction": settings.max_cpu_fraction,
                                 "windows": settings.contribution_windows,
                                 "battery_handoff_s": settings.battery_handoff_s},  # D-43
                **diagnostics.heartbeat_extras(S(request), d)}
        # The group's node configuration version over the site's defaults; sharing off pauses it (S10.8).
        return node_config.apply(reply, node_config.current_version(S(request), d["group_id"]))

    @app.post("/api/v1/devices/{device_id}/telemetry", tags=["devices"])
    async def upload_telemetry(device_id: str, body: TelemetryBatchIn, request: Request):
        """Idle samples, state changes, health and error counts from an agent's on-disk buffer (S2.3, S2.4,
        S3.5). Repeats are ignored. Each record kind needs its own consent: idle data or diagnostics."""
        d = _device_by_token(request, device_id)
        kinds = {r.kind for r in body.records} or {"idle"}
        if not telemetry.has_consent(json.loads(d["consent"]) if d["consent"] else None, kinds):
            what = ("diagnostics" if telemetry.has_consent(json.loads(d["consent"]) if d["consent"] else None,
                                                           kinds & telemetry.IDLE_KINDS) else "idle-data collection")
            raise ApiError(403, "TELEMETRY_NO_CONSENT", f"The device owner has not consented to {what}.")
        node = request.app.state.node_keys.key(device_id)
        return await run_in_threadpool(telemetry.ingest, S(request), node, body, settings.org_id, settings.site_id,
                                       request.app.state.node_keys.key)

    @app.get("/api/v1/groups/{group_id}/devices/{device_id}/idle", tags=["devices"])
    async def idle_timeline(group_id: str, device_id: str, request: Request, hours: float = 24,
                            p: Principal = Depends(current)):
        """A device's idle samples and state changes, for its owner or a group administrator."""
        require_group(p, group_id)
        d = S(request).one("SELECT owner_id, name FROM devices WHERE id = ? AND group_id = ?", (device_id, group_id))
        if not d or (d["owner_id"] != p.member_id and not p.is_admin):
            raise not_found()
        hours = min(max(hours, 0.1), 24 * 90)
        node = request.app.state.node_keys.key(device_id)
        out = telemetry.timeline(S(request), node, now() - timedelta(hours=hours))
        return {"device_id": device_id, "name": d["name"], "hours": hours, **out}

    @app.get("/api/v1/groups/{group_id}/network", tags=["devices"])
    async def network(group_id: str, request: Request, p: Principal = Depends(current)):
        """The network graph of the group's devices: measured links, whether each link is fast enough to
        join a cluster, and each device's cluster (S5.4). Group administrators only."""
        require_group(p, group_id)
        require_admin(p)
        keys = request.app.state.node_keys
        devices = {keys.key(r["id"]): {"device_id": r["id"], "name": r["name"]} for r in S(request).all(
            "SELECT id, name FROM devices WHERE group_id = ? AND status != 'revoked'", (group_id,))}
        return await run_in_threadpool(graph.network_view, S(request), devices, cluster_policy(settings),
                                       settings.cluster_max_age_h, 3 * settings.bandwidth_every_h)

    @app.get("/api/v1/groups/{group_id}/devices/{device_id}/availability", tags=["devices"])
    async def availability(group_id: str, device_id: str, request: Request, horizon_min: int | None = None,
                           p: Principal = Depends(current)):
        """How likely a device is to stay idle (S6.1): the estimate for now, in its current state, and for each
        hour of the week (Monday 00:00 first, coordinator local time). Group administrators only."""
        require_group(p, group_id)
        require_admin(p)
        d = S(request).one("SELECT id, name, capabilities FROM devices WHERE id = ? AND group_id = ?"
                           " AND status != 'revoked'", (device_id, group_id))
        if not d:
            raise not_found()
        pred = request.app.state.predictor
        node = request.app.state.node_keys.key(device_id)
        state = json.loads(d["capabilities"] or "{}").get("node_state")
        term, est = pred.availability(node, state, horizon_min=horizon_min)
        return {"device_id": device_id, "name": d["name"], "node_state": state, "availability": round(term, 4),
                "now": est.as_dict(), "fitted_at": pred.updated_at, "window_days": pred.policy.window_days,
                "horizons_min": list(pred.policy.horizons_min), "week": pred.week(node, est.horizon_min)}

    @app.get("/api/v1/devices/{device_id}/model-file", tags=["devices"])
    async def model_file(device_id: str, request: Request):
        """Byte ranges of the model a device is assigned to prefetch (FR 30), for LAN or test use."""
        d = _device_by_token(request, device_id)
        pending = request.app.state.prefetch.get(d["group_id"])
        if not pending or device_id not in pending["manifests"]:
            raise ApiError(404, "NO_PREFETCH", "This device has no partition to download.")
        man = pending["manifests"][device_id]
        allowed = [(t["offset"], t["offset"] + t["nbytes"]) for t in man["tensors"]]
        m = re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers.get("range", ""))
        if not m:
            raise ApiError(416, "RANGE_REQUIRED", "Request one assigned byte range.")
        start, end = int(m.group(1)), int(m.group(2)) + 1
        if not any(a <= start and end <= b for a, b in allowed):  # only this device's own ranges
            raise ApiError(403, "RANGE_NOT_ASSIGNED", "That range is not part of this device's partition.")
        path = await run_in_threadpool(request.app.state.runtime.model_path, man["model"],
                                       pending["explanation"].get("model_file"))

        def chunks():
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start
                while left:
                    data = f.read(min(left, 1 << 20))
                    if not data:
                        return
                    left -= len(data)
                    yield data
        return StreamingResponse(chunks(), status_code=206, media_type="application/octet-stream",
                                 headers={"Content-Range": f"bytes {start}-{end - 1}/{path.stat().st_size}",
                                          "Content-Length": str(end - start)})

    @app.get("/api/v1/devices/{device_id}/probe-model", tags=["devices"])
    async def probe_model(device_id: str, request: Request):
        """The decode-probe reference model (S5.6), whole, for an enrolled device over the pinned channel."""
        _device_by_token(request, device_id)
        offer = await run_in_threadpool(probe_offer, request.app)
        if not offer:
            raise ApiError(404, "PROBE_MODEL_UNAVAILABLE", "This coordinator has no decode-probe model to serve.")
        path = request.app.state.runtime.model_path(PROBE_MODEL)

        def chunks():
            with open(path, "rb") as f:
                while data := f.read(1 << 20):
                    yield data
        return StreamingResponse(chunks(), media_type="application/octet-stream",
                                 headers={"Content-Length": str(offer["nbytes"])})

    @app.patch("/api/v1/devices/{device_id}/policy", tags=["devices"])
    async def update_policy(device_id: str, body: PolicyPatch, request: Request, p: Principal = Depends(current)):
        """Owners set limits; administrators may only disable. Agents also apply local ceilings (FR 07)."""
        store = S(request)
        d = store.one("SELECT * FROM devices WHERE id = ? AND group_id = ?", (device_id, p.group_id))
        if not d:
            raise not_found()
        changes = body.model_dump(exclude_none=True)
        is_owner = d["owner_id"] == p.member_id
        if not is_owner:
            if not p.is_admin or set(changes) - {"disabled"}:
                raise ApiError(403, "FORBIDDEN", "Only the device owner can change its contribution limits.")
        status = d["status"]
        if changes.pop("disabled", None):
            status = "disabled"
        policy = {**json.loads(d["policy"]), **changes}
        with store.tx() as c:
            c.execute("UPDATE devices SET policy = ?, policy_rev = policy_rev + 1, status = ? WHERE id = ?",
                      (json.dumps(policy), status, device_id))
            store.audit(c, p.group_id, p.member_id, "device.policy", device_id)
        return {"device_id": device_id, "status": status, "policy": {k: v for k, v in policy.items() if k != "reported_paused"}}

    @app.get("/api/v1/groups/{group_id}/devices", tags=["devices"])
    async def list_devices(group_id: str, request: Request, p: Principal = Depends(current)):
        require_group(p, group_id)
        out = []
        hardware = {d["id"]: json.loads(d["capabilities"]).get("hardware")
                    for d in S(request).all("SELECT id, capabilities FROM devices WHERE group_id = ?", (group_id,))}
        for prof in _profiles(S(request), group_id, settings, request.app.state.path_rtt,
                              netprobe.figures(request.app), _availability(request.app),
                              request.app.state.lost_devices, request.app.state.switching):
            state = ("unavailable" if not prof.ready else "paused" if prof.paused else
                     "incompatible" if prof.backend_digest not in (request.app.state.runtime.backend_digest,
                                                                   request.app.state.replica_runtime.backend_digest)
                     else "ready")
            out.append({"device_id": prof.device_id, "name": prof.name, "os": prof.os, "arch": prof.arch,
                        "state": state, "budget_bytes": prof.budget_bytes, "power": prof.power,
                        "worker_running": prof.endpoint is not None, "node_state": prof.node_state,
                        "link_mbps": prof.link_mbps, "availability": prof.availability,
                        "contribution_level": prof.contribution_level,
                        "hardware": hardware.get(prof.device_id)})
        return {"devices": out}

    # --- Deployments ------------------------------------------------------------------------
    @app.post("/api/v1/groups/{group_id}/deployment", tags=["deployments"])
    async def deploy(group_id: str, body: DeploymentIn, request: Request, p: Principal = Depends(current)):
        """Plan with the filter-and-score pipeline, then load (FR 13, FR 14, FR 31)."""
        require_group(p, group_id)
        require_admin(p)
        entry = replicas.model_entry(request.app, group_id, body.model)
        if not entry:
            raise ApiError(400, "UNKNOWN_MODEL", "That model is not in the group's catalog.")
        model, meta = entry
        sched = request.app.state.scheduler
        g = sched.group(group_id)
        if body.replace and (g.running or len(g.queue)):
            raise ApiError(409, "DEPLOYMENT_BUSY", "Wait for queued and running requests to finish.", True)
        local = getattr(request.app.state.runtime, "local_device", None)
        profiles = _profiles(S(request), group_id, settings, request.app.state.path_rtt,
                             await run_in_threadpool(netprobe.figures, request.app), _availability(request.app),
                             request.app.state.lost_devices, request.app.state.switching)
        caps = {r["id"]: json.loads(r["capabilities"]) for r in S(request).all(
            "SELECT id, capabilities FROM devices WHERE group_id = ?", (group_id,))}
        # Router v1 (S7.2): whole-model replicas when a node can hold the model alone, else a split.
        replica_policy = PlacementPolicy(backend_digest=request.app.state.replica_runtime.backend_digest,
                                         local_device=local)
        kind, why, nodes = replicas.route(profiles, caps, model, replica_policy, body, local)
        if kind == "replica" and not meta.get("sha256"):
            if body.route == "replica":
                raise ApiError(409, "PLACEMENT_INFEASIBLE", "This model has no pinned file for replicas.")
            kind, why, nodes = "split", "the model has no pinned file to give a replica", []
        if body.autoscale and kind != "replica":
            raise ApiError(409, "PLACEMENT_INFEASIBLE", f"Autoscaling scales replicas, and this model is served as "
                           f"a split ({why}). Deploy it without autoscale, with standby: true for recovery.")
        if kind == "replica":
            plans = [replicas.replica_plan(n, model, replica_policy, why, body.slots, meta) for n in nodes]
        else:
            policy = PlacementPolicy(backend_digest=request.app.state.runtime.backend_digest,
                                     require_all=body.require_all, local_device=local,
                                     active_sequences=settings.active_generations)
            explanation = plan(profiles, model, policy, standby.last_order(S(request), group_id, model.name))
            if not explanation["feasible"]:
                raise ApiError(409, "PLACEMENT_INFEASIBLE", explanation.get("reason", "No feasible placement."),
                               extra={"explanation": explanation})
            explanation.update({"route": "split", "route_reason": why, "standby": False,
                                "request": body.model_dump(), "model_file": replicas.pinned_file(meta)})
        if body.replace:  # release the previous backends before loading a new revision
            replicas.cancel(request.app, group_id)
            await standby.cancel_loads(request.app, group_id)
            for old in list(g.deployments):
                await unload(request.app, old)
            sched.set_deployment(group_id, None, None)
            with S(request).tx() as c:
                c.execute("UPDATE deployments SET state = 'retired' WHERE group_id = ? AND state != 'retired'",
                          (group_id,))
                c.execute("DELETE FROM autoscale WHERE group_id = ?", (group_id,))  # S8.9: the new deployment decides
                c.execute("DELETE FROM kept_copies WHERE group_id = ?", (group_id,))  # D-43: likewise
        if kind == "split":  # the fleet counts it as a copy from here on, so it does not restore one beside it
            g.deploying.add(model.name)
        fleet.keep(request.app, group_id, model.name, kind, len(plans) if kind == "replica" else 1 + body.standby,
                   body.slots, p.member_id)
        if kind == "replica":
            ids = [replicas.start(request.app, group_id, model.name, e, meta, p.member_id) for e in plans]
            if body.autoscale:
                fleet.enable(request.app, group_id, model.name, body.slots, p.member_id)
            return JSONResponse({"deployment_id": ids[0], "deployments": ids, "model": model.name, "route": "replica",
                                 "route_reason": why, "state": "loading", "explanation": plans[0]}, status_code=202)
        dep_id = new_id("dep")
        with S(request).tx() as c:
            c.execute("INSERT INTO deployments VALUES (?,?,?,?,?,?,?)",
                      (dep_id, group_id, model.name, policy.backend_digest, json.dumps(explanation), "loading", iso(now())))
        request.app.state.prefetch.pop(group_id, None)
        request.app.state.prefetch_errors.pop(group_id, None)
        if body.prefetch:
            try:
                return await _start_prefetch(request, group_id, dep_id, model.name, meta, explanation, p.member_id)
            finally:
                g.deploying.discard(model.name)  # counted as a pending prefetch now
        try:
            try:
                loaded = await load_now(request.app, group_id, dep_id, explanation, p.member_id)
            except RuntimeFailure as e:
                raise ApiError(503 if e.retryable else 409, e.code, e.message, e.retryable)
            out = {"deployment_id": dep_id, "model": model.name, "state": "ready", "loaded": loaded,
                   "explanation": explanation}
            if body.standby:  # S8.4: a second split on other nodes, ready to take over
                sid = await standby.deploy_split(request.app, group_id, model.name, body.model_dump(), standby=True,
                                                 kind="standby", t0=time.perf_counter(), reason="requested at deploy")
                out["standby"] = {"deployment_id": sid, "state": "ready" if sid else "infeasible"}
        finally:
            g.deploying.discard(model.name)  # until the standby is loaded too: the fleet must not load one beside it
        return out

    async def _start_prefetch(request: Request, group_id: str, dep_id: str, model_name: str, meta: dict,
                              explanation: dict, member_id: str):
        runtime, store = request.app.state.runtime, S(request)
        if not hasattr(runtime, "stage_tensors") or not meta.get("sha256"):
            _fail_deployment(store, group_id, dep_id, "PREFETCH_UNSUPPORTED")
            raise ApiError(409, "PREFETCH_UNSUPPORTED", "This backend or model cannot prefetch partitions.")
        local = getattr(runtime, "local_device", None)
        url = (f"/api/v1/devices/{{device_id}}/model-file" if settings.model_source == "coordinator"
               or not meta.get("url") else meta["url"])  # a group's own model has no other source
        try:
            manifests = await run_in_threadpool(partition.build, runtime, model_name, meta, explanation["stages"], url,
                                                request.app.state.tensor_hash_dir)
        except (RuntimeFailure, ValueError) as e:
            _fail_deployment(store, group_id, dep_id, "PREFETCH_UNSUPPORTED", str(e))
            raise ApiError(409, "PREFETCH_UNSUPPORTED", getattr(e, "message", str(e)))
        remote = {st["device_id"] for st in explanation["stages"] if st["name"] != local}
        manifests = {k: {**v, "url": v["url"].replace("{device_id}", k)} for k, v in manifests.items() if k in remote}
        with store.tx() as c:
            c.execute("UPDATE deployments SET state = 'preparing' WHERE id = ?", (dep_id,))
            store.audit(c, group_id, member_id, "deployment.prefetch", dep_id)
        request.app.state.prefetch[group_id] = {"deployment_id": dep_id, "explanation": explanation,
                                                "manifests": manifests, "member_id": member_id,
                                                "started": time.monotonic()}
        summary = [{"device_id": k, "tensors": len(v["tensors"]), "bytes_prefetch": v["bytes_prefetch"],
                    "bytes_stage": v["bytes_stage"]} for k, v in manifests.items()]
        return JSONResponse({"deployment_id": dep_id, "model": model_name, "state": "preparing",
                             "prefetch": summary, "explanation": explanation}, status_code=202)

    @app.get("/api/v1/groups/{group_id}/deployment", tags=["deployments"])
    async def get_deployment(group_id: str, request: Request, p: Principal = Depends(current)):
        require_group(p, group_id)
        row = S(request).one("SELECT * FROM deployments WHERE group_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                             (group_id,))
        if not row:
            return {"state": "unavailable", "deployment_id": None}
        out = {"deployment_id": row["id"], "model": row["model"], "state": row["state"]}
        pending = request.app.state.prefetch.get(group_id)
        if pending and pending["deployment_id"] == row["id"]:
            out["prefetch"] = _prefetch_progress(S(request), pending)
        err = request.app.state.prefetch_errors.get(group_id)
        if err and row["state"] == "failed":
            out["error"] = err
        err = request.app.state.replica_errors.get(row["id"])
        if err and row["state"] == "failed":
            out["error"] = err
        if p.is_admin:
            out["explanation"] = json.loads(row["placement"])
        # Every deployment of the group that is not retired (S7.3): replicas, splits, models side by side.
        out["deployments"] = []
        for r in S(request).all("SELECT id, model, state, placement FROM deployments WHERE group_id = ? AND state"
                                " IN ('loading', 'preparing', 'ready') ORDER BY created_at, rowid", (group_id,)):
            pl = json.loads(r["placement"])
            out["deployments"].append({"deployment_id": r["id"], "model": r["model"], "state": r["state"],
                                       "route": pl.get("route", "split"), "nodes": [s["device_id"] for s in pl["stages"]],
                                       "slots": pl.get("slots", 1)})
        return out

    @app.get("/api/v1/groups/{group_id}/queue", tags=["deployments"])
    async def queue_view(group_id: str, request: Request, p: Principal = Depends(current)):
        """Content-free queue view for administrators: positions and states, never prompts."""
        require_group(p, group_id)
        require_admin(p)
        g = request.app.state.scheduler.group(group_id)
        names = {r["id"]: r["display_name"] for r in S(request).all("SELECT id, display_name FROM members WHERE group_id = ?",
                                                                     (group_id,))}
        items = [{"position": i + 1, "request_id": rid, "member": names.get(g.queue.member_of(rid)), "state": "queued"}
                 for i, rid in enumerate(g.queue.service_order())]
        running = [{"request_id": rid, "state": "running"} for rid in g.running]
        return {"running": running, "queued": items}

    # --- Conversations ----------------------------------------------------------------------
    def _branch_out(row) -> dict:
        return {"branch_id": row["id"], "visibility": row["visibility"], "title": row["title"],
                "owner_id": row["owner_id"], "source_branch_id": row["source_branch_id"], "created_at": row["created_at"],
                "temporary": bool(row["temporary"]), "keep_until": row["retention_deadline"]}

    @app.post("/api/v1/conversations", status_code=201, tags=["conversations"])
    async def create_conversation(body: ConversationIn, request: Request, p: Principal = Depends(current)):
        if not can_create_with_visibility(p, body.visibility):
            raise ApiError(403, "FORBIDDEN", "This credential cannot create shared conversations.")
        bid = new_id("br")
        retention = chat.history_days(S(request), settings, p.group_id)
        # A guest's chats, and a chat its owner asked not to keep, are temporary (S9.5, D-26).
        temporary = body.temporary or chat.is_guest(S(request), p.member_id)
        with S(request).tx() as c:
            S(request).create_branch(c, bid, p.group_id, p.member_id, body.visibility.value,
                                     body.title or "New conversation", retention,
                                     temporary_hours=settings.temporary_hours if temporary else None)
        return _branch_out(S(request).one("SELECT * FROM branches WHERE id = ?", (bid,)))

    @app.get("/api/v1/conversations", tags=["conversations"])
    async def list_conversations(request: Request, p: Principal = Depends(current)):
        rows = S(request).all("SELECT * FROM branches WHERE group_id = ? AND deleted_at IS NULL AND "
                              "(visibility = 'group' OR owner_id = ?) AND temporary = 0 ORDER BY created_at DESC",
                              (p.group_id, p.member_id))
        return {"conversations": [_branch_out(r) for r in rows if can_read_branch(p, _branch(r))]}

    @app.get("/api/v1/conversations/{branch_id}", tags=["conversations"])
    async def get_conversation(branch_id: str, request: Request, p: Principal = Depends(current)):
        row = _load_branch(S(request), p, branch_id)
        msgs = [{"message_id": m["id"], "role": m["role"], "content": m["content"], "completion_state": m["completion_state"],
                 "created_at": m["created_at"]} for m in S(request).branch_messages(branch_id)]
        # The caller's question still waiting for its answer, so a reopened or reloaded chat can follow or stop it.
        pending = S(request).one("SELECT * FROM requests WHERE branch_id = ? AND member_id = ? AND status IN "
                                 "('queued','reserved','running') ORDER BY created_at DESC", (branch_id, p.member_id))
        return {**_branch_out(row), "messages": msgs, "pending_request": _admission_out(pending) if pending else None}

    @app.delete("/api/v1/conversations/{branch_id}", status_code=204, tags=["conversations"])
    async def delete_conversation(branch_id: str, request: Request, p: Principal = Depends(current)):
        row = _load_branch(S(request), p, branch_id)
        if not can_delete_branch(p, _branch(row)):
            raise ApiError(403, "FORBIDDEN", "Only the conversation owner can delete it.")
        with S(request).tx() as c:
            c.execute("UPDATE branches SET deleted_at = ? WHERE id = ?", (iso(now()), branch_id))
            c.execute("DELETE FROM messages WHERE branch_id = ?", (branch_id,))  # purge live content
            S(request).audit(c, p.group_id, p.member_id, "conversation.delete", branch_id)

    @app.post("/api/v1/conversations/{branch_id}/fork", status_code=201, tags=["conversations"])
    async def fork(branch_id: str, body: ForkIn, request: Request, p: Principal = Depends(current)):
        """Visibility changes create a new branch with immutable visibility (FR 18)."""
        store = S(request)
        row = _load_branch(store, p, branch_id)
        source_msgs = store.branch_messages(branch_id)
        try:
            copy_ids = plan_fork(p, _branch(row), body.visibility, [m["id"] for m in source_msgs],
                                 body.include_message_ids, body.include_all, body.preview_confirmed)
        except ForkError as e:
            status = {"NOT_FOUND": 404, "FORBIDDEN": 403}.get(e.code, 409)
            raise ApiError(status, e.code, str(e))
        by_id = {m["id"]: m for m in source_msgs}
        bid = new_id("br")
        # Titles can carry private text (they default to the first message), so a widening fork
        # never inherits one; the user names the shared branch explicitly or gets a neutral title.
        widening = row["visibility"] == Visibility.PRIVATE.value and body.visibility is Visibility.GROUP
        title = body.title or ("Shared conversation" if widening else row["title"])
        retention = chat.history_days(store, settings, p.group_id)
        with store.tx() as c:
            store.create_branch(c, bid, p.group_id, p.member_id, body.visibility.value,
                                title, retention, source=branch_id,
                                temporary_hours=settings.temporary_hours if row["temporary"] else None)
            for mid in copy_ids:
                m = by_id[mid]
                store.add_message(c, new_id("msg"), bid, m["author_id"], m["role"], m["content"], m["completion_state"])
            store.audit(c, p.group_id, p.member_id, "conversation.fork", bid,
                        json.dumps({"source": branch_id, "copied": copy_ids, "visibility": body.visibility.value}))
        return {**_branch_out(store.one("SELECT * FROM branches WHERE id = ?", (bid,))), "copied_message_ids": copy_ids}

    # --- Inference requests -------------------------------------------------------------------
    @app.post("/api/v1/requests", status_code=202, tags=["requests"])
    async def create_request(body: RequestIn, request: Request, p: Principal = Depends(current)):
        return admit_request(request, p, body)

    @app.get("/api/v1/requests/{request_id}", tags=["requests"])
    async def get_request(request_id: str, request: Request, p: Principal = Depends(current)):
        r = S(request).one("SELECT * FROM requests WHERE id = ? AND member_id = ?", (request_id, p.member_id))
        if not r:
            raise not_found()
        out = request_status(request, r)
        return out

    @app.post("/api/v1/requests/{request_id}/cancel", tags=["requests"])
    async def cancel_request(request_id: str, request: Request, p: Principal = Depends(current)):
        r = S(request).one("SELECT * FROM requests WHERE id = ? AND group_id = ?", (request_id, p.group_id))
        if not r or (r["member_id"] != p.member_id and not p.is_admin):
            raise not_found()
        if RequestState(r["status"]) in TERMINAL:
            return {"request_id": request_id, "status": r["status"]}
        request.app.state.scheduler.cancel(p.group_id, request_id)
        await asyncio.sleep(0)
        return {"request_id": request_id, "status": "cancelling"}

    @app.get("/api/v1/requests/{request_id}/events", tags=["requests"])
    async def events(request_id: str, request: Request, p: Principal = Depends(current)):
        """Owner-scoped event stream with replay from Last-Event-ID (spec 9.3)."""
        r = S(request).one("SELECT * FROM requests WHERE id = ? AND member_id = ?", (request_id, p.member_id))
        ch = request.app.state.scheduler.channels.get(request_id)
        if not r or not ch:
            raise not_found()
        after = int(request.headers.get("last-event-id", "0") or 0)

        async def gen():
            async for ev in ch.iterate(after):
                yield _sse(ev)
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})


def request_status(request: Request, r) -> dict:
    out = {"request_id": r["id"], "attempt": r["attempt"], "status": r["status"], "visibility": r["visibility"],
           "branch_id": r["branch_id"], "deployment_id": r["deployment_id"], "finish_reason": r["finish_reason"],
           "error_code": r["error_code"], "error_reference": r["error_reference"],
           "usage": {"prompt_tokens": r["prompt_tokens"], "completion_tokens": r["completion_tokens"]}}
    if r["status"] == "queued":
        out["position"] = request.app.state.scheduler.position(r["group_id"], r["id"])
    return out


def admit_request(request: Request, p: Principal, body: RequestIn) -> dict:
    """Shared admission path for chat and API callers (FR 15, FR 22, FR 24, FR 25)."""
    store, sched, settings = S(request), request.app.state.scheduler, request.app.state.settings
    g = sched.group(p.group_id)
    model = g.model_of(body.model)
    # Another network's deployment of the model counts as serving it (S8.10).
    serving = g.serving_model(model) or [s for s in g.peers.values() if s.model == model]
    if not serving and body.model != DEFAULT_MODEL and body.model not in known_models(request.app, p.group_id):
        raise ApiError(400, "UNKNOWN_MODEL", "Unknown model. Use group-default or a model from /v1/models.")
    if not g.deployments and not g.peers:
        raise ApiError(503, "MODEL_UNAVAILABLE", "The model is not ready. Try again when it is.", True)
    if not serving:
        raise ApiError(503, "MODEL_UNAVAILABLE", "That model has no ready deployment in this group.", True)
    if not can_create_with_visibility(p, body.visibility):
        raise ApiError(403, "FORBIDDEN", "This credential needs the share scope to create shared content.")

    payload_fp = hashlib.sha256(body.model_dump_json(exclude={"client_request_id"}).encode()).hexdigest()
    if body.client_request_id:
        prior = store.one("SELECT * FROM requests WHERE member_id = ? AND client_request_id = ? AND created_at > ?",
                          (p.member_id, body.client_request_id, iso(now() - timedelta(hours=24))))
        if prior:
            if prior["payload_fingerprint"] != payload_fp:
                raise ApiError(409, "IDEMPOTENCY_CONFLICT", "This client_request_id was used with different content.")
            return _admission_out(prior)

    history, branch_id = [], body.branch_id
    if branch_id:
        row = _load_branch(store, p, branch_id)
        b = _branch(row)
        if b.visibility is not body.visibility:
            raise ApiError(409, "VISIBILITY_CONFLICT", "The request visibility does not match the conversation.")
        if not can_write_branch(p, b):
            raise ApiError(403, "SINGLE_WRITER", "Shared conversations have one writer; fork it to continue.")
        # One question at a time in a conversation: the next waits for this answer (Colin, 2026-12-29).
        if store.one("SELECT 1 FROM requests WHERE branch_id = ? AND status IN ('queued','reserved','running')",
                     (branch_id,)):
            raise ApiError(409, "REQUEST_IN_PROGRESS", "This chat is still waiting for an answer. Wait for it, stop "
                           "it, or start a new chat to ask something else.")
        history = [m for m in store.branch_messages(branch_id) if m["completion_state"] == "complete"]

    new_msgs = [m.model_dump() for m in body.messages]
    # What every deployment of the model can hold: a model keeps the context it was added with.
    limit = min([settings.max_context_tokens] + [int(m["max_context_tokens"]) for s in serving
                                                 if isinstance(m := s.placement.get("model"), dict)
                                                 and m.get("max_context_tokens")])
    prompt = context_tokens([{"content": m["content"]} for m in history] + new_msgs)
    max_output = body.max_output_tokens
    if max_output is None:
        max_output = min(settings.default_output_tokens, settings.max_output_tokens, max(256, limit - prompt))
    elif max_output > settings.max_output_tokens:
        raise ApiError(400, "INVALID_FIELDS", f"max_output_tokens can be at most {settings.max_output_tokens} here.")
    used = prompt + max_output
    if used > limit:
        raise ApiError(422, "CONTEXT_TOO_LONG",
                       f"Prompt, history, and reserved output need {used} tokens; the limit is "
                       f"{limit}. Start a new conversation or shorten the message.")
    _check_limits(request.app, p, max_output)
    try:
        sched.check_capacity(p.group_id, p.member_id)
    except QueueFull as e:
        msg = ("You already have the maximum number of waiting requests." if e.scope == "member"
               else "The group's queue is full.")
        raise ApiError(429, "QUEUE_FULL", msg, True, headers={"Retry-After": "10"})

    rid = new_id("req")
    retention = chat.history_days(store, settings, p.group_id)
    guest = chat.is_guest(store, p.member_id)
    with store.tx() as c:
        if not branch_id:
            branch_id = new_id("br")
            title = (new_msgs[-1]["content"][:60] or "New conversation")
            store.create_branch(c, branch_id, p.group_id, p.member_id, body.visibility.value, title, retention,
                                temporary_hours=settings.temporary_hours if guest else None)
        ids = [m["id"] for m in history]
        for m in new_msgs:
            mid = new_id("msg")
            store.add_message(c, mid, branch_id, p.member_id, m["role"], m["content"])
            ids.append(mid)
        # deployment_id is where the request is expected to run; the scheduler records where it really ran.
        c.execute("INSERT INTO requests (id, group_id, member_id, branch_id, deployment_id, visibility, status, "
                  "context_message_ids, max_output_tokens, temperature, seed, client_request_id, payload_fingerprint, "
                  "created_at, updated_at, model) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (rid, p.group_id, p.member_id, branch_id, serving[-1].deployment_id, body.visibility.value, "queued",
                   json.dumps(ids), max_output, body.temperature, body.seed, body.client_request_id,
                   payload_fp, iso(now()), iso(now()), model))
        store.audit(c, p.group_id, p.member_id, "request.admit", rid)
    sched.admit(p.group_id, p.member_id, rid, model, people.rank_of(store, settings, p.member_id))
    request.app.state.request_times.setdefault((p.group_id, p.member_id), deque()).append(time.monotonic())
    with obs.bound(request_id=rid, deployment_id=serving[-1].deployment_id):
        obs.log(log, logging.INFO, "request admitted", visibility=body.visibility.value,
                max_output_tokens=max_output, context_messages=len(ids))
    return _admission_out(store.one("SELECT * FROM requests WHERE id = ?", (rid,)))


def _check_limits(app, p: Principal, max_output_tokens: int) -> None:
    """Per-user limits (S8.1): a rolling one-minute request rate, and output tokens per UTC day, counting what is
    already queued or running at its maximum. Both answer 429 with Retry-After."""
    settings = app.state.settings
    times = app.state.request_times.setdefault((p.group_id, p.member_id), deque())
    cutoff = time.monotonic() - 60
    while times and times[0] < cutoff:
        times.popleft()
    if len(times) >= settings.rate_per_minute:
        wait = max(1, int(times[0] - cutoff) + 1)
        raise ApiError(429, "REQUEST_RATE_LIMITED", f"You can send {settings.rate_per_minute} requests a minute. "
                       f"Try again in {wait} s.", True, headers={"Retry-After": str(wait)})
    if settings.daily_output_tokens:
        day = now().replace(hour=0, minute=0, second=0, microsecond=0)
        row = app.state.store.one(
            "SELECT COALESCE(SUM(CASE WHEN status IN ('queued','reserved','running') THEN max_output_tokens"
            " ELSE COALESCE(completion_tokens, 0) END), 0) AS used FROM requests WHERE member_id = ? AND created_at >= ?",
            (p.member_id, iso(day)))
        if row["used"] + max_output_tokens > settings.daily_output_tokens:
            wait = int((day + timedelta(days=1) - now()).total_seconds()) + 1
            raise ApiError(429, "QUOTA_EXCEEDED", f"Today's limit is {settings.daily_output_tokens} output tokens; "
                           f"{row['used']} are used or reserved. It resets at midnight UTC.", True,
                           headers={"Retry-After": str(wait)})


def known_models(app, group_id: str) -> set[str]:
    """Models a request may name: the catalog, plus the group's own models (S7.5)."""
    own = {r["name"] for r in app.state.store.all("SELECT name FROM models WHERE group_id = ? AND removed_at IS NULL",
                                                  (group_id,))}
    return set(CATALOG) | own


def _admission_out(r) -> dict:
    return {"request_id": r["id"], "status": r["status"], "visibility": r["visibility"], "branch_id": r["branch_id"],
            "deployment_id": r["deployment_id"], "status_url": f"/api/v1/requests/{r['id']}",
            "events_url": f"/api/v1/requests/{r['id']}/events"}


def app_from_env() -> FastAPI:
    """The uvicorn factory: reads the site config (IDLEMESH_SITE_CONFIG), sets up JSON logging, builds the app."""
    from .. import site_config  # local import: tests build apps directly and need no YAML

    site = site_config.from_env()
    if site:
        obs.setup_logging(site.logging.level, site.log_file(), int(site.logging.max_mb * 1024 * 1024),
                          site.logging.keep)
        obs.set_site(site.site.org_id, site.site.site_id)
    else:
        obs.setup_logging("info")
    app = create_app(Settings.from_site(site) if site else None)
    app.state.site = site
    obs.log(log, logging.INFO, "coordinator starting", runtime=type(app.state.runtime).__name__,
            site_config=os.environ.get(site_config.ENV) is not None, telemetry_tier=site.telemetry.tier if site else None,
            db_sync=app.state.store.sync)
    return app
