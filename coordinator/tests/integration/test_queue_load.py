"""The fair queue under load (S8.1): simulated users against a live coordinator.

Two heavy users keep four requests going at all times; six light users send one every 1.5 s. With four slots,
the heavy users' eight requests keep a backlog in the queue, yet every light request completes and waits no
longer than the heavy ones, and the two heavy users share evenly. (With only as many heavy requests as slots
there is no backlog: a heavy request then lands in the slot its predecessor just freed, and the wait
comparison measures timing luck. It failed that way on the Linux server, 2026-12-01.) The same tool runs against the real fleet
(experiments/load/simulate_users.py). Then the per-user limits refuse what they should.
"""
import asyncio
import sys
from pathlib import Path

import httpx
from live import coordinator, mac_heartbeat, until

from idlemesh_coord.runtime.fake import FakeRuntime

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "experiments" / "load"))
from simulate_users import simulate  # noqa: E402

PASS = "load test passphrase"


def _group(base: str, n_members: int) -> tuple[httpx.Client, str, list[str]]:
    c = httpx.Client(base_url=base, timeout=60)
    g = c.post("/api/v1/groups", json={"name": "Load", "owner_login": "owner", "owner_display_name": "Owner",
                                       "passphrase": PASS}).json()
    info = c.post("/api/v1/auth/login", json={"group_id": g["group_id"], "login": "owner", "passphrase": PASS}).json()
    c.headers["X-CSRF-Token"] = info["csrf_token"]
    keys = []
    for i in range(n_members):
        code = c.post(f"/api/v1/groups/{g['group_id']}/invites", json={}).json()["code"]
        u = httpx.Client(base_url=base, timeout=60)
        assert u.post("/api/v1/invitations/redeem", json={"code": code, "login": f"student{i}",
                                                          "display_name": f"Student {i}", "passphrase": PASS}
                      ).status_code == 201
        li = u.post("/api/v1/auth/login", json={"group_id": g["group_id"], "login": f"student{i}",
                                                "passphrase": PASS}).json()
        u.headers["X-CSRF-Token"] = li["csrf_token"]
        keys.append(u.post("/api/v1/credentials", json={"name": "load"}).json()["secret"])
    return c, g["group_id"], keys


def test_light_users_are_not_starved_by_heavy_ones(tmp_path):
    rt = FakeRuntime(0.02)
    rt.backend_digest = "llama.cpp-v0.9.0"  # what the simulated device reports
    # per_member_queue=4: a heavy user's four requests may all be waiting at once without being refused.
    with coordinator(tmp_path, rt, active_generations=4, group_queue=100, rate_per_minute=1000,
                     per_member_queue=4) as (base, _):
        c, gid, keys = _group(base, 8)
        with mac_heartbeat(c, base):
            until(lambda: c.get(f"/api/v1/groups/{gid}/devices").json()["devices"][0]["state"] == "ready", 10,
                  "device ready")
            assert c.post(f"/api/v1/groups/{gid}/deployment", json={"model": "fixture-small"}).status_code == 200
            r = asyncio.run(simulate(base, keys, n_heavy=2, seconds=10, heavy_inflight=4, light_every=1.5,
                                     tokens=16))
    heavy, light = r["heavy"], r["light"]
    assert heavy["refused"] == 0 and heavy["failed"] == 0, r
    assert light["failed"] == 0 and light["refused"] == 0 and light["completed"] >= 6 * 5, r
    # The heavy users kept the slots busy. Light users go first, so on a slow machine the heavy share falls: the
    # Windows CI runner got exactly 21 heavy to 42 light (2026-12-29) against an old "more than half" line.
    assert heavy["completed"] > light["completed"] / 3, r
    assert light["wait_p50_s"] <= heavy["wait_p50_s"], r        # arriving light users go ahead of the backlog
    assert light["wait_p95_s"] < 1.5, r                         # about one service time (16 tokens x 20 ms)
    assert r["jain_heavy"] >= 0.9, r


def test_rate_and_daily_quota_refuse_with_retry_after(tmp_path):
    rt = FakeRuntime(0)
    rt.backend_digest = "llama.cpp-v0.9.0"
    with coordinator(tmp_path, rt, rate_per_minute=3, daily_output_tokens=40, per_member_queue=10) as (base, _):
        c, gid, keys = _group(base, 1)
        with mac_heartbeat(c, base):
            until(lambda: c.get(f"/api/v1/groups/{gid}/devices").json()["devices"][0]["state"] == "ready", 10,
                  "device ready")
            assert c.post(f"/api/v1/groups/{gid}/deployment", json={"model": "fixture-small"}).status_code == 200
            h = {"Authorization": f"Bearer {keys[0]}"}
            body = {"model": "group-default", "max_tokens": 15, "messages": [{"role": "user", "content": "hi"}]}
            codes = [httpx.post(f"{base}/v1/chat/completions", json=body, headers=h, timeout=30) for _ in range(4)]
    assert [r.status_code for r in codes[:2]] == [200, 200]
    third = codes[2]  # 15 + 15 + 15 > 40 tokens today
    assert third.status_code == 429 and third.json()["error"]["code"] == "QUOTA_EXCEEDED"
    assert int(third.headers["retry-after"]) > 0
    fourth = codes[3]  # three admissions this minute, counting the refused one? no: only admitted ones count
    assert fourth.status_code == 429 and fourth.json()["error"]["code"] in ("QUOTA_EXCEEDED", "REQUEST_RATE_LIMITED")
