"""Per-group admission, fair queueing, reservation, and execution (spec Section 7, FR 15, FR 24; S7.3).

A group can have several ready deployments (S7.3, D-31): the replicas of one model, a split model, or models
side by side. Each request names a model (or the group's default, the most recently deployed model). The
loop starts the first waiting request, in fair-queue order, that has a deployment of its model with a free
slot. A replica has `slots` slots (llama-server -np); a split deployment has `active_generations`. KV cache
for the maximum configured context is reserved on every stage before generation starts.

Every finished request leaves one performance record (S7.6, `inference_events`): queue wait, time to first
token, tokens and speed, predicted against actual per-token time, the route, the nodes and the outcome.
It holds no prompt or reply text. Events are kept in a bounded in-memory buffer per request and delivered
only to authorized subscribers by the API layer.
"""
import asyncio
import contextlib
import json
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field

from . import obs
from .api import errors
from .config import Settings
from .domain.fairqueue import FairQueue
from .domain.ledger import InsufficientCapacity, Ledger
from .domain.lifecycle import TERMINAL, RequestState, check_transition
from .runtime.base import Cancelled, Generation, RuntimeFailure
from .security import new_id
from .store import Store, iso, now
from .tokens import context_tokens

MAX_EVENTS = 40_000  # above the longest reply (schemas.MAX_OUTPUT_TOKENS): one event per token
HANDOFF_WAIT_S = 20    # a handed-off reply can also stay where it is, so it does not wait long for room elsewhere
DEFAULT_MODEL = "group-default"

log = logging.getLogger("idlemesh_coord.scheduler")


class Channel:
    def __init__(self, request_id: str):
        self.request_id = request_id
        self.events: list[dict] = []
        self.done = False
        self._signal = asyncio.Event()

    def emit(self, type_: str, payload: dict | None = None, terminal: bool = False) -> None:
        if len(self.events) < MAX_EVENTS or terminal:
            self.events.append({"request_id": self.request_id, "sequence": len(self.events) + 1,
                                "type": type_, "payload": payload or {}})
        self.done = self.done or terminal
        old, self._signal = self._signal, asyncio.Event()
        old.set()

    async def wait_for_new(self, timeout: float) -> bool:
        """Wait until another event is emitted; False on timeout. Safe to cancel."""
        try:
            await asyncio.wait_for(asyncio.shield(self._signal.wait()), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def iterate(self, after: int = 0):
        i = after
        while True:
            while i < len(self.events):
                yield self.events[i]
                i += 1
            if self.done:
                return
            signal = self._signal
            await signal.wait()


FEDERATED_BRANCH = "federated"  # branch of a request run here for another network: nothing stored (S8.10)

@dataclass
class Served:
    """One ready deployment the scheduler can start requests on."""
    deployment_id: str
    placement: dict
    slots: int
    ledger: Ledger = field(default_factory=Ledger)
    running: set = field(default_factory=set)   # request ids generating on this deployment
    since: float = field(default_factory=time.perf_counter)
    yielding: float | None = None   # since when a node of it yields to its owner (S8.2): no new work
    updating: bool = False          # its nodes switch to a new release once it is idle (D-53): no new work
    yield_level: float = 1.0
    suspect: bool = False           # a silent reply's nodes are being probed (D-43): no new work meanwhile
    last_piece: float = 0           # perf_counter of the last piece of any reply: every node worked just then
    gaps: deque = field(default_factory=lambda: deque(maxlen=64))  # recent seconds between tokens (D-43)

    def stall_limit(self, floor_s: float, factor: float) -> float:
        """How long a reply may go silent before its nodes are probed (D-43): `factor` x the recent 95th
        percentile gap between tokens, never below `floor_s`. Before enough tokens are seen, `floor_s`."""
        if len(self.gaps) < 8:
            return floor_s
        g = sorted(self.gaps)
        return max(floor_s, factor * g[min(len(g) - 1, int(0.95 * len(g)))])

    @property
    def model(self) -> str:
        return self.placement["model"]["name"]

    @property
    def route(self) -> str:
        return self.placement.get("route", "split")

    def free(self) -> bool:
        return (self.yielding is None and not self.updating and not self.suspect
                and len(self.running) < self.slots)


@dataclass
class GroupRuntime:
    queue: FairQueue
    deployments: dict = field(default_factory=dict)  # deployment id -> Served, oldest first
    running: dict = field(default_factory=dict)      # request id -> cancel event
    serving: dict = field(default_factory=dict)      # request id -> deployment id it runs on
    models: dict = field(default_factory=dict)       # waiting or running request id -> model it asked for
    admitted_at: dict = field(default_factory=dict)  # request id -> monotonic seconds
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    lost: set = field(default_factory=set)           # running requests interrupted by device loss
    moving: dict = field(default_factory=dict)       # running request id -> why it is being handed off (S8.2)
    reloading: set = field(default_factory=set)      # models whose lost split is being replaced (S8.4)
    deploying: set = field(default_factory=set)      # models whose split an administrator is loading now
    peers: dict = field(default_factory=dict)        # peer deployment id -> Served: another network's (S8.10)

    def default(self) -> Served | None:
        """The group's default deployment: the most recently added."""
        return next(reversed(self.deployments.values()), None)

    @property
    def deployment_id(self) -> str | None:
        d = self.default()
        return d.deployment_id if d else None

    @property
    def placement(self) -> dict | None:
        d = self.default()
        return d.placement if d else None

    def model_of(self, requested: str | None) -> str | None:
        """The model a request means: its own, or the default deployment's for group-default."""
        if requested and requested != DEFAULT_MODEL:
            return requested
        d = self.default()
        return d.model if d else None

    def serving_model(self, model: str | None) -> list[Served]:
        return [s for s in self.deployments.values() if s.model == model]

    def candidates(self, model: str | None, exclude: frozenset | set = frozenset(), forward: bool = False,
                   peers_ok: bool = True) -> tuple[list[Served], bool]:
        """Deployments of `model`, leaving out `exclude`, that can start a request now, and whether any (busy or
        not) exist. A standby (S8.4) is used only when no primary deployment of the model is left. Another
        network's deployment (S8.10) only when no local one is free, and only if the model has no local
        deployment or `forward` (the request waited long enough here, or is moving after a loss). Never for a
        request another network sent here (`peers_ok` false): work crosses one network boundary at most."""
        served = [s for s in self.serving_model(model) if s.deployment_id not in exclude]
        primary = [s for s in served if not s.placement.get("standby")]
        free = [s for s in (primary or served) if s.free()]
        peers = [s for s in self.peers.values() if s.model == model and s.deployment_id not in exclude
                 and peers_ok]
        if not free and peers and (forward or not served):
            free = [s for s in peers if s.free()]
        return free, bool(served or peers)

    def stages(self):
        """Every (deployment, stage) pair the group's ready deployments use."""
        for s in self.deployments.values():
            for st in s.placement.get("stages", []):
                yield s, st


class Scheduler:
    def __init__(self, store: Store, runtime, settings: Settings, replica_runtime=None):
        self.store, self.runtime, self.settings = store, runtime, settings
        self.replica_runtime = replica_runtime   # serves route "replica" deployments (S7.1); None: use runtime
        self.peer_runtime = None                 # serves route "peer" deployments: another network (S8.10)
        self.inline: dict[str, list[dict]] = {}  # request id -> messages held in memory only (a peer's, D-26)
        self.local_only: set[str] = set()        # requests another network sent here: never forwarded again
        self.groups: dict[str, GroupRuntime] = {}
        self.channels: dict[str, Channel] = {}
        self._tasks: set[asyncio.Task] = set()
        self._loop_task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        # Checks a silent deployment's nodes (D-43): `await watchdog(group_id, served, silent_s)` is True when
        # they all answer; when one does not, it takes the deployment out of service itself (its requests move).
        self.watchdog = None
        self._checks: set[asyncio.Task] = set()  # checks under way, kept so they are not collected

    # --- lifecycle --------------------------------------------------------------------------
    def start(self) -> None:
        self._loop_task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        for g in self.groups.values():
            for ev in g.running.values():
                ev.set()
        if self._loop_task:
            self._loop_task.cancel()
        for t in list(self._tasks):
            try:
                await asyncio.wait_for(t, 2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass

    def group(self, group_id: str) -> GroupRuntime:
        if group_id not in self.groups:
            self.groups[group_id] = GroupRuntime(FairQueue(self.settings.per_member_queue, self.settings.group_queue))
        return self.groups[group_id]

    def runtime_for(self, placement: dict):
        if placement.get("route") == "replica" and self.replica_runtime is not None:
            return self.replica_runtime
        if placement.get("route") == "peer" and self.peer_runtime is not None:
            return self.peer_runtime
        return self.runtime

    # --- deployments ------------------------------------------------------------------------
    def set_deployment(self, group_id: str, deployment_id: str | None, placement: dict | None) -> None:
        """Make this the group's only deployment (None: no deployment)."""
        g = self.group(group_id)
        g.deployments.clear()
        if deployment_id and placement:
            self.add_deployment(group_id, deployment_id, placement)

    def add_deployment(self, group_id: str, deployment_id: str, placement: dict) -> None:
        g = self.group(group_id)
        # Sequences the deployment was planned for: a replica's slots, or a split's active_sequences. Its KV
        # cache is reserved for all of them, and each running request holds one share.
        slots = placement.get("slots") if placement.get("route") == "replica" else             (placement.get("policy") or {}).get("active_sequences")
        g.deployments[deployment_id] = Served(
            deployment_id, placement, max(1, int(slots or 1)),
            Ledger({s["device_id"]: s["kv_bytes"] for s in placement["stages"]}))
        self._wake.set()

    def remove_peer(self, group_id: str, deployment_id: str) -> None:
        """Another network's deployment is gone (S8.10): its requests here move, as after a loss (S8.3)."""
        g = self.group(group_id)
        served = g.peers.pop(deployment_id, None)
        for rid in list(served.running if served else ()):
            g.lost.add(rid)
            ev = g.running.get(rid)
            if ev:
                ev.set()

    def remove_deployment(self, group_id: str, deployment_id: str, lost: bool = True) -> None:
        """Stop starting work on a deployment; its running requests fail (lost) or are cancelled."""
        g = self.group(group_id)
        served = g.deployments.pop(deployment_id, None)
        if not served:
            return
        for rid in list(served.running):
            if lost:
                g.lost.add(rid)
            ev = g.running.get(rid)
            if ev:
                ev.set()

    def deployment_ready(self, group_id: str) -> bool:
        return bool(self.group(group_id).deployments)

    # --- admission --------------------------------------------------------------------------
    def check_capacity(self, group_id: str, member_id: str) -> None:
        self.group(group_id).queue.check(member_id)

    def admit(self, group_id: str, member_id: str, request_id: str, model: str | None = None, rank: int = 0) -> None:
        """`rank` is the member's priority (S9.2, D-56): higher ranks are served first."""
        g = self.group(group_id)
        g.queue.push(member_id, request_id, rank)
        g.models[request_id] = g.model_of(model)
        g.admitted_at[request_id] = time.perf_counter()
        self.channels[request_id] = ch = Channel(request_id)
        ch.emit("queued", {"position": g.queue.position(request_id)})
        self._wake.set()

    def position(self, group_id: str, request_id: str) -> int | None:
        return self.group(group_id).queue.position(request_id)

    def cancel(self, group_id: str, request_id: str) -> bool:
        g = self.group(group_id)
        if g.queue.remove(request_id):
            self._finish(g, request_id, RequestState.CANCELLED, "cancelled", {"reason": "cancelled before start"})
            return True
        ev = g.running.get(request_id)
        if ev:
            ev.set()
            return True
        return False

    def device_lost(self, group_id: str, deployment_id: str | None = None) -> None:
        """A required partition disappeared: fail active work clearly; never claim success (spec 10). Only the
        requests on `deployment_id` when one is named; the group's other deployments keep serving."""
        g = self.group(group_id)
        for rid, ev in g.running.items():
            if deployment_id is None or g.serving.get(rid) == deployment_id:
                g.lost.add(rid)
                ev.set()

    def cancel_member(self, group_id: str, member_id: str) -> int:
        g = self.group(group_id)
        ids = g.queue.requests_of(member_id)
        rows = self.store.all("SELECT id FROM requests WHERE group_id = ? AND member_id = ? AND status IN ('reserved','running')",
                              (group_id, member_id))
        ids += [r["id"] for r in rows]
        return sum(self.cancel(group_id, rid) for rid in ids)

    # --- internals ---------------------------------------------------------------------------
    def _transition(self, request_id: str, new: RequestState, **fields) -> None:
        row = self.store.one("SELECT status FROM requests WHERE id = ?", (request_id,))
        check_transition(RequestState(row["status"]), new)
        self.store.set_request(request_id, status=new.value, **fields)

    def _finish(self, g: GroupRuntime, request_id: str, state: RequestState, event: str, payload: dict,
                perf: dict | None = None, **fields):
        if event == "failed":  # S9.4: the person sees this reference, and support finds the request from it
            req = self.store.one("SELECT group_id, member_id FROM requests WHERE id = ?", (request_id,))
            ref = errors.issue(self.store, fields.get("error_code") or payload.get("code", "INTERNAL"), None,
                               request_id=request_id, group_id=req["group_id"] if req else None,
                               member_id=req["member_id"] if req else None)
            payload = {**payload, "reference": ref}
            fields["error_reference"] = ref
        self._transition(request_id, state, **fields)
        admitted = g.admitted_at.pop(request_id, None)
        g.models.pop(request_id, None)
        self.inline.pop(request_id, None)
        self.local_only.discard(request_id)
        code = fields.get("error_code")
        level = logging.INFO if state in (RequestState.COMPLETED, RequestState.CANCELLED) else logging.WARNING
        dep = (perf or {}).get("deployment_id") or g.deployment_id
        with obs.bound(request_id=request_id, deployment_id=dep):
            obs.log(log, level, f"request {state.value}", error_code=code, outcome=state.value,
                    since_admitted_ms=round((time.perf_counter() - admitted) * 1000) if admitted else None,
                    completion_tokens=fields.get("completion_tokens"), finish_reason=fields.get("finish_reason"))
        try:
            self._record(request_id, state, code, admitted, perf or {}, fields)
        except Exception:  # noqa: BLE001 - a metrics write must never change a request's outcome
            log.exception("cannot record the inference event", extra={"error_code": "INTERNAL"})
        ch = self.channels.get(request_id)
        if ch:
            ch.emit(event, payload, terminal=True)

    def _record(self, request_id: str, state: RequestState, code: str | None, admitted: float | None, perf: dict,
                fields: dict) -> None:
        """The request's performance record (S7.6). Times are monotonic differences, in milliseconds."""
        req = self.store.one("SELECT group_id, attempt, model, prompt_tokens, completion_tokens FROM requests"
                             " WHERE id = ?", (request_id,))
        end = time.perf_counter()
        started, first, last = perf.get("started"), perf.get("first_token"), perf.get("last_token")
        tokens = fields.get("completion_tokens", req["completion_tokens"]) or perf.get("tokens") or 0
        actual = (last - first) * 1000 / (tokens - 1) if first and last and tokens > 1 else None
        decode_s = (last - first) if first and last and last > first else None
        placement = perf.get("placement") or {}
        budget = placement.get("latency_budget") or {}
        with self.store.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO inference_events (request_id, group_id, ts, model, route, route_reason,"
                " deployment_id, nodes, attempt, outcome, error_code, queue_wait_ms, ttft_ms, duration_ms,"
                " prompt_tokens, completion_tokens, tokens_per_s, predicted_ms_per_token, actual_ms_per_token,"
                " stage_timings, backend_digest, versions) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (request_id, req["group_id"], iso(now()), (placement.get("model") or {}).get("name") or req["model"],
                 placement.get("route"), placement.get("route_reason"), perf.get("deployment_id"),
                 json.dumps([s["device_id"] for s in placement.get("stages", [])]), req["attempt"], state.value, code,
                 round(((started or end) - admitted) * 1000, 1) if admitted else None,
                 round((first - started) * 1000, 1) if first and started else None,
                 round((end - started) * 1000, 1) if started else None,
                 fields.get("prompt_tokens", req["prompt_tokens"]), tokens or None,
                 round((tokens - 1) / decode_s, 2) if decode_s and tokens > 1 else None,
                 budget.get("per_token_ms"), round(actual, 2) if actual else None,
                 json.dumps(perf["timings"]) if perf.get("timings") else None, perf.get("backend_digest"),
                 json.dumps(self._versions(placement)) if placement else None))

    def _versions(self, placement: dict) -> dict:
        """Coordinator, backend and each node's agent version, for the performance record (S7.6)."""
        from . import __version__
        ids = [s["device_id"] for s in placement.get("stages", [])]
        agents = {}
        for r in self.store.all(f"SELECT id, capabilities FROM devices WHERE id IN ({','.join('?' * len(ids))})",
                                ids) if ids else []:
            agents[r["id"]] = json.loads(r["capabilities"]).get("agent_version")
        return {"coordinator": __version__, "backend": placement.get("policy", {}).get("backend_digest"),
                "agents": agents}

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            for g in list(self.groups.values()):
                self._expire_waiting(g)
                self._dispatch(g)

    def _expire_waiting(self, g: GroupRuntime) -> None:
        limit = time.perf_counter() - self.settings.wait_deadline_s
        for rid in [r for r in g.queue.service_order() if g.admitted_at.get(r, limit + 1) < limit]:
            g.queue.remove(rid)
            self._finish(g, rid, RequestState.EXPIRED, "failed",
                         {"code": "WAIT_DEADLINE", "message": "The request waited too long and was not started.",
                          "retryable": True}, error_code="WAIT_DEADLINE")

    def _pick(self, g: GroupRuntime, model: str | None, rid: str | None = None) -> Served | None:
        """The least busy ready deployment of `model` with a free slot (oldest first on a tie). Another network
        only after the request has waited `forward_after_s` here, or when its model is not served here."""
        waited = time.perf_counter() - g.admitted_at.get(rid, time.perf_counter()) if rid else 0.0
        free, _ = g.candidates(model, forward=waited >= self.settings.forward_after_s,
                               peers_ok=rid not in self.local_only)
        return min(free, key=lambda s: len(s.running)) if free else None

    def _dispatch(self, g: GroupRuntime) -> None:
        for rid in g.queue.service_order():
            served = self._pick(g, g.models.get(rid), rid)
            if served is None:
                continue  # nothing free for this model; a later request may want another model
            g.queue.take(rid)
            cancel = asyncio.Event()
            g.running[rid] = cancel
            g.serving[rid] = served.deployment_id
            served.running.add(rid)  # holds the slot until _begin reserves it, so one pass cannot overfill it
            task = asyncio.get_running_loop().create_task(self._execute(g, rid, cancel, served))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _execute(self, g: GroupRuntime, rid: str, cancel: asyncio.Event, served: Served) -> None:
        """Run one request. If its deployment is lost or the request is handed off (S8.3, S8.2), it moves to another
        ready deployment of the same model and continues from the text already streamed: that text is sent as an
        assistant prefill, and output that repeats it is skipped (llama-server returns it again). At most
        `max_attempts` attempts; if no deployment frees up within `recovery_wait_s`, it fails with WORKER_LOST."""
        # This task's context carries the IDs, so runtime and worker logs made on its behalf are tagged too.
        obs.request_id.set(rid)
        obs.deployment_id.set(served.deployment_id)
        ch = self.channels[rid]
        req = self.store.one("SELECT * FROM requests WHERE id = ?", (rid,))
        model = g.models.get(rid) or served.model
        parts: list[str] = []
        runtime = self.runtime_for(served.placement)
        perf = {"deployment_id": served.deployment_id, "placement": served.placement, "started": time.perf_counter(),
                "backend_digest": getattr(runtime, "backend_digest", None)}
        state = {"tokens": 0, "finish": None, "timings": None}
        attempt = req["attempt"]
        deadline = time.perf_counter() + self.settings.active_deadline_s
        # Deployments this request was lost on. A lost node stays listed until its heartbeat times out, so without
        # this a later move (a handoff, say) could send the request straight back to it.
        dead: set[str] = set()
        try:
            ids = json.loads(req["context_message_ids"])
            rows = {r["id"]: r for r in self.store.all(
                f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
            messages = [{"role": rows[i]["role"], "content": rows[i]["content"]} for i in ids]
            if rid in self.inline:  # a peer's request (S8.10): its messages were never stored
                messages = self.inline.pop(rid)
            first = True
            while True:
                runtime = self.runtime_for(served.placement)
                try:
                    self._begin(g, rid, served, attempt, first, runtime, ch)
                    first = False
                    perf.update(deployment_id=served.deployment_id, placement=served.placement,
                                backend_digest=getattr(runtime, "backend_digest", None))
                    await asyncio.wait_for(self._consume(runtime, served, messages, req, parts, cancel, perf, state, ch,
                                                         g),
                                           timeout=max(0.1, deadline - time.perf_counter()))
                    break
                except (Cancelled, RuntimeFailure) as e:
                    moved = g.moving.pop(rid, None)
                    lost = rid in g.lost or moved is not None or (
                        isinstance(e, RuntimeFailure) and e.code in ("WORKER_LOST", "MODEL_UNAVAILABLE", "FEDERATION_BUSY",
                                                     "FEDERATION_UNAVAILABLE"))
                    if not lost:
                        raise
                    g.lost.discard(rid)
                    self._release(g, served, rid)
                    kind = "handoff" if moved else "lost"
                    if not moved:
                        dead.add(served.deployment_id)
                    waited = time.perf_counter()
                    cancel = asyncio.Event()  # a fresh event: a user's cancel while it waits must still work
                    g.running[rid] = cancel
                    nxt = None
                    if attempt < self.settings.max_attempts:
                        # Tell the client at once that the reply is being moved, so a student sees "restoring"
                        # rather than a frozen reply while another copy is found or loaded (D-43).
                        wait_s = min(HANDOFF_WAIT_S if moved else math.inf, self.settings.recovery_wait_s)
                        ch.emit("recovering", {"kind": kind, "from_deployment": served.deployment_id,
                                               "streamed_tokens": state["tokens"],
                                               "wait_s": wait_s})
                        nxt = await self._recovery_target(g, cancel, model, dead | {served.deployment_id},
                                                         min(deadline, time.perf_counter() + wait_s),
                                                         peers_ok=rid not in self.local_only)
                    outcome = "moved" if nxt else "gave_up"
                    if nxt is None and moved and (served.deployment_id in g.deployments
                                                  or served.deployment_id in g.peers):
                        # A handoff with nowhere to go: finish here at the throttled speed rather than fail.
                        nxt, outcome = served, "stayed"
                    self._record_recovery(g, rid, attempt, kind, moved or str(e) or "deployment lost", served, nxt,
                                          (time.perf_counter() - waited) * 1000, state["tokens"], outcome)
                    if nxt is None:
                        raise RuntimeFailure("WORKER_LOST", "A required device became unavailable and no other "
                                             "deployment could take the request over.") from None
                    attempt += 1
                    self.store.set_request(rid, attempt=attempt, deployment_id=nxt.deployment_id)
                    ch.emit("recovered", {"attempt": attempt, "kind": kind, "from_deployment": served.deployment_id,
                                          "to_deployment": nxt.deployment_id, "streamed_tokens": state["tokens"],
                                          "wait_ms": round((time.perf_counter() - waited) * 1000, 1)})
                    obs.log(log, logging.WARNING, "request moved to another deployment", error_code="WORKER_LOST",
                            kind=kind, attempt=attempt, from_deployment=served.deployment_id,
                            to_deployment=nxt.deployment_id, streamed_tokens=state["tokens"])
                    served = nxt
            perf["timings"] = state["timings"]
            self._save_reply(req, parts, "complete")
            usage = {"prompt_tokens": context_tokens(messages), "completion_tokens": state["tokens"]}
            usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
            self._finish(g, rid, RequestState.COMPLETED, "completed",
                         {"finish_reason": state["finish"], "usage": usage}, perf,
                         finish_reason=state["finish"], prompt_tokens=usage["prompt_tokens"],
                         completion_tokens=usage["completion_tokens"])
        except Cancelled:
            self._save_reply(req, parts, "incomplete")
            perf["tokens"] = state["tokens"]
            self._finish(g, rid, RequestState.CANCELLED, "cancelled", {"partial": bool(parts)}, perf)
        except asyncio.TimeoutError:
            self._save_reply(req, parts, "incomplete")
            perf["tokens"] = state["tokens"]
            self._finish(g, rid, RequestState.EXPIRED, "failed",
                         {"code": "ACTIVE_DEADLINE", "message": "Generation exceeded its deadline.", "retryable": True},
                         perf, error_code="ACTIVE_DEADLINE")
        except RuntimeFailure as e:
            self._save_reply(req, parts, "incomplete")
            perf["tokens"] = state["tokens"]
            self._finish(g, rid, RequestState.FAILED, "failed",
                         {"code": e.code, "message": e.message, "retryable": e.retryable}, perf, error_code=e.code)
        finally:
            self._release(g, served, rid)
            g.running.pop(rid, None)
            g.serving.pop(rid, None)
            g.lost.discard(rid)
            g.moving.pop(rid, None)
            self._wake.set()

    def _begin(self, g: GroupRuntime, rid: str, served: Served, attempt: int, first: bool, runtime, ch) -> None:
        """Reserve the request's share of the deployment and announce where it runs."""
        if served.deployment_id not in g.deployments and served.deployment_id not in g.peers:
            raise RuntimeFailure("MODEL_UNAVAILABLE", "The model is not ready. Try again when it is.")
        try:
            served.ledger.reserve(rid, {d: b // served.slots for d, b in served.placement["reservation_bytes"].items()})
        except InsufficientCapacity:
            raise RuntimeFailure("CAPACITY", "Not enough reserved memory is available right now.")
        served.running.add(rid)
        g.serving[rid] = served.deployment_id
        nodes = [st["device_id"] for st in served.placement.get("stages", [])]
        if first:
            self._transition(rid, RequestState.RESERVED, deployment_id=served.deployment_id)
            self._transition(rid, RequestState.RUNNING)
            obs.log(log, logging.INFO, "request started", attempt=attempt, nodes=nodes, route=served.route)
            ch.emit("started", {"deployment_id": served.deployment_id, "attempt": attempt, "route": served.route,
                                "route_reason": served.placement.get("route_reason"), "nodes": nodes,
                                "partition_map": runtime.partition_map(served.deployment_id)})

    @staticmethod
    def _release(g: GroupRuntime, served: Served, rid: str) -> None:
        served.ledger.release(rid)
        served.running.discard(rid)

    async def _consume(self, runtime, served: Served, messages, req, parts: list[str], cancel, perf: dict,
                       state: dict, ch, g: GroupRuntime | None = None) -> None:
        """Stream one attempt. After a move, the streamed text goes in as an assistant prefill, and any output that
        repeats it is dropped before anything reaches the client.

        A reply that goes silent for longer than its deployment's stall limit has its nodes probed (D-43): a node
        powered off sends no error, so waiting for one is not enough. If every node answers, the reply keeps
        waiting (a slow node, or a long prompt); if one does not, the watchdog takes the deployment out of service,
        which sets `cancel`, and the request moves (S8.3). A cancel is acted on at once, even mid-silence."""
        skip = "".join(parts)
        prompt = messages + ([{"role": "assistant", "content": skip}] if skip else [])
        budget = req["max_output_tokens"]
        pending, matched = "", not skip
        result = Generation()
        # A peer network uses its own setting (S8.10). Everything else, the health checks included, stays at 0.
        t = 0 if served.route == "peer" else self.settings.temperature_of(served.model)
        stream = runtime.generate_stream(served.deployment_id, prompt, budget, req["seed"], cancel, result,
                                         **({"temperature": t} if t else {}))
        it = stream.__aiter__()
        cancelled = asyncio.ensure_future(cancel.wait())
        nxt: asyncio.Future | None = None
        last = time.perf_counter()
        first = True
        ended = False
        try:
            while True:
                if nxt is None:
                    nxt = asyncio.ensure_future(it.__anext__())
                limit = served.stall_limit(self.settings.stall_after_s, self.settings.stall_factor)
                done, _ = await asyncio.wait({nxt, cancelled}, timeout=limit, return_when=asyncio.FIRST_COMPLETED)
                if nxt in done:
                    try:
                        piece = nxt.result()
                    except StopAsyncIteration:
                        ended = True
                        break
                    nxt = None
                    t = served.last_piece = time.perf_counter()
                    if not first:
                        served.gaps.append(t - last)
                    first, last = False, t
                    if not piece:
                        continue  # hidden reasoning: the model is working, so not a stall
                    if not matched:
                        pending += piece
                        if skip.startswith(pending):  # still inside the echoed text
                            if len(pending) == len(skip):
                                matched, pending = True, ""
                            continue
                        matched = True
                        piece, pending = (pending[len(skip):] if pending.startswith(skip) else pending), ""
                        if not piece:
                            continue
                    perf.setdefault("first_token", t)
                    perf["last_token"] = t
                    parts.append(piece)
                    state["tokens"] += 1
                    ch.emit("token", {"text": piece})
                    if state["tokens"] >= budget:
                        state["finish"] = "length"
                        break
                    continue
                if cancelled in done:
                    raise Cancelled()
                # On its own: a check may wait for a node to answer again (D-51), and the reply may resume meanwhile.
                check = asyncio.ensure_future(self._silent(g, served, time.perf_counter() - last))
                self._checks.add(check)
                check.add_done_callback(self._checks.discard)
        finally:
            cancelled.cancel()
            if nxt is not None and not nxt.done():
                nxt.cancel()
                with contextlib.suppress(BaseException):
                    await nxt
            with contextlib.suppress(Exception):
                await stream.aclose()
        if ended:
            state["finish"] = result.finish_reason
        state["timings"] = result.timings or state["timings"]

    async def _silent(self, g: GroupRuntime | None, served: Served, silent_s: float) -> None:
        """A reply on `served` has been silent for `silent_s`: have the watchdog check its nodes (D-43). One check
        at a time per deployment; replies on it that fall silent meanwhile just keep waiting for the outcome."""
        if self.watchdog is None or g is None or served.route == "peer" or served.suspect:
            return  # another network's deployment is that network's to check (S8.10)
        gid = next((k for k, v in self.groups.items() if v is g), None)
        if gid is None:
            return
        served.suspect = True
        try:
            alive = await self.watchdog(gid, served, silent_s)
        except Exception:  # noqa: BLE001 - a failed check must never fail the request
            log.exception("cannot check a silent deployment", extra={"error_code": "INTERNAL"})
            alive = True
        finally:
            served.suspect = False
        if alive:
            obs.log(log, logging.DEBUG, "reply silent, but its nodes answer", deployment_id=served.deployment_id,
                    silent_s=round(silent_s, 2))

    async def _recovery_target(self, g: GroupRuntime, cancel: asyncio.Event, model: str, failed: set[str],
                               deadline: float, peers_ok: bool = True):
        """Another ready deployment of `model`, not one of `failed`, with a free slot, waiting up to
        `deadline` while one exists but is busy, or is being loaded. None at once when there is neither."""
        while True:
            free, others = g.candidates(model, exclude=failed, forward=True, peers_ok=peers_ok)
            if free:
                return min(free, key=lambda s: len(s.running))
            if cancel.is_set():
                raise Cancelled()  # the user cancelled while it waited
            if not (others or model in g.reloading) or time.perf_counter() >= deadline:
                return None
            await asyncio.sleep(0.1)

    def handoff(self, group_id: str, request_id: str, reason: str) -> bool:
        """Move a running request to another deployment (S8.2: its node is yielding to its owner)."""
        g = self.group(group_id)
        ev = g.running.get(request_id)
        if ev is None or request_id in g.moving:
            return False
        g.moving[request_id] = reason
        ev.set()
        return True

    def _record_recovery(self, g: GroupRuntime, rid: str, attempt: int, kind: str, reason: str, frm: Served,
                         to: Served | None, wait_ms: float, streamed: int, outcome: str) -> None:
        """One row per move (S8.5): what happened, where from and to, how long the request waited, how much of the
        reply had been streamed, and the outcome: moved, stayed (a handoff with nowhere to go) or gave_up. No text."""
        try:
            with self.store.tx() as c:
                c.execute("INSERT INTO recoveries (request_id, attempt, ts, group_id, kind, reason, model, from_deployment,"
                          " to_deployment, from_nodes, to_nodes, wait_ms, streamed_tokens, outcome)"
                          " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (rid, attempt, iso(now()), self.store.one("SELECT group_id FROM requests WHERE id = ?",
                                                                    (rid,))["group_id"], kind, reason[:200], frm.model,
                           frm.deployment_id, to.deployment_id if to else None,
                           json.dumps([s["device_id"] for s in frm.placement.get("stages", [])]),
                           json.dumps([s["device_id"] for s in to.placement.get("stages", [])]) if to else None,
                           round(wait_ms, 1), streamed, outcome))
        except Exception:  # noqa: BLE001 - a metrics write must never change a request's outcome
            log.exception("cannot record the recovery", extra={"error_code": "INTERNAL"})

    def _save_reply(self, req, parts: list[str], state: str) -> None:
        if not parts or req["branch_id"] == FEDERATED_BRANCH:  # a peer's reply is never stored here (D-26)
            return
        with self.store.tx() as c:
            self.store.add_message(c, new_id("msg"), req["branch_id"], None, "assistant", "".join(parts), state)


__all__ = ["Scheduler", "Channel", "Served", "TERMINAL"]
