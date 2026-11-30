"""Alerts for administrators (S8.7): raised by rules over recent records, one per subject, acknowledged by an
administrator, resolved when the condition clears. Kept on the coordinator; no email or webhook yet."""
import json
from datetime import timedelta

from conftest import enroll

from idlemesh_coord.api import alerts
from idlemesh_coord.store import iso, now


def _events(app, gid, outcomes, wait_ms=100.0, ago_min=1):
    with app.state.store.tx() as c:
        for i, outcome in enumerate(outcomes):
            c.execute("INSERT INTO inference_events (request_id, group_id, ts, model, outcome, error_code, queue_wait_ms)"
                      " VALUES (?,?,?,?,?,?,?)", (f"req_{ago_min}_{i}_{outcome}", gid,
                                                  iso(now() - timedelta(minutes=ago_min)), "m", outcome,
                                                  "WORKER_LOST" if outcome == "failed" else None, wait_ms))


def _active(admin, gid, state="active"):
    r = admin.get(f"/api/v1/groups/{gid}/alerts?state={state}")
    assert r.status_code == 200, r.text
    return r.json()["alerts"]


def test_an_error_spike_opens_one_alert_that_an_admin_acknowledges_and_that_resolves(client, group, app):
    alice, gid = group["alice"], group["group"]["group_id"]
    _events(app, gid, ["failed"] * 6 + ["completed"] * 4)
    alerts.evaluate(app)
    [a] = _active(alice, gid)
    assert (a["kind"], a["severity"], a["state"], a["count"]) == ("error_spike", "critical", "open", 1)
    assert "6 of 10 requests failed" in a["message"] and a["details"]["codes"] == {"WORKER_LOST": 6}
    alerts.evaluate(app)  # still firing: the same alert, counted again
    [a] = _active(alice, gid)
    assert a["count"] == 2
    r = alice.post(f"/api/v1/groups/{gid}/alerts/{a['id']}/acknowledge")
    assert r.status_code == 200 and r.json()["state"] == "acknowledged"
    assert _active(alice, gid)[0]["state"] == "acknowledged"
    assert app.state.store.one("SELECT 1 FROM audit WHERE operation = 'alert.acknowledged'")
    with app.state.store.tx() as c:  # the failures age out of the window
        c.execute("UPDATE inference_events SET ts = ?", (iso(now() - timedelta(hours=2)),))
    alerts.evaluate(app)
    assert _active(alice, gid) == []
    [done] = _active(alice, gid, "resolved")
    assert done["resolution"] == "the condition cleared" and done["resolved_at"]


def test_a_few_failures_among_many_requests_are_not_a_spike(client, group, app):
    alice, gid = group["alice"], group["group"]["group_id"]
    _events(app, gid, ["failed"] * 5 + ["completed"] * 40 + ["cancelled"] * 10)
    alerts.evaluate(app)
    assert _active(alice, gid) == []


def test_a_silent_node_alerts_unless_it_went_to_sleep(client, group, app):
    alice, gid = group["alice"], group["group"]["group_id"]
    a = enroll(client, alice, "Lab A", 8, 8, 50, 2)
    b = enroll(client, alice, "Lab B", 8, 8, 50, 2)
    with app.state.store.tx() as c:
        c.execute("UPDATE devices SET last_seen = ?", (iso(now() - timedelta(minutes=45)),))
        caps = json.loads(c.execute("SELECT capabilities FROM devices WHERE id = ?", (b["device_id"],)).fetchone()[0])
        c.execute("UPDATE devices SET capabilities = ? WHERE id = ?",
                  (json.dumps({**caps, "node_state": "sleeping"}), b["device_id"]))
    alerts.evaluate(app)
    [s] = _active(alice, gid)
    assert (s["kind"], s["subject"]) == ("node_silent", a["device_id"]) and "Lab A" in s["message"]
    assert s["details"]["see"].endswith(f"/devices/{a['device_id']}/crash-reports")
    client.post(f"/api/v1/devices/{a['device_id']}/heartbeat", json={"capabilities": a["capabilities"]},
                headers={"Authorization": f"Bearer {a['device_token']}"})
    alerts.evaluate(app)
    assert _active(alice, gid) == []


def test_a_crash_loop_from_departures_or_the_agents_own_counts(client, group, app):
    alice, gid = group["alice"], group["group"]["group_id"]
    a = enroll(client, alice, "Lab A", 8, 8, 50, 2)
    b = enroll(client, alice, "Lab B", 8, 8, 50, 2)
    with app.state.store.tx() as c:
        for kind in ("cap_kill", "lost", "stopped"):
            c.execute("INSERT INTO departures (ts, group_id, deployment_id, model, route, kind, reason, nodes)"
                      " VALUES (?,?,?,?,?,?,?,?)", (iso(now()), gid, "dep_x", "m", "replica", kind, "t",
                                                    json.dumps([a["device_id"]])))
        key = app.state.node_keys.key(b["device_id"])
        for i, restarts in enumerate((1, 2, 5)):
            c.execute("INSERT INTO node_health (node, ts, cpu_util, mem_used_gb, agent_uptime_s, worker_restarts,"
                      " cap_kills, tunnel_errors, telemetry_buffer_bytes, telemetry_dropped, received_at)"
                      " VALUES (?,?,?,?,?,?,?,?,?,?,?)", (key, iso(now() - timedelta(minutes=3 - i)), 0.1, 1.0, 60,
                                                          restarts, 0, 0, 0, 0, iso(now())))
    alerts.evaluate(app)
    found = {x["subject"]: x for x in _active(alice, gid) if x["kind"] == "crash_loop"}
    assert set(found) == {a["device_id"], b["device_id"]}
    assert found[a["device_id"]]["details"]["times"] == 3 and found[b["device_id"]]["details"]["times"] == 4


def test_long_queue_waits_alert(client, group, app):
    alice, gid = group["alice"], group["group"]["group_id"]
    _events(app, gid, ["completed"] * 4, wait_ms=90_000)
    alerts.evaluate(app)
    assert _active(alice, gid) == []  # fewer than five requests: not enough to judge
    _events(app, gid, ["completed"] * 2, wait_ms=95_000, ago_min=2)
    alerts.evaluate(app)
    [q] = _active(alice, gid)
    assert q["kind"] == "queue_wait" and "target is 60 s" in q["message"]


def test_a_canary_regression_alerts_at_once_and_resolves_when_its_deployment_goes(client, group, app):
    alice, gid = group["alice"], group["group"]["group_id"]
    row = {"deployment_id": "dep_gone", "model": "m", "prompt_id": "count", "outcome": "drift"}
    app.state.on_canary_regression(gid, row, "output differs from the reference for prompt count")
    app.state.on_canary_regression(gid, row, "output differs from the reference for prompt count")
    [c] = _active(alice, gid)
    assert (c["kind"], c["subject"], c["count"]) == ("canary_regression", "dep_gone", 2)
    alerts.evaluate(app)  # the deployment is not served (any more)
    assert _active(alice, gid) == []


def test_only_administrators_see_or_acknowledge_alerts(client, group, app):
    alice, bob, gid = group["alice"], group["bob"], group["group"]["group_id"]
    _events(app, gid, ["failed"] * 6)
    alerts.evaluate(app)
    aid = _active(alice, gid)[0]["id"]
    assert bob.get(f"/api/v1/groups/{gid}/alerts").status_code == 403
    assert bob.post(f"/api/v1/groups/{gid}/alerts/{aid}/acknowledge").status_code == 403
    assert bob.get("/api/v1/metrics/alerts").status_code == 403
    dash = alice.get("/api/v1/metrics/alerts").json()
    assert dash[0]["kind"] == "error_spike" and dash[0]["see"] == "/api/v1/metrics/inference-events"
    assert alice.get(f"/api/v1/groups/{gid}/alerts?state=bogus").status_code == 400


def test_the_liveness_monitor_checks_the_rules(client, group, app):
    import time
    alice, gid = group["alice"], group["group"]["group_id"]
    _events(app, gid, ["failed"] * 6)
    app.state.alerts_next = 0
    deadline = time.time() + 10
    while not _active(alice, gid) and time.time() < deadline:
        time.sleep(0.1)
    assert _active(alice, gid)[0]["kind"] == "error_spike"
