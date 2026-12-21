"""Read-only metrics for dashboards (S3.6): flat JSON rows that Grafana's Infinity data source turns into tables
and time series.

Grafana reads these over HTTPS with an administrator's metrics key (scope "metrics", which works on these paths
only) instead of opening the SQLite file: the database stays private to the coordinator, and Grafana can run
anywhere. Telemetry is stored under pseudonymous node keys (D-16); these endpoints map keys back to device names
for the caller's own group only, using the salt that never leaves the coordinator.

Time range: `from_ms` and `to_ms` (Grafana's ${__from} and ${__to}), or `hours` back from now. Hour-of-week
figures use the coordinator's local time zone, which for a campus coordinator is the campus's.
"""
import json
import math
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, Request
from starlette.concurrency import run_in_threadpool

from .. import graph
from ..domain.access import Principal
from ..store import iso, now, parse
from ..telemetry import COORDINATOR_NODE, _ts
from .auth import current, require_metrics
from .errors import ApiError

MAX_RANGE = timedelta(days=90)
MAX_ROWS = 50_000
DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _range(from_ms: int | None, to_ms: int | None, hours: float) -> tuple[str, str]:
    end = datetime.fromtimestamp(to_ms / 1000, timezone.utc) if to_ms else now()
    start = datetime.fromtimestamp(from_ms / 1000, timezone.utc) if from_ms else end - timedelta(hours=hours)
    start = max(start, end - MAX_RANGE)
    return _ts(start), _ts(end)


def _nodes(app, group_id: str) -> dict[str, dict]:
    """Telemetry node key -> device row, for one group's devices."""
    keys = app.state.node_keys
    return {keys.key(d["id"]): d for d in app.state.store.all(
        "SELECT id, name, capabilities, last_seen, status FROM devices WHERE group_id = ?", (group_id,))}


def _in(nodes: dict) -> tuple[str, list]:
    return ",".join("?" * len(nodes)) or "NULL", list(nodes)


def node_list(app, group_id: str) -> list[dict]:
    settings = app.state.settings
    rows = []
    for node, d in sorted(_nodes(app, group_id).items(), key=lambda kv: kv[1]["name"]):
        cap = json.loads(d["capabilities"])
        hw = cap.get("hardware") or {}
        gpus = hw.get("gpus") or []
        online = bool(d["last_seen"]) and (now() - parse(d["last_seen"])).total_seconds() <= settings.heartbeat_unassign_s
        rows.append({
            "name": d["name"], "node": node, "status": "online" if online and d["status"] == "active" else
            ("disabled" if d["status"] != "active" else "offline"),
            "node_state": cap.get("node_state") if online else None, "os": cap.get("os"), "arch": cap.get("arch"),
            "cpu": hw.get("cpu_model"), "cpu_threads": hw.get("cpu_threads"),
            "ram_gb": round(hw["ram_bytes"] / 1e9, 1) if hw.get("ram_bytes") else None,
            "unified_memory": hw.get("unified_memory"),
            "gpus": ", ".join(g["name"] for g in gpus) or None,
            "vram_gb": round(sum(g.get("vram_bytes") or 0 for g in gpus) / 1e9, 1) or None,
            "backends": ", ".join(hw.get("backends") or []) or None, "idle_source": hw.get("idle_source"),
            "power": cap.get("power"), "last_seen": d["last_seen"],
        })
    return rows


def idle_heatmap(app, group_id: str, start: str, end: str, node_name: str | None) -> list[dict]:
    """Share of idle samples by day of week and hour (local time): one row per day, a column per hour.
    Idle means what D-17 says: no input for idle_after_s, or a locked session."""
    nodes = {k: d for k, d in _nodes(app, group_id).items() if not node_name or d["name"] == node_name}
    marks, args = _in(nodes)
    idle_after = app.state.settings.idle_after_s
    total, idle = defaultdict(int), defaultdict(int)
    for r in app.state.store.all(
            f"SELECT ts, seconds_since_input, session_locked FROM idle_samples WHERE node IN ({marks})"
            f" AND ts >= ? AND ts <= ? LIMIT {MAX_ROWS * 4}", (*args, start, end)):
        t = datetime.fromisoformat(r["ts"]).astimezone()
        key = (t.weekday(), t.hour)
        total[key] += 1
        if r["session_locked"] == 1 or (r["seconds_since_input"] is not None and r["seconds_since_input"] >= idle_after):
            idle[key] += 1
    return [{"day": DAYS[d], **{f"{h:02d}": round(idle[(d, h)] / total[(d, h)], 2) if total[(d, h)] else None
                               for h in range(24)}} for d in range(7)]


def health(app, group_id: str, start: str, end: str) -> list[dict]:
    nodes = _nodes(app, group_id)
    marks, args = _in(nodes)
    rows = app.state.store.all(
        "SELECT node, ts, cpu_util, gpu_util, mem_used_gb, gpu_mem_used_gb, temp_c, cache_disk_free_gb, agent_uptime_s,"
        " worker_restarts, cap_kills, tunnel_errors, telemetry_buffer_bytes, telemetry_dropped FROM node_health"
        f" WHERE node IN ({marks}) AND ts >= ? AND ts <= ? ORDER BY ts LIMIT {MAX_ROWS}", (*args, start, end))
    return [{**{k: r[k] for k in r.keys() if k != "node"}, "node": nodes[r["node"]]["name"]} for r in rows]


def states(app, group_id: str, start: str, end: str) -> list[dict]:
    nodes = _nodes(app, group_id)
    marks, args = _in(nodes)
    rows = app.state.store.all(
        "SELECT node, ts, state, seconds_since_input, session_locked, cpu_util, gpu_util, contribution_level,"
        f" level_reason FROM idle_samples WHERE node IN ({marks}) AND ts >= ? AND ts <= ? ORDER BY ts"
        f" LIMIT {MAX_ROWS}", (*args, start, end))
    return [{"ts": r["ts"], "node": nodes[r["node"]]["name"], "state": r["state"],
             "seconds_since_input": r["seconds_since_input"],
             "session_locked": None if r["session_locked"] is None else bool(r["session_locked"]),
             "cpu_util": r["cpu_util"], "gpu_util": r["gpu_util"], "contribution_level": r["contribution_level"],
             "level_reason": r["level_reason"]} for r in rows]


def crashes(app, group_id: str, start: str, end: str) -> list[dict]:
    """Crash reports (S4.3) from the group's nodes, newest first."""
    rows = app.state.store.all(
        "SELECT c.id, c.ts, c.kind, c.version, c.build_hash, c.os, c.summary, d.name FROM crash_reports c"
        " JOIN devices d ON d.id = c.device_id WHERE c.group_id = ? AND c.ts >= ? AND c.ts <= ?"
        f" ORDER BY c.ts DESC LIMIT {MAX_ROWS}", (group_id, start, end))
    return [{"ts": r["ts"], "node": r["name"], "kind": r["kind"], "version": r["version"],
             "build_hash": r["build_hash"], "os": r["os"], "summary": r["summary"], "crash_id": r["id"]} for r in rows]


# Codes the network view counts as probe health (S5.5): failed or refused tests, degraded links, tunnel faults.
NETWORK_CODES = ("NET_PROBE_FAILED", "NET_PROBE_REFUSED", "LINK_DEGRADED", "TUNNEL_FAILED", "TUNNEL_HANDSHAKE_FAILED",
                 "TUNNEL_HANDSHAKE_TIMEOUT", "TUNNEL_DIAL_FAILED", "TUNNEL_WORKER_UNREACHABLE")


def error_rates(app, group_id: str, start: str, end: str, bucket_min: int,
                codes: list[str] | None = None) -> list[dict]:
    """Error events per code in fixed buckets, from the group's nodes and from the coordinator itself; only
    `codes` when given."""
    nodes = _nodes(app, group_id)
    marks, args = _in(nodes)
    counts: dict[tuple, int] = defaultdict(int)
    width = bucket_min * 60
    only = f" AND code IN ({','.join('?' * len(codes))})" if codes else ""
    for r in app.state.store.all(
            f"SELECT node, ts, code, count FROM error_events WHERE (node IN ({marks}) OR node = ?)"
            f" AND ts >= ? AND ts <= ?{only} LIMIT {MAX_ROWS}",
            (*args, COORDINATOR_NODE, start, end, *(codes or []))):
        t = datetime.fromisoformat(r["ts"]).timestamp()
        bucket = datetime.fromtimestamp(t - t % width, timezone.utc)
        source = "coordinator" if r["node"] == COORDINATOR_NODE else nodes[r["node"]]["name"]
        counts[(bucket, r["code"], source)] += r["count"]
    return [{"ts": iso(b), "code": code, "source": source, "count": n}
            for (b, code, source), n in sorted(counts.items())]


def network_links(app, group_id: str, start: str, end: str, method: str | None) -> list[dict]:
    """Network figures over time (S5.5): each node's link to the coordinator, and links between the group's
    nodes, oldest first. `method` limits them to one way of measuring: "heartbeat" (RTT on change), "tunnel"
    (the bandwidth test, S5.2) or one an agent reported."""
    nodes = _nodes(app, group_id)
    marks, args = _in(nodes)
    by = " AND method = ?" if method else ""
    rows = app.state.store.all(
        f"SELECT src, dst, ts, method, rtt_ms_p50, rtt_ms_p95, bandwidth_mbps FROM net_edges WHERE src IN ({marks})"
        f" AND (dst = ? OR dst IN ({marks})) AND ts >= ? AND ts <= ?{by} ORDER BY ts LIMIT {MAX_ROWS}",
        (*args, COORDINATOR_NODE, *args, start, end, *([method] if method else [])))
    return [{"ts": r["ts"], "node": nodes[r["src"]]["name"],
             "peer": "coordinator" if r["dst"] == COORDINATOR_NODE else nodes[r["dst"]]["name"],
             "method": r["method"], "rtt_ms_p50": r["rtt_ms_p50"], "rtt_ms_p95": r["rtt_ms_p95"],
             "bandwidth_mbps": r["bandwidth_mbps"]} for r in rows]


def predictor_accuracy(app, group_id: str, start: str, end: str, horizon_min: int | None) -> list[dict]:
    """The predictor's live accuracy over time (S6.4): for each scoring run, the mean predicted chance of staying
    idle against the observed rate, and the Brier score, for the fleet and each of the group's nodes. `gap` is
    predicted minus observed: drift shows as a gap moving away from 0."""
    nodes = _nodes(app, group_id)
    marks, args = _in(nodes)
    h = horizon_min or app.state.settings.predictor_default_horizon_min
    rows = app.state.store.all(
        f"SELECT * FROM predictor_accuracy WHERE (node = '*' OR node IN ({marks})) AND horizon_min = ?"
        f" AND ts >= ? AND ts <= ? ORDER BY ts LIMIT {MAX_ROWS}", (*args, h, start, end))
    return [{"ts": r["ts"], "node": "fleet" if r["node"] == "*" else nodes[r["node"]]["name"],
             "horizon_min": r["horizon_min"], "n": r["n"], "mean_p": r["mean_p"], "observed": r["observed"],
             "gap": round(r["mean_p"] - r["observed"], 4), "brier": r["brier"], "brier_node_rate": r["brier_node"]}
            for r in rows]


# One colour per cluster in the network map, largest cluster first; nodes in no cluster are grey.
CLUSTER_COLORS = ["#3274D9", "#56A64B", "#E0B400", "#A352CC", "#FF780A", "#00A3A3", "#E02F44", "#8AB8FF"]


def _view(app, group_id: str) -> dict:
    settings, keys = app.state.settings, app.state.node_keys
    devices = {keys.key(r["id"]): {"device_id": r["id"], "name": r["name"]} for r in app.state.store.all(
        "SELECT id, name FROM devices WHERE group_id = ? AND status != 'revoked'", (group_id,))}
    policy = graph.ClusterPolicy(max_rtt_ms=settings.cluster_max_rtt_ms, min_mbps=settings.cluster_min_mbps)
    return graph.network_view(app.state.store, devices, policy, settings.cluster_max_age_h,
                              3 * settings.bandwidth_every_h)


def network_nodes(app, group_id: str) -> list[dict]:
    """One row per node: its subnet, cluster and newest figures to the coordinator (S5.5)."""
    view = _view(app, group_id)
    size = {c["cluster_id"]: len(c["devices"]) for c in view["clusters"]}
    return [{"name": n["name"], "subnet": n["subnet"], "cluster": n["cluster_id"],
             "cluster_size": size.get(n["cluster_id"]), "coordinator_rtt_ms": n["coordinator_rtt_ms"],
             "link_mbps": n["coordinator_mbps"], "link_measured_at": n["coordinator_mbps_at"],
             "cluster_since": n["cluster_since"]} for n in view["nodes"]]


def _num(v: float | None, unit: str) -> str:
    return f"{v:g} {unit}" if v is not None else ""


def network_graph(app, group_id: str, part: str) -> list[dict]:
    """The network map for Grafana's node graph panel (S5.5): `part` is "nodes" or "edges". The coordinator
    is a node; every device is joined to it by its own link, and to other devices by the links that join a
    cluster (measured or relayed)."""
    view = _view(app, group_id)
    color = {c["cluster_id"]: CLUSTER_COLORS[i % len(CLUSTER_COLORS)] for i, c in enumerate(view["clusters"])}
    if part == "nodes":
        rows = [{"id": "coordinator", "title": "coordinator", "subtitle": "head", "mainstat": "",
                 "secondarystat": "", "color": "#8f8f8f"}]
        for n in view["nodes"]:
            rows.append({"id": n["device_id"], "title": n["name"], "subtitle": n["subnet"] or "no subnet",
                         "mainstat": n["cluster_id"] or "no cluster",
                         "secondarystat": _num(n["coordinator_mbps"], "Mbps"),
                         "color": color.get(n["cluster_id"], "#8f8f8f")})
        return rows
    rows = []
    for n in view["nodes"]:
        if n["coordinator_rtt_ms"] is not None or n["coordinator_mbps"] is not None:
            rows.append({"id": f"{n['device_id']}-coordinator", "source": n["device_id"], "target": "coordinator",
                         "mainstat": _num(n["coordinator_rtt_ms"], "ms"),
                         "secondarystat": _num(n["coordinator_mbps"], "Mbps"), "kind": "head"})
    for link in view["links"]:
        if link["joins"]:
            rows.append({"id": f"{link['a']}-{link['b']}", "source": link["a"], "target": link["b"],
                         "mainstat": _num(link["rtt_ms_p50"], "ms"), "secondarystat": link["source"],
                         "kind": "cluster"})
    return rows


def _pct(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile; None for no values."""
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    return round(v[min(len(v) - 1, max(0, math.ceil(q / 100 * len(v)) - 1))], 2)


INFERENCE_FIELDS = ("ttft_ms", "actual_ms_per_token", "duration_ms", "queue_wait_ms", "tokens_per_s")


def _inference_rows(app, group_id: str, start: str, end: str) -> list:
    return app.state.store.all(
        "SELECT ts, model, route, outcome, error_code, queue_wait_ms, ttft_ms, duration_ms, prompt_tokens,"
        " completion_tokens, tokens_per_s, predicted_ms_per_token, actual_ms_per_token, request_id, nodes, attempt"
        f" FROM inference_events WHERE group_id = ? AND ts >= ? AND ts <= ? ORDER BY ts LIMIT {MAX_ROWS}",
        (group_id, start, end))


def inference_latency(app, group_id: str, start: str, end: str, bucket_min: int) -> list[dict]:
    """Per time bucket and per model and route (S7.6): request counts and p50/p95/p99 of time to first token
    and per-token time, plus p95 queue wait. Completed requests only for the latency figures."""
    width = bucket_min * 60
    groups: dict[tuple, list] = defaultdict(list)
    for r in _inference_rows(app, group_id, start, end):
        t = datetime.fromisoformat(r["ts"]).timestamp()
        groups[(datetime.fromtimestamp(t - t % width, timezone.utc), r["model"], r["route"] or "split")].append(r)
    out = []
    for (bucket, model, route), rows in sorted(groups.items()):
        ok = [r for r in rows if r["outcome"] == "completed"]
        row = {"ts": iso(bucket), "series": f"{model} · {route}", "model": model, "route": route,
               "requests": len(rows), "failed": sum(r["outcome"] != "completed" for r in rows)}
        for f, short in (("ttft_ms", "ttft"), ("actual_ms_per_token", "token_ms")):
            for q in (50, 95, 99):
                row[f"{short}_p{q}"] = _pct([r[f] for r in ok], q)
        row["queue_wait_p95"] = _pct([r["queue_wait_ms"] for r in rows], 95)
        out.append(row)
    return out


def inference_summary(app, group_id: str, start: str, end: str) -> list[dict]:
    """One row per model and route over the range (S7.6): counts by outcome, percentiles, and how far the
    placement's per-token prediction was from what requests saw."""
    groups: dict[tuple, list] = defaultdict(list)
    for r in _inference_rows(app, group_id, start, end):
        groups[(r["model"], r["route"] or "split")].append(r)
    out = []
    for (model, route), rows in sorted(groups.items()):
        ok = [r for r in rows if r["outcome"] == "completed"]
        errs = [(r["predicted_ms_per_token"] - r["actual_ms_per_token"]) / r["actual_ms_per_token"] * 100
                for r in ok if r["predicted_ms_per_token"] and r["actual_ms_per_token"]]
        row = {"model": model, "route": route, "requests": len(rows), "completed": len(ok),
               "failed": sum(r["outcome"] == "failed" for r in rows),
               "cancelled": sum(r["outcome"] == "cancelled" for r in rows),
               "expired": sum(r["outcome"] == "expired" for r in rows),
               "prediction_error_pct_median": _pct(errs, 50)}
        for f in INFERENCE_FIELDS:
            for q in (50, 95, 99):
                row[f"{f}_p{q}"] = _pct([r[f] for r in (rows if f == "queue_wait_ms" else ok)], q)
        out.append(row)
    return out


def inference_events(app, group_id: str, start: str, end: str, limit: int) -> list[dict]:
    """The newest performance records (S7.6), newest first. Content-free: no prompt or reply text.
    `timings` are llama-server's own: tokens read, reused (`cache_n`) and generated, hidden reasoning included."""
    rows = app.state.store.all(
        "SELECT * FROM inference_events WHERE group_id = ? AND ts >= ? AND ts <= ? ORDER BY ts DESC LIMIT ?",
        (group_id, start, end, limit))
    names = {d["id"]: d["name"] for d in app.state.store.all("SELECT id, name FROM devices WHERE group_id = ?",
                                                             (group_id,))}
    return [{"ts": r["ts"], "request_id": r["request_id"], "model": r["model"], "route": r["route"],
             "outcome": r["outcome"], "error_code": r["error_code"],
             "nodes": ", ".join(names.get(n, n) for n in json.loads(r["nodes"] or "[]")),
             "queue_wait_ms": r["queue_wait_ms"], "ttft_ms": r["ttft_ms"], "duration_ms": r["duration_ms"],
             "prompt_tokens": r["prompt_tokens"], "completion_tokens": r["completion_tokens"],
             "tokens_per_s": r["tokens_per_s"], "predicted_ms_per_token": r["predicted_ms_per_token"],
             "actual_ms_per_token": r["actual_ms_per_token"], "attempt": r["attempt"],
             "timings": json.loads(r["stage_timings"] or "{}")} for r in rows]


def departures(app, group_id: str, start: str, end: str, bucket_min: int) -> list[dict]:
    """Deployments leaving service per time bucket and kind (S8.5): lost, drained, cap_kill, stopped, yield."""
    width = bucket_min * 60
    counts: dict[tuple, int] = defaultdict(int)
    for r in app.state.store.all("SELECT ts, kind FROM departures WHERE group_id = ? AND ts >= ? AND ts <= ?"
                                 f" LIMIT {MAX_ROWS}", (group_id, start, end)):
        t = datetime.fromisoformat(r["ts"]).timestamp()
        counts[(datetime.fromtimestamp(t - t % width, timezone.utc), r["kind"])] += 1
    return [{"ts": iso(b), "kind": k, "count": n} for (b, k), n in sorted(counts.items())]


def recovery_summary(app, group_id: str, start: str, end: str) -> list[dict]:
    """Per kind of move (lost, handoff) over the range (S8.5): how many moved, stayed or gave up, how long requests
    waited for another deployment, how much had been streamed, and the tokens lost with the requests that
    could not move."""
    rows = app.state.store.all("SELECT * FROM recoveries WHERE group_id = ? AND ts >= ? AND ts <= ?"
                               f" LIMIT {MAX_ROWS}", (group_id, start, end))
    out = []
    for kind in sorted({r["kind"] for r in rows}):
        rs = [r for r in rows if r["kind"] == kind]
        moved = [r for r in rs if r["outcome"] == "moved"]
        out.append({"kind": kind, "moves": len(rs), "moved": len(moved),
                    "stayed": sum(r["outcome"] == "stayed" for r in rs),
                    "gave_up": sum(r["outcome"] == "gave_up" for r in rs),
                    "wait_ms_p50": _pct([r["wait_ms"] for r in moved], 50),
                    "wait_ms_p95": _pct([r["wait_ms"] for r in moved], 95),
                    "streamed_tokens_median": _pct([r["streamed_tokens"] for r in rs], 50),
                    "lost_tokens": sum(r["streamed_tokens"] or 0 for r in rs if r["outcome"] == "gave_up"),
                    "reruns": sum(1 for r in moved if not r["streamed_tokens"])})
    return out


def recoveries(app, group_id: str, start: str, end: str, limit: int) -> list[dict]:
    """The newest moves, newest first, with node names; no text."""
    names = {d["id"]: d["name"] for d in app.state.store.all("SELECT id, name FROM devices WHERE group_id = ?",
                                                             (group_id,))}
    nm = lambda raw: ", ".join(names.get(n, n) for n in json.loads(raw or "[]"))  # noqa: E731
    return [{"ts": r["ts"], "kind": r["kind"], "outcome": r["outcome"], "model": r["model"], "reason": r["reason"],
             "from": nm(r["from_nodes"]), "to": nm(r["to_nodes"]), "wait_ms": r["wait_ms"],
             "streamed_tokens": r["streamed_tokens"], "request_id": r["request_id"], "attempt": r["attempt"]}
            for r in app.state.store.all("SELECT * FROM recoveries WHERE group_id = ? AND ts >= ? AND ts <= ?"
                                         " ORDER BY ts DESC LIMIT ?", (group_id, start, end, limit))]


def register(app: FastAPI) -> None:
    @app.get("/api/v1/metrics/departures", tags=["metrics"])
    async def metrics_departures(request: Request, p: Principal = Depends(current), from_ms: int | None = None,
                                 to_ms: int | None = None, hours: float = 24 * 7, bucket_min: int = 60):
        """Deployments leaving service by kind per bucket (S8.5)."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        return await run_in_threadpool(departures, request.app, p.group_id, start, end, min(max(bucket_min, 1), 1440))

    @app.get("/api/v1/metrics/recovery-summary", tags=["metrics"])
    async def metrics_recovery_summary(request: Request, p: Principal = Depends(current), from_ms: int | None = None,
                                       to_ms: int | None = None, hours: float = 24 * 7):
        """Moves by kind: moved, gave up, wait percentiles, lost tokens, re-runs (S8.5)."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        return await run_in_threadpool(recovery_summary, request.app, p.group_id, start, end)

    @app.get("/api/v1/metrics/recoveries", tags=["metrics"])
    async def metrics_recoveries(request: Request, p: Principal = Depends(current), from_ms: int | None = None,
                                 to_ms: int | None = None, hours: float = 24 * 7, limit: int = 200):
        """The newest moves of requests between deployments (S8.5)."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        return await run_in_threadpool(recoveries, request.app, p.group_id, start, end, min(max(limit, 1), 2000))

    @app.get("/api/v1/metrics/inference", tags=["metrics"])
    async def metrics_inference(request: Request, p: Principal = Depends(current), from_ms: int | None = None,
                                to_ms: int | None = None, hours: float = 24, bucket_min: int = 15):
        """Request latency percentiles per time bucket, model and route (S7.6)."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        return await run_in_threadpool(inference_latency, request.app, p.group_id, start, end,
                                       min(max(bucket_min, 1), 1440))

    @app.get("/api/v1/metrics/inference-summary", tags=["metrics"])
    async def metrics_inference_summary(request: Request, p: Principal = Depends(current), from_ms: int | None = None,
                                        to_ms: int | None = None, hours: float = 24):
        """Per model and route over the range: outcomes, p50/p95/p99, and the prediction error (S7.6)."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        return await run_in_threadpool(inference_summary, request.app, p.group_id, start, end)

    @app.get("/api/v1/metrics/inference-events", tags=["metrics"])
    async def metrics_inference_events(request: Request, p: Principal = Depends(current), from_ms: int | None = None,
                                       to_ms: int | None = None, hours: float = 24, limit: int = 200):
        """The newest per-request performance records (S7.6), with no prompt or reply text."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        return await run_in_threadpool(inference_events, request.app, p.group_id, start, end,
                                       min(max(limit, 1), 2000))

    @app.get("/api/v1/metrics/nodes", tags=["metrics"])
    async def metrics_nodes(request: Request, p: Principal = Depends(current)):
        """Every node in the group with its hardware profile, backends and current state (S3.3, S3.4)."""
        require_metrics(p)
        return await run_in_threadpool(node_list, request.app, p.group_id)

    @app.get("/api/v1/metrics/idle-heatmap", tags=["metrics"])
    async def metrics_idle_heatmap(request: Request, p: Principal = Depends(current), from_ms: int | None = None,
                                   to_ms: int | None = None, hours: float = 24 * 28, node: str | None = None):
        """Share of time idle by day of week and hour, across the group's nodes or one node (by name)."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        return await run_in_threadpool(idle_heatmap, request.app, p.group_id, start, end, node)

    @app.get("/api/v1/metrics/health", tags=["metrics"])
    async def metrics_health(request: Request, p: Principal = Depends(current), from_ms: int | None = None,
                             to_ms: int | None = None, hours: float = 24):
        """Node health samples (S3.5), oldest first, one row per node per sample."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        return await run_in_threadpool(health, request.app, p.group_id, start, end)

    @app.get("/api/v1/metrics/states", tags=["metrics"])
    async def metrics_states(request: Request, p: Principal = Depends(current), from_ms: int | None = None,
                             to_ms: int | None = None, hours: float = 24):
        """Idle samples with each node's state, oldest first, for a state timeline."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        return await run_in_threadpool(states, request.app, p.group_id, start, end)

    @app.get("/api/v1/metrics/crashes", tags=["metrics"])
    async def metrics_crashes(request: Request, p: Principal = Depends(current), from_ms: int | None = None,
                              to_ms: int | None = None, hours: float = 24 * 7):
        """Agent and worker crash reports (S4.3) from the group's nodes, newest first."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        return await run_in_threadpool(crashes, request.app, p.group_id, start, end)

    @app.get("/api/v1/metrics/errors", tags=["metrics"])
    async def metrics_errors(request: Request, p: Principal = Depends(current), from_ms: int | None = None,
                             to_ms: int | None = None, hours: float = 24, bucket_min: int = 5,
                             codes: str | None = None):
        """Error events per code per time bucket, by source (a node's name, or coordinator). `codes` is a
        comma-separated list to count only those, or "network" for the network view's probe-health codes."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        wanted = list(NETWORK_CODES) if codes == "network" else (
            [c.strip() for c in codes.split(",") if c.strip()][:50] if codes else None)
        return await run_in_threadpool(error_rates, request.app, p.group_id, start, end,
                                       min(max(bucket_min, 1), 1440), wanted)

    @app.get("/api/v1/metrics/network-links", tags=["metrics"])
    async def metrics_network_links(request: Request, p: Principal = Depends(current), from_ms: int | None = None,
                                    to_ms: int | None = None, hours: float = 24 * 7, method: str | None = None):
        """Network figures over time (S5.5): RTT and bandwidth per node and link, optionally one method only."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        return await run_in_threadpool(network_links, request.app, p.group_id, start, end, method)

    @app.get("/api/v1/metrics/predictor-accuracy", tags=["metrics"])
    async def metrics_predictor_accuracy(request: Request, p: Principal = Depends(current), from_ms: int | None = None,
                                         to_ms: int | None = None, hours: float = 24 * 14,
                                         horizon_min: int | None = None):
        """Predicted against actual staying idle, over time (S6.4); the fleet is the node named "fleet"."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        return await run_in_threadpool(predictor_accuracy, request.app, p.group_id, start, end, horizon_min)

    @app.get("/api/v1/metrics/network-nodes", tags=["metrics"])
    async def metrics_network_nodes(request: Request, p: Principal = Depends(current)):
        """Each node's subnet, cluster and newest figures to the coordinator (S5.5)."""
        require_metrics(p)
        return await run_in_threadpool(network_nodes, request.app, p.group_id)

    @app.get("/api/v1/metrics/network-graph", tags=["metrics"])
    async def metrics_network_graph(request: Request, p: Principal = Depends(current), part: str = "nodes"):
        """The network map as node-graph frames (S5.5): part=nodes or part=edges."""
        require_metrics(p)
        if part not in ("nodes", "edges"):
            raise ApiError(400, "INVALID_FIELDS", "part must be nodes or edges.")
        return await run_in_threadpool(network_graph, request.app, p.group_id, part)
