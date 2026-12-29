import random

import pytest

from idlemesh_coord.catalog import CATALOG
from idlemesh_coord.domain.access import Branch, ForkError, Principal, Role, Scope, Visibility, can_read_branch, \
    can_write_branch, plan_fork
from idlemesh_coord.domain.fairqueue import FairQueue, QueueFull
from idlemesh_coord.domain.ledger import InsufficientCapacity, Ledger
from idlemesh_coord.domain.lifecycle import TERMINAL, InvalidTransition, RequestState, check_transition
from idlemesh_coord.domain.placement import GB, DeviceProfile, PlacementPolicy, plan

ALICE = Principal("m_alice", "g1", Role.ADMIN)
BOB = Principal("m_bob", "g1", Role.USER)
EVE = Principal("m_eve", "g2", Role.ADMIN)


# --- Visibility (FR 17 to FR 21) -----------------------------------------------------------------
def test_private_branch_only_readable_by_owner_even_for_admins():
    private = Branch("b1", "g1", BOB.member_id, Visibility.PRIVATE)
    assert can_read_branch(BOB, private)
    assert not can_read_branch(ALICE, private)  # admin status never overrides content rules
    assert not can_read_branch(EVE, private)


def test_shared_branch_readable_by_group_but_single_writer():
    shared = Branch("b2", "g1", ALICE.member_id, Visibility.GROUP)
    assert can_read_branch(BOB, shared) and not can_write_branch(BOB, shared)
    assert can_write_branch(ALICE, shared)
    assert not can_read_branch(EVE, shared)  # other groups never cross over


def test_revoked_member_reads_nothing():
    gone = Principal("m_bob", "g1", Role.USER, active=False)
    assert not can_read_branch(gone, Branch("b", "g1", "m_bob", Visibility.PRIVATE))


def test_private_to_shared_never_inherits_hidden_history():
    src = Branch("b", "g1", ALICE.member_id, Visibility.PRIVATE)
    ids = ["m1", "m2", "m3"]
    assert plan_fork(ALICE, src, Visibility.GROUP, ids, [], False, False) == []
    with pytest.raises(ForkError) as e:
        plan_fork(ALICE, src, Visibility.GROUP, ids, None, True, True)
    assert e.value.code == "INVALID_SELECTION"
    with pytest.raises(ForkError) as e:
        plan_fork(ALICE, src, Visibility.GROUP, ids, ["m2"], False, False)
    assert e.value.code == "PREVIEW_REQUIRED"
    assert plan_fork(ALICE, src, Visibility.GROUP, ids, ["m3", "m1"], False, True) == ["m1", "m3"]


def test_shared_to_private_copies_after_confirmation():
    src = Branch("b", "g1", ALICE.member_id, Visibility.GROUP)
    assert plan_fork(BOB, src, Visibility.PRIVATE, ["m1", "m2"], None, True, True) == ["m1", "m2"]
    with pytest.raises(ForkError):
        plan_fork(BOB, src, Visibility.PRIVATE, ["m1"], None, True, False)


def test_fork_rejects_foreign_messages_and_unreadable_sources():
    src = Branch("b", "g1", ALICE.member_id, Visibility.PRIVATE)
    with pytest.raises(ForkError) as e:
        plan_fork(BOB, src, Visibility.PRIVATE, ["m1"], ["m1"], False, True)
    assert e.value.code == "NOT_FOUND"
    with pytest.raises(ForkError):
        plan_fork(ALICE, src, Visibility.PRIVATE, ["m1"], ["mX"], False, True)


def test_credential_without_share_scope_cannot_publish():
    key = Principal("m_bob", "g1", Role.USER, via="credential", scopes=frozenset({Scope.INFERENCE}))
    with pytest.raises(ForkError) as e:
        plan_fork(key, Branch("b", "g1", "m_bob", Visibility.PRIVATE), Visibility.GROUP, [], [], False, False)
    assert e.value.code == "FORBIDDEN"


# --- Lifecycle (spec 7.1) --------------------------------------------------------------------------
def test_terminal_states_are_final():
    for t in TERMINAL:
        for s in RequestState:
            with pytest.raises(InvalidTransition):
                check_transition(t, s)


def test_cannot_skip_reservation():
    with pytest.raises(InvalidTransition):
        check_transition(RequestState.QUEUED, RequestState.RUNNING)
    check_transition(RequestState.QUEUED, RequestState.RESERVED)
    check_transition(RequestState.RESERVED, RequestState.RUNNING)


# --- Fair queue (FR 24) ------------------------------------------------------------------------------
def test_round_robin_across_members_fifo_within_member():
    q = FairQueue(per_member=3, group_limit=10)
    for rid in ("a1", "a2", "a3"):
        q.push("alice", rid)
    q.push("bob", "b1")
    q.push("carol", "c1")
    assert q.service_order() == ["a1", "b1", "c1", "a2", "a3"]
    assert [q.pop()[1] for _ in range(5)] == ["a1", "b1", "c1", "a2", "a3"]
    assert q.pop() is None


def test_queue_limits_per_member_and_group():
    q = FairQueue(per_member=2, group_limit=3)
    q.push("alice", "a1")
    q.push("alice", "a2")
    with pytest.raises(QueueFull) as e:
        q.push("alice", "a3")
    assert e.value.scope == "member"
    q.push("bob", "b1")
    with pytest.raises(QueueFull) as e:
        q.push("carol", "c1")
    assert e.value.scope == "group"


def test_remove_and_position():
    q = FairQueue()
    q.push("alice", "a1")
    q.push("bob", "b1")
    assert q.position("b1") == 2
    assert q.remove("a1") and not q.remove("a1")
    assert q.position("b1") == 1 and len(q) == 1


# --- Ledger (FR 15) ----------------------------------------------------------------------------------
def test_reservations_are_all_or_nothing():
    led = Ledger({"mac": 100, "hp": 10})
    led.reserve("r1", {"mac": 60, "hp": 5})
    with pytest.raises(InsufficientCapacity):
        led.reserve("r2", {"mac": 30, "hp": 6})
    assert led.free("mac") == 40  # failed reservation left nothing behind
    led.release("r1")
    assert led.free("hp") == 10


def test_ledger_never_overcommits_under_random_load():
    rng = random.Random(7)
    budgets = {"a": 1000, "b": 300, "c": 50}
    led, held = Ledger(budgets), []
    for i in range(2000):
        if held and rng.random() < 0.4:
            led.release(held.pop(rng.randrange(len(held))))
            continue
        demand = {d: rng.randint(0, 120) for d in budgets}
        try:
            led.reserve(f"r{i}", demand)
            held.append(f"r{i}")
        except InsufficientCapacity:
            pass
        assert all(led.reserved(d) <= budgets[d] for d in budgets)


def test_lowering_budget_below_reservations_requires_drain():
    led = Ledger({"hp": 10})
    led.reserve("r", {"hp": 8})
    assert led.set_budget("hp", 6) is False


# --- Placement pipeline (FR 31, spec 3.2, 7.2) ---------------------------------------------------------
def dev(i, budget_gb, bw, rtt, **kw):
    return DeviceProfile(device_id=i, name=i, os="t", arch="t", backend_digest=kw.pop("backend_digest", "fake-runtime-0.1"),
                         formats=("gguf",), budget_bytes=int(budget_gb * GB), mem_bandwidth_gbps=bw, rtt_ms=rtt, **kw)


REF = [dev("mac", 64, 800, 1), dev("hp", 8, 51, 5), dev("vm", 4.5, 15, 60)]
POLICY = PlacementPolicy(backend_digest="fake-runtime-0.1")


def test_test_c_pilot_needs_all_three_and_no_single_device_fits():
    out = plan(REF, CATALOG["pilot-test-c"], POLICY)
    assert out["feasible"], out.get("reason")
    assert out["single_device_fit"] == []
    # Execution order ends on the strongest device, which also holds the output head.
    assert [s["device_id"] for s in out["stages"]] == ["vm", "hp", "mac"]
    assert out["stages"][-1]["layers"][1] == 64 and out["stages"][-1]["holds_output_head"]
    assert not any(s["holds_output_head"] for s in out["stages"][:-1])
    assert all(s["margin_bytes"] >= 0 for s in out["stages"])
    assert "Test C" in out["capacity_basis"]
    # Latency budget: the slow VM stage dominates even though it holds few layers.
    assert out["latency_budget"]["dominant_stage"] == "vm"


def test_small_model_uses_fewest_devices_unless_cooperation_test():
    small = CATALOG["fixture-small"]
    assert [s["device_id"] for s in plan(REF, small, POLICY)["stages"]] == ["mac"]
    coop = PlacementPolicy(backend_digest="fake-runtime-0.1", require_all=True)
    assert len(plan(REF, small, coop)["stages"]) == 3


def test_filters_record_reasons_and_never_place_ineligible_devices():
    devices = [dev("mac", 64, 800, 1), dev("hp", 8, 51, 5, power="battery"),
               dev("vm", 4.5, 15, 60, backend_digest="other"), dev("old", 8, 20, 5, ready=False),
               dev("tiny", 1, 20, 5)]
    out = plan(devices, CATALOG["pilot-test-c"], POLICY)
    reasons = {f["device_id"]: f["filter"] for f in out["filtered_out"]}
    assert reasons == {"hp": "power", "vm": "backend_digest", "old": "ready", "tiny": "budget"}
    assert not out["feasible"] and "insufficient combined capacity" in out["reason"]


def test_battery_device_allowed_when_owner_opts_in():
    devices = [dev("mac", 64, 800, 1), dev("hp", 8, 51, 5, power="battery", allow_battery=True), dev("vm", 4.5, 15, 60)]
    assert plan(devices, CATALOG["pilot-test-c"], POLICY)["feasible"]


def test_plan_is_reproducible():
    a = plan(REF, CATALOG["pilot-test-c"], POLICY)
    b = plan(list(reversed(REF)), CATALOG["pilot-test-c"], POLICY)
    assert a == b


def test_output_head_counts_against_the_final_stage():
    from dataclasses import replace
    model = CATALOG["pilot-test-c"]
    without = plan(REF, replace(model, head_bytes=0), POLICY)
    with_head = plan(REF, model, POLICY)
    assert with_head["stages"][-1]["weights_bytes"] - without["stages"][-1]["weights_bytes"] >= 0
    huge = replace(model, head_bytes=int(5 * GB))
    assert not plan(REF, huge, POLICY)["feasible"]  # the head alone can close the narrow Test C window


def test_a_whole_model_replica_also_holds_the_token_table():
    # Measured in the sim (2026-12-08): a qwen2.5-0.5b-q8 replica peaked at 788 MB; without the token table the plan
    # said 643 MB, so a 0.7 GB cap passed placement and the worker was killed at its cap.
    from dataclasses import replace
    model = CATALOG["qwen2.5-0.5b-q8"]
    split = plan([dev("n", 1, 51, 5)], model, POLICY)["stages"][0]
    whole = plan([dev("n", 1, 51, 5)], model, replace(POLICY, whole_model=True))["stages"][0]
    assert whole["weights_bytes"] - split["weights_bytes"] == model.embed_bytes > 0
    used = whole["weights_bytes"] + whole["kv_bytes"] + whole["runtime_bytes"]
    assert abs(used - 788e6) < 25e6
    assert not plan([dev("n", 0.8, 51, 5)], model, replace(POLICY, whole_model=True))["single_device_fit"]
    labelled = plan([dev("n", 1, 51, 5)], model, replace(POLICY, whole_model=True, local_device="n"))
    out = labelled["output_layer"]
    assert "replica" in out["reason"] and not out["on_coordinator"]  # not "the coordinator's own machine"


def test_real_small_model_fits_every_device_so_it_is_not_a_capacity_result():
    out = plan(REF, CATALOG["qwen2.5-0.5b-q8"], POLICY)
    assert set(out["single_device_fit"]) == {"mac", "hp", "vm"}
    assert [s["device_id"] for s in out["stages"]] == ["mac"]
    assert out["capacity_basis"] == "fits a single eligible device budget"


def test_latency_budget_counts_overhead_round_trips_and_link_traffic():
    from idlemesh_coord.domain.placement import LLAMACPP_RPC_V090 as cost
    out = plan(REF, CATALOG["pilot-test-c"], POLICY)
    lb = out["latency_budget"]
    assert lb["remote_stages"] == 2  # the Mac runs last and is the coordinator-local stage
    assert lb["backend_overhead_ms"] == round(cost.first_remote_ms + cost.extra_remote_ms, 2)
    assert lb["network_ms"] == round(cost.round_trips_per_token * (60 + 5), 2)  # vm and hp round trips
    slow = [dev("mac", 64, 800, 1), dev("hp", 8, 51, 5, link_mbps=25), dev("vm", 4.5, 15, 60, link_mbps=25)]
    slow_lb = plan(slow, CATALOG["pilot-test-c"], POLICY)["latency_budget"]
    traffic_ms = 2 * cost.bytes_per_token_per_remote * 8 / 25e6 * 1000
    assert abs(slow_lb["network_ms"] - (lb["network_ms"] + traffic_ms)) < 0.05


def test_committed_calibration_meets_the_30_percent_target():
    """Evidence check: held-out topologies in the committed Phase 1 run stay within spec 7.2's target."""
    import json
    from pathlib import Path
    runs = sorted((Path(__file__).resolve().parents[3] / "experiments" / "llamacpp-feasibility" / "results").glob("phase1-latency-*.json"))
    if not runs:
        pytest.skip("no committed latency calibration run")
    report = json.loads(runs[-1].read_text())
    assert report["validation"] and all(abs(v["error_pct"]) <= 30 for v in report["validation"])
    assert all(abs(v["error_pct"]) > 30 for v in report["bandwidth_only_model"])  # the old model fails


def test_path_rtt_replaces_heartbeat_rtt_and_keeps_the_planned_budget():
    from idlemesh_coord.domain.placement import LLAMACPP_RPC_V090 as cost
    from idlemesh_coord.domain.placement import reestimate_with_path_rtt
    policy = PlacementPolicy(backend_digest="fake-runtime-0.1", local_device="mac")
    out = plan(REF, CATALOG["pilot-test-c"], policy)
    before = dict(out["latency_budget"])
    assert before["rtt_source"] == "heartbeat"
    reestimate_with_path_rtt(out, {"vm": {"mean_ms": 9.0, "median_ms": 8.5, "min_ms": 7.0, "p90_ms": 12.0,
                                          "samples": 16}})
    vm = next(s for s in out["stages"] if s["device_id"] == "vm")
    hp = next(s for s in out["stages"] if s["device_id"] == "hp")
    assert vm["rtt_ms"] == 9.0 and vm["planned_rtt_ms"] == 60 and vm["rtt_source"] == "tunnel"
    assert hp["rtt_ms"] == 5 and hp["rtt_source"] == "heartbeat"
    after = out["latency_budget"]
    assert out["planned_latency_budget"]["per_token_ms"] == before["per_token_ms"]
    assert abs((before["network_ms"] - after["network_ms"]) - cost.round_trips_per_token * 51) < 0.02
    assert after["rtt_source"] == "heartbeat+tunnel"
    assert reestimate_with_path_rtt(out, {}) is out  # nothing measured: unchanged


def test_planning_prefers_a_recent_tunnel_rtt():
    import time
    from idlemesh_coord.api.app import PATH_RTT_MAX_AGE_S, _planning_rtt
    now = time.monotonic()
    assert _planning_rtt({"d": (9.0, now)}, "d", 18.0) == (9.0, "tunnel")
    assert _planning_rtt({"d": (9.0, now - PATH_RTT_MAX_AGE_S - 1)}, "d", 18.0) == (18.0, "heartbeat")
    assert _planning_rtt(None, "d", 18.0) == (18.0, "heartbeat")


# --- Availability and contribution terms (S6.3) -----------------------------------------------------------------
def test_placement_prefers_the_node_more_likely_to_stay_idle():
    small = CATALOG["fixture-small"]
    likely = dev("night-desk", 8, 51, 5, availability=0.92, availability_basis="hour")
    unlikely = dev("hot-desk", 8, 51, 5, availability=0.15, availability_basis="hour")
    out = plan([unlikely, likely], small, POLICY)
    assert [s["device_id"] for s in out["stages"]] == ["night-desk"]
    scores = {s["device_id"]: s for s in out["scores"]}
    assert scores["night-desk"]["components"]["availability"] == 0.92
    assert scores["hot-desk"]["inputs"]["availability_basis"] == "hour"
    assert out["stages"][0]["availability"] == 0.92


def test_capacity_is_weighted_by_the_contribution_level():
    small = CATALOG["fixture-small"]
    full = dev("full", 8, 51, 5, contribution_level=1.0, contribution_reason="idle_ramp")
    half = dev("half", 8, 80, 5, contribution_level=0.5, contribution_reason="time_window")  # faster, but halved
    out = plan([half, full], small, POLICY)
    assert [s["device_id"] for s in out["stages"]] == ["full"]
    scores = {s["device_id"]: s for s in out["scores"]}
    assert scores["half"]["inputs"]["effective_bandwidth_gbps"] == 40.0
    assert scores["half"]["components"]["bandwidth"] == round(40 / 51, 4)
    alone = plan([half], small, POLICY)["stages"][0]
    assert alone["effective_bandwidth_gbps"] == 40.0 and alone["bandwidth_gbps"] == 80
    assert alone["est_compute_ms"] == pytest.approx(2 * plan([dev("x", 8, 80, 5)], small, POLICY)["stages"][0]
                                                    ["est_compute_ms"], rel=0.01)


def test_a_node_at_level_zero_is_filtered_with_the_governors_reason():
    out = plan([dev("mac", 64, 800, 1), dev("hp", 8, 51, 5, contribution_level=0.0, contribution_reason="policy")],
               CATALOG["fixture-small"], POLICY)
    assert {f["device_id"]: f["reason"] for f in out["filtered_out"]} == {"hp": "contribution level 0 (policy)"}


def test_without_a_predictor_or_level_the_terms_are_neutral():
    out = plan(REF, CATALOG["pilot-test-c"], POLICY)
    assert all(s["components"]["availability"] == 1.0 for s in out["scores"])
    assert all(s["inputs"]["contribution_level"] is None for s in out["scores"])


# --- Layers spread over the machines (D-45) ----------------------------------------------------------------------
SPREAD = PlacementPolicy(backend_digest="fake-runtime-0.1", require_all=True, local_device="coord")


def _layers(out):
    assert out["feasible"], out.get("reason")
    return {s["device_id"]: s["layers"][1] - s["layers"][0] for s in out["stages"]}


def test_layers_are_shared_by_what_each_machine_offers_and_the_server_takes_more():
    model = CATALOG["qwen2.5-0.5b-q8"]
    nodes = [dev("coord", 16, 25, 0)] + [dev(f"pc{i}", 8, 25 * (i + 1), 15) for i in range(3)]
    got = _layers(plan(nodes, model, SPREAD))
    assert sum(got.values()) == model.layers
    assert got["coord"] == max(got.values()) < model.layers / 2
    pcs = [got[f"pc{i}"] for i in range(3)]
    assert max(pcs) - min(pcs) <= 1  # equal budgets, equal shares: speed does not decide


def test_a_machine_at_a_reduced_level_gets_a_smaller_share():
    nodes = [dev("coord", 8, 25, 0), dev("full", 8, 25, 5, contribution_level=1.0),
             dev("half", 8, 25, 5, contribution_level=0.5)]
    got = _layers(plan(nodes, CATALOG["qwen2.5-0.5b-q8"], SPREAD))
    assert got["half"] < got["full"] and got["half"] >= 1


def test_a_small_machine_is_never_given_more_than_it_holds():
    model = CATALOG["pilot-test-c"]
    out = plan(REF, model, PlacementPolicy(backend_digest="fake-runtime-0.1", require_all=True))
    assert sum(_layers(out).values()) == model.layers
    assert all(s["margin_bytes"] >= 0 for s in out["stages"])


@pytest.mark.parametrize("reason, said", [("user_activity", "its owner is using it"), ("leaving", "about to stop")])
def test_a_machine_in_use_gets_no_layers(reason, said):
    """The yield rule takes such a node's work back at once (S8.2), so placing it there reloads for ever."""
    nodes = [dev("coord", 8, 25, 0), dev("busy", 8, 25, 5, contribution_level=0.02, contribution_reason=reason),
             dev("idle", 8, 25, 5, contribution_level=0.05, contribution_reason="idle_ramp")]
    out = plan(nodes, CATALOG["qwen2.5-0.5b-q8"], SPREAD)
    assert set(_layers(out)) == {"coord", "idle"}
    assert said in next(f["reason"] for f in out["filtered_out"] if f["device_id"] == "busy")


def _order(out):
    assert out["feasible"], out.get("reason")
    return [(s["device_id"], s["layers"]) for s in out["stages"]]


def test_a_changed_ping_does_not_move_layers():
    """Nodes keep their layers on disk; a new order would make each download others (120b on 2026-12-21: 22 GB)."""
    model = CATALOG["qwen2.5-0.5b-q8"]

    def nodes(*rtts):
        return [dev("coord", 16, 25, 0)] + [dev(f"pc{i}", 8, 25, rtt) for i, rtt in enumerate(rtts)]
    first = plan(nodes(4, 5, 6), model, SPREAD)
    ids = [s["device_id"] for s in first["stages"]]
    assert _order(plan(nodes(6, 5, 4), model, SPREAD)) != _order(first)  # what used to happen
    assert _order(plan(nodes(6, 5, 4), model, SPREAD, ids)) == _order(first)
    assert _order(plan(nodes(4, 5, 6), model, SPREAD, [])) == _order(first)


def test_machines_that_come_and_go_leave_the_others_in_order():
    model = CATALOG["qwen2.5-0.5b-q8"]
    nodes = [dev("coord", 16, 25, 0), dev("a", 8, 25, 9), dev("b", 8, 25, 3), dev("new", 8, 25, 1)]
    out = plan(nodes, model, SPREAD, ["b", "gone", "a", "coord"])
    assert [s["device_id"] for s in out["stages"]] == ["new", "b", "a", "coord"]
    assert out["stages"][-1]["holds_output_head"] and sum(_layers(out).values()) == model.layers


def test_priority_ranks_are_served_first_and_members_take_turns_within_a_rank():
    """S9.2, D-56: a higher rank goes first; within one rank, round-robin; limits count every rank."""
    q = FairQueue(per_member=3, group_limit=10)
    q.push("u1", "a1")
    q.push("u2", "b1")
    q.push("u1", "a2")
    q.push("gen", "g1", rank=1)
    q.push("sup", "s1", rank=2)
    q.push("gen2", "h1", rank=1)
    assert q.service_order() == ["s1", "g1", "h1", "a1", "b1", "a2"]
    assert q.position("s1") == 1 and q.position("a1") == 4
    assert q.pop() == ("sup", "s1")
    assert q.take("h1") and q.service_order() == ["g1", "a1", "b1", "a2"]
    assert q.member_of("a2") == "u1" and q.member_of("s1") is None
    q.push("u1", "a3", rank=1)  # a member whose level changed keeps one limit across ranks
    assert q.requests_of("u1") == ["a3", "a1", "a2"]
    with pytest.raises(QueueFull):
        q.push("u1", "a4")
    assert q.remove("g1") and q.remove("a3") and q.service_order() == ["a1", "b1", "a2"]
