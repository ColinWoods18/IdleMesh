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


def test_a_standby_whose_stage_connection_dropped_is_replaced_by_a_standby(client, group, app, runtime):
    """D-43: a node cut while it held only a standby comes back, but llama.cpp never reconnects the stage. The
    tunnel reports the drop; the broken standby goes out of service and a new standby is planned, so a reply
    never moves onto a dead copy."""
    alice, gid = group["alice"], group["group"]["group_id"]
    [enroll(client, alice, f"Lab {i}", 8, 8, 50 + i, 2) for i in range(4)]
    r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": "fixture-small", "standby": True})
    assert r.status_code == 200, r.text
    primary, sb = r.json()["deployment_id"], r.json()["standby"]["deployment_id"]
    g = app.state.scheduler.group(gid)
    app.state.tunnels.on_drop(sb, "10.0.0.9:50100")  # as the tunnel thread calls it
    deadline = time.time() + 5
    while (sb in g.deployments or not any(d.placement.get("standby") for d in g.deployments.values()))             and time.time() < deadline:
        time.sleep(0.05)
    assert sb not in g.deployments
    assert primary in g.deployments and g.deployments[primary].placement.get("standby") is not True
    new = [d for d in g.deployments.values() if d.placement.get("standby")]
    assert len(new) == 1 and new[0].deployment_id != sb
    gone = app.state.store.one("SELECT kind, reason FROM departures WHERE deployment_id = ?", (sb,))
    assert gone["kind"] == "lost" and "stage connection" in gone["reason"]
    app.state.tunnels.on_drop(sb, "10.0.0.9:50100")  # a late second report changes nothing
    rid = _ask(alice, tokens=4)
    assert _finished(alice, rid)["status"] == "completed"


def test_the_fleet_does_not_restore_a_split_while_its_deploy_is_loading(client, group, app, runtime,
                                                                        reference_devices):
    """On the machines (2026-12-09) a 7B split took minutes to load; meanwhile the fleet saw no copy, restored
    one on a single node, and that copy took the head's worker. A split loading through deploy is a copy."""
    from idlemesh_coord.api import fleet
    alice, gid = group["alice"], group["group"]["group_id"]
    seen = {}
    real = runtime.load_deployment

    async def slow_load(dep_id, placement):
        await fleet._keep_copies(app, gid)  # a fleet pass while this deploy is still loading
        seen["restoring"] = dict(app.state.fleet["restoring"])
        return await real(dep_id, placement)

    runtime.load_deployment = slow_load
    try:
        r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": "fixture-small", "require_all": True})
    finally:
        runtime.load_deployment = real
    assert r.status_code == 200, r.text
    assert (gid, "fixture-small") not in seen["restoring"]
    assert "fixture-small" not in app.state.scheduler.group(gid).deploying


def test_the_fleet_does_not_restore_a_split_while_its_weights_are_being_prepared(client, group, app, runtime,
                                                                                 reference_devices, monkeypatch):
    """On the machines (2026-12-10) a fleet pass ran while a deploy was still hashing the model, and loaded a second
    copy that held every worker."""
    from idlemesh_coord.catalog import CATALOG
    from idlemesh_coord.runtime.base import RuntimeFailure
    alice, gid = group["alice"], group["group"]["group_id"]
    seen = {}

    def slow_build(*_):
        seen["deploying"] = set(app.state.scheduler.group(gid).deploying)
        raise RuntimeFailure("STOP", "far enough")

    monkeypatch.setattr("idlemesh_coord.api.app.partition.build", slow_build)
    runtime.stage_tensors = lambda *_: []
    monkeypatch.setattr("idlemesh_coord.api.app.replicas.model_entry", lambda app, g, n: (
        CATALOG[n],
        {"file": "f.gguf", "sha256": "0" * 64, "license": "x"}))
    r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": "fixture-small", "require_all": True,
                                                             "prefetch": True, "route": "split"})
    assert r.status_code == 409 and seen["deploying"] == {"fixture-small"}
    assert not app.state.scheduler.group(gid).deploying


def test_a_new_deployment_withdraws_a_background_load(client, group, app, runtime, reference_devices):
    import asyncio

    from idlemesh_coord.api import standby
    alice, gid = group["alice"], group["group"]["group_id"]
    state = {}

    async def endless():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise

    async def start():
        standby.track(app, gid, asyncio.get_running_loop().create_task(endless()))
        await asyncio.sleep(0.05)
    client.portal.call(start)
    r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": "fixture-small", "require_all": True})
    assert r.status_code == 200, r.text
    assert state == {"cancelled": True}


def test_a_redeploy_keeps_the_layers_where_they_are_when_pings_change(client, group, app, runtime):
    """The layers stay on disk, so a new order would make every node download others (120b on 2026-12-21)."""
    alice, gid = group["alice"], group["group"]["group_id"]
    devs = [enroll(client, alice, f"Lab {i}", 8, 8, 50, 2 + i) for i in range(4)]

    def deploy():
        r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": "fixture-small", "require_all": True})
        assert r.status_code == 200, r.text
        return [(s["device_id"], s["layers"]) for s in r.json()["explanation"]["stages"]]
    first = deploy()
    middle = [d for d, _ in first[:-1]]  # all but the holder of the output layer
    for rtt, d in zip((3.0, 3.1, 3.2), middle):  # now the first machine is the quickest of them
        dev = next(x for x in devs if x["device_id"] == d)
        r = client.post(f"/api/v1/devices/{d}/heartbeat", json={"capabilities": {**dev["capabilities"], "rtt_ms": rtt},
                        "paused": False}, headers={"Authorization": f"Bearer {dev['device_token']}"})
        assert r.status_code == 200, r.text
    assert deploy() == first
