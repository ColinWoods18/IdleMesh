"""A real agent serving a whole-model replica with a real llama-server, behind its mTLS tunnel (S7.1).

No Metal head is needed: the coordinator only streams from the node's llama-server. The agent downloads the
model from the coordinator, checks it, switches its worker from rpc-server to llama-server, and the
coordinator serves a request through the tunnel. Pausing the node stops the replica; a memory cap below what
llama-server needs kills it. Synthetic prompts only.
"""
import json
import time

import pytest
from live import (AGENT, LLAMA_SERVER, MODELS, MODEL_FILE, RPC_SERVER, all_ready, coordinator, enroll_agent,
                  free_port, owner_client, start_agent, stop_agents, until)

from idlemesh_coord.runtime.fake import FakeRuntime

GB = 10**9
pytestmark = pytest.mark.skipif(not (AGENT.exists() and RPC_SERVER.exists() and LLAMA_SERVER.exists()
                                     and MODEL_FILE.exists()),
                                reason="agent, llama.cpp rpc-server and llama-server, or the model, not present")


def _deployments(c, gid):
    return c.get(f"/api/v1/groups/{gid}/deployment").json().get("deployments", [])


def _ask(c, text="Say hello in five words.", **kw):
    r = c.post("/api/v1/requests", json={"model": "group-default", "visibility": "private", "max_output_tokens": 16,
                                         "messages": [{"role": "user", "content": text}], **kw})
    assert r.status_code == 202, r.text
    rid = r.json()["request_id"]
    s = until(lambda: (x := c.get(f"/api/v1/requests/{rid}").json())["status"] in
              ("completed", "failed", "cancelled", "expired") and x, 120, "request finished")
    return rid, s


def test_a_node_serves_a_replica_and_its_owner_controls_still_apply(tmp_path, monkeypatch):
    monkeypatch.setenv("IDLEMESH_MODEL_DIR", str(MODELS))
    agents = []
    with coordinator(tmp_path, FakeRuntime(0)) as (base, app):
        c, gid = owner_client(base)
        try:
            state = enroll_agent(c, base, tmp_path, "Lab PC", "hp-elitebook", cap_gb=3)
            log = tmp_path / "agent.log"
            agents.append(start_agent(state, log, "--worker-port", str(free_port()), "--worker-threads", "4",
                                      "--tunnel-listen", f"127.0.0.1:{free_port()}", "--cache-dir",
                                      str(tmp_path / "cache")))
            until(lambda: all_ready(c, gid, 1, local="none"), 30, "worker running")
            dev = c.get(f"/api/v1/groups/{gid}/devices").json()["devices"][0]

            r = c.post(f"/api/v1/groups/{gid}/deployment", json={"model": "qwen2.5-0.5b-q8", "route": "replica"})
            assert r.status_code == 202, r.text
            dep = r.json()["deployment_id"]
            until(lambda: any(d["deployment_id"] == dep and d["state"] == "ready" for d in _deployments(c, gid)),
                  240, "replica ready")
            cached = tmp_path / "cache" / "models" / MODEL_FILE.name
            assert cached.stat().st_size == MODEL_FILE.stat().st_size  # downloaded whole and verified

            rid, s = _ask(c)
            assert s["status"] == "completed" and s["usage"]["completion_tokens"] > 0, s
            ev = app.state.store.one("SELECT * FROM inference_events WHERE request_id = ?", (rid,))
            assert ev["route"] == "replica" and ev["ttft_ms"] > 0 and ev["tokens_per_s"] > 0
            assert json.loads(ev["stage_timings"])["predicted_n"] > 0  # llama-server's own timings, recorded

            # A follow-up reads only what is new (D-50); a new conversation gets nothing from this one but its start.
            _, s = _ask(c, "Here is a list of colours: " + ", ".join(["red", "green", "blue"] * 40) + ". Name one.")
            _ask(c, "Now name another.", branch_id=s["branch_id"])
            follow, first_turn = [e["timings"] for e in c.get("/api/v1/metrics/inference-events?limit=2").json()]
            assert follow["cache_n"] > 200 and follow["prompt_n"] < 50, follow
            assert first_turn["cache_n"] < 50 and first_turn["prompt_n"] > 200, first_turn

            # Canaries (S8.6): a real llama-server gives the same greedy output twice on an idle deployment.
            first = c.post(f"/api/v1/groups/{gid}/canaries/run", timeout=300).json()["runs"]
            second = c.post(f"/api/v1/groups/{gid}/canaries/run", timeout=300).json()["runs"]
            assert {r["outcome"] for r in first} == {"reference"}, first
            assert {r["outcome"] for r in second} == {"ok"}, second
            assert all(r["tokens_per_s"] > 0 for r in second)
            print("\ncanary speeds (tokens/s):", [r["tokens_per_s"] for r in second])

            # The owner pauses the node: the replica stops, and the coordinator drops it.
            assert c.patch(f"/api/v1/devices/{dev['device_id']}/policy", json={"paused": True}).status_code == 200
            until(lambda: not any(d["deployment_id"] == dep for d in _deployments(c, gid)), 30, "replica dropped")
            assert c.patch(f"/api/v1/devices/{dev['device_id']}/policy", json={"paused": False}).status_code == 200

            # A cap below what llama-server needs kills it (the model alone is 0.53 GB).
            r = c.post(f"/api/v1/groups/{gid}/deployment", json={"model": "qwen2.5-0.5b-q8", "route": "replica"})
            assert r.status_code == 202, r.text
            dep2 = r.json()["deployment_id"]
            until(lambda: any(d["deployment_id"] == dep2 and d["state"] == "ready" for d in _deployments(c, gid)),
                  120, "second replica ready (model already cached)")
            assert c.patch(f"/api/v1/devices/{dev['device_id']}/policy",
                           json={"memory_cap_bytes": 200_000_000}).status_code == 200
            until(lambda: not any(d["deployment_id"] == dep2 for d in _deployments(c, gid)), 30, "replica killed")
            deadline = time.time() + 10
            while "MEMORY_CAP_EXCEEDED" not in log.read_text(errors="replace") and \
                    "worker killed" not in log.read_text(errors="replace") and time.time() < deadline:
                time.sleep(0.2)
            text = log.read_text(errors="replace")
            assert "worker killed" in text and "llama-server replica" in text
        finally:
            stop_agents(agents)
