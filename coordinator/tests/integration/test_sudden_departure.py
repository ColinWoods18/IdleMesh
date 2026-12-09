"""A node gone without a word (D-43, docs/design/sudden-departure.md): the coordinator notices a silent reply,
probes the node, and moves the reply within about 2 to 3 s; it restores lost copies and keeps min_copies.

The replica backend is the fake runtime, made to fall silent mid-reply the way a powered-off node does (no error,
no more tokens), and the tunnel a stand-in whose probe answers as the test says. deploy/sim/poweroff.py runs the
same thing with real agents and llama-servers."""
import asyncio
import time
from datetime import datetime, timedelta

import pytest
from test_replicas import MODEL, Tunnels, _beat, _events, _nodes, _serve, own_model  # noqa: F401 - fixtures

from idlemesh_coord.api import fleet, liveness
from idlemesh_coord.api.app import _profiles, create_app
from idlemesh_coord.config import Settings
from idlemesh_coord.runtime.fake import FakeRuntime
from idlemesh_coord.store import iso, now


class SilentRuntime(FakeRuntime):
    """A replica backend whose deployments in `silent` stop sending after a few tokens, without an error: the
    stream just waits, as llama-server's does when its node loses power."""

    def __init__(self, delay: float):
        super().__init__(delay)
        self.silent: set[str] = set()
        self.after = 4

    async def generate_stream(self, deployment_id, messages, max_tokens, seed, cancel, result):
        n = 0
        async for piece in super().generate_stream(deployment_id, messages, max_tokens, seed, cancel, result):
            if deployment_id in self.silent and n >= self.after:
                await asyncio.Event().wait()  # silence, for ever
            n += 1
            yield piece


class ProbedTunnels(Tunnels):
    """The tunnel stand-in, with a probe that fails for the endpoints in `dead`."""

    def __init__(self, real):
        super().__init__(real)
        self.dead: set[str] = set()
        self.probes: list[str] = []

    def alive(self, remote, cert, timeout=0.5, tries=2):
        self.probes.append(remote)
        return remote not in self.dead


@pytest.fixture
def silent():
    return SilentRuntime(0.05)


@pytest.fixture
def app(tmp_path, runtime, silent):
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "tiny.gguf").write_bytes(b"GGUF" + bytes(4092))
    a = create_app(Settings(db_path=str(tmp_path / "idlemesh.sqlite3"), model_dir=str(tmp_path / "models"),
                            recovery_wait_s=5, stall_after_s=0.5, probe_timeout_s=0.1, fleet_scale_down_s=0),
                   runtime, replica_runtime=silent)
    a.state.net_probe["next_sweep"] = float("inf")
    return a


@pytest.fixture
def tunnels(app):
    t = ProbedTunnels(app.state.tunnels)
    app.state.tunnels = t
    return t


def _ask(user, tokens=24):
    r = user.post("/api/v1/requests", json={"model": MODEL, "visibility": "private", "max_output_tokens": tokens,
                                            "messages": [{"role": "user", "content": "tell me something"}]})
    assert r.status_code == 202, r.text
    return r.json()["request_id"]


def _wait_tokens(app, rid, n, timeout=5):
    ch = app.state.scheduler.channels[rid]
    deadline = time.time() + timeout
    while sum(e["type"] == "token" for e in ch.events) < n and time.time() < deadline:
        time.sleep(0.01)


def _endpoint(dev):
    return f"192.0.2.{dev['n']}:50443"  # what _beat reports as the node's tunnel


def _serve_assigned(client, app, nodes) -> list[dict]:
    """Serve on the nodes that were given a replica (placement picks them by score); returns those nodes."""
    given = [d for d in nodes if (_beat(client, d).get("assignment") or {}).get("route") == "replica"]
    _serve(client, app, given)
    return given


def _serving(app, gid, rid, nodes, deps):
    dep = app.state.scheduler.group(gid).serving[rid]
    return dep, nodes[deps.index(dep)]


def test_a_silent_node_is_probed_and_the_reply_moves_in_seconds(client, group, app, own_model, tunnels, silent):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2})
    deps = _serve(client, app, nodes)
    rid = _ask(alice)
    _wait_tokens(app, rid, 1)
    dep, node = _serving(app, gid, rid, nodes, deps)
    silent.silent.add(dep)              # the node powers off: no error, no more tokens
    tunnels.dead.add(_endpoint(node))   # and nothing answers on its tunnel
    t0 = time.time()
    events = _events(alice, rid)
    kinds = [e["type"] for e in events]
    assert kinds[-1] == "completed" and "recovered" in kinds, kinds
    assert kinds.index("recovering") < kinds.index("recovered")  # the client hears at once that it is moving
    moved = next(e for e in events if e["type"] == "recovered")
    assert moved["payload"]["kind"] == "lost" and moved["payload"]["from_deployment"] == dep
    assert time.time() - t0 < 4  # silence (0.5 s) + probes, not the 15 s heartbeat timeout
    text = "".join(e["payload"]["text"] for e in events if e["type"] == "token")
    assert text.count("Simulated answer") == 1, text

    # The node is lost: its deployment is out of service, placement leaves it out, and the next request does not
    # go to it, although its last heartbeat is still fresh.
    assert dep not in app.state.scheduler.group(gid).deployments
    assert node["device_id"] in app.state.lost_devices
    profiles = {p.device_id: p for p in _profiles(app.state.store, gid, app.state.settings,
                                                  lost=app.state.lost_devices)}
    assert not profiles[node["device_id"]].ready
    nxt = _ask(alice, tokens=4)
    assert [e["type"] for e in _events(alice, nxt)][-1] == "completed"
    assert app.state.store.one("SELECT deployment_id FROM requests WHERE id = ?", (nxt,))["deployment_id"] != dep
    dep_row = app.state.store.one("SELECT kind, reason FROM departures WHERE deployment_id = ?", (dep,))
    assert dep_row["kind"] == "lost" and "did not answer a probe" in dep_row["reason"]

    # Its next heartbeat brings it back.
    _beat(client, node)
    profiles = {p.device_id: p for p in _profiles(app.state.store, gid, app.state.settings,
                                                  lost=app.state.lost_devices)}
    assert profiles[node["device_id"]].ready and node["device_id"] not in app.state.lost_devices


def test_a_slow_node_that_answers_keeps_its_reply(client, group, app, own_model, tunnels, silent):
    """Silence alone condemns nothing: a node that answers the probe (busy, on a slow link) keeps its work."""
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2})
    _serve(client, app, nodes)
    silent.token_delay_s = 0.8  # slower than the stall limit, but alive
    rid = _ask(alice, tokens=4)
    events = _events(alice, rid, timeout=15)
    kinds = [e["type"] for e in events]
    assert kinds[-1] == "completed" and "recovered" not in kinds, kinds
    assert tunnels.probes, "the silence should have been checked"
    assert not app.state.lost_devices


def test_a_late_heartbeat_is_probed_before_the_timeout(client, group, app, own_model, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2})
    deps = _serve(client, app, nodes)
    late = iso(now() - timedelta(seconds=9))  # 1.5 intervals late, well before the 15 s timeout
    with app.state.store.tx() as c:
        c.execute("UPDATE devices SET last_seen = ? WHERE id = ?", (late, nodes[0]["device_id"]))
    tunnels.dead.add(_endpoint(nodes[0]))

    async def go():
        liveness.maybe_probe_late(app)
        for _ in range(100):
            await asyncio.sleep(0.02)
            if not app.state.probing:
                break
    asyncio.run(go())
    assert deps[0] not in app.state.scheduler.group(gid).deployments
    assert deps[1] in app.state.scheduler.group(gid).deployments  # the other node answered nothing wrong


def test_a_lost_copy_is_restored_on_another_node(client, group, app, own_model, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group, n=3)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2})
    given = _serve_assigned(client, app, nodes)
    assert len(given) == 2
    asyncio.run(liveness.device_gone(app, given[0]["device_id"], "test: powered off"))
    assert len(app.state.scheduler.group(gid).serving_model(MODEL)) == 1
    actions = asyncio.run(fleet.scale_pass(app))
    restored = [a for a in actions if a["action"] == "restore"]
    assert len(restored) == 1 and restored[0]["node"] not in {d["device_id"] for d in given}, actions
    assert asyncio.run(fleet.scale_pass(app)) == []  # loading counts: no second copy started meanwhile


def test_a_restore_with_no_room_retries_when_the_lost_node_returns(client, group, app, own_model, tunnels):
    # Measured in the sim (2026-12-08): the only node with room was the one that lost power, and the restore sat
    # out a 60 s backoff after it came back.
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group, n=2)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2})
    given = _serve_assigned(client, app, nodes)
    assert len(given) == 2
    asyncio.run(liveness.device_gone(app, given[0]["device_id"], "test: powered off"))
    assert [a for a in asyncio.run(fleet.scale_pass(app)) if a["action"] == "restore"] == []  # nowhere to go
    assert app.state.fleet["retry_at"], "backing off"
    time.sleep(0.01)
    _beat(client, given[0])  # power back
    assert not app.state.fleet["retry_at"]
    actions = asyncio.run(fleet.scale_pass(app))
    restored = [a for a in actions if a["action"] == "restore"]
    assert [a["node"] for a in restored] == [given[0]["device_id"]], (actions, app.state.lost_devices)


def test_busy_hours_keep_two_copies_and_after_hours_one(client, group, app, own_model, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    app.state.settings.fleet_windows = [{"name": "busy-waking-hours", "days": ["mon", "tue", "wed", "thu", "fri"],
                                         "start": "08:00", "end": "22:00", "min_copies": 2}]
    nodes = _nodes(client, group, n=3)
    app.state.fleet["clock"] = lambda: datetime(2026, 12, 8, 10, 0)  # a Tuesday morning
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 1})
    assert len(_serve_assigned(client, app, nodes)) == 1
    assert fleet.bounds(app)["min_copies"] == 2
    actions = asyncio.run(fleet.scale_pass(app))
    assert [a["action"] for a in actions] == ["restore"] and actions[0]["window"] == "busy-waking-hours"
    _serve(client, app, [n for n in nodes if n["device_id"] == actions[0]["node"]])
    assert len(app.state.scheduler.group(gid).serving_model(MODEL)) == 2

    app.state.fleet["clock"] = lambda: datetime(2026, 12, 8, 23, 30)  # after hours: one copy is enough
    assert fleet.bounds(app)["min_copies"] == 1
    actions = asyncio.run(fleet.scale_pass(app))  # idle, and fleet_scale_down_s is 0 here: released at once
    assert [a["action"] for a in actions] == ["down"]
    assert len(app.state.scheduler.group(gid).serving_model(MODEL)) == 1


@pytest.mark.parametrize("notice,words", [("shutdown", "shutting down"), ("sleep", "going to sleep")])
def test_an_operating_system_notice_moves_the_reply_at_once(client, group, app, own_model, tunnels, silent, notice,
                                                           words):
    # Part D: the agent heard its operating system say it is about to stop. It sends one heartbeat and is gone;
    # the reply moves on that heartbeat, before the watchdog would notice the silence.
    app.state.settings.stall_after_s = 30  # so only the notice can move it in time
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2})
    deps = _serve(client, app, nodes)
    rid = _ask(alice)
    _wait_tokens(app, rid, 1)
    dep, node = _serving(app, gid, rid, nodes, deps)
    silent.silent.add(dep)
    t0 = time.time()
    worker = {"state": "running", "endpoint": _endpoint(node), "rss_bytes": 1, "peak_rss_bytes": 1, "cap_kills": 0,
              "transport": "mtls", "mode": "replica", "deployment_id": dep, "can_replica": True}
    r = client.post(f"/api/v1/devices/{node['device_id']}/heartbeat", headers={
        "Authorization": f"Bearer {node['device_token']}"}, json={
        "capabilities": node["capabilities"], "worker": worker, "paused": True,
        "contribution": {"level": 1.0, "reason": "leaving", "leaving_s": 0, "leaving_for": notice}})
    assert r.status_code == 200, r.text
    events = _events(alice, rid)
    kinds = [e["type"] for e in events]
    assert kinds[-1] == "completed" and "recovered" in kinds, kinds
    assert time.time() - t0 < 3
    assert node["device_id"] in app.state.lost_devices
    row = app.state.store.one("SELECT kind, reason FROM departures WHERE deployment_id = ?", (dep,))
    assert row["kind"] == "lost" and words in row["reason"]
    _beat(client, node)  # awake again
    profiles = {p.device_id: p for p in _profiles(app.state.store, gid, app.state.settings,
                                                  lost=app.state.lost_devices)}
    assert profiles[node["device_id"]].ready
