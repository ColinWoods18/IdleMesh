"""Yield, don't leave (S8.2): when a node's owner comes back, the node gets no new work, a reply it is generating
moves whenever another deployment has room (D-43: the owner first), and once drained the node's deployment is
released. A node leaving for power (D-43) is handled the same way, within its handoff time."""
import time

from test_replicas import MODEL, _events, _nodes, _serve, app, own_model, tunnels  # noqa: F401 - fixtures


def _owner(client, dev, back: bool, deployment_id: str, contribution: dict | None = None):
    """A heartbeat from a node serving its replica, with the owner at the keyboard or not."""
    worker = {"state": "running", "endpoint": f"192.0.2.{dev['n']}:50443", "rss_bytes": 1, "peak_rss_bytes": 1,
              "cap_kills": 0, "transport": "mtls", "mode": "replica", "deployment_id": deployment_id,
              "can_replica": True}
    contribution = contribution or ({"level": 0.02, "reason": "user_activity"} if back
                                    else {"level": 1.0, "reason": "idle_ramp"})
    r = client.post(f"/api/v1/devices/{dev['device_id']}/heartbeat",
                    json={"capabilities": dev["capabilities"], "worker": worker, "contribution": contribution,
                          "replica": {"deployment_id": deployment_id, "state": "ready"}},
                    headers={"Authorization": f"Bearer {dev['device_token']}"})
    assert r.status_code == 200, r.text
    return r.json()


def _ask(user, tokens=40):
    return user.post("/api/v1/requests", json={"model": MODEL, "visibility": "private", "max_output_tokens": tokens,
                                               "messages": [{"role": "user", "content": "hello"}]}).json()["request_id"]


def _until(pred, timeout=8):
    deadline = time.time() + timeout
    while not pred() and time.time() < deadline:
        time.sleep(0.02)
    return pred()


def _setup(client, group, app, n):
    alice, gid = group["alice"], group["group"]["group_id"]
    app.state.replica_runtime.token_delay_s = 0.05
    nodes = _nodes(client, group, n=n)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": n})
    deps = _serve(client, app, nodes)
    return alice, gid, nodes, deps


def test_a_returning_owner_gets_the_node_back_and_the_reply_finishes_elsewhere(client, group, app, own_model,
                                                                                tunnels):
    alice, gid, nodes, deps = _setup(client, group, app, 2)
    g = app.state.scheduler.group(gid)
    rid = _ask(alice)
    assert _until(lambda: rid in g.serving)
    i = deps.index(g.serving[rid])
    busy, other = nodes[i], nodes[1 - i]
    t0 = time.perf_counter()
    _owner(client, busy, True, deps[i])
    events = _events(alice, rid)
    moved = next(e for e in events if e["type"] == "recovered")["payload"]
    assert moved["kind"] == "handoff" and moved["to_deployment"] == deps[1 - i] and events[-1]["type"] == "completed"
    assert "yielding" in app.state.store.one("SELECT reason FROM recoveries WHERE request_id = ?", (rid,))["reason"]

    # Released once nothing runs on it: the node's assignment goes away, so its agent frees the memory.
    assert _until(lambda: deps[i] not in g.deployments)
    release_s = time.perf_counter() - t0
    assert app.state.store.one("SELECT state FROM deployments WHERE id = ?", (deps[i],))["state"] == "released"
    dep = app.state.store.one("SELECT * FROM departures WHERE deployment_id = ?", (deps[i],))
    assert dep["kind"] == "yield" and dep["yield_ms"] is not None and dep["yield_ms"] < release_s * 1000 + 50
    assert _owner(client, busy, True, deps[i])["assignment"] is None
    # New work goes to the other node.
    rid2 = _ask(alice, tokens=4)
    assert _events(alice, rid2)[-1]["type"] == "completed" and \
        app.state.store.one("SELECT deployment_id FROM requests WHERE id = ?", (rid2,))["deployment_id"] == deps[1 - i]
    assert other


def test_with_nowhere_to_go_the_reply_finishes_slowly_then_the_node_is_released(client, group, app, own_model,
                                                                                tunnels):
    alice, gid, nodes, deps = _setup(client, group, app, 1)
    g = app.state.scheduler.group(gid)
    rid = _ask(alice, tokens=12)
    assert _until(lambda: rid in g.serving)
    _owner(client, nodes[0], True, deps[0])
    events = _events(alice, rid)
    assert events[-1]["type"] == "completed" and not any(e["type"] == "recovered" for e in events)
    assert _until(lambda: deps[0] not in g.deployments)
    # While it yields, nothing new starts there; now it is gone, a new request has no deployment.
    r = alice.post("/api/v1/requests", json={"model": MODEL, "visibility": "private", "max_output_tokens": 4,
                                             "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 503


def test_if_the_owner_leaves_before_the_release_the_node_keeps_serving(client, group, app, own_model, tunnels):
    alice, gid, nodes, deps = _setup(client, group, app, 1)
    g = app.state.scheduler.group(gid)
    rid = _ask(alice, tokens=30)
    assert _until(lambda: rid in g.serving)
    _owner(client, nodes[0], True, deps[0])
    assert g.deployments[deps[0]].yielding is not None
    _owner(client, nodes[0], False, deps[0])
    assert g.deployments[deps[0]].yielding is None
    assert _events(alice, rid)[-1]["type"] == "completed"
    time.sleep(1.5)  # a liveness pass or two
    assert deps[0] in g.deployments


def test_a_node_leaving_for_power_hands_off_at_once_and_is_released(client, group, app, own_model, tunnels):
    """Unplugged, and not allowed to serve on battery (D-43): the agent keeps its worker up to battery_handoff_s and
    reports `leaving`; every reply moves at once, even one that would finish sooner where it is."""
    alice, gid, nodes, deps = _setup(client, group, app, 2)
    g = app.state.scheduler.group(gid)
    rid = _ask(alice, tokens=6)  # short: finishing here would be quicker than moving
    assert _until(lambda: rid in g.serving)
    i = deps.index(g.serving[rid])
    _owner(client, nodes[i], True, deps[i], contribution={"level": 1.0, "reason": "leaving", "leaving_s": 15})
    events = _events(alice, rid)
    moved = next(e for e in events if e["type"] == "recovered")["payload"]
    assert moved["kind"] == "handoff" and moved["to_deployment"] == deps[1 - i] and events[-1]["type"] == "completed"
    assert _until(lambda: deps[i] not in g.deployments)
    assert app.state.store.one("SELECT kind FROM departures WHERE deployment_id = ?", (deps[i],))["kind"] == "yield"
    assert app.state.settings.battery_handoff_s == 15  # sent to agents with the governor settings
