"""One performance record per request, and the metrics Grafana reads (S7.6)."""
import json
import time

from idlemesh_coord.api.metrics import _pct

CANARY = "zebra-violet-7731"


def _run(user, text, max_tokens=12):
    rid = user.post("/api/v1/requests", json={"model": "group-default", "visibility": "private",
                                              "max_output_tokens": max_tokens,
                                              "messages": [{"role": "user", "content": text}]}).json()["request_id"]
    deadline = time.time() + 10
    while time.time() < deadline:
        s = user.get(f"/api/v1/requests/{rid}").json()
        if s["status"] in ("completed", "failed", "cancelled", "expired"):
            return rid, s
        time.sleep(0.05)
    raise AssertionError("request did not finish")


def test_every_request_leaves_a_content_free_performance_record(client, group, app, deployed):
    alice, bob = group["alice"], group["bob"]
    app.state.runtime.token_delay_s = 0.01  # the fixture runtime is instant; real timings need a delay
    rid, s = _run(alice, f"tell me about {CANARY}")
    assert s["status"] == "completed"
    rec = app.state.store.one("SELECT * FROM inference_events WHERE request_id = ?", (rid,))
    assert (rec["model"], rec["route"], rec["outcome"]) == ("fixture-small", "split", "completed")
    assert rec["queue_wait_ms"] >= 0 and rec["ttft_ms"] > 0 and rec["duration_ms"] >= rec["ttft_ms"]
    assert rec["completion_tokens"] == 12 and rec["tokens_per_s"] > 0 and rec["actual_ms_per_token"] > 0
    assert rec["predicted_ms_per_token"] == deployed["explanation"]["latency_budget"]["per_token_ms"]
    assert json.loads(rec["nodes"]) == [s["device_id"] for s in deployed["explanation"]["stages"]]
    versions = json.loads(rec["versions"])
    assert versions["coordinator"] and set(versions["agents"]) == set(json.loads(rec["nodes"]))
    assert CANARY not in json.dumps(dict(rec))

    # A request cancelled while it waits is recorded too, with no generation figures.
    app.state.runtime.token_delay_s = 0.2
    long = bob.post("/api/v1/requests", json={"model": "group-default", "visibility": "private",
                                              "max_output_tokens": 50,
                                              "messages": [{"role": "user", "content": "long"}]}).json()["request_id"]
    queued = alice.post("/api/v1/requests", json={"model": "group-default", "visibility": "private",
                                                  "max_output_tokens": 5,
                                                  "messages": [{"role": "user", "content": "wait"}]}).json()
    assert alice.post(f"/api/v1/requests/{queued['request_id']}/cancel").status_code in (200, 202, 204)
    bob.post(f"/api/v1/requests/{long}/cancel")
    deadline = time.time() + 5
    while time.time() < deadline and app.state.store.one(
            "SELECT COUNT(*) AS n FROM inference_events")["n"] < 3:
        time.sleep(0.05)
    rec = app.state.store.one("SELECT * FROM inference_events WHERE request_id = ?", (queued["request_id"],))
    assert rec["outcome"] == "cancelled" and rec["ttft_ms"] is None


def test_latency_percentiles_by_model_and_route(client, group, app, deployed):
    alice = group["alice"]
    app.state.runtime.token_delay_s = 0.01
    for i in range(4):
        _run(alice, f"question {i}", max_tokens=6 + i)
    rows = alice.get("/api/v1/metrics/inference?bucket_min=60").json()
    assert {r["series"] for r in rows} == {"fixture-small · split"}
    assert sum(r["requests"] for r in rows) == 4
    row = rows[-1]
    assert row["ttft_p50"] <= row["ttft_p95"] <= row["ttft_p99"] and row["token_ms_p50"] > 0
    summary = alice.get("/api/v1/metrics/inference-summary").json()
    assert len(summary) == 1 and summary[0]["completed"] == 4 and summary[0]["failed"] == 0
    assert summary[0]["prediction_error_pct_median"] is not None
    events = alice.get("/api/v1/metrics/inference-events?limit=2").json()
    assert len(events) == 2 and events[0]["ts"] >= events[1]["ts"] and events[0]["nodes"]
    assert events[0]["timings"] == {}  # the fake runtime sends none
    assert group["bob"].get("/api/v1/metrics/inference").status_code == 403  # administrators only


def test_nearest_rank_percentiles():
    assert (_pct(list(range(1, 11)), 50), _pct(list(range(1, 11)), 95), _pct(list(range(1, 101)), 99)) == (5, 10, 99)
    assert _pct([None, 3.0], 50) == 3.0 and _pct([], 50) is None
