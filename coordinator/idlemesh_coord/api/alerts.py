"""Alerts for administrators (S8.7), kept on the coordinator: no email or webhook yet.

Rules are checked once a minute from the liveness monitor, over the last `alert_window_min` minutes:

- `error_spike`: at least `alert_error_min` requests failed or expired, and they are at least `alert_error_rate`
  of the requests that finished.
- `node_silent`: an active node not heard from for `alert_silent_min` minutes that had not reported going to
  sleep, and was heard from in the last week (a node gone for longer is retired, not alerting).
- `crash_loop`: a node's worker went down `alert_crash_count` times: worker restarts and memory-cap kills it
  reported (diagnostics consent), or deployments on it lost, stopped or killed (seen by the coordinator).
- `queue_wait`: the 95th percentile queue wait above `alert_queue_p95_s`, over at least five requests.
- `canary_regression`: raised at once by a canary (S8.6), on the deployment.

One alert per (group, kind, subject) at a time: while it is open or acknowledged, firing again only updates its
count and message. Alerts resolve themselves when the condition clears; acknowledging one only records that an
administrator has seen it. Each alert names where to look next (the node's diagnostics, crash reports, or the
metric behind it). Administrators read them at `GET /api/v1/groups/{group_id}/alerts` and in Grafana.
"""
import json
import logging
import time
from datetime import timedelta

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool

from .. import obs
from ..security import new_id
from ..store import iso, now, parse
from .auth import current, require_admin, require_group, require_metrics
from .errors import ApiError, not_found

log = logging.getLogger("idlemesh_coord.alerts")

KINDS = ("error_spike", "node_silent", "crash_loop", "queue_wait", "canary_regression")
ACTIVE = ("open", "acknowledged")


def init(app) -> None:
    app.state.alerts_next = time.monotonic() + 60
    app.state.on_canary_regression = lambda gid, row, why: raise_alert(
        app, gid, "canary_regression", row["deployment_id"], "warning",
        f"Canary {row['outcome']} on {row['model']}: {why}.",
        {"model": row["model"], "prompt_id": row["prompt_id"], "outcome": row["outcome"],
         "see": "/api/v1/metrics/canary-runs"})


def maybe_evaluate(app) -> None:
    """Called from the liveness monitor every second; checks the rules once a minute."""
    if time.monotonic() < app.state.alerts_next:
        return
    app.state.alerts_next = time.monotonic() + app.state.settings.alert_every_s
    evaluate(app)


def raise_alert(app, group_id: str, kind: str, subject: str, severity: str, message: str, details: dict) -> dict:
    """Open an alert, or update the active one for the same group, kind and subject."""
    store, ts = app.state.store, iso(now())
    with store.tx() as c:
        cur = c.execute("SELECT * FROM alerts WHERE group_id = ? AND kind = ? AND subject = ? AND state IN"
                        " ('open', 'acknowledged')", (group_id, kind, subject)).fetchone()
        if cur:
            c.execute("UPDATE alerts SET last_ts = ?, count = count + 1, message = ?, details = ?, severity = ?"
                      " WHERE id = ?", (ts, message[:500], json.dumps(details), severity, cur["id"]))
            return dict(cur) | {"last_ts": ts, "count": cur["count"] + 1, "message": message}
        aid = new_id("alr")
        c.execute("INSERT INTO alerts (id, group_id, kind, subject, severity, state, message, details, first_ts,"
                  " last_ts, count) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (aid, group_id, kind, subject, severity, "open", message[:500], json.dumps(details), ts, ts, 1))
    obs.log(log, logging.WARNING, "alert raised", error_code="ALERT_RAISED", alert_id=aid, kind=kind,
            subject=subject, severity=severity, detail=message[:200])
    return {"id": aid, "kind": kind, "subject": subject, "state": "open", "message": message}


def resolve(app, group_id: str, kind: str, subject: str, why: str) -> None:
    with app.state.store.tx() as c:
        n = c.execute("UPDATE alerts SET state = 'resolved', resolved_at = ?, resolution = ? WHERE group_id = ?"
                      " AND kind = ? AND subject = ? AND state IN ('open', 'acknowledged')",
                      (iso(now()), why[:200], group_id, kind, subject)).rowcount
    if n:
        obs.log(log, logging.INFO, "alert resolved", kind=kind, subject=subject, detail=why[:200])


def evaluate(app) -> None:
    """Check every rule for every group: raise what fires, resolve what has cleared."""
    store = app.state.store
    for g in store.all("SELECT id FROM groups"):
        gid = g["id"]
        firing: dict[tuple[str, str], tuple[str, str, dict]] = {}
        for rule in (_errors, _silent, _crashes, _queue):
            try:
                firing.update(rule(app, gid))
            except Exception:  # noqa: BLE001 - one broken rule must not stop the others
                log.exception("alert rule failed", extra={"error_code": "INTERNAL"})
        for (kind, subject), (severity, message, details) in firing.items():
            raise_alert(app, gid, kind, subject, severity, message, details)
        for a in store.all("SELECT kind, subject FROM alerts WHERE group_id = ? AND state IN ('open', 'acknowledged')",
                           (gid,)):
            key = (a["kind"], a["subject"])
            if a["kind"] == "canary_regression":
                if _canary_cleared(app, gid, a["subject"]):
                    resolve(app, gid, *key, "the deployment's newest canaries are all good, or it is gone")
            elif key not in firing:
                resolve(app, gid, *key, "the condition cleared")


def _since(app) -> str:
    return iso(now() - timedelta(minutes=app.state.settings.alert_window_min))


def _errors(app, gid):
    s = app.state.settings
    rows = app.state.store.all("SELECT outcome, error_code FROM inference_events WHERE group_id = ? AND ts >= ?",
                               (gid, _since(app)))
    bad = [r for r in rows if r["outcome"] in ("failed", "expired")]
    done = [r for r in rows if r["outcome"] != "cancelled"]
    if len(bad) < s.alert_error_min or len(bad) < s.alert_error_rate * len(done):
        return {}
    codes: dict[str, int] = {}
    for r in bad:
        codes[r["error_code"] or "unknown"] = codes.get(r["error_code"] or "unknown", 0) + 1
    top = ", ".join(f"{k} {v}" for k, v in sorted(codes.items(), key=lambda kv: -kv[1])[:3])
    return {("error_spike", "requests"): (
        "critical" if len(bad) >= 0.5 * len(done) else "warning",
        f"{len(bad)} of {len(done)} requests failed in the last {s.alert_window_min} minutes ({top}).",
        {"failed": len(bad), "finished": len(done), "codes": codes, "see": "/api/v1/metrics/inference-events"})}


def _silent(app, gid):
    s = app.state.settings
    out, t = {}, now()
    for d in app.state.store.all("SELECT id, name, last_seen, capabilities FROM devices WHERE group_id = ? AND"
                                 " status = 'active' AND last_seen IS NOT NULL", (gid,)):
        gone = (t - parse(d["last_seen"])).total_seconds()
        state = json.loads(d["capabilities"] or "{}").get("node_state")
        if s.alert_silent_min * 60 <= gone <= 7 * 86400 and state != "sleeping":
            out[("node_silent", d["id"])] = (
                "warning", f"{d['name']} has not reported for {gone / 60:.0f} minutes (last state: {state or 'unknown'}).",
                {"device": d["name"], "last_seen": d["last_seen"],
                 "see": f"/api/v1/groups/{gid}/devices/{d['id']}/crash-reports"})
    return out


def _crashes(app, gid):
    s, store, keys = app.state.settings, app.state.store, app.state.node_keys
    since = _since(app)
    devices = {d["id"]: d["name"] for d in store.all("SELECT id, name FROM devices WHERE group_id = ?"
                                                    " AND status != 'revoked'", (gid,))}
    counts = {d: 0 for d in devices}
    for r in store.all("SELECT nodes FROM departures WHERE group_id = ? AND ts >= ? AND kind IN"
                       " ('lost', 'cap_kill', 'stopped')", (gid, since)):
        for n in json.loads(r["nodes"] or "[]"):
            if n in counts:
                counts[n] += 1
    for dev in devices:  # what the agent itself counted, where its owner consented to diagnostics
        h = store.one("SELECT MAX(worker_restarts) - MIN(worker_restarts) AS restarts,"
                      " MAX(cap_kills) - MIN(cap_kills) AS kills FROM node_health WHERE node = ? AND ts >= ?",
                      (keys.key(dev), since))
        if h and h["restarts"] is not None:
            counts[dev] = max(counts[dev], (h["restarts"] or 0) + (h["kills"] or 0))
    return {("crash_loop", dev): (
        "critical", f"{devices[dev]}'s worker went down {n} times in the last {s.alert_window_min} minutes.",
        {"device": devices[dev], "times": n, "see": f"/api/v1/groups/{gid}/devices/{dev}/crash-reports"})
        for dev, n in counts.items() if n >= s.alert_crash_count}


def _queue(app, gid):
    from .metrics import _pct
    s = app.state.settings
    waits = [r["queue_wait_ms"] for r in app.state.store.all(
        "SELECT queue_wait_ms FROM inference_events WHERE group_id = ? AND ts >= ? AND queue_wait_ms IS NOT NULL",
        (gid, _since(app)))]
    p95 = _pct(waits, 95) if len(waits) >= 5 else None
    if p95 is None or p95 <= s.alert_queue_p95_s * 1000:
        return {}
    return {("queue_wait", "queue"): (
        "warning", f"Requests waited {p95 / 1000:.0f} s or more (95th percentile) in the last "
                   f"{s.alert_window_min} minutes; the target is {s.alert_queue_p95_s:g} s.",
        {"p95_ms": p95, "requests": len(waits), "see": "/api/v1/metrics/inference"})}


def _canary_cleared(app, gid: str, deployment_id: str) -> bool:
    sched = app.state.scheduler
    if deployment_id not in sched.group(gid).deployments:
        return True
    from . import canary
    latest = [r for r in canary.summary(app, gid) if r["deployment_id"] == deployment_id]
    return bool(latest) and all(r["outcome"] not in canary.REGRESSIONS for r in latest)


def listing(app, group_id: str, state: str, limit: int) -> list[dict]:
    states = ACTIVE if state == "active" else (state,)
    rows = app.state.store.all(
        f"SELECT * FROM alerts WHERE group_id = ? AND state IN ({','.join('?' * len(states))})"
        " ORDER BY CASE severity WHEN 'critical' THEN 0 ELSE 1 END, last_ts DESC LIMIT ?", (group_id, *states, limit))
    return [{**dict(r), "details": json.loads(r["details"] or "{}")} for r in rows]


def register(app: FastAPI) -> None:
    from .metrics import _range

    @app.get("/api/v1/groups/{group_id}/alerts", tags=["alerts"])
    async def list_alerts(group_id: str, request: Request, state: str = "active", limit: int = 200,
                          p=Depends(current)):
        """Alerts, critical first then newest (S8.7). state: active (open or acknowledged, the default), open,
        acknowledged or resolved. Group administrators only."""
        require_group(p, group_id)
        require_admin(p)
        if state not in ("active", "open", "acknowledged", "resolved"):
            raise ApiError(400, "INVALID_FIELDS", "state must be active, open, acknowledged or resolved.")
        return {"alerts": await run_in_threadpool(listing, request.app, group_id, state, min(max(limit, 1), 1000))}

    @app.post("/api/v1/groups/{group_id}/alerts/{alert_id}/acknowledge", tags=["alerts"])
    async def acknowledge(group_id: str, alert_id: str, request: Request, p=Depends(current)):
        """Record that an administrator has seen an alert. It stays listed until its condition clears."""
        require_group(p, group_id)
        require_admin(p)
        store = request.app.state.store
        with store.tx() as c:
            a = c.execute("SELECT state FROM alerts WHERE id = ? AND group_id = ?", (alert_id, group_id)).fetchone()
            if not a:
                raise not_found()
            if a["state"] == "open":
                c.execute("UPDATE alerts SET state = 'acknowledged', acked_by = ?, acked_at = ? WHERE id = ?",
                          (p.member_id, iso(now()), alert_id))
                store.audit(c, group_id, p.member_id, "alert.acknowledged", alert_id)
        return store.one("SELECT id, state, acked_at FROM alerts WHERE id = ?", (alert_id,))

    @app.get("/api/v1/metrics/alerts", tags=["metrics"])
    async def metrics_alerts(request: Request, p=Depends(current), from_ms: int | None = None,
                             to_ms: int | None = None, hours: float = 24 * 7):
        """Alerts active now or raised in the range, for the dashboard (S8.7)."""
        require_metrics(p)
        start, end = _range(from_ms, to_ms, hours)
        rows = await run_in_threadpool(request.app.state.store.all, (
            "SELECT * FROM alerts WHERE group_id = ? AND (state IN ('open', 'acknowledged') OR"
            " (last_ts >= ? AND first_ts <= ?)) ORDER BY CASE state WHEN 'resolved' THEN 1 ELSE 0 END,"
            " last_ts DESC LIMIT 500"), (p.group_id, start, end))
        return [{k: r[k] for k in ("first_ts", "last_ts", "kind", "severity", "state", "message", "count",
                                   "resolved_at")} | {"see": json.loads(r["details"] or "{}").get("see")}
                for r in rows]
