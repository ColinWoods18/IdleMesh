"""A split with no other copy waits for a silent node before it loads the model again (D-51).

On 2026-12-21 a MacBook missed one 1.5 s probe during a hiccup of about 9 s, and gpt-oss-120b loaded again without it
for 13 minutes. The backend is the fake runtime and the probe a stand-in; deploy/sim/poweroff.py --mode blip does the
same with real agents and a real cut."""
import asyncio
import time

import pytest
from test_standby import _ask, _finished

from idlemesh_coord.api import liveness
from idlemesh_coord.config import Settings


@pytest.fixture
def split(client, group, app, runtime, reference_devices, monkeypatch):
    """A loaded split whose node `vm` can go silent: `dead` holds the devices that do not answer a probe."""
    alice, gid = group["alice"], group["group"]["group_id"]
    r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": "fixture-small", "require_all": True})
    assert r.status_code == 200, r.text
    dep, dead, probes = r.json()["deployment_id"], set(), []

    async def node_answers(app_, device_id):
        probes.append(device_id)
        return device_id not in dead
    monkeypatch.setattr(liveness, "node_answers", node_answers)
    app.state.settings.stall_after_s = 0.3
    served = app.state.scheduler.group(gid).deployments[dep]
    assert served.placement["load_s"] >= 0  # recorded at every load
    served.placement["load_s"] = 100.0
    app.state.settings.split_wait_share, app.state.settings.split_wait_s = 0.1, 3  # waits 3 s
    real = runtime.generate_stream

    async def stops_while_dead(*args, **kw):
        n = 0
        async for piece in real(*args, **kw):
            n += 1
            while n > 3 and dead and not args[4].is_set():
                await asyncio.sleep(0.02)
            yield piece
    runtime.generate_stream, runtime.token_delay_s = stops_while_dead, 0.03
    return {"alice": alice, "gid": gid, "dep": dep, "dead": dead, "probes": probes, "served": served,
            "vm": reference_devices["vm"]["device_id"]}


def test_a_short_cut_keeps_the_model_and_the_reply(app, split):
    split["dead"].add(split["vm"])
    rid = _ask(split["alice"])
    time.sleep(1.5)  # several failed probes: before D-51 the first one ended the deployment
    assert split["probes"].count(split["vm"]) >= 2
    assert split["dep"] in app.state.scheduler.group(split["gid"]).deployments
    split["dead"].clear()
    s = _finished(split["alice"], rid)
    assert s["status"] == "completed" and s["attempt"] == 1 and s["deployment_id"] == split["dep"], s
    assert not app.state.lost_devices
    assert not app.state.store.all("SELECT * FROM reloads") and not app.state.store.all("SELECT * FROM departures")


def test_a_node_that_stays_away_is_lost_after_the_wait(app, split):
    split["dead"].add(split["vm"])
    t0 = time.time()
    rid = _ask(split["alice"])
    g = app.state.scheduler.group(split["gid"])
    while split["dep"] in g.deployments and time.time() - t0 < 10:
        time.sleep(0.05)
    assert 2.5 < time.time() - t0 < 6
    split["dead"].clear()
    s = _finished(split["alice"], rid)
    assert s["status"] == "completed" and s["attempt"] == 2, s


def test_a_cancel_does_not_wait_for_the_node(split):
    split["dead"].add(split["vm"])
    rid = _ask(split["alice"])
    time.sleep(0.8)
    t0 = time.time()
    split["alice"].post(f"/api/v1/requests/{rid}/cancel")
    assert _finished(split["alice"], rid)["status"] == "cancelled" and time.time() - t0 < 1


def test_a_heartbeat_or_a_token_counts_as_an_answer(app, split):
    split["dead"].add(split["vm"])
    served = split["served"]

    async def go(change):
        check = asyncio.ensure_future(liveness._unanswered(app, [split["vm"]], 3, [served]))
        await asyncio.sleep(0.2)
        change()
        t0 = time.perf_counter()
        return await check, time.perf_counter() - t0

    def token():
        served.last_piece = time.perf_counter()

    def beat():
        with app.state.store.tx() as c:
            c.execute("UPDATE devices SET last_seen = '2999-01-01T00:00:00+00:00' WHERE id = ?", (split["vm"],))
    for change in (token, beat):
        gone, took = asyncio.run(go(change))
        assert gone == [] and took < 1.5


def test_only_a_split_with_nothing_beside_it_waits(app, split):
    g, served, s = app.state.scheduler.group(split["gid"]), split["served"], app.state.settings
    assert liveness.patience(app, g, served) == 3
    served.placement["load_s"] = 20.0  # quick to load again: a tenth of that
    assert liveness.patience(app, g, served) == 2
    served.placement.pop("load_s")
    assert liveness.patience(app, g, served) == 0
    served.placement["load_s"] = 100.0
    twin = type(served)("dep_twin", dict(served.placement), 1)
    g.deployments["dep_twin"] = twin  # a standby or another copy: move at once
    try:
        assert liveness.patience(app, g, served) == 0
    finally:
        del g.deployments["dep_twin"]
    served.placement["route"] = "replica"
    assert liveness.patience(app, g, served) == 0
    s.split_wait_s = 0


def test_a_node_keeps_its_worker_longer_than_the_wait():
    s = Settings()
    assert s.lease_s == 60 > s.split_wait_s
    s.split_wait_s = 0
    assert s.lease_s == 30
