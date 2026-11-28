"""Split models after a loss (S8.4): reload on the nodes left, or promote a standby at once."""
import time

from conftest import enroll

from idlemesh_coord.store import iso


def _ask(user, tokens=60):
    return user.post("/api/v1/requests", json={"model": "group-default", "visibility": "private",
                                               "max_output_tokens": tokens,
                                               "messages": [{"role": "user", "content": "go"}]}).json()["request_id"]


def _finished(user, rid, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = user.get(f"/api/v1/requests/{rid}").json()
        if s["status"] in ("completed", "failed", "cancelled", "expired"):
            return s
        time.sleep(0.05)
    raise AssertionError("request did not finish")


def _lose(client, device_id):
    with client.app.state.store.tx() as c:
        c.execute("UPDATE devices SET last_seen = ? WHERE id = ?", (iso(__import__("datetime").datetime(2000, 1, 1)),
                                                                    device_id))


def test_a_lost_split_is_reloaded_on_the_nodes_left_and_the_reply_continues(client, group, app, runtime,
                                                                            reference_devices):
    alice, gid = group["alice"], group["group"]["group_id"]
    r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": "fixture-small", "require_all": True})
    assert r.status_code == 200, r.text
    first = r.json()["deployment_id"]
    runtime.token_delay_s = 0.05
    rid = _ask(alice)
    time.sleep(0.4)
    _lose(client, reference_devices["vm"]["device_id"])
    s = _finished(alice, rid)
    assert s["status"] == "completed" and s["attempt"] == 2, s
    rel = app.state.store.one("SELECT * FROM reloads WHERE lost_deployment = ?", (first,))
    assert (rel["kind"], rel["outcome"]) == ("reload", "ready") and rel["recovery_ms"] > 0
    new = app.state.scheduler.group(gid).deployments[rel["new_deployment"]]
    assert reference_devices["vm"]["device_id"] not in {st["device_id"] for st in new.placement["stages"]}
    assert app.state.store.one("SELECT outcome FROM recoveries WHERE request_id = ?", (rid,))["outcome"] == "moved"


def test_a_standby_takes_over_at_once_and_a_new_one_is_planned(client, group, app, runtime):
    alice, gid = group["alice"], group["group"]["group_id"]
    devs = [enroll(client, alice, f"Lab {i}", 8, 8, 50 + i, 2) for i in range(4)]
    r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": "fixture-small", "standby": True})
    assert r.status_code == 200, r.text
    primary, sb = r.json()["deployment_id"], r.json()["standby"]["deployment_id"]
    g = app.state.scheduler.group(gid)
    assert g.deployments[sb].placement["standby"] is True
    used = {st["device_id"] for st in g.deployments[primary].placement["stages"]}
    assert not used & {st["device_id"] for st in g.deployments[sb].placement["stages"]}  # disjoint nodes
    # The standby takes no work while the primary serves.
    rid = _ask(alice, tokens=4)
    _finished(alice, rid)
    assert app.state.store.one("SELECT deployment_id FROM requests WHERE id = ?", (rid,))["deployment_id"] == primary
    lost = next(d for d in devs if d["device_id"] in used)
    _lose(client, lost["device_id"])
    deadline = time.time() + 5
    while primary in g.deployments and time.time() < deadline:
        time.sleep(0.05)
    rel = app.state.store.one("SELECT * FROM reloads WHERE lost_deployment = ? AND kind = 'promoted'", (primary,))
    assert rel["new_deployment"] == sb and rel["recovery_ms"] < 2000
    assert g.deployments[sb].placement["standby"] is False
    rid = _ask(alice, tokens=4)
    assert _finished(alice, rid)["status"] == "completed"
