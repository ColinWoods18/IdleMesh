"""Whole-model replicas through the coordinator API (S7.1 to S7.3, D-31).

The replica backend is the fake runtime and the tunnel a stand-in, so these tests check the coordinator's side:
the router, the assignment a node gets, asynchronous loading, the model download, dispatch across replicas, a
replica that stops, and the route in each request's trace. test_replica_agent.py runs a real agent and a
real llama-server."""
import asyncio
import hashlib
import json
import time
from dataclasses import asdict, replace

import pytest
from conftest import GB, enroll

from idlemesh_coord.api import replicas
from idlemesh_coord.api.app import create_app
from idlemesh_coord.catalog import CATALOG
from idlemesh_coord.config import Settings
from idlemesh_coord.runtime.fake import FakeRuntime
from idlemesh_coord.store import iso, now

MODEL = "tiny-own"
BLOB = b"GGUF" + bytes(4092)


@pytest.fixture
def app(tmp_path, runtime):
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "tiny.gguf").write_bytes(BLOB)
    settings = Settings(db_path=str(tmp_path / "idlemesh.sqlite3"), model_dir=str(tmp_path / "models"))
    a = create_app(settings, runtime, replica_runtime=FakeRuntime(0.05))
    a.state.net_probe["next_sweep"] = float("inf")
    return a


@pytest.fixture
def own_model(app, group):
    """A small model the group added itself (the S7.5 table), with a real file on the coordinator."""
    spec = asdict(replace(CATALOG["fixture-small"], name=MODEL))
    with app.state.store.tx() as c:
        c.execute("INSERT INTO models VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (group["group"]["group_id"], MODEL, "tiny.gguf", hashlib.sha256(BLOB).hexdigest(), len(BLOB),
                   "local", "apache-2.0", None, json.dumps(spec), "test", iso(now()), None))
    return MODEL


class Tunnels:
    def __init__(self, real):
        self.identity, self.opened, self.closed = real.identity, [], []
        self.reports_drops: dict[str, bool] = {}

    def open(self, owner, remote, cert, report_drops=True):
        self.opened.append((owner, remote))
        self.reports_drops[owner] = report_drops
        return f"127.0.0.1:{60000 + len(self.opened)}"

    def close(self, owner):
        self.closed.append(owner)

    def close_all(self):
        pass

    def measure_bandwidth(self, *a, **k):
        raise AssertionError("no bandwidth tests here")


def _beat(client, dev, mode="rpc", deployment_id=None, replica=None, state="running", can_replica=True):
    worker = {"state": state, "endpoint": f"192.0.2.{dev['n']}:50443", "rss_bytes": 1, "peak_rss_bytes": 1,
              "cap_kills": 0, "transport": "mtls", "mode": mode, "deployment_id": deployment_id,
              "can_replica": can_replica}
    body = {"capabilities": dev["capabilities"], "worker": worker}
    if replica:
        body["replica"] = replica
    r = client.post(f"/api/v1/devices/{dev['device_id']}/heartbeat", json=body,
                    headers={"Authorization": f"Bearer {dev['device_token']}"})
    assert r.status_code == 200, r.text
    return r.json()


def _nodes(client, group, n=2, **kw):
    out = []
    for i in range(n):
        d = enroll(client, group["alice"], f"Lab {i + 1}", 8, 8, 50 + i, 2)
        d["n"] = i + 1
        _beat(client, d, **kw)
        out.append(d)
    return out


def _advance(app):
    async def go():
        await replicas.advance(app)
        for p in list(app.state.replica_pending.values()):
            if p["task"]:
                await p["task"]
    asyncio.run(go())


def _assigned(client, nodes) -> list[str]:
    """Each node's replica deployment, from its heartbeat reply (the router orders nodes by score)."""
    return [_beat(client, d)["assignment"]["deployment_id"] for d in nodes]


def _serve(client, app, nodes):
    """Each node reports its replica running, as an agent does once its llama-server is up. Returns the
    deployments in node order."""
    deps = _assigned(client, nodes)
    for d, dep in zip(nodes, deps):
        _beat(client, d, mode="replica", deployment_id=dep, replica={"deployment_id": dep, "state": "ready"})
    _advance(app)
    return deps


@pytest.fixture
def tunnels(app):
    t = Tunnels(app.state.tunnels)
    app.state.tunnels = t
    return t


def test_a_model_that_fits_one_node_becomes_replicas_and_serves(client, group, app, own_model, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group)
    r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2})
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["route"] == "replica" and len(body["deployments"]) == 2 and "fits one node" in body["route_reason"]
    assert "api_key" not in json.dumps(body)  # the key never reaches the API, only the node

    # Each node is told what to serve, with the model's checks and a key of its own.
    reply = _beat(client, nodes[0])
    a = reply["assignment"]
    assert a["route"] == "replica" and a["replica"]["sha256"] == hashlib.sha256(BLOB).hexdigest()
    assert a["replica"]["nbytes"] == len(BLOB) and a["replica"]["url"].endswith("/replica-model")
    other = _beat(client, nodes[1])["assignment"]
    assert other["deployment_id"] != a["deployment_id"] and other["replica"]["api_key"] != a["replica"]["api_key"]

    # Only the assigned node can download the file.
    got = client.get(a["replica"]["url"], headers={"Authorization": f"Bearer {nodes[0]['device_token']}"})
    assert got.status_code == 200 and got.content == BLOB
    assert client.get(a["replica"]["url"], headers={"Authorization": f"Bearer {nodes[1]['device_token']}"}
                      ).status_code == 401
    assert alice.get(f"/api/v1/groups/{gid}/deployment").json()["deployments"][0]["state"] == "loading"

    assert sorted(_serve(client, app, nodes)) == sorted(body["deployments"])
    deps = alice.get(f"/api/v1/groups/{gid}/deployment").json()["deployments"]
    assert [d["state"] for d in deps] == ["ready", "ready"] and {d["route"] for d in deps} == {"replica"}
    assert len(tunnels.opened) == 2
    assert set(tunnels.reports_drops.values()) == {False}  # llama-server closes idle HTTP connections itself

    r = alice.post("/api/v1/requests", json={"model": MODEL, "visibility": "private", "max_output_tokens": 8,
                                             "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 202, r.text
    rid = r.json()["request_id"]
    events = _events(alice, rid)
    started = next(e for e in events if e["type"] == "started")["payload"]
    assert started["route"] == "replica" and "fits one node" in started["route_reason"]
    assert events[-1]["type"] == "completed"
    rec = app.state.store.one("SELECT * FROM inference_events WHERE request_id = ?", (rid,))
    assert (rec["route"], rec["model"], rec["outcome"]) == ("replica", MODEL, "completed")
    assert rec["ttft_ms"] is not None and rec["completion_tokens"] == 8 and rec["tokens_per_s"] > 0


def _events(user, rid, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = user.get(f"/api/v1/requests/{rid}").json()
        if s["status"] in ("completed", "failed", "cancelled", "expired"):
            break
        time.sleep(0.05)
    r = user.get(f"/api/v1/requests/{rid}/events", headers={"Accept": "application/json"})
    if r.headers.get("content-type", "").startswith("text/event-stream"):
        return [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
    return r.json()["events"]


def test_two_replicas_serve_two_queued_requests_at_once(client, group, app, own_model, tunnels):
    alice, bob, gid = group["alice"], group["bob"], group["group"]["group_id"]
    nodes = _nodes(client, group)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2})
    deps = _serve(client, app, nodes)
    ids = [u.post("/api/v1/requests", json={"model": "group-default", "visibility": "private",
                                            "max_output_tokens": 20,
                                            "messages": [{"role": "user", "content": "hello"}]}).json()["request_id"]
           for u in (alice, bob)]
    deadline = time.time() + 5
    g = app.state.scheduler.group(gid)
    while len(g.running) < 2 and time.time() < deadline:
        time.sleep(0.01)
    assert len(g.running) == 2 and set(g.serving.values()) == set(deps)  # one on each replica, in parallel
    for rid, u in zip(ids, (alice, bob)):
        assert _events(u, rid)[-1]["type"] == "completed"


def test_too_big_for_one_node_is_split_and_the_trace_says_why(client, group, app, reference_devices, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": "pilot-test-c"})
    assert r.status_code == 200, r.text
    expl = r.json()["explanation"]
    assert expl["route"] == "split" and "single eligible node" in expl["route_reason"]
    forced = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": "pilot-test-c", "route": "replica"})
    assert forced.status_code == 409 and forced.json()["error"]["code"] == "PLACEMENT_INFEASIBLE"


def test_nodes_without_llama_server_get_no_replica(client, group, app, own_model, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    _nodes(client, group, can_replica=False)
    r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "route": "replica"})
    assert r.status_code == 409 and "llama-server" in r.json()["error"]["message"]


def test_a_failed_download_fails_only_that_replica(client, group, app, own_model, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2})
    deps = _assigned(client, nodes)
    _beat(client, nodes[0], replica={"deployment_id": deps[0], "state": "failed", "error": "disk full"})
    _beat(client, nodes[1], mode="replica", deployment_id=deps[1], replica={"deployment_id": deps[1], "state": "ready"})
    _advance(app)
    states = {d["deployment_id"]: d["state"] for d in alice.get(f"/api/v1/groups/{gid}/deployment").json()["deployments"]}
    assert states == {deps[1]: "ready"}
    row = app.state.store.one("SELECT state FROM deployments WHERE id = ?", (deps[0],))
    assert row["state"] == "failed" and app.state.replica_errors[deps[0]]["code"] == "PREFETCH_FAILED"


def test_a_replica_killed_at_its_memory_cap_fails_at_once_not_after_hours(client, group, app, own_model, tunnels):
    # Found in the sim (2026-12-08): the cap stopped the worker while it loaded and the deployment stayed "loading"
    # until the 6 h load timeout.
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2})
    deps = _assigned(client, nodes)
    dev = nodes[0]
    worker = {"state": "stopped", "endpoint": "192.0.2.1:50443", "rss_bytes": 0, "peak_rss_bytes": 788_000_000, "cap_kills": 1,
              "transport": "mtls", "mode": "replica", "deployment_id": deps[0], "can_replica": True,
              "last_stop_reason": "memory cap exceeded"}
    r = client.post(f"/api/v1/devices/{dev['device_id']}/heartbeat",
                    json={"capabilities": dev["capabilities"], "worker": worker},
                    headers={"Authorization": f"Bearer {dev['device_token']}"})
    assert r.status_code == 200, r.text
    _beat(client, nodes[1], mode="replica", deployment_id=deps[1], replica={"deployment_id": deps[1], "state": "ready"})
    _advance(app)
    assert app.state.store.one("SELECT state FROM deployments WHERE id = ?", (deps[0],))["state"] == "failed"
    err = app.state.replica_errors[deps[0]]
    assert err["code"] == "MEMORY_CAP_EXCEEDED" and "788 MB" in err["message"]
    states = {d["deployment_id"]: d["state"] for d in alice.get(f"/api/v1/groups/{gid}/deployment").json()["deployments"]}
    assert states == {deps[1]: "ready"}


def test_a_replica_that_stops_is_dropped_and_the_others_keep_serving(client, group, app, own_model, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2})
    deps = _serve(client, app, nodes)
    _beat(client, nodes[0], mode="rpc")  # the owner came back; the agent went back to rpc-server
    deadline = time.time() + 5
    g = app.state.scheduler.group(gid)
    while deps[0] in g.deployments and time.time() < deadline:
        time.sleep(0.05)
    assert list(g.deployments) == [deps[1]]
    assert app.state.store.one("SELECT state FROM deployments WHERE id = ?", (deps[0],))["state"] == "unavailable"
    assert deps[0] in tunnels.closed
    assert _beat(client, nodes[0])["assignment"] is None
    rid = alice.post("/api/v1/requests", json={"model": MODEL, "visibility": "private", "max_output_tokens": 4,
                                               "messages": [{"role": "user", "content": "hi"}]}).json()["request_id"]
    assert _events(alice, rid)[-1]["type"] == "completed"


def test_models_side_by_side(client, group, app, own_model, tunnels, reference_devices):
    alice, gid = group["alice"], group["group"]["group_id"]
    split = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": "fixture-small", "route": "split",
                                                                 "require_all": True})
    assert split.status_code == 200, split.text
    nodes = _nodes(client, group, n=1)
    deps = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replace": False}).json()
    assert deps["route"] == "replica"
    _serve(client, app, nodes)
    key = alice.post("/api/v1/credentials", json={"name": "app"}).json()["secret"]
    ids = {m["id"] for m in client.get("/v1/models", headers={"Authorization": f"Bearer {key}"}).json()["data"]}
    assert {"group-default", "fixture-small", MODEL} <= ids
    for model, route in (("fixture-small", "split"), (MODEL, "replica")):
        rid = alice.post("/api/v1/requests", json={"model": model, "visibility": "private", "max_output_tokens": 4,
                                                   "messages": [{"role": "user", "content": "hi"}]}).json()["request_id"]
        events = _events(alice, rid)
        assert next(e for e in events if e["type"] == "started")["payload"]["route"] == route
