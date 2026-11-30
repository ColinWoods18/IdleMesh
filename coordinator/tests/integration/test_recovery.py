"""Request-level recovery across replicas (S8.3): a node leaves mid-reply, and the reply finishes on another
replica, continuing from the text already streamed, with nothing said twice."""
import time

import pytest
from test_replicas import MODEL, Tunnels, _beat, _events, _nodes, _serve, own_model  # noqa: F401 - fixtures

from idlemesh_coord.api.app import create_app
from idlemesh_coord.config import Settings
from idlemesh_coord.runtime.base import Cancelled, RuntimeFailure
from idlemesh_coord.runtime.fake import FakeRuntime


class EchoRuntime(FakeRuntime):
    """Like llama-server on a prefill: it answers the whole reply again, from the beginning."""

    async def generate_stream(self, deployment_id, messages, max_tokens, seed, cancel, result):
        if messages and messages[-1]["role"] == "assistant":
            messages = messages[:-1]
        async for piece in super().generate_stream(deployment_id, messages, max_tokens, seed, cancel, result):
            yield piece


@pytest.fixture(params=[FakeRuntime, EchoRuntime], ids=["continues", "echoes"])
def replica_runtime(request):
    return request.param(0.05)


@pytest.fixture
def app(tmp_path, runtime, replica_runtime):
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "tiny.gguf").write_bytes(b"GGUF" + bytes(4092))
    a = create_app(Settings(db_path=str(tmp_path / "idlemesh.sqlite3"), model_dir=str(tmp_path / "models"),
                            recovery_wait_s=5), runtime, replica_runtime=replica_runtime)
    a.state.net_probe["next_sweep"] = float("inf")
    return a


@pytest.fixture
def tunnels(app):
    t = Tunnels(app.state.tunnels)
    app.state.tunnels = t
    return t


def _ask(user, tokens=40):
    r = user.post("/api/v1/requests", json={"model": MODEL, "visibility": "private", "max_output_tokens": tokens,
                                            "messages": [{"role": "user", "content": "tell me something"}]})
    assert r.status_code == 202, r.text
    return r.json()["request_id"]


def _wait_tokens(app, rid, n, timeout=5):
    ch = app.state.scheduler.channels[rid]
    deadline = time.time() + timeout
    while sum(e["type"] == "token" for e in ch.events) < n and time.time() < deadline:
        time.sleep(0.01)


def _node_of(app, gid, rid, nodes):
    dep = app.state.scheduler.group(gid).serving[rid]
    return next(d for d in nodes if _beat_assign(app, d) == dep)


def _beat_assign(app, d):
    return next((s.deployment_id for g in app.state.scheduler.groups.values() for s in g.deployments.values()
                 if s.placement["stages"][0]["device_id"] == d["device_id"]), None)


def test_a_node_leaving_mid_reply_finishes_elsewhere_without_repeating(client, group, app, own_model, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2})
    _serve(client, app, nodes)
    rid = _ask(alice)
    _wait_tokens(app, rid, 5)
    gone = _node_of(app, gid, rid, nodes)
    _beat(client, gone, mode="rpc")  # its owner came back; the liveness monitor drops that replica
    events = _events(alice, rid)
    kinds = [e["type"] for e in events]
    assert kinds[-1] == "completed" and "recovered" in kinds, kinds
    moved = next(e for e in events if e["type"] == "recovered")["payload"]
    assert moved["kind"] == "lost" and moved["streamed_tokens"] >= 5 and moved["attempt"] == 2
    text = "".join(e["payload"]["text"] for e in events if e["type"] == "token")
    assert text.count("Simulated answer") == 1, text  # the streamed part was not sent again
    assert text.startswith("Simulated answer from the DIFA fake runtime.")

    status = alice.get(f"/api/v1/requests/{rid}").json()
    assert status["status"] == "completed" and status["attempt"] == 2
    rec = app.state.store.one("SELECT * FROM recoveries WHERE request_id = ?", (rid,))
    assert (rec["kind"], rec["outcome"], rec["attempt"]) == ("lost", "moved", 1) and rec["streamed_tokens"] >= 5
    ev = app.state.store.one("SELECT attempt, outcome FROM inference_events WHERE request_id = ?", (rid,))
    assert (ev["attempt"], ev["outcome"]) == (2, "completed")


def test_with_no_other_replica_the_request_fails_clearly(client, group, app, own_model, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group, n=1)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL})
    _serve(client, app, nodes)
    rid = _ask(alice)
    _wait_tokens(app, rid, 3)
    t0 = time.time()
    _beat(client, nodes[0], mode="rpc")
    events = _events(alice, rid)
    assert events[-1]["type"] == "failed" and events[-1]["payload"]["code"] == "WORKER_LOST"
    assert time.time() - t0 < 4  # no waiting when no other deployment of the model exists
    rec = app.state.store.one("SELECT outcome FROM recoveries WHERE request_id = ?", (rid,))
    assert rec["outcome"] == "gave_up"


def test_a_handoff_moves_a_running_request(client, group, app, own_model, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2})
    _serve(client, app, nodes)
    rid = _ask(alice)
    _wait_tokens(app, rid, 4)
    assert app.state.scheduler.handoff(gid, rid, "node yielding to its owner")
    events = _events(alice, rid)
    moved = next(e for e in events if e["type"] == "recovered")["payload"]
    assert moved["kind"] == "handoff" and events[-1]["type"] == "completed"
    assert app.state.store.one("SELECT reason FROM recoveries WHERE request_id = ?", (rid,))["reason"] == \
        "node yielding to its owner"


def test_a_user_can_still_cancel_while_the_request_waits_to_move(client, group, app, own_model, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": 2, "slots": 1})
    _serve(client, app, nodes)
    blocker = _ask(group["bob"], tokens=40)  # holds the other replica's only slot
    rid = _ask(alice)
    _wait_tokens(app, rid, 2)
    _wait_tokens(app, blocker, 2)
    assert app.state.scheduler.handoff(gid, rid, "test")
    time.sleep(0.3)
    assert alice.post(f"/api/v1/requests/{rid}/cancel").status_code in (200, 202, 204)
    assert _events(alice, rid)[-1]["type"] == "cancelled"
    assert Cancelled  # imported for the runtime contract


def _break(app, broken: set):
    """Deployments in `broken` fail mid-reply but stay listed: a killed node, before its heartbeat times out."""
    rt = app.state.scheduler.replica_runtime
    orig = rt.generate_stream

    async def gen(deployment_id, *args):
        async for piece in orig(deployment_id, *args):
            if deployment_id in broken:
                raise RuntimeFailure("WORKER_LOST", "The node stopped responding.")
            yield piece
    rt.generate_stream = gen


def _lose_then_hand_off(client, group, app, n):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group, n=n)
    alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "replicas": n})
    _serve(client, app, nodes)
    broken: set = set()
    _break(app, broken)
    rid = _ask(alice, tokens=60)
    _wait_tokens(app, rid, 3)
    dead = app.state.scheduler.group(gid).serving[rid]
    broken.add(dead)
    deadline = time.time() + 5
    while app.state.scheduler.group(gid).serving.get(rid) in (dead, None) and time.time() < deadline:
        time.sleep(0.01)
    _wait_tokens(app, rid, 8)
    assert app.state.scheduler.handoff(gid, rid, "yielding: test")
    events = _events(alice, rid)
    rows = app.state.store.all("SELECT * FROM recoveries WHERE request_id = ? ORDER BY attempt", (rid,))
    return dead, events, rows


def test_a_request_is_never_moved_back_to_a_deployment_it_was_lost_on(client, group, app, own_model, tunnels):
    dead, events, rows = _lose_then_hand_off(client, group, app, 3)
    assert events[-1]["type"] == "completed", [e["type"] for e in events]
    assert [(r["kind"], r["outcome"]) for r in rows] == [("lost", "moved"), ("handoff", "moved")]
    assert all(r["to_deployment"] != dead for r in rows)


def test_a_handoff_with_nowhere_to_go_finishes_where_it_is(client, group, app, own_model, tunnels):
    dead, events, rows = _lose_then_hand_off(client, group, app, 2)
    assert events[-1]["type"] == "completed", [e["type"] for e in events]
    assert [(r["kind"], r["outcome"]) for r in rows] == [("lost", "moved"), ("handoff", "stayed")]
    assert rows[1]["to_deployment"] == rows[1]["from_deployment"] != dead
    text = "".join(e["payload"]["text"] for e in events if e["type"] == "token")
    assert text.count("Simulated answer") == 1, text
