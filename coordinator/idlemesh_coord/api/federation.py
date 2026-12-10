"""Federation endpoints (S8.10): what peers call (signed, under /federation/v1), and what administrators read.

A peer's request runs through this coordinator's own queue, slots and recovery, as a pseudonymous user. Its
messages are held in memory only, and its reply is streamed back and never stored here (D-26). Peers together
get at most `serve_share` of a model's slots, and none while this network's own requests wait.
"""
import asyncio
import logging
import math
import statistics
import time
from collections import Counter
from datetime import timedelta

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .. import __version__, federation, obs
from ..domain.fairqueue import QueueFull
from ..scheduler import FEDERATED_BRANCH
from ..security import new_id
from ..store import iso, now
from ..tokens import context_tokens
from ..transport import grouped
from .auth import current, require_admin, require_metrics
from .errors import ApiError
from .schemas import MAX_OUTPUT_TOKENS

log = logging.getLogger("idlemesh_coord.federation")


class _Message(BaseModel):
    role: str = Field(pattern="^(system|user|assistant)$")
    content: str = Field(max_length=200_000)


class FedRequestIn(BaseModel):
    origin_request_id: str | None = Field(None, max_length=64)
    model: str = Field(min_length=1, max_length=128)
    model_sha256: str | None = Field(None, max_length=64)
    messages: list[_Message] = Field(min_length=1, max_length=500)
    max_output_tokens: int = Field(ge=1, le=MAX_OUTPUT_TOKENS)
    seed: int | None = None
    user: str = Field(min_length=1, max_length=64, pattern="^[A-Za-z0-9_-]+$")


def init(app) -> None:
    app.state.federation = federation.load(app.state.settings)
    app.state.fed_requests = {}   # request id -> the peer it runs for
    app.state.fed_next = 0.0
    app.state.fed_task = None


def maybe_refresh(app) -> None:
    """Called from the liveness monitor every second: fetch the peers' summaries every federation_summary_s."""
    if app.state.federation is None or time.monotonic() < app.state.fed_next:
        return
    if app.state.fed_task and not app.state.fed_task.done():
        return
    app.state.fed_next = time.monotonic() + app.state.settings.federation_summary_s

    async def guarded():
        try:
            await federation.refresh(app)
        except Exception:  # noqa: BLE001 - federation must never stop the coordinator
            log.exception("federation refresh failed", extra={"error_code": "INTERNAL"})
    app.state.fed_task = asyncio.get_running_loop().create_task(guarded())


def _sha(app, gid: str, model: str) -> str | None:
    from . import replicas
    entry = replicas.model_entry(app, gid, model)
    return entry[1].get("sha256") if entry else None


def summary(app) -> dict:
    """What this coordinator offers its peers now. No node names, IDs, addresses or hardware."""
    s, sched, store = app.state.settings, app.state.scheduler, app.state.store
    out = {"name": s.federation_name, "api": 1, "coordinator": __version__, "ts": iso(now()), "models": []}
    if not s.federation_group:
        return out
    g = sched.group(s.federation_group)
    fed_rids = app.state.fed_requests
    waiting_local = Counter(m for r, m in g.models.items() if r not in g.serving and r not in fed_rids)
    peers_using = Counter(m for r, m in g.models.items() if r in fed_rids)
    models: dict[str, dict] = {}
    for d in g.deployments.values():
        if d.placement.get("standby"):
            continue
        m = models.setdefault(d.model, {"slots": 0, "free": 0})
        m["slots"] += d.slots
        m["free"] += max(0, d.slots - len(d.running)) if d.yielding is None else 0
    since = iso(now() - timedelta(hours=1))
    for name, m in sorted(models.items()):
        allowed = max(1, math.floor(s.serve_share * m["slots"]))
        offer = max(0, min(m["free"] - waiting_local[name], allowed - peers_using[name]))
        speeds = [r["tokens_per_s"] for r in store.all(
            "SELECT tokens_per_s FROM inference_events WHERE group_id = ? AND model = ? AND ts >= ? AND"
            " tokens_per_s IS NOT NULL", (s.federation_group, name, since))]
        out["models"].append({"name": name, "sha256": _sha(app, s.federation_group, name), "offer": offer,
                              "queue": waiting_local[name], "tokens_per_s": statistics.median(speeds) if speeds else None})
    return out


def _denied(e: federation.FederationError) -> JSONResponse:
    obs.log(log, logging.WARNING, "federation call refused", error_code=e.code, detail=e.message)
    return JSONResponse({"error": {"code": e.code, "message": e.message, "retryable": False}}, status_code=e.status)


def register(app: FastAPI) -> None:
    from .app import _sse

    @app.get(f"{federation.API}/summary", tags=["federation"], include_in_schema=False)
    async def fed_summary(request: Request):
        fed = request.app.state.federation
        if fed is None:
            raise ApiError(404, "FEDERATION_DISABLED", "Federation is not configured on this coordinator.")
        try:
            peer = fed.verify("GET", request.url.path, request.headers, await request.body())
        except federation.FederationError as e:
            return _denied(e)
        out = await run_in_threadpool(summary, request.app)
        obs.log(log, logging.DEBUG, "summary sent", peer=peer.name, models=len(out["models"]))
        return out

    @app.post(f"{federation.API}/requests", tags=["federation"], include_in_schema=False)
    async def fed_request(request: Request):
        a = request.app
        fed, s, sched, store = a.state.federation, a.state.settings, a.state.scheduler, a.state.store
        if fed is None or not s.federation_group:
            raise ApiError(404, "FEDERATION_DISABLED", "Federation is not configured on this coordinator.")
        raw = await request.body()
        try:
            peer = fed.verify("POST", request.url.path, request.headers, raw)
        except federation.FederationError as e:
            return _denied(e)
        try:
            body = FedRequestIn.model_validate_json(raw)
        except ValueError as e:
            raise ApiError(400, "INVALID_FIELDS", f"Invalid federation request: {str(e)[:200]}")
        gid = s.federation_group
        g = sched.group(gid)
        local = [d for d in g.serving_model(body.model) if not d.placement.get("standby")]
        sha = _sha(a, gid, body.model)
        if not local or (body.model_sha256 and sha and body.model_sha256 != sha):
            raise ApiError(404, "FEDERATION_MODEL_MISMATCH", "This network does not serve that model file.")
        allowed = max(1, math.floor(s.serve_share * sum(d.slots for d in local)))
        using = sum(1 for r, m in g.models.items() if r in a.state.fed_requests and m == body.model)
        if using >= allowed:
            raise ApiError(429, "FEDERATION_BUSY", "Other networks are using their share of this model here.", True)
        messages = [m.model_dump() for m in body.messages]
        if context_tokens(messages) + body.max_output_tokens > s.max_context_tokens:
            raise ApiError(422, "CONTEXT_TOO_LONG", "The request is longer than this network allows.")
        member = f"peer:{peer.name}:{body.user}"
        try:
            sched.check_capacity(gid, member)
        except QueueFull:
            raise ApiError(429, "FEDERATION_BUSY", "The queue here is full.", True)
        rid = new_id("req")
        with store.tx() as c:  # no message text: the request row holds only what the queue and metrics need
            c.execute("INSERT INTO requests (id, group_id, member_id, branch_id, deployment_id, visibility, status, "
                      "context_message_ids, max_output_tokens, temperature, seed, client_request_id, "
                      "payload_fingerprint, created_at, updated_at, model) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (rid, gid, member, FEDERATED_BRANCH, local[-1].deployment_id, "private", "queued", "[]",
                       body.max_output_tokens, None, body.seed, None, None, iso(now()), iso(now()), body.model))
            store.audit(c, gid, None, "federation.request", rid, peer.name)
        sched.inline[rid] = messages
        sched.local_only.add(rid)  # runs on this network's nodes only: never sent on to another peer
        a.state.fed_requests[rid] = peer.name
        sched.admit(gid, member, rid, body.model)
        with obs.bound(request_id=rid):
            obs.log(log, logging.INFO, "request from a peer admitted", peer=peer.name,
                    origin_request_id=body.origin_request_id, max_output_tokens=body.max_output_tokens)
        ch = sched.channels[rid]

        async def gen():
            done = False
            try:
                async for ev in ch.iterate(0):
                    if ev["type"] in ("completed", "failed", "cancelled"):
                        done = True
                    yield _sse(ev)
            finally:
                if not done:  # the peer went away or cancelled: stop the work here
                    sched.cancel(gid, rid)
                a.state.fed_requests.pop(rid, None)
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    @app.get("/api/v1/federation", tags=["federation"])
    async def fed_status(request: Request, p=Depends(current)):
        """This coordinator's federation identity (to give to a peer's administrator) and each peer's state.
        Administrators only."""
        require_admin(p)
        fed, s = request.app.state.federation, request.app.state.settings
        if fed is None:
            return {"enabled": False, "reason": "no peers configured, or no control certificate"}
        g = request.app.state.scheduler.group(s.federation_group) if s.federation_group else None
        return {"enabled": True, "name": fed.name, "fingerprint": grouped(fed.fingerprint),
                "group_id": s.federation_group,
                "peers": [{"name": pr.name, "url": pr.url, "state": pr.state(s.federation_stale_s),
                           "summary_age_s": round(time.monotonic() - pr.summary_at, 1) if pr.summary_at else None,
                           "error": pr.error, "models": (pr.summary or {}).get("models", []),
                           "running_here_for_us": sum(len(d.running) for k, d in (g.peers if g else {}).items()
                                                      if k.startswith(f"peer:{pr.name}:"))}
                          for pr in fed.peers.values()]}

    @app.get("/api/v1/metrics/federation", tags=["metrics"])
    async def metrics_federation(request: Request, p=Depends(current), hours: float = 24 * 7):
        """Per peer: requests and tokens this network sent there, and served here for it (S8.10)."""
        require_metrics(p)
        store = request.app.state.store
        since = iso(now() - timedelta(hours=hours))
        out: dict[str, dict] = {}

        def row(peer):
            return out.setdefault(peer, {"peer": peer, "forwarded": 0, "forwarded_tokens": 0, "forwarded_failed": 0,
                                         "served": 0, "served_tokens": 0})
        for r in store.all("SELECT deployment_id, outcome, completion_tokens FROM inference_events WHERE group_id = ?"
                           " AND ts >= ? AND deployment_id LIKE 'peer:%'", (p.group_id, since)):
            x = row(r["deployment_id"].split(":")[1])
            x["forwarded"] += 1
            x["forwarded_tokens"] += r["completion_tokens"] or 0
            x["forwarded_failed"] += r["outcome"] in ("failed", "expired")
        for r in store.all("SELECT member_id, completion_tokens FROM requests WHERE group_id = ? AND created_at >= ?"
                           " AND member_id LIKE 'peer:%'", (p.group_id, since)):
            x = row(r["member_id"].split(":")[1])
            x["served"] += 1
            x["served_tokens"] += r["completion_tokens"] or 0
        return sorted(out.values(), key=lambda x: x["peer"])

