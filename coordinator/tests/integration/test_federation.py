"""Federation (S8.10, D-24, D-38): two coordinators on this PC, each serving HTTPS with its control certificate,
each listing the other. A request entering one is served by the other's cluster, and the reply comes back
through the first; nothing of it is stored on the serving side."""
import json
import threading
import time
from contextlib import ExitStack, contextmanager

import httpx
import pytest
import uvicorn
from conftest import GB
from live import PASS, free_port, until

from idlemesh_coord import federation
from idlemesh_coord.api.app import create_app
from idlemesh_coord.config import CONTROL_KEEP_ALIVE_S, Settings
from idlemesh_coord.runtime.fake import FakeRuntime
from idlemesh_coord.transport import CoordinatorIdentity

FAST = dict(federation_summary_s=0.5, federation_stale_s=5, forward_after_s=1, recovery_wait_s=10)


class Net:
    """One network: a coordinator over HTTPS, its owner's session, its group, and fake nodes that heartbeat."""

    def __init__(self, name, tmp_path):
        self.name, self.dir = name, tmp_path / name
        self.identity = CoordinatorIdentity(str(self.dir), "coordinator-control", "IdleMesh coordinator control")
        self.port = free_port()
        self.url = f"https://127.0.0.1:{self.port}"
        self.runtime = FakeRuntime(0.02)

    def peer_entry(self):
        return {"name": self.name, "url": self.url, "fingerprint": " ".join(
            self.identity.fingerprint[i:i + 4] for i in range(0, 64, 4))}  # as an administrator types it

    @contextmanager
    def serve(self, peers, **settings):
        self.app = create_app(Settings(db_path=str(self.dir / "idlemesh.sqlite3"),
                                       control_cert=str(self.identity.cert_path), federation_name=self.name,
                                       federation_peers=[p.peer_entry() for p in peers], **{**FAST, **settings}),
                              self.runtime)
        self.app.state.net_probe["next_sweep"] = float("inf")
        server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning",
                                               timeout_keep_alive=CONTROL_KEEP_ALIVE_S,
                                               ssl_certfile=str(self.identity.cert_path),
                                               ssl_keyfile=str(self.identity.key_path)))
        self.server = server
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        until(lambda: server.started, 20, f"{self.name} start")
        self.c = httpx.Client(base_url=self.url, verify=False, timeout=60)
        g = self.c.post("/api/v1/groups", json={"name": self.name, "owner_login": "owner",
                                                "owner_display_name": "Owner", "passphrase": PASS}).json()
        info = self.c.post("/api/v1/auth/login", json={"group_id": g["group_id"], "login": "owner",
                                                       "passphrase": PASS}).json()
        self.c.headers["X-CSRF-Token"] = info["csrf_token"]
        self.gid = g["group_id"]
        self.app.state.settings.federation_group = self.gid
        self.stop = threading.Event()
        try:
            yield self
        finally:
            self.stop.set()
            server.should_exit = True
            t.join(20)

    def node(self, name="node", gb=8):
        code = self.c.post("/api/v1/devices/enrollment-codes").json()["code"]
        caps = {"os": "test", "arch": "x86_64", "backend_digest": "fake-runtime-0.1", "formats": ["gguf"],
                "allocatable_bytes": gb * GB, "mem_bandwidth_gbps": 50, "rtt_ms": 1, "power": "ac"}
        dev = self.c.post("/api/v1/devices/enroll", json={"code": code, "name": name, "public_key": "k",
                                                          "capabilities": caps,
                                                          "policy": {"memory_cap_bytes": gb * GB}}).json()

        def beat():
            while not self.stop.is_set():
                try:
                    httpx.post(f"{self.url}/api/v1/devices/{dev['device_id']}/heartbeat", json={"capabilities": caps},
                               headers={"Authorization": f"Bearer {dev['device_token']}"}, timeout=10, verify=False)
                except httpx.HTTPError:
                    pass
                self.stop.wait(2)
        threading.Thread(target=beat, daemon=True).start()
        until(lambda: any(d["state"] == "ready" for d in self.c.get(f"/api/v1/groups/{self.gid}/devices")
                          .json()["devices"]), 20, f"{self.name} node ready")
        return dev

    def deploy(self):
        r = self.c.post(f"/api/v1/groups/{self.gid}/deployment", json={"model": "fixture-small"})
        assert r.status_code == 200, r.text

    def ask(self, tokens=30, text="hello from a student"):
        r = self.c.post("/api/v1/requests", json={"model": "fixture-small", "visibility": "private",
                                                  "max_output_tokens": tokens,
                                                  "messages": [{"role": "user", "content": text}]})
        assert r.status_code == 202, r.text
        return r.json()["request_id"]

    def events(self, rid):
        out = []
        with self.c.stream("GET", f"/api/v1/requests/{rid}/events", timeout=120) as resp:
            for line in resp.iter_lines():
                if line.startswith("data: "):
                    out.append(json.loads(line[6:]))
                    if out[-1]["type"] in ("completed", "failed", "cancelled"):
                        return out
        return out

    def offers(self, peer, model="fixture-small"):
        g = self.app.state.scheduler.group(self.gid)
        return g.peers.get(federation.peer_deployment_id(peer, model))


@pytest.fixture
def two(tmp_path):
    a, b = Net("engineering", tmp_path), Net("library", tmp_path)
    with ExitStack() as stack:
        stack.enter_context(a.serve([b]))
        stack.enter_context(b.serve([a]))
        yield a, b


def _text(events):
    return "".join(e["payload"]["text"] for e in events if e["type"] == "token")


def test_a_model_not_served_here_runs_on_the_peer_and_nothing_stays_there(two):
    a, b = two
    b.node()
    b.deploy()
    until(lambda: a.offers("library"), 20, "the library's model offered to engineering")
    rid = a.ask(text="a private question")
    events = a.events(rid)
    started = next(e for e in events if e["type"] == "started")["payload"]
    assert events[-1]["type"] == "completed", events[-3:]
    assert started["route"] == "peer" and "forwarded to library" in started["route_reason"]
    assert _text(events).startswith("Simulated answer")
    rec = a.app.state.store.one("SELECT deployment_id, outcome FROM inference_events WHERE request_id = ?", (rid,))
    assert rec["deployment_id"] == "peer:library:fixture-small" and rec["outcome"] == "completed"
    # The serving side kept the request's numbers, as a pseudonymous user, and no text at all.
    [row] = b.app.state.store.all("SELECT * FROM requests WHERE member_id LIKE 'peer:%'")
    assert row["member_id"].startswith("peer:engineering:") and row["status"] == "completed"
    assert row["context_message_ids"] == "[]" and row["branch_id"] == "federated"
    assert not b.app.state.store.all("SELECT 1 FROM messages WHERE content LIKE '%private question%'"
                                     " OR content LIKE 'Simulated answer%'")
    assert a.app.state.store.one("SELECT 1 FROM messages WHERE content LIKE 'Simulated answer%'")  # kept at home
    m = {r["peer"]: r for r in a.c.get("/api/v1/metrics/federation").json()}
    assert m["library"]["forwarded"] == 1 and m["library"]["forwarded_tokens"] > 0
    assert {r["peer"]: r for r in b.c.get("/api/v1/metrics/federation").json()}["engineering"]["served"] == 1


def test_a_busy_network_forwards_after_waiting_and_uses_its_own_nodes_first(two):
    a, b = two
    for net in (a, b):
        net.node()
        net.deploy()
    until(lambda: a.offers("library") and a.offers("library").slots > 0, 20, "the library's offer")
    a.runtime.token_delay_s = 0.1
    first = a.ask(tokens=60)
    time.sleep(0.3)
    second = a.ask(tokens=10)  # the only local slot is busy: after forward_after_s it goes to the library
    ev2 = a.events(second)
    assert ev2[-1]["type"] == "completed"
    assert next(e for e in ev2 if e["type"] == "started")["payload"]["route"] == "peer"
    ev1 = a.events(first)
    assert next(e for e in ev1 if e["type"] == "started")["payload"]["route"] != "peer"  # local first


def test_a_loss_on_the_serving_network_finishes_the_reply_at_home(two):
    a, b = two
    for net in (a, b):
        net.node()
        net.deploy()
    until(lambda: a.offers("library") and a.offers("library").slots > 0, 20, "the library's offer")
    a.runtime.token_delay_s = 0.15
    blocker = a.ask(tokens=25)
    time.sleep(0.3)
    b.runtime.fail_after_tokens = 6  # the library's node dies mid-reply, and it has no other deployment
    rid = a.ask(tokens=20)
    events = a.events(rid)
    kinds = [e["type"] for e in events]
    assert kinds[-1] == "completed" and "recovered" in kinds, [(e["type"], e["payload"]) for e in events if e["type"] != "token"]
    moved = next(e for e in events if e["type"] == "recovered")["payload"]
    assert moved["from_deployment"] == "peer:library:fixture-small" and not moved["to_deployment"].startswith("peer:")
    assert _text(events).count("Simulated answer") == 1  # continued, not said again
    assert a.events(blocker)[-1]["type"] == "completed"
    # The library never sent engineering's request on (back to engineering): one network boundary at most.
    assert not b.app.state.store.all("SELECT 1 FROM inference_events WHERE deployment_id LIKE 'peer:%'")
    assert b.app.state.store.one("SELECT outcome FROM recoveries")["outcome"] == "gave_up"


def test_the_serving_side_keeps_a_share_for_its_own_students(two):
    a, b = two
    b.node()
    b.deploy()
    until(lambda: a.offers("library"), 20, "the library's offer")
    b.runtime.token_delay_s = 0.1
    fed = a.app.state.federation
    body = json.dumps({"model": "fixture-small", "messages": [{"role": "user", "content": "x"}],
                       "max_output_tokens": 50, "user": "u1"}).encode()

    def post(payload=body, signer=fed):
        path = "/federation/v1/requests"
        return httpx.Client(base_url=b.url, verify=False, timeout=30).send(httpx.Request(
            "POST", b.url + path, content=payload,
            headers={**signer.sign("POST", path, payload), "Content-Type": "application/json"}), stream=True)
    first = post()
    assert first.status_code == 200
    second = post()  # one slot, so peers' share is one request
    assert second.status_code == 429 and json.loads(second.read())["error"]["code"] == "FEDERATION_BUSY"
    first.close()


def test_strangers_replays_and_impostors_are_refused(two, tmp_path):
    a, b = two
    fed = a.app.state.federation
    path = "/federation/v1/summary"
    with httpx.Client(base_url=b.url, verify=False, timeout=10) as c:
        signed = fed.sign("GET", path, b"")
        assert c.get(path, headers=signed).status_code == 200
        r = c.get(path, headers=signed)  # the same nonce again
        assert r.status_code == 401 and r.json()["error"]["code"] == "FEDERATION_UNTRUSTED"
        assert c.get(path).status_code == 401  # unsigned
        stranger_id = CoordinatorIdentity(str(tmp_path / "stranger"), "coordinator-control", "x")
        stranger = federation.Federation("stranger", stranger_id.cert_pem, federation.serialization.load_pem_private_key(
            stranger_id.key_path.read_bytes(), password=None))
        r = c.get(path, headers=stranger.sign("GET", path, b""))
        assert r.status_code == 403 and "not listed" in r.json()["error"]["message"]
    # A peer listed with the wrong fingerprint is never trusted: engineering refuses to talk to it.
    peer = fed.peers["library"]
    peer.fingerprint, peer.ctx = "0" * 64, None
    with pytest.raises(federation.FederationError, match="does not match"):
        import asyncio
        asyncio.run(fed.context(peer))
    status = a.c.get("/api/v1/federation").json()
    assert status["enabled"] and status["name"] == "engineering" and len(status["fingerprint"].split()) == 16
