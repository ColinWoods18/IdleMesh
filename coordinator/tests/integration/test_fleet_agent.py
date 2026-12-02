"""S8.9 with real agents and real llama-servers: demand starts a second replica on another node, and once the
queue is empty the extra replica is released and its node goes back to plain contribution. Synthetic prompts."""
import json
import threading
import time

import httpx
import pytest
from live import (AGENT, LLAMA_SERVER, MODELS, MODEL_FILE, RPC_SERVER, all_ready, coordinator, enroll_agent,
                  free_port, owner_client, start_agent, stop_agents, until)

from idlemesh_coord.runtime.fake import FakeRuntime

pytestmark = pytest.mark.skipif(not (AGENT.exists() and RPC_SERVER.exists() and LLAMA_SERVER.exists()
                                     and MODEL_FILE.exists()),
                                reason="agent, llama.cpp rpc-server and llama-server, or the model, not present")


def test_demand_starts_a_second_replica_and_an_empty_queue_releases_it(tmp_path, monkeypatch):
    monkeypatch.setenv("IDLEMESH_MODEL_DIR", str(MODELS))
    agents = []
    with coordinator(tmp_path, FakeRuntime(0), fleet_every_s=2, fleet_scale_down_s=5, fleet_warm_standbys=0,
                     fleet_min_active_nodes=1, fleet_max_active_nodes=2, per_member_queue=10) as (base, app):
        c, gid = owner_client(base)
        try:
            for name, profile in (("Lab A", "hp-elitebook"), ("Lab B", "ubuntu-vm")):
                state = enroll_agent(c, base, tmp_path, name, profile, cap_gb=3)
                agents.append(start_agent(state, tmp_path / f"{profile}.log", "--worker-port", str(free_port()),
                                          "--worker-threads", "4", "--tunnel-listen", f"127.0.0.1:{free_port()}",
                                          "--cache-dir", str(tmp_path / f"cache-{profile}")))
            until(lambda: all_ready(c, gid, 2, local="none"), 30, "two workers running")
            r = c.post(f"/api/v1/groups/{gid}/deployment", json={
                "model": "qwen2.5-0.5b-q8", "route": "replica", "replicas": 1, "slots": 1, "autoscale": True})
            assert r.status_code == 202, r.text
            g = app.state.scheduler.group(gid)
            until(lambda: len(g.deployments) == 1, 300, "the first replica ready")

            done = []

            def ask(rid):
                with httpx.Client(base_url=base, cookies=c.cookies, timeout=600) as s:
                    with s.stream("GET", f"/api/v1/requests/{rid}/events") as resp:
                        for line in resp.iter_lines():
                            if line.startswith("data: ") and json.loads(line[6:])["type"] in ("completed", "failed"):
                                done.append(json.loads(line[6:])["type"])
                                return
            t0 = time.perf_counter()
            rids = []
            for _ in range(8):  # enough work to outlast loading the second replica (about 20 s here)
                r = c.post("/api/v1/requests", json={
                    "model": "group-default", "visibility": "private", "max_output_tokens": 400,
                    "messages": [{"role": "user", "content": "Write the numbers from one to three hundred in words."}]})
                assert r.status_code == 202, r.text
                rids.append(r.json()["request_id"])
            threads = [threading.Thread(target=ask, args=(rid,), daemon=True) for rid in rids]
            for t in threads:
                t.start()
            until(lambda: len(g.deployments) == 2, 240, "a second replica, started for the queue")
            print(f"\nscale-up: second replica ready {time.perf_counter() - t0:.1f} s after the requests arrived")
            nodes = {s.placement["stages"][0]["device_id"] for s in g.deployments.values()}
            assert len(nodes) == 2  # on the other node
            for t in threads:
                t.join(600)
            assert done == ["completed"] * 8, done
            t1 = time.perf_counter()
            until(lambda: len(g.deployments) == 1, 60, "the extra replica released")
            print(f"scale-down: released {time.perf_counter() - t1:.1f} s after the queue emptied")
            ev = [r["action"] for r in app.state.store.all("SELECT action FROM fleet_events ORDER BY id")]
            assert ev == ["up", "down"], ev
            usage = app.state.store.one("SELECT SUM(node_seconds) AS s, MAX(peak_active) AS p FROM fleet_usage")
            assert usage["p"] == 2 and usage["s"] > 0
            released = app.state.store.one("SELECT nodes FROM departures WHERE kind = 'scale_down'")
            assert released and json.loads(released["nodes"])[0] in nodes
        finally:
            stop_agents(agents)
