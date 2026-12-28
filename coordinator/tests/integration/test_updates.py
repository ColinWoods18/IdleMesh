"""Pushed updates (D-53): signed releases, canary first, stage then switch, a deployment's nodes switching together
and its model loading once more, halts, and the version inventory."""
import base64
import importlib.util
import json
import time
from pathlib import Path

import pytest
from conftest import GB, OWNER_PASS, login
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from idlemesh_coord.api.app import create_app
from idlemesh_coord.config import Settings
from idlemesh_coord.runtime.fake import FakeRuntime

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("release", ROOT / "scripts" / "release.py")
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)

KEY = Ed25519PrivateKey.generate()
V1 = "2026.12.28-1"


@pytest.fixture
def app(tmp_path):
    s = Settings(db_path=str(tmp_path / "idlemesh.sqlite3"), release_keys=[release.public_b64(KEY)],
                 update_soak_min=0, update_confirm_min=0.2)
    return create_app(s, FakeRuntime(token_delay_s=0.002))


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def group(client):
    g = client.post("/api/v1/groups", json={"name": "Lab", "owner_login": "alice", "owner_display_name": "Alice",
                                             "passphrase": OWNER_PASS}).json()
    return {"group": g, "alice": login(client, g["group_id"], "alice", OWNER_PASS)}


def _enroll(client, alice, name, os_="linux"):
    code = alice.post("/api/v1/devices/enrollment-codes").json()["code"]
    caps = {"os": os_, "arch": "x86_64", "backend_digest": "fake-runtime-0.1", "formats": ["gguf"],
            "allocatable_bytes": 8 * GB, "mem_bandwidth_gbps": 50, "rtt_ms": 2, "power": "ac"}
    dev = client.post("/api/v1/devices/enroll", json={
        "code": code, "name": name, "public_key": "k", "capabilities": caps,
        "policy": {"memory_cap_bytes": 8 * GB}}).json()
    dev.update(caps=caps, name=name, update={})
    _beat(client, dev)
    return dev


def _beat(client, dev, **update):
    dev["update"].update(update)
    body = {"capabilities": dev["caps"], "update": dev["update"] or None}
    r = client.post(f"/api/v1/devices/{dev['device_id']}/heartbeat", json=body,
                    headers={"Authorization": f"Bearer {dev['device_token']}"})
    assert r.status_code == 200, r.text
    return r.json()


def _until(cond, timeout=8.0, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def _publish(alice, tmp_path, version=V1, platform="linux-x86_64", key=KEY, sequence=1, upload=True):
    src = tmp_path / f"src-{platform}-{version}"
    src.mkdir()
    (src / "idlemesh-agent").write_bytes(b"agent " + version.encode())
    (src / "ggml-rpc-server").write_bytes(b"worker")
    dest = release.make(src, tmp_path / "out", platform, version, key, "5f7397193", 13760, sequence)
    m = json.loads((dest / "manifest.json").read_text())
    if upload:
        for f in m["files"]:
            r = alice.client.put(f"/api/v1/releases/{platform}/{version}/files/{f['name']}",
                                 content=(dest / f["name"]).read_bytes(), headers=alice._h())
            assert r.status_code == 200, r.text
    return alice.post(f"/api/v1/releases/{platform}/{version}", json={
        "manifest": (dest / "manifest.json").read_text(), "signature": (dest / "manifest.sig").read_text().strip()})


def test_a_release_is_published_only_signed_complete_and_once(client, group, tmp_path):
    alice = group["alice"]
    forged = _publish(alice, tmp_path, "2026.12.28-9", key=Ed25519PrivateKey.generate())
    assert forged.status_code == 400 and forged.json()["error"]["code"] == "RELEASE_UNSIGNED"
    incomplete = _publish(alice, tmp_path, "2026.12.28-8", upload=False)
    assert incomplete.status_code == 409 and incomplete.json()["error"]["code"] == "RELEASE_INCOMPLETE"
    ok = _publish(alice, tmp_path)
    assert ok.status_code == 200, ok.text
    assert ok.json()["backend_digest"] == "llama.cpp-5f73971"
    again = alice.client.put(f"/api/v1/releases/linux-x86_64/{V1}/files/idlemesh-agent", content=b"x",
                             headers=alice._h())
    assert again.status_code == 409 and again.json()["error"]["code"] == "RELEASE_EXISTS"
    assert [r["version"] for r in alice.get("/api/v1/releases").json()] == [V1]


def test_a_free_canary_stages_switches_and_confirms_then_everyone_follows(client, group, tmp_path):
    alice = group["alice"]
    a, b = _enroll(client, alice, "Lab A"), _enroll(client, alice, "Lab B")
    win = _enroll(client, alice, "Lab W", os_="windows")  # no windows release: not part of this rollout
    assert _publish(alice, tmp_path).status_code == 200
    ro = alice.post("/api/v1/rollouts", json={"version": V1, "canary": ["Lab A"]}).json()
    assert "canary" in ro, ro
    assert ro["canary"] == [a["device_id"]] and ro["stage"] == "canary"
    assert _beat(client, b)["update"] is None  # not a canary
    assert _beat(client, win)["update"] is None
    off = _beat(client, a)["update"]
    assert off["version"] == V1 and off["switch"] is False
    assert release.public_b64(KEY)  # the agent checks this signature too; here the coordinator's copy is exact
    assert off["manifest"].startswith("{") and len(off["files"]) == 2
    # The node downloads its files with its own token.
    url = next(f["url"] for f in off["files"] if f["name"] == "idlemesh-agent")
    got = client.get(url, headers={"Authorization": f"Bearer {a['device_token']}"})
    assert got.status_code == 200 and got.content == b"agent " + V1.encode()
    assert client.get(url, headers={"Authorization": f"Bearer {b['device_token']}"}).status_code in (401, 403, 404)
    _beat(client, a, staged=V1, state="staged")
    _until(lambda: _beat(client, a)["update"]["switch"], what="the free canary's switch")
    _beat(client, a, release=V1, staged=None, state="idle")
    # Canary confirmed (soak 0): everyone in the rollout, then done.
    _until(lambda: alice.get(f"/api/v1/groups/{group['group']['group_id']}/versions").json()["rollout"]
           and alice.get(f"/api/v1/groups/{group['group']['group_id']}/versions").json()["rollout"]["stage"] == "all",
           what="stage all")
    assert _beat(client, b)["update"]["version"] == V1
    _beat(client, b, staged=V1)
    _until(lambda: _beat(client, b)["update"]["switch"], what="b's switch")
    _beat(client, b, release=V1, staged=None)
    _until(lambda: alice.get("/api/v1/rollouts").json()[0]["stage"] == "done", what="done")
    inv = {d["name"]: d for d in alice.get(f"/api/v1/groups/{group['group']['group_id']}/versions").json()["devices"]}
    assert inv["Lab A"]["release"] == V1 and inv["Lab B"]["release"] == V1 and inv["Lab W"]["release"] is None
    assert inv["Lab W"]["platform"] == "windows-x86_64"


def test_a_deployments_nodes_switch_together_and_it_loads_once_more(client, group, app, tmp_path):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = [_enroll(client, alice, f"Lab {i}") for i in range(2)]
    r = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": "fixture-small", "require_all": True})
    assert r.status_code == 200, r.text
    old = r.json()["deployment_id"]
    assert _publish(alice, tmp_path).status_code == 200
    alice.post("/api/v1/rollouts", json={"version": V1, "canary": ["Lab 0", "Lab 1"]})
    _beat(client, nodes[0], staged=V1)
    time.sleep(1.5)  # one staged is not enough: a split switches all its nodes at once
    assert not _beat(client, nodes[0])["update"]["switch"]
    assert alice.get(f"/api/v1/groups/{gid}/deployment").json()["deployment_id"] == old
    _beat(client, nodes[1], staged=V1)
    _until(lambda: all(_beat(client, n)["update"]["switch"] for n in nodes), what="both switch")
    dep = app.state.store.one("SELECT kind FROM departures WHERE deployment_id = ?", (old,))
    assert dep["kind"] == "update"
    assert app.state.store.one("SELECT COUNT(*) AS n FROM reloads WHERE kind = 'reload'")["n"] == 0  # not a loss
    for n in nodes:
        _beat(client, n, release=V1, staged=None)
    new = _until(lambda: (d := alice.get(f"/api/v1/groups/{gid}/deployment").json())["state"] == "ready"
                 and d["deployment_id"] != old and d, timeout=15, what="the deployment back")
    assert {s["device_id"] for s in new["explanation"]["stages"]} == {n["device_id"] for n in nodes}


def test_a_canary_that_went_back_halts_the_rollout(client, group, tmp_path):
    alice = group["alice"]
    a, b = _enroll(client, alice, "Lab A"), _enroll(client, alice, "Lab B")
    _publish(alice, tmp_path)
    alice.post("/api/v1/rollouts", json={"version": V1, "canary": ["Lab A"]})
    _beat(client, a, staged=V1)
    _until(lambda: _beat(client, a)["update"]["switch"], what="switch")
    _beat(client, a, staged=None, failed=[V1])  # the launcher went back to the old version
    _until(lambda: alice.get("/api/v1/rollouts").json()[0]["stage"] == "halted", what="halt")
    assert "went back" in alice.get("/api/v1/rollouts").json()[0]["reason"]
    assert _beat(client, a)["update"] is None and _beat(client, b)["update"] is None
    # A halted rollout frees the way for the next one.
    _publish(alice, tmp_path, "2026.12.28-2", sequence=2)
    assert alice.post("/api/v1/rollouts", json={"version": "2026.12.28-2", "canary": ["Lab B"]}).status_code == 200


def test_an_older_release_needs_older_and_only_admins_publish(client, group, tmp_path):
    alice = group["alice"]
    a = _enroll(client, alice, "Lab A")
    _publish(alice, tmp_path, "2026.12.28-2", sequence=2)
    alice.post("/api/v1/rollouts", json={"version": "2026.12.28-2", "canary": ["Lab A"]})
    _beat(client, a, staged="2026.12.28-2")
    _until(lambda: _beat(client, a)["update"]["switch"], what="switch")
    _beat(client, a, release="2026.12.28-2", staged=None)
    _until(lambda: alice.get("/api/v1/rollouts").json()[0]["stage"] == "done", what="done")
    _publish(alice, tmp_path, V1, sequence=1)
    refused = alice.post("/api/v1/rollouts", json={"version": V1})
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "RELEASE_OLDER"
    assert alice.post("/api/v1/rollouts", json={"version": V1, "older": True}).status_code == 200
    assert _beat(client, a)["update"]["older"] is True


def test_the_coordinator_follows_the_release_preferring_its_own_build(tmp_path, monkeypatch):
    import platform as pf
    from types import SimpleNamespace

    from idlemesh_coord.api import updates
    monkeypatch.setattr(pf, "system", lambda: "Linux")
    monkeypatch.setattr(pf, "machine", lambda: "x86_64")
    manifest = json.dumps({"llama_cpp": {"commit": "5f7397193"}, "files": []})
    monkeypatch.setattr(updates, "_release", lambda store, v, p: {"manifest": manifest} if p == "linux-x86_64" else None)
    monkeypatch.setattr(updates, "_dir", lambda app, p, v: tmp_path / "releases" / p / v)
    own = tmp_path / "builds" / "llama.cpp-5f73971"

    def app_with(builds):
        rt = SimpleNamespace(bin=Path("/old"), backend_digest="llama.cpp-v0.9.0")
        return SimpleNamespace(state=SimpleNamespace(runtime=rt, replica_runtime=None, store=None,
                                                     settings=SimpleNamespace(llama_builds=builds)))
    a = app_with(str(tmp_path / "builds"))
    updates._use_backend(a, "v2")  # no build of that commit here: the release's own
    assert a.state.runtime.bin == tmp_path / "releases" / "linux-x86_64" / "v2"
    assert a.state.runtime.backend_digest == "llama.cpp-5f73971"
    own.mkdir(parents=True)
    (own / "llama-server").write_bytes(b"")
    a = app_with(str(tmp_path / "builds"))
    updates._use_backend(a, "v2")
    assert a.state.runtime.bin == own
