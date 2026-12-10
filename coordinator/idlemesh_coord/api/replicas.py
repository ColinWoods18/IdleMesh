"""Replica deployments (S7.1 to S7.3, D-05, D-31; docs/design/replica-serving.md).

The router (S7.2) serves a model as whole-model replicas when an eligible node can hold it alone and its agent
can run llama-server; otherwise the model is split, as before. Replicas load asynchronously: the heartbeat
reply assigns the node its replica (model file, checks and an API key), the node downloads the model and starts
llama-server, and the liveness monitor calls `advance` until the replica answers through its tunnel. A replica
that fails or times out fails its deployment with a code; the group's other deployments are not touched.

The API key exists only in memory here and in the node's environment. It is never stored in the deployment's
explanation, which administrators can read.
"""
import dataclasses
import asyncio
import hashlib
import json
import logging
import secrets
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from .. import obs
from ..catalog import CATALOG, MODEL_FILES
from ..domain.placement import ModelSpec, PlacementPolicy, plan
from ..runtime.base import RuntimeFailure
from ..security import new_id
from ..store import iso, now
from ..transport import TunnelError
from .errors import ApiError

log = logging.getLogger("idlemesh_coord.replicas")


def init(app) -> None:
    app.state.replica_pending = {}   # deployment id -> what is needed to finish loading it
    app.state.replica_keys = {}      # deployment id -> API key (memory only)
    app.state.verified_files = {}    # path -> sha256 already checked
    app.state.replica_errors = {}    # deployment id -> why it failed


# --- the model file a replica downloads ---------------------------------------------------------------------
def model_entry(app, group_id: str, name: str) -> tuple[ModelSpec, dict] | None:
    """A model's placement spec and file metadata: the group's own models (S7.5) first, then the catalog."""
    row = app.state.store.one("SELECT * FROM models WHERE group_id = ? AND name = ? AND removed_at IS NULL",
                              (group_id, name))
    if row:
        spec = json.loads(row["spec"])
        return ModelSpec(**spec), {"file": row["file"], "sha256": row["sha256"], "license": row["license"],
                                   "nbytes": row["nbytes"], "own": True}
    if name in CATALOG and name in MODEL_FILES:
        return CATALOG[name], dict(MODEL_FILES[name])
    if name in CATALOG:
        return CATALOG[name], {}
    return None


def pinned_file(meta: dict) -> dict | None:
    """The file and hash a split plan carries, so the llama.cpp runtime can load a group's own model (S7.5)."""
    return {"file": meta["file"], "sha256": meta["sha256"]} if meta.get("file") and meta.get("sha256") else None


def model_path(app, meta: dict) -> Path:
    """Where this coordinator keeps a model file: beside the llama.cpp runtime's models, else settings.model_dir."""
    runtime_dir = getattr(app.state.runtime, "model_dir", None)
    base = Path(runtime_dir or app.state.settings.model_dir or ".")
    return base / meta["file"]


def verified_path(app, meta: dict) -> Path:
    """The model file, checked against its SHA-256 the first time (blocking: call from a thread)."""
    path = model_path(app, meta)
    if not path.is_file():
        raise RuntimeFailure("MODEL_MISSING", f"Model file {meta['file']} is not on the coordinator.", False)
    if app.state.verified_files.get(str(path)) != meta["sha256"]:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while chunk := f.read(1 << 22):
                h.update(chunk)
        if h.hexdigest() != meta["sha256"]:
            raise RuntimeFailure("MODEL_HASH_MISMATCH", "Model file failed hash verification.", False)
        app.state.verified_files[str(path)] = meta["sha256"]
    return path


# --- routing (S7.2) --------------------------------------------------------------------------------------------
def can_replica(cap: dict) -> bool:
    w = cap.get("worker") or {}
    return bool(w.get("can_replica")) and w.get("state") == "running"


def route(profiles, caps: dict[str, dict], model: ModelSpec, policy: PlacementPolicy, body,
          local: str | None) -> tuple[str, str, list]:
    """Decide how to serve `model`: ("replica", why, [device profiles]) or ("split", why, [])."""
    if body.route == "split":
        return "split", "split requested", []
    if body.route == "auto" and (body.require_all or body.prefetch):
        return "split", "require_all or prefetch requested, which only a split uses", []
    if body.route == "replica" and (body.require_all or body.prefetch):
        raise ApiError(400, "INVALID_FIELDS", "require_all and prefetch apply to split deployments only.")
    whole = plan(profiles, model, dataclasses.replace(policy, whole_model=True))
    fits = set(whole.get("single_device_fit", []))
    order = [s["device_id"] for s in whole.get("scores", [])]
    by_id = {p.device_id: p for p in profiles}
    nodes = [by_id[d] for d in order if d in fits and by_id[d].name != local and can_replica(caps.get(d, {}))]
    if nodes:
        why = (f"fits one node: {len(nodes)} eligible node(s) can hold the whole model "
               f"({model.layers} layers); {min(body.replicas, len(nodes))} replica(s) requested")
        return "replica", why, nodes[:body.replicas]
    if body.route == "replica":
        reason = ("no eligible node can hold the whole model and run llama-server" if not fits else
                  "the nodes that fit cannot run llama-server (no llama-server beside the worker, or no worker)")
        raise ApiError(409, "PLACEMENT_INFEASIBLE", f"Cannot serve this model as a replica: {reason}.",
                       extra={"explanation": whole})
    return "split", ("no single eligible node can hold the whole model" if not fits else
                     "the nodes that fit cannot run llama-server"), []


def replica_plan(profile, model: ModelSpec, policy: PlacementPolicy, why: str, slots: int, meta: dict) -> dict:
    """The explanation for one replica: the whole model on one node, no network term (tokens stream back; no
    round trip sits on the decode path)."""
    one = PlacementPolicy(backend_digest=policy.backend_digest, headroom_fraction=policy.headroom_fraction,
                          active_sequences=slots, local_device=profile.name, weights=policy.weights,
                          backend_cost=policy.backend_cost, whole_model=True)
    out = plan([profile], model, one)
    if not out["feasible"]:
        raise ApiError(409, "PLACEMENT_INFEASIBLE", f"{profile.name}: {out.get('reason')}",
                       extra={"explanation": out})
    out.update({"route": "replica", "route_reason": why, "slots": slots, "model_sha256": meta.get("sha256")})
    return out


# --- loading ------------------------------------------------------------------------------------------------
def start(app, group_id: str, model_name: str, explanation: dict, meta: dict, member_id: str) -> str:
    """Create one replica deployment in state `loading` and hand it to its node at the next heartbeat."""
    store = app.state.store
    dep_id = new_id("dep")
    stage = explanation["stages"][0]
    with store.tx() as c:
        c.execute("INSERT INTO deployments VALUES (?,?,?,?,?,?,?)",
                  (dep_id, group_id, model_name, explanation["policy"]["backend_digest"], json.dumps(explanation),
                   "loading", iso(now())))
        store.audit(c, group_id, member_id, "deployment.replica", dep_id, stage["device_id"])
    app.state.replica_keys[dep_id] = secrets.token_urlsafe(24)
    app.state.replica_pending[dep_id] = {"group_id": group_id, "device_id": stage["device_id"], "model": model_name,
                                         "meta": meta, "explanation": explanation, "member_id": member_id,
                                         "started": time.monotonic(), "task": None}
    obs.log(log, logging.INFO, "replica assigned", deployment_id=dep_id, model=model_name, device=stage["device_id"])
    return dep_id


def assignment_for(app, device_id: str) -> dict | None:
    """The replica a device should serve: pending or ready. None when it has none."""
    for dep_id, p in app.state.replica_pending.items():
        if p["device_id"] == device_id:
            return _assignment(app, dep_id, p["model"], p["meta"], p["explanation"], device_id)
    for g in app.state.scheduler.groups.values():
        for served in g.deployments.values():
            if served.route == "replica" and served.placement["stages"][0]["device_id"] == device_id:
                p = served.placement
                return _assignment(app, served.deployment_id, served.model, p.get("_meta", {}), p, device_id)
    return None


def _assignment(app, dep_id: str, model: str, meta: dict, explanation: dict, device_id: str) -> dict | None:
    key = app.state.replica_keys.get(dep_id)
    if not key or not meta.get("sha256"):
        return None
    nbytes = meta.get("nbytes")
    if nbytes is None:
        try:
            nbytes = model_path(app, meta).stat().st_size
        except OSError:
            return None
    return {"deployment_id": dep_id, "layers": explanation["stages"][0]["layers"], "route": "replica",
            "replica": {"deployment_id": dep_id, "model": model, "file": meta["file"], "sha256": meta["sha256"],
                        "nbytes": nbytes, "url": f"/api/v1/devices/{device_id}/replica-model",
                        "api_key": key, "slots": explanation.get("slots", 1),
                        # llama-server shares its context among its slots; the plan reserved the KV for this much
                        "ctx": int((explanation.get("model") or {}).get("max_context_tokens") or 4096)
                        * explanation.get("slots", 1)}}


def fail(app, dep_id: str, code: str, detail: str) -> None:
    p = app.state.replica_pending.pop(dep_id, None)
    app.state.replica_keys.pop(dep_id, None)
    if not p:
        return
    store = app.state.store
    with store.tx() as c:
        c.execute("UPDATE deployments SET state = 'failed' WHERE id = ?", (dep_id,))
        store.audit(c, p["group_id"], None, "deployment.failed", dep_id, f"{code}: {detail}"[:300])
    app.state.replica_errors[dep_id] = {"code": code, "message": detail[:300]}
    obs.log(log, logging.WARNING, "replica failed", error_code=code, deployment_id=dep_id, detail=detail[:300])


def cancel(app, group_id: str) -> None:
    """Withdraw a group's pending replicas (a new deployment replaces them)."""
    for dep_id in [d for d, p in app.state.replica_pending.items() if p["group_id"] == group_id]:
        task = app.state.replica_pending[dep_id].get("task")
        if task and not task.done():
            task.cancel()
        app.state.replica_pending.pop(dep_id, None)
        app.state.replica_keys.pop(dep_id, None)


async def advance(app) -> None:
    """From the liveness monitor: start loading each replica whose node reports it running; fail on a node's
    reported error or a timeout."""
    store, settings = app.state.store, app.state.settings
    for dep_id, p in list(app.state.replica_pending.items()):
        if p["task"] is not None:
            continue  # loading
        d = store.one("SELECT capabilities, public_key FROM devices WHERE id = ?", (p["device_id"],))
        cap = json.loads(d["capabilities"]) if d else {}
        rep = cap.get("replica") or {}
        worker = cap.get("worker") or {}
        if rep.get("deployment_id") == dep_id and rep.get("state") == "failed":
            fail(app, dep_id, "PREFETCH_FAILED", f"the node could not get the model: {rep.get('error')}")
            continue
        if (worker.get("mode") == "replica" and worker.get("deployment_id") == dep_id
                and worker.get("state") != "running" and "memory cap" in (worker.get("last_stop_reason") or "")):
            # Its node's memory cap stopped the replica while it loaded: it will not start again by itself (the
            # agent waits for a higher cap), so fail now with the reason rather than "loading" for hours.
            fail(app, dep_id, "MEMORY_CAP_EXCEEDED", f"the node's memory cap is too small for this model: its worker "
                 f"used {worker.get('peak_rss_bytes', 0) / 1e6:.0f} MB")
            continue
        if time.monotonic() - p["started"] > settings.prefetch_timeout_s:
            fail(app, dep_id, "LOAD_TIMEOUT", "the node did not start the replica in time")
            continue
        if worker.get("mode") == "replica" and worker.get("deployment_id") == dep_id and worker.get("state") == "running":
            p["task"] = asyncio.get_running_loop().create_task(_load(app, dep_id, p, worker, d["public_key"]))


async def _load(app, dep_id: str, p: dict, worker: dict, cert: str) -> None:
    store, sched = app.state.store, app.state.scheduler
    explanation = json.loads(json.dumps(p["explanation"]))
    st = explanation["stages"][0]
    st["transport"] = worker.get("transport", "plaintext")
    try:
        if st["transport"] == "mtls":
            try:
                # HTTP: llama-server closes idle connections itself, which is not a lost worker.
                st["rpc_endpoint"] = await run_in_threadpool(app.state.tunnels.open, dep_id, worker["endpoint"], cert,
                                                             report_drops=False)
            except TunnelError as e:
                raise RuntimeFailure("TUNNEL_FAILED", f"{st['name']}: {e}") from None
        else:
            st["rpc_endpoint"] = worker["endpoint"]
        runtime = sched.runtime_for(explanation)
        await runtime.load_deployment(dep_id, {**explanation, "api_key": app.state.replica_keys.get(dep_id)})
    except RuntimeFailure as e:
        await run_in_threadpool(app.state.tunnels.close, dep_id)
        fail(app, dep_id, e.code, e.message)
        return
    except asyncio.CancelledError:
        await run_in_threadpool(app.state.tunnels.close, dep_id)
        raise
    if app.state.replica_pending.pop(dep_id, None) is None:  # withdrawn while it loaded
        await sched.runtime_for(explanation).unload_deployment(dep_id)
        await run_in_threadpool(app.state.tunnels.close, dep_id)
        return
    with store.tx() as c:
        c.execute("UPDATE deployments SET state = 'ready', placement = ? WHERE id = ?", (json.dumps(explanation), dep_id))
        store.audit(c, p["group_id"], p["member_id"], "deployment.ready", dep_id)
    sched.add_deployment(p["group_id"], dep_id, {**explanation, "_meta": p["meta"]})
    obs.log(log, logging.INFO, "replica ready", deployment_id=dep_id, model=p["model"], device=p["device_id"],
            load_s=round(time.monotonic() - p["started"], 1))


def register(app: FastAPI, device_by_token) -> None:
    @app.get("/api/v1/devices/{device_id}/replica-model", tags=["devices"])
    async def replica_model(device_id: str, request: Request):
        """The whole model file of this device's replica (S7.1), over the pinned channel, to that device only."""
        device_by_token(request, device_id)
        a = assignment_for(request.app, device_id)
        if not a:
            raise ApiError(404, "NO_PREFETCH", "This device has no replica to download.")
        meta = (request.app.state.replica_pending.get(a["deployment_id"]) or {}).get("meta")
        if meta is None:
            served = next((s for g in request.app.state.scheduler.groups.values()
                           for s in g.deployments.values() if s.deployment_id == a["deployment_id"]), None)
            meta = served.placement.get("_meta", {}) if served else {}
        try:
            path = await run_in_threadpool(verified_path, request.app, meta)
        except RuntimeFailure as e:
            raise ApiError(404, e.code, e.message)
        return FileResponse(path, media_type="application/octet-stream")


__all__ = ["advance", "assignment_for", "cancel", "fail", "init", "model_entry", "register", "replica_plan", "route",
           "start", "verified_path", "can_replica"]
