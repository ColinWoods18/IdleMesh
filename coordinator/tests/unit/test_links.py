"""Each node's link to the coordinator (S5.2, S5.3, S5.5): when a bandwidth test is due, how it is stored, when a
link counts as degraded, and how placement uses the figure."""
import logging
from datetime import datetime, timedelta

from idlemesh_coord import graph
from idlemesh_coord.catalog import CATALOG
from idlemesh_coord.domain.placement import (LLAMACPP_RPC_V090, DeviceProfile, PlacementPolicy, plan,
                                             reestimate_with_path_rtt, stage_network_ms, stage_traffic_bytes)
from idlemesh_coord.graph import links
from idlemesh_coord.store import Store, iso, now

GB = 10**9
BW = {"mbps": 90.0, "up_mbps": 95.0, "down_mbps": 90.0, "bytes": 8 << 20, "duration_ms": 1500.0}
RULE = links.BandwidthRule(every_h=168, off_hours_only=True, off_hours_start="20:00", off_hours_end="07:00")
WEDNESDAY_NOON = datetime(2026, 11, 25, 12, 0)
WEDNESDAY_NIGHT = datetime(2026, 11, 25, 23, 30)


def _store(tmp_path) -> Store:
    return Store(str(tmp_path / "db.sqlite3"))


def _row(store, node, mbps, hours_ago=0.0, method=links.TUNNEL, rtt=None):
    with store.tx() as c:
        c.execute("INSERT INTO net_edges (src, dst, ts, method, rtt_ms_p50, rtt_ms_p95, bandwidth_mbps, received_at)"
                  " VALUES (?,?,?,?,?,?,?,?)", (node, "coordinator", iso(now() - timedelta(hours=hours_ago)), method,
                                                rtt, rtt, mbps, iso(now())))


def test_off_hours_cross_midnight_and_include_weekends():
    assert links.in_off_hours(WEDNESDAY_NIGHT, "20:00", "07:00")
    assert links.in_off_hours(datetime(2026, 11, 25, 6, 59), "20:00", "07:00")
    assert not links.in_off_hours(datetime(2026, 11, 25, 7, 0), "20:00", "07:00")
    assert not links.in_off_hours(WEDNESDAY_NOON, "20:00", "07:00")
    assert links.in_off_hours(datetime(2026, 11, 28, 12, 0), "20:00", "07:00")  # Saturday
    assert links.in_off_hours(WEDNESDAY_NOON, "11:00", "13:00") and not links.in_off_hours(WEDNESDAY_NIGHT, "11:00", "13:00")


def test_first_test_and_network_change_are_due_at_once_the_refresh_waits_for_off_hours(tmp_path):
    store = _store(tmp_path)
    assert links.due(store, "a", RULE, WEDNESDAY_NOON) == "first"
    _row(store, "a", 90, hours_ago=1)
    assert links.due(store, "a", RULE, WEDNESDAY_NOON) is None
    with store.tx() as c:  # the node moved network after its last test
        c.execute("INSERT INTO node_networks (node, subnet, since) VALUES ('a', '10.2.0.0/24', ?)", (iso(now()),))
    assert links.due(store, "a", RULE, WEDNESDAY_NOON) == "network_changed"

    _row(store, "b", 90, hours_ago=200)  # older than bandwidth_every_h
    assert links.due(store, "b", RULE, WEDNESDAY_NOON) is None
    assert links.due(store, "b", RULE, WEDNESDAY_NIGHT) == "refresh"
    anytime = links.BandwidthRule(every_h=168, off_hours_only=False)
    assert links.due(store, "b", anytime, WEDNESDAY_NOON) == "refresh"


def test_a_test_is_stored_and_a_much_slower_link_is_a_degradation_event(tmp_path, caplog):
    store = _store(tmp_path)
    first = links.record(store, "a", BW, None, "org", "site", "first")
    assert first == {"node": "a", "mbps": 90.0, "reason": "first", "degraded": False, "previous_mbps": None}
    row = store.one("SELECT * FROM net_edges WHERE src = 'a'")
    assert (row["dst"], row["method"], row["bandwidth_mbps"], row["org_id"]) == ("coordinator", "tunnel_test", 90.0, "org")

    with caplog.at_level(logging.WARNING, logger="idlemesh_coord.graph"):
        assert not links.record(store, "a", {**BW, "mbps": 60.0}, None, None, None, "refresh")["degraded"]
        assert not caplog.records
        out = links.record(store, "a", {**BW, "mbps": 25.0}, None, None, None, "refresh")
    assert out["degraded"] and out["previous_mbps"] == 60.0
    assert [r.error_code for r in caplog.records] == ["LINK_DEGRADED"]
    assert links.link_mbps(store, 24)["a"][0] == 25.0  # the newest figure wins


def test_old_figures_do_not_count_for_placement(tmp_path):
    store = _store(tmp_path)
    _row(store, "a", 90, hours_ago=600)
    _row(store, "b", 40, hours_ago=1)
    assert set(links.link_mbps(store, 3 * 168)) == {"b"}


def test_a_heartbeat_rtt_jump_on_the_same_network_is_a_degradation_event(tmp_path, caplog):
    store = _store(tmp_path)
    rule = graph.RttRule(refresh_h=24, change_frac=0.5, change_ms=1.0)
    graph.observe(store, "a", "10.1.0.0/24", 2.0, rule, None, None)
    with caplog.at_level(logging.WARNING, logger="idlemesh_coord.graph"):
        assert "degraded" not in graph.observe(store, "a", "10.1.0.0/24", 1.0, rule, None, None)  # faster: fine
        out = graph.observe(store, "a", "10.1.0.0/24", 9.0, rule, None, None)
    assert out["degraded"] == {"previous": 2.0, "current": 9.0}  # 1.0 was too small a change to record
    assert [r.error_code for r in caplog.records] == ["LINK_DEGRADED"]
    with caplog.at_level(logging.WARNING, logger="idlemesh_coord.graph"):
        caplog.clear()
        assert "degraded" not in graph.observe(store, "a", "10.9.0.0/16", 30.0, rule, None, None)  # new network
    assert not caplog.records


def test_tunnel_test_rows_do_not_change_relayed_links(tmp_path):
    store = _store(tmp_path)
    _row(store, "a", None, method="heartbeat", rtt=2.0, hours_ago=1)
    _row(store, "a", 90, rtt=0.3)
    from idlemesh_coord.graph.service import coordinator_rtt
    assert coordinator_rtt(store, 72)["a"][0] == 2.0


# --- Placement with link bandwidth (S5.3) ---------------------------------------------------------------
def dev(i, budget_gb, bw, rtt, **kw):
    return DeviceProfile(device_id=i, name=i, os="t", arch="t", backend_digest="fake-runtime-0.1", formats=("gguf",),
                         budget_bytes=int(budget_gb * GB), mem_bandwidth_gbps=bw, rtt_ms=rtt, **kw)


POLICY = PlacementPolicy(backend_digest="fake-runtime-0.1", require_all=True, local_device="mac")


def test_a_measured_link_adds_its_traffic_to_the_stage_and_lowers_its_score():
    cost = LLAMACPP_RPC_V090
    assert stage_network_ms(5, None, cost) == 5 * cost.round_trips_per_token
    assert round(stage_network_ms(5, 100, cost), 2) == round(5 * 1.02 + 0.62e6 * 8 / 100e6 * 1000, 2)  # 54.7 ms

    unknown = plan([dev("mac", 64, 800, 1), dev("hp", 8, 51, 5)], CATALOG["fixture-small"], POLICY)
    slow = plan([dev("mac", 64, 800, 1), dev("hp", 8, 51, 5, link_mbps=100, link_source="tunnel_test")],
                CATALOG["fixture-small"], POLICY)
    hp_before = next(s for s in unknown["stages"] if s["device_id"] == "hp")
    hp_after = next(s for s in slow["stages"] if s["device_id"] == "hp")
    assert (hp_after["link_mbps"], hp_after["link_source"]) == (100, "tunnel_test")
    assert hp_after["est_network_ms"] - hp_before["est_network_ms"] == round(0.62e6 * 8 / 100e6 * 1000, 2)
    assert unknown["latency_budget"]["links_unmeasured"] == ["hp"] and slow["latency_budget"]["links_unmeasured"] == []
    score = {s["device_id"]: s["components"]["latency"] for s in slow["scores"]}
    assert score["hp"] < {s["device_id"]: s["components"]["latency"] for s in unknown["scores"]}["hp"]


def test_a_link_timed_at_load_replaces_the_planned_figure():
    out = plan([dev("mac", 64, 800, 1), dev("hp", 8, 51, 5)], CATALOG["fixture-small"], POLICY)
    before = out["latency_budget"]["per_token_ms"]
    reestimate_with_path_rtt(out, {}, links={"hp": {**BW, "mbps": 200.0}})
    hp = next(s for s in out["stages"] if s["device_id"] == "hp")
    assert (hp["link_mbps"], hp["link_source"], hp["planned_link_mbps"]) == (200.0, "tunnel_test", None)
    assert out["planned_latency_budget"]["per_token_ms"] == before
    assert round(out["latency_budget"]["per_token_ms"] - before, 2) == round(0.62e6 * 8 / 200e6 * 1000, 2)


# --- Per-stage traffic (D-41) -------------------------------------------------------------------------------
QWEN = CATALOG["qwen2.5-0.5b-q8"]
# Three remote stages, the coordinator holding none (as on the simulated fleet, 2026-12-03).
REMOTE = PlacementPolicy(backend_digest="fake-runtime-0.1", require_all=True, local_device="coordinator")


def test_only_the_output_stage_carries_the_logits():
    cost = LLAMACPP_RPC_V090
    hidden = cost.stage_overhead_bytes + 2 * 4 * 896
    assert stage_traffic_bytes(QWEN, False, cost) == hidden                          # about 15.8 KB
    assert stage_traffic_bytes(QWEN, True, cost) == hidden + 4 * 151936              # about 623 KB
    # Measured per token on the simulated fleet: 10.5-18.7 KB through a middle stage, 626 KB through the head.
    assert 10e3 < stage_traffic_bytes(QWEN, False, cost) < 19e3
    assert abs(stage_traffic_bytes(QWEN, True, cost) - 626e3) < 10e3
    # Sizes unknown (fixtures, models stored before D-41): the flat figure for every stage, as before.
    fixture = CATALOG["fixture-small"]
    assert stage_traffic_bytes(fixture, False, cost) == stage_traffic_bytes(fixture, True, cost) == 0.62e6


def test_a_slow_middle_stage_costs_its_hidden_state_not_the_logits():
    """The simulated fleet's three-node run: a single layer behind a 72 Mbps link used to cost 69 ms a token."""
    nodes = [dev("lab-a-1", 1, 11, 0.5, link_mbps=963, stability=1.0), dev("lab-a-2", 0.12, 11, 0.5, link_mbps=950),
             dev("wifi-1", 0.12, 11, 6.4, link_mbps=72.4)]
    out = plan(nodes, QWEN, REMOTE)
    by = {s["device_id"]: s for s in out["stages"]}
    head = next(s for s in out["stages"] if s["holds_output_head"])
    assert head["traffic_bytes_per_token"] == round(stage_traffic_bytes(QWEN, True, LLAMACPP_RPC_V090))
    wifi = by["wifi-1"]
    assert not wifi["holds_output_head"]
    assert wifi["traffic_bytes_per_token"] == round(stage_traffic_bytes(QWEN, False, LLAMACPP_RPC_V090))
    assert wifi["est_network_ms"] == round(1.02 * 6.4 + wifi["traffic_bytes_per_token"] * 8 / 72.4e6 * 1000, 2)
    assert wifi["est_network_ms"] < 10  # was 75 ms with 0.62 MB charged to every stage
    # Re-estimating at load keeps each stage's own figure.
    reestimate_with_path_rtt(out, {"wifi-1": {"mean_ms": 5.9}})
    wifi = next(s for s in out["stages"] if s["device_id"] == "wifi-1")
    assert wifi["est_network_ms"] == round(1.02 * 5.9 + wifi["traffic_bytes_per_token"] * 8 / 72.4e6 * 1000, 2)


def test_the_output_layer_avoids_a_slow_link():
    """Scores count the logits, so the device that will hold the output layer is not the one behind Wi-Fi."""
    fast, slow = dev("lab", 1, 11, 0.5, link_mbps=950), dev("wifi", 1, 11, 6.4, link_mbps=72.4)
    out = plan([slow, fast], QWEN, REMOTE)
    assert next(s for s in out["stages"] if s["holds_output_head"])["device_id"] == "lab"


def test_a_plan_stored_before_per_stage_traffic_keeps_the_flat_figure():
    out = plan([dev("mac", 64, 800, 1), dev("hp", 8, 51, 5, link_mbps=100)], QWEN, POLICY)
    for s in out["stages"]:
        del s["traffic_bytes_per_token"]
    reestimate_with_path_rtt(out, {"hp": {"mean_ms": 5.0}})
    hp = next(s for s in out["stages"] if s["device_id"] == "hp")
    assert hp["est_network_ms"] == round(5.0 * 1.02 + 0.62e6 * 8 / 100e6 * 1000, 2)


# --- The output layer on the coordinator's machine (D-42) ---------------------------------------------------
HOSTED = PlacementPolicy(backend_digest="fake-runtime-0.1", require_all=True, local_device="coord")


def test_the_coordinators_machine_holds_the_output_layer_even_when_ranked_lower():
    """A modest coordinator device still takes the output layer from a faster node: the logits stay local."""
    nodes = [dev("coord", 1, 5, 0.0), dev("fast", 1, 50, 0.5, link_mbps=950), dev("wifi", 0.12, 11, 6.4, link_mbps=72)]
    out = plan(nodes, QWEN, HOSTED)
    head = out["stages"][-1]
    assert head["device_id"] == "coord" and head["holds_output_head"]
    assert out["output_layer"]["on_coordinator"] and "logits stay off the network" in out["output_layer"]["reason"]
    assert head["est_network_ms"] == 0.0  # local: no round trip, no traffic
    # The remote stages carry only their hidden state.
    hidden = round(stage_traffic_bytes(QWEN, False, LLAMACPP_RPC_V090))
    assert all(s["traffic_bytes_per_token"] == hidden for s in out["stages"][:-1])


def test_scores_leave_out_the_logits_when_the_coordinator_holds_them():
    nodes = [dev("coord", 1, 5, 0.0), dev("wifi", 1, 11, 6.4, link_mbps=72)]
    hosted = {s["device_id"]: s["components"]["latency"] for s in plan(nodes, QWEN, HOSTED)["scores"]}
    remote = {s["device_id"]: s["components"]["latency"] for s in plan(nodes, QWEN, REMOTE)["scores"]}
    assert hosted["wifi"] > remote["wifi"]  # a middle stage over Wi-Fi costs little; holding the output, a lot


def test_without_an_eligible_coordinator_device_the_best_ranked_holds_it_and_says_why():
    nodes = [dev("coord", 1, 5, 0.0, paused=True), dev("fast", 1, 50, 0.5, link_mbps=950),
             dev("slow", 1, 11, 0.5, link_mbps=950)]
    out = plan(nodes, QWEN, PlacementPolicy(backend_digest="fake-runtime-0.1", local_device="coord"))
    assert out["stages"][-1]["device_id"] == "fast" and not out["output_layer"]["on_coordinator"]
    assert "coord (the coordinator's machine) is not eligible: paused by owner" in out["output_layer"]["reason"]
    missing = plan(nodes[1:], QWEN, PlacementPolicy(backend_digest="fake-runtime-0.1", local_device="nobody"))
    assert "not among the devices for this plan" in missing["output_layer"]["reason"]
    unset = plan(nodes[1:], QWEN, PlacementPolicy(backend_digest="fake-runtime-0.1"))
    assert "no device on the coordinator's machine is configured" in unset["output_layer"]["reason"]


def test_a_coordinator_device_too_small_for_the_output_layer_falls_back():
    tiny = dev("coord", 0.1, 5, 0.0)  # its budget cannot hold the 138 MiB output layer and one layer
    nodes = [tiny, dev("fast", 1, 50, 0.5, link_mbps=950), dev("slow", 1, 11, 0.5, link_mbps=950)]
    out = plan(nodes, QWEN, PlacementPolicy(backend_digest="fake-runtime-0.1", local_device="coord"))
    assert out["feasible"] and out["stages"][-1]["device_id"] != "coord"
    assert "cannot hold the output layer" in out["output_layer"]["reason"]
