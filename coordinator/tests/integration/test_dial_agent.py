"""A real agent that opens its worker tunnel to the coordinator (D-46), with a real rpc-server behind it."""
import json

import pytest
from live import (HAVE_STACK, MODELS, BIN, coordinator, enroll_agent, free_port, owner_client, start_agent, stop_agents,
                  until)

from idlemesh_coord.runtime.llamacpp import LlamaCppRuntime

pytestmark = pytest.mark.skipif(not HAVE_STACK, reason="agent binary, llama.cpp build, or model not present")


def _worker(app, dev):
    row = app.state.store.one("SELECT * FROM devices WHERE id = ?", (dev,))
    return row, json.loads(row["capabilities"]).get("worker") or {}


def test_a_split_runs_over_connections_the_nodes_opened(tmp_path):
    node_port = free_port()
    rt = LlamaCppRuntime(str(BIN), str(MODELS), "none", {}, log_dir=str(tmp_path))
    agents = []
    with coordinator(tmp_path, rt, node_listen=f"127.0.0.1:{node_port}") as (base, app):
        c, gid = owner_client(base)
        try:
            ids = []
            for name, profile in (("HP EliteBook", "hp-elitebook"), ("Ubuntu VM", "ubuntu-vm")):
                state = enroll_agent(c, base, tmp_path, name, profile)
                ids.append(json.loads(state.read_text())["device_id"])
                agents.append(start_agent(state, tmp_path / f"{profile}.log", "--worker-port", str(free_port()),
                                          "--worker-threads", "2", "--assume-idle",
                                          "--tunnel-dial", f"127.0.0.1:{node_port}"))
            until(lambda: all(_worker(app, d)[1].get("state") == "running" for d in ids), 40, "running workers")
            row, worker = _worker(app, ids[0])
            assert worker["endpoint"] == f"dial:{ids[0]}" and worker["transport"] == "mtls"
            tm = app.state.tunnels
            until(lambda: len(tm._parked.get(ids[0], [])) == 3, 10, "three spare connections")
            assert tm.alive(worker["endpoint"], row["public_key"])
            assert tm.measure_bandwidth(worker["endpoint"], row["public_key"], nbytes=1 << 20)["mbps"] > 0
            until(lambda: len(tm._parked.get(ids[0], [])) == 3, 10, "the used connection replaced")

            r = c.post(f"/api/v1/groups/{gid}/deployment", json={"model": "qwen2.5-0.5b-q8", "require_all": True,
                                                                 "route": "split"})
            assert r.status_code == 200, r.text
            stages = r.json()["explanation"]["stages"]
            assert {s["device_id"] for s in stages} == set(ids) and all(s["rtt_source"] == "tunnel" for s in stages)
            req = c.post("/api/v1/requests", json={"model": "group-default", "visibility": "private",
                                                   "max_output_tokens": 12,
                                                   "messages": [{"role": "user", "content": "Count to five."}]})
            st = until(lambda: (s := c.get(req.json()["status_url"]).json())["status"] in ("completed", "failed") and s,
                       90, "answer")
            assert st["status"] == "completed", st

            agents[0].kill()  # gone without a word
            agents[0].wait(15)
            until(lambda: not tm.alive(worker["endpoint"], row["public_key"]), 10, "the dead node noticed")
        finally:
            stop_agents(agents)
