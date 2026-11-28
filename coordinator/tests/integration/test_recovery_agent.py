"""S8.3 acceptance with real agents and real llama-servers: kill the node serving a reply, and the reply
completes on the other replica, continuing from what was already streamed. Synthetic prompts only."""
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


def test_killing_the_serving_node_mid_reply_finishes_on_the_other(tmp_path, monkeypatch):
    monkeypatch.setenv("IDLEMESH_MODEL_DIR", str(MODELS))
    agents, by_device = [], {}
    with coordinator(tmp_path, FakeRuntime(0)) as (base, app):
        c, gid = owner_client(base)
        try:
            for name, profile in (("Lab A", "hp-elitebook"), ("Lab B", "ubuntu-vm")):
                state = enroll_agent(c, base, tmp_path, name, profile, cap_gb=3)
                proc = start_agent(state, tmp_path / f"{profile}.log", "--worker-port", str(free_port()),
                                   "--worker-threads", "4", "--tunnel-listen", f"127.0.0.1:{free_port()}",
                                   "--cache-dir", str(tmp_path / f"cache-{profile}"))
                agents.append(proc)
                by_device[json.loads(state.read_text())["device_id"]] = proc
            until(lambda: all_ready(c, gid, 2, local="none"), 30, "two workers running")
            r = c.post(f"/api/v1/groups/{gid}/deployment",
                       json={"model": "qwen2.5-0.5b-q8", "route": "replica", "replicas": 2})
            assert r.status_code == 202, r.text
            until(lambda: [d["state"] for d in c.get(f"/api/v1/groups/{gid}/deployment").json()["deployments"]]
                  == ["ready", "ready"], 300, "both replicas ready")

            r = c.post("/api/v1/requests", json={
                "model": "group-default", "visibility": "private", "max_output_tokens": 200,
                "messages": [{"role": "user", "content": "Write the numbers from one to two hundred in words."}]})
            rid = r.json()["request_id"]
            events: list[dict] = []

            def read():
                with httpx.Client(base_url=base, cookies=c.cookies, timeout=300) as s:
                    with s.stream("GET", f"/api/v1/requests/{rid}/events") as resp:
                        for line in resp.iter_lines():
                            if line.startswith("data: "):
                                events.append(json.loads(line[6:]))
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            until(lambda: sum(e["type"] == "token" for e in events) >= 10, 60, "ten tokens streamed")
            serving = app.state.scheduler.group(gid).serving[rid]
            device = app.state.store.one("SELECT placement FROM deployments WHERE id = ?", (serving,))
            device_id = json.loads(device["placement"])["stages"][0]["device_id"]
            t_kill = time.perf_counter()
            by_device[device_id].kill()  # the agent and, through its Job Object, its llama-server
            reader.join(240)
            kinds = [e["type"] for e in events]
            assert kinds[-1] == "completed" and "recovered" in kinds, kinds
            moved = next(e for e in events if e["type"] == "recovered")["payload"]
            assert moved["streamed_tokens"] >= 10 and moved["to_deployment"] != serving
            first_after = next(i for i, e in enumerate(events) if e["type"] == "recovered")
            text_before = "".join(e["payload"]["text"] for e in events[:first_after] if e["type"] == "token")
            text_after = "".join(e["payload"]["text"] for e in events[first_after:] if e["type"] == "token")
            assert text_after and not text_after.startswith(text_before[:20])  # not said again
            rec = app.state.store.one("SELECT * FROM recoveries WHERE request_id = ?", (rid,))
            assert rec["outcome"] == "moved"
            print(f"\nbefore the kill: {text_before!r}\nafter: {text_after[:160]!r}")
            print(f"\nrecovered after {time.perf_counter() - t_kill:.1f} s in all; waited {rec['wait_ms']} ms for "
                  f"the other replica; {moved['streamed_tokens']} tokens had been streamed")
        finally:
            stop_agents(agents)
