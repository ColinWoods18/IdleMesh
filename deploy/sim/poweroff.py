"""Sudden departure test: a node stops mid-reply with no warning (deploy/sim/README.md, "Power-off test").

Starts a reply, waits for `--after` tokens, then takes the node serving it away in one of three ways, or slows it:

  freeze   docker pause: the machine hangs. Its kernel still answers TCP, so connections look alive.
  cut      a power cut: its link drops every packet (netem loss 100%), then it freezes. Nothing answers.
  kill     docker kill: the container and its network vanish.
  blip     its link drops every packet for --blip-s seconds, then works again; the machine stays up. A split with no
           other copy should wait it out (D-51): the reply finishes where it was, with no `recovered` event.
  slow     its link gets 500 ms of delay each way, and it stays up. The check that a slow node is not called lost:
           the reply must finish there with no `recovered` event.

It records every event of the reply with its time, then reports how long the reply stalled, when the coordinator
noticed (the `recovered` event), whether the reply finished, whether text repeated, and whether the coordinator
and the next request still work. The node is brought back afterwards (unless --leave). Results go to
experiments/llamacpp-feasibility/results/sim-poweroff-<route>-<mode>-<utc>.json.

  python deploy/sim/sim.py up
  python deploy/sim/sim.py pilot deploy --route replica --replicas 2
  python deploy/sim/poweroff.py --mode cut
"""
import argparse
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import sim  # noqa: E402  (the fleet's helpers: sign-in, compose, the fleet file)

RESULTS = sim.ROOT / "experiments" / "llamacpp-feasibility" / "results"
SLOW = "delay 500ms"
PROMPT = "Count from 1 to 300, separated by single spaces, and nothing else."


def take_down(fleet: dict, node: str, mode: str) -> None:
    if mode == "slow":
        sim.compose("exec", "-T", node, "sim-link", SLOW, SLOW)  # both directions: a 1 s round trip
        return
    if mode in ("cut", "blip"):
        sim.compose("exec", "-T", node, "sim-link", "loss 100%")
    if mode == "blip":
        return
    sim.compose("kill" if mode == "kill" else "pause", node)


def bring_back(fleet: dict, node: str, mode: str) -> None:
    if mode == "kill":
        sim.compose("start", node, check=False)
        return
    if mode not in ("slow", "blip"):
        sim.compose("unpause", node, check=False)
    if mode in ("cut", "slow", "blip"):
        line = next(n for n in sim.all_nodes(fleet) if n["name"] == node).get("netem", "")
        sim.compose("exec", "-T", node, "sim-link", line or "off", check=False)


def device_names(c: httpx.Client, gid: str) -> dict[str, str]:
    return {d["device_id"]: d["name"] for d in c.get(f"/api/v1/groups/{gid}/devices").json()["devices"]}


def stream(c: httpx.Client, rid: str, t0: float, events: list, on_token) -> None:
    """Read the request's event stream until it ends; each event gets the time since t0."""
    with c.stream("GET", f"/api/v1/requests/{rid}/events", timeout=httpx.Timeout(600, connect=10)) as r:
        kind = None
        for line in r.iter_lines():
            if line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: "):
                raw = json.loads(line[6:])
                ev = {"t": round(time.perf_counter() - t0, 3), "type": kind, **raw.get("payload", {})}
                events.append(ev)
                if kind == "token":
                    on_token(ev)
                if kind in ("completed", "failed", "cancelled", "expired", "done"):
                    return


def head_processes() -> list[str]:
    """llama-server processes in the coordinator's container (a split's head, D-42)."""
    out = sim.compose("exec", "-T", "coordinator", "sh", "-c", "ps -eo pid,stat,etime,args | grep [l]lama-server",
                      check=False, capture_output=True, text=True).stdout
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=["freeze", "cut", "kill", "slow", "blip"], default="cut")
    ap.add_argument("--blip-s", type=float, default=8, help="with --mode blip: how long the link is down")
    ap.add_argument("--after", type=int, default=15, help="tokens streamed before the node goes")
    ap.add_argument("--max-tokens", type=int, default=160)
    ap.add_argument("--node", help="which node to take (default: a remote node serving the reply)")
    ap.add_argument("--leave", action="store_true", help="do not bring the node back afterwards")
    ap.add_argument("--restore-wait", type=float, default=90,
                    help="seconds to wait for the lost copy to come back after the node does (D-43)")
    ap.add_argument("--fleet", default=str(HERE / "fleet.yaml"))
    a = ap.parse_args()

    fleet = sim.load_fleet(Path(a.fleet))
    state = sim.sign_in(sim.base_url(fleet))
    if not state:
        sys.exit("No simulated group. Run: python deploy/sim/sim.py up")
    c, gid = sim.api(state), state["group_id"]
    dep = c.get(f"/api/v1/groups/{gid}/deployment").json()
    if dep.get("state") != "ready":
        sys.exit(f"The deployment is {dep.get('state')}: deploy first (see the docstring).")
    names, host = device_names(c, gid), sim.host_name(fleet)

    r = c.post("/api/v1/requests", json={"model": "group-default", "visibility": "private",
                                         "max_output_tokens": a.max_tokens,
                                         "messages": [{"role": "user", "content": PROMPT}]})
    r.raise_for_status()
    rid = r.json()["request_id"]
    t0 = time.perf_counter()
    events: list[dict] = []
    gone: dict = {}

    def on_token(ev: dict) -> None:
        if gone or sum(e["type"] == "token" for e in events) < a.after:
            return
        started = next(e for e in events if e["type"] == "started")
        remote = [names.get(d, d) for d in started["nodes"] if names.get(d, d) != host]
        node = a.node or (remote[-1] if remote else None)
        if not node:
            gone["error"] = "no remote node serves this reply"
            return
        gone.update(node=node, route=started.get("route"), nodes=[names.get(d, d) for d in started["nodes"]])
        def act():  # off the reading thread, so the stream keeps being read while docker runs
            gone["t_start"] = round(time.perf_counter() - t0, 3)
            take_down(fleet, node, a.mode)
            gone["t"] = round(time.perf_counter() - t0, 3)
            if a.mode == "blip":
                time.sleep(max(0.0, a.blip_s - (gone["t"] - gone["t_start"])))
                bring_back(fleet, node, a.mode)
                gone["back"] = round(time.perf_counter() - t0, 3)
        gone["thread"] = threading.Thread(target=act)
        gone["thread"].start()

    copies = ready_copies(c, gid)
    res = None
    try:
        res = measure(a, fleet, c, gid, rid, t0, events, gone, on_token)
    finally:
        if "thread" in gone:
            gone.pop("thread").join()
        if gone.get("node") and not a.leave:
            bring_back(fleet, gone["node"], a.mode)
    if res is None:
        return
    # D-43 part B: the lost copy comes back once a node with room is ready (here: the one brought back).
    back = time.perf_counter()
    restored = None
    if gone.get("node") and not a.leave and copies:
        while time.perf_counter() - back < a.restore_wait:
            if len(ready_copies(c, gid)) >= len(copies):
                restored = round(time.perf_counter() - back, 1)
                break
            time.sleep(2)
    res["summary"]["copies_before"] = len(copies)
    res["summary"]["copies_restored_after_s"] = restored
    save(res, a.mode)


def ready_copies(c: httpx.Client, gid: str) -> list[dict]:
    d = c.get(f"/api/v1/groups/{gid}/deployment").json()
    return [x for x in d.get("deployments", []) if x["state"] == "ready" and not x.get("standby")]


def save(res: dict, mode: str) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / f"sim-poweroff-{res['route'] or 'none'}-{mode}-{res['utc']}.json"
    out.write_text(json.dumps(res, indent=2))
    print(json.dumps(res["summary"], indent=2))
    print(f"saved {out.relative_to(sim.ROOT)}")


def measure(a, fleet, c, gid, rid, t0, events, gone, on_token) -> dict:
    stream(c, rid, t0, events, on_token)
    if "thread" in gone:
        gone.pop("thread").join()
    status = c.get(f"/api/v1/requests/{rid}").json()
    conv = c.get(f"/api/v1/conversations/{status['branch_id']}").json()
    answer = next((m["content"] for m in reversed(conv["messages"]) if m["role"] == "assistant"), "")

    tokens = [e for e in events if e["type"] == "token"]
    t_down = gone.get("t_start")
    before = [e["t"] for e in tokens if t_down is not None and e["t"] <= t_down]
    after = [e["t"] for e in tokens if t_down is not None and e["t"] > t_down]
    recovered = [e for e in events if e["type"] == "recovered"]
    words = answer.split()
    if words and not answer[-1:].isspace():
        words = words[:-1]  # the token limit can cut the last number short ("56 5" for 57): not a repeat
    nums = [w for w in words if w.isdigit()]
    repeats = sum(1 for x, y in zip(nums, nums[1:]) if int(y) <= int(x))
    gaps = [round(y - x, 3) for x, y in zip([e["t"] for e in tokens], [e["t"] for e in tokens][1:])]

    head_after = head_processes()
    t1 = time.perf_counter()
    nxt = c.post("/api/v1/requests", json={"model": "group-default", "visibility": "private", "max_output_tokens": 16,
                                           "messages": [{"role": "user", "content": "Say hello."}]}).json()
    while "request_id" in nxt:
        s = c.get(f"/api/v1/requests/{nxt['request_id']}").json()
        if s["status"] in ("completed", "failed", "cancelled", "expired") or time.perf_counter() - t1 > 180:
            break
        time.sleep(0.5)
    next_req = ({"status": s["status"], "error_code": s.get("error_code"), "elapsed_s": round(time.perf_counter() - t1, 2)}
                if "request_id" in nxt else {"status": "refused", "error_code": (nxt.get("error") or {}).get("code")})
    deployment_after = c.get(f"/api/v1/groups/{gid}/deployment").json().get("state")

    res = {
        "test": "sudden-departure", "utc": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"), "mode": a.mode,
        "route": gone.get("route"), "nodes": gone.get("nodes"), "taken": gone.get("node"), "error": gone.get("error"),
        "summary": {
            "status": status["status"], "error_code": status.get("error_code"),
            "tokens": len(tokens), "tokens_before": len(before),
            "down_at_s": t_down, "down_took_s": round(gone["t"] - t_down, 3) if "t" in gone else None,
            "stall_s": max((round(y - x, 3) for x, y in zip(before[-1:] + after, after)), default=None) if before else None,
            "noticed_after_s": round(recovered[0]["t"] - t_down, 3) if recovered and t_down is not None else None,
            "recovering_after_s": next((round(e["t"] - t_down, 3) for e in events if e["type"] == "recovering"),
                                       None) if t_down is not None else None,
            "recoveries": [{k: e.get(k) for k in ("kind", "attempt", "streamed_tokens", "wait_ms")} for e in recovered],
            "repeated_numbers": repeats, "max_gap_s": max(gaps) if gaps else None,
            "total_s": tokens[-1]["t"] if tokens else None,
            "coordinator_ok": next_req["status"] == "completed", "next_request": next_req,
            "deployment_after": deployment_after, "head_llama_server_after": head_after,
        },
        "events": [{k: v for k, v in e.items() if k not in ("text", "data")} | ({"text": e["text"]} if "text" in e else {})
                   for e in events if e["type"] != "token"],
        "token_times": [e["t"] for e in tokens],
        "answer": answer,  # a synthetic prompt (counting), kept to check for repeated text
    }
    return res


if __name__ == "__main__":
    main()
