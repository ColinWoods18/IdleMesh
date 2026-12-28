"""Remote node configuration and the kill switch (S10.8, D-54): versions over the site's defaults, rollback,
audit, the kill switch pausing every node through its policy, and the version each node applied (S10.6)."""
from conftest import GB, OWNER_PASS, login


def _setup(client):
    g = client.post("/api/v1/groups", json={"name": "Lab", "owner_login": "alice", "owner_display_name": "Alice",
                                             "passphrase": OWNER_PASS}).json()
    alice = login(client, g["group_id"], "alice", OWNER_PASS)
    code = alice.post("/api/v1/devices/enrollment-codes").json()["code"]
    caps = {"os": "linux", "arch": "x86_64", "backend_digest": "fake-runtime-0.1", "formats": ["gguf"],
            "allocatable_bytes": 8 * GB, "mem_bandwidth_gbps": 50, "rtt_ms": 2, "power": "ac"}
    dev = client.post("/api/v1/devices/enroll", json={"code": code, "name": "n1", "public_key": "k",
                                                       "capabilities": caps,
                                                       "policy": {"memory_cap_bytes": 8 * GB}}).json()

    def beat(**extra):
        r = client.post(f"/api/v1/devices/{dev['device_id']}/heartbeat", json={"capabilities": caps, **extra},
                        headers={"Authorization": f"Bearer {dev['device_token']}"})
        assert r.status_code == 200, r.text
        return r.json()
    return g["group_id"], alice, beat


def test_a_config_change_reaches_nodes_and_is_rolled_back(client):
    gid, alice, beat = _setup(client)
    site = beat()
    assert site["config"] == {"version": 0, "sharing": True, "log_level": None}
    r = alice.put(f"/api/v1/groups/{gid}/node-config",
                  json={"settings": {"yield_level": 0.05, "telemetry_interval_s": 30, "log_level": "debug"},
                        "note": "quieter yield"})
    assert r.status_code == 200 and r.json()["version"] == 1
    got = beat()
    assert got["contribution"]["yield_level"] == 0.05 and got["telemetry"]["interval_s"] == 30
    assert got["config"] == {"version": 1, "sharing": True, "log_level": "debug"}
    assert got["contribution"]["ramp_s"] == site["contribution"]["ramp_s"], "the rest follows the site"
    beat(config_version=1)
    cfg = alice.get(f"/api/v1/groups/{gid}/node-config").json()
    assert cfg["version"] == 1 and cfg["nodes"][0]["applied"] == 1 and cfg["history"][0]["note"] == "quieter yield"
    # Back to the site's defaults: a new version, the history kept.
    r = alice.post(f"/api/v1/groups/{gid}/node-config/rollback", json={"version": 0})
    assert r.json() == {"version": 2, "settings": {}}
    back = beat()
    assert back["contribution"] == site["contribution"] and back["config"]["version"] == 2
    assert [h["version"] for h in alice.get(f"/api/v1/groups/{gid}/node-config").json()["history"]] == [2, 1]
    assert alice.post(f"/api/v1/groups/{gid}/node-config/rollback", json={"version": 9}).status_code == 404
    assert alice.put(f"/api/v1/groups/{gid}/node-config",
                     json={"settings": {"yield_level": 3}}).status_code == 400
    assert alice.put(f"/api/v1/groups/{gid}/node-config",
                     json={"settings": {"anything": 1}}).status_code == 400
    ops = [r["operation"] for r in client.app.state.store.all("SELECT operation FROM audit WHERE group_id = ?",
                                                              (gid,))]
    assert ops.count("node_config.set") == 1 and ops.count("node_config.rollback") == 1


def test_the_kill_switch_pauses_every_node_and_restores_their_own_policy(client):
    gid, alice, beat = _setup(client)
    alice.put(f"/api/v1/groups/{gid}/node-config", json={"settings": {"yield_level": 0.2}})
    assert beat()["policy"]["paused"] is False
    r = alice.post(f"/api/v1/groups/{gid}/kill-switch", json={"sharing": False, "note": "bad build"})
    assert r.status_code == 200 and r.json()["settings"] == {"sharing": False, "yield_level": 0.2}
    off = beat()
    assert off["policy"]["paused"] is True and off["config"]["sharing"] is False
    assert alice.post(f"/api/v1/groups/{gid}/kill-switch", json={"sharing": False}).status_code == 409
    assert alice.post(f"/api/v1/groups/{gid}/kill-switch", json={"sharing": True}).status_code == 200
    on = beat()
    assert on["policy"]["paused"] is False and on["contribution"]["yield_level"] == 0.2
    stored = client.app.state.store.one("SELECT policy FROM devices WHERE group_id = ?", (gid,))
    assert '"paused": false' in stored["policy"], "the node's own policy was never changed"


def test_only_administrators_change_node_configuration(client, group):
    gid, bob = group["group"]["group_id"], group["bob"]
    assert bob.put(f"/api/v1/groups/{gid}/node-config", json={"settings": {}}).status_code == 403
    assert bob.post(f"/api/v1/groups/{gid}/kill-switch", json={"sharing": False}).status_code == 403
    assert bob.get(f"/api/v1/groups/{gid}/node-config").status_code == 403
    assert client.put(f"/api/v1/groups/{gid}/node-config", json={"settings": {}}).status_code == 401
