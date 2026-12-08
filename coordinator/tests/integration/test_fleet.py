"""Fleet scaling (S8.9, D-12): autoscaled replicas follow queue demand between a minimum and a maximum of active
nodes, more nodes overnight, scale down only when idle, and active node-hours are tracked."""
import asyncio
import time
from datetime import datetime

import pytest
from test_replicas import MODEL, BLOB, Tunnels, _advance, _beat, _nodes, own_model  # noqa: F401 - fixtures

from idlemesh_coord.api import fleet
from idlemesh_coord.api.app import create_app
from idlemesh_coord.config import Settings
from idlemesh_coord.runtime.fake import FakeRuntime

NIGHT = {"name": "overnight", "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "start": "20:00",
         "end": "07:00", "min_active_nodes": 3}


@pytest.fixture
def app(tmp_path, runtime):
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "tiny.gguf").write_bytes(BLOB)
    a = create_app(Settings(db_path=str(tmp_path / "idlemesh.sqlite3"), model_dir=str(tmp_path / "models"),
                            fleet_warm_standbys=0, fleet_min_active_nodes=1, fleet_max_active_nodes=3,
                            fleet_scale_down_s=0, fleet_every_s=3600, fleet_windows=[NIGHT]),
                   runtime, replica_runtime=FakeRuntime(0.05))
    a.state.net_probe["next_sweep"] = float("inf")
    return a


@pytest.fixture
def tunnels(app):
    t = Tunnels(app.state.tunnels)
    app.state.tunnels = t
    return t


@pytest.fixture
def noon(app):
    app.state.fleet["clock"] = lambda: datetime(2026, 12, 2, 12, 0)  # a Wednesday, outside the overnight window
    return app


def _settle(client, app, nodes):
    """Every node answers its heartbeat assignment as an agent does: a ready replica for the one it was given."""
    for d in nodes:
        a = _beat(client, d).get("assignment")
        if a and a.get("route") == "replica":
            dep = a["deployment_id"]
            _beat(client, d, mode="replica", deployment_id=dep, replica={"deployment_id": dep, "state": "ready"})
        else:
            _beat(client, d)
    _advance(app)


def _ready(app, gid):
    return [s for s in app.state.scheduler.group(gid).deployments.values() if s.model == MODEL]


def _pass(app):
    return asyncio.run(fleet.scale_pass(app))


def _ask(user, tokens=300):
    r = user.post("/api/v1/requests", json={"model": MODEL, "visibility": "private", "max_output_tokens": tokens,
                                            "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 202, r.text
    return r.json()["request_id"]


def _deploy(alice, gid, **kw):
    r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "route": "replica", "autoscale": True,
                                                             "slots": 1, **kw})
    assert r.status_code == 202, r.text


def test_replicas_follow_the_queue_up_to_the_maximum_and_back_down(client, group, noon, own_model, tunnels):
    app, alice, gid = noon, group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group, n=4)
    _deploy(alice, gid)
    _settle(client, app, nodes)
    assert len(_ready(app, gid)) == 1
    app.state.scheduler.replica_runtime.token_delay_s = 0.2  # long replies, so requests pile up
    rids = [_ask(alice), _ask(group["bob"]), _ask(alice), _ask(group["bob"])]
    ups = _pass(app)
    assert [a["action"] for a in ups] == ["up", "up"]  # four requests want four, but max_active_nodes is 3
    _settle(client, app, nodes)
    assert len(_ready(app, gid)) == 3
    status = alice.get(f"/api/v1/groups/{gid}/fleet").json()
    [m] = status["models"]
    assert (m["demand"], m["need"], m["ready"]) == (4, 3, 3) and status["active_nodes"] == 3
    for rid in rids:
        alice.post(f"/api/v1/requests/{rid}/cancel")
    deadline = time.time() + 10
    while app.state.scheduler.group(gid).models and time.time() < deadline:
        time.sleep(0.05)
    _pass(app)
    _pass(app)
    assert len(_ready(app, gid)) == 1  # one release a pass, down to the minimum
    downs = app.state.store.all("SELECT kind FROM departures WHERE kind = 'scale_down'")
    assert len(downs) == 2
    events = alice.get("/api/v1/metrics/fleet-events").json()
    assert [e["action"] for e in events] == ["down", "down", "up", "up"] and events[0]["node"].startswith("Lab")


def test_a_replica_still_generating_is_not_released(client, group, noon, own_model, tunnels):
    app, alice, gid = noon, group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group, n=3)
    _deploy(alice, gid, replicas=2)
    _settle(client, app, nodes)
    assert len(_ready(app, gid)) == 2
    app.state.scheduler.replica_runtime.token_delay_s = 0.2
    rid = _ask(alice)
    deadline = time.time() + 5
    while rid not in app.state.scheduler.group(gid).serving and time.time() < deadline:
        time.sleep(0.01)
    serving = app.state.scheduler.group(gid).serving[rid]
    _pass(app)  # demand 1 needs 1: the idle replica goes, not the one generating
    assert [s.deployment_id for s in _ready(app, gid)] == [serving]
    _pass(app)
    assert [s.deployment_id for s in _ready(app, gid)] == [serving]  # never below one, and never mid-reply
    alice.post(f"/api/v1/requests/{rid}/cancel")


def test_overnight_the_fleet_keeps_more_nodes_active(client, group, app, own_model, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group, n=4)
    app.state.fleet["clock"] = lambda: datetime(2026, 12, 2, 23, 30)
    _deploy(alice, gid)
    _settle(client, app, nodes)
    assert fleet.bounds(app) == {"min": 3, "max": 3, "warm_standbys": 0, "window": "overnight", "min_copies": 1}
    assert len(_pass(app)) == 2  # no demand, but the overnight minimum is three nodes
    _settle(client, app, nodes)
    assert len(_ready(app, gid)) == 3
    assert {e["window"] for e in alice.get("/api/v1/metrics/fleet-events").json()} == {"overnight"}
    app.state.fleet["clock"] = lambda: datetime(2026, 12, 3, 7, 30)  # morning: back to the daytime minimum
    _pass(app)
    _pass(app)
    assert len(_ready(app, gid)) == 1


def test_the_overnight_window_runs_past_midnight():
    w = NIGHT | {"days": ["fri"]}
    assert fleet._in_window(w, datetime(2026, 12, 4, 22, 0))      # Friday night
    assert fleet._in_window(w, datetime(2026, 12, 5, 6, 59))      # early Saturday, still Friday's night
    assert not fleet._in_window(w, datetime(2026, 12, 5, 22, 0))  # Saturday night is not listed
    assert not fleet._in_window(w, datetime(2026, 12, 4, 6, 0))   # early Friday belongs to Thursday's night


def test_active_node_hours_are_tracked(client, group, noon, own_model, tunnels):
    app, alice, gid = noon, group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group, n=2)
    _deploy(alice, gid, replicas=2)
    _settle(client, app, nodes)
    app.state.fleet["last_tick"] = time.monotonic() - 1800  # half an hour since the last pass ...
    app.state.settings.fleet_every_s = 900                  # ... capped at three passes' worth
    _pass(app)
    [row] = alice.get("/api/v1/metrics/fleet").json()
    assert row["peak_active"] == 2 and row["node_hours"] == pytest.approx(1.0, abs=0.01)
    assert alice.get(f"/api/v1/groups/{gid}/fleet").json()["node_hours_today"] == pytest.approx(1.0, abs=0.01)


def test_autoscale_needs_replicas_and_administrators(client, group, noon, own_model, tunnels):
    alice, bob, gid = group["alice"], group["bob"], group["group"]["group_id"]
    _nodes(client, group, n=2, can_replica=False)  # no llama-server beside the workers: only a split is possible
    r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL, "autoscale": True})
    assert r.status_code == 409 and "Autoscaling scales replicas" in r.json()["error"]["message"]
    assert bob.get(f"/api/v1/groups/{gid}/fleet").status_code == 403
    assert bob.get("/api/v1/metrics/fleet").status_code == 403


def test_turning_autoscale_off_leaves_the_replicas_alone(client, group, noon, own_model, tunnels):
    app, alice, gid = noon, group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group, n=3)
    _deploy(alice, gid, replicas=3)
    _settle(client, app, nodes)
    assert alice.delete(f"/api/v1/groups/{gid}/fleet/autoscale/{MODEL}").json()["removed"] == 1
    _pass(app)
    assert len(_ready(app, gid)) == 3


def test_scale_down_waits_until_demand_has_stayed_low(client, group, noon, own_model, tunnels):
    app, alice, gid = noon, group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group, n=2)
    _deploy(alice, gid, replicas=2)
    _settle(client, app, nodes)
    app.state.settings.fleet_scale_down_s = 300
    _pass(app)
    assert len(_ready(app, gid)) == 2  # surplus noticed, not yet released
    key = (gid, MODEL)
    app.state.fleet["low_since"][key] -= 301  # five minutes on, still surplus
    _pass(app)
    assert len(_ready(app, gid)) == 1
