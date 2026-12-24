"""Scheduled benchmark canaries (S8.6): golden prompts on every ready deployment, a reference per setup, and a
regression when an answer is wrong or the speed drops; a right answer in other words is drift, recorded only (D-52)."""
import logging
import threading
import time

import pytest
from test_replicas import MODEL, BLOB, Tunnels, _nodes, _serve, own_model  # noqa: F401 - fixtures

from idlemesh_coord.api import canary
from idlemesh_coord.api.app import create_app
from idlemesh_coord.config import Settings
from idlemesh_coord.runtime.fake import FakeRuntime

PROMPTS = len(canary.GOLDEN)
ANSWERS = {"count": ", ".join(canary.NUMBER_WORDS), "capital": "Paris is the capital of France.",
           "code": "def square(x):\n    return x * x"}


def answering(rt, answers=ANSWERS):
    """The fake runtime only simulates text: give each golden prompt `answers[id]`, at the fake's own pace."""
    orig = rt.generate_stream
    ids = {p["messages"][-1]["content"]: p["id"] for p in canary.GOLDEN}

    async def gen(deployment_id, messages, *args, **kw):
        pid = ids.get(messages[-1]["content"])
        words = answers[pid].split(" ") if pid else None
        i = 0
        async for piece in orig(deployment_id, messages, *args, **kw):
            if words is None:
                yield piece
            elif i < len(words):
                yield (" " if i else "") + words[i]
                i += 1
        if words is not None and i < len(words):
            yield " " + " ".join(words[i:])
    rt.generate_stream = gen
    return orig


@pytest.fixture
def app(tmp_path, runtime):
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "tiny.gguf").write_bytes(BLOB)
    a = create_app(Settings(db_path=str(tmp_path / "idlemesh.sqlite3"), model_dir=str(tmp_path / "models"),
                            canary_wait_s=0.5), runtime, replica_runtime=FakeRuntime(0.005))
    a.state.net_probe["next_sweep"] = float("inf")
    return a


@pytest.fixture
def tunnels(app):
    t = Tunnels(app.state.tunnels)
    app.state.tunnels = t
    return t


@pytest.fixture
def served(client, group, app, own_model, tunnels):
    alice, gid = group["alice"], group["group"]["group_id"]
    nodes = _nodes(client, group, n=1)
    assert alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": MODEL}).status_code == 202
    _serve(client, app, nodes)
    answering(app.state.scheduler.replica_runtime)
    return gid


def _run(alice, gid):
    r = alice.post(f"/api/v1/groups/{gid}/canaries/run")
    assert r.status_code == 200, r.text
    return r.json()["runs"]


def test_the_first_run_is_the_reference_and_the_next_one_matches(group, served):
    alice, gid = group["alice"], served
    first = _run(alice, gid)
    assert len(first) == PROMPTS and {r["outcome"] for r in first} == {"reference"}
    second = _run(alice, gid)
    assert {r["outcome"] for r in second} == {"ok"} and all(r["matches"] == 1 for r in second)
    assert all(r["tokens"] > 0 and r["tokens_per_s"] > 0 and r["ttft_ms"] is not None for r in second)
    latest = alice.get("/api/v1/metrics/canaries").json()
    assert len(latest) == PROMPTS and {r["outcome"] for r in latest} == {"ok"} and latest[0]["nodes"] == "Lab 1"


def test_a_canary_never_reuses_a_conversation(group, served, app):
    rt, seen = app.state.scheduler.replica_runtime, []
    orig = rt.generate_stream

    async def watch(*args, **kw):
        seen.append(kw)
        async for piece in orig(*args, **kw):
            yield piece
    rt.generate_stream = watch
    _run(group["alice"], served)
    assert seen == [{"reuse": False}] * PROMPTS


def _regressions(app):
    seen = []
    app.state.on_canary_regression = lambda g, row, why: seen.append((g, row["outcome"], why))
    return seen


def test_a_right_answer_in_other_words_is_drift_and_raises_nothing(group, served, app, caplog):
    """gpt-oss-120b gave three right answers to `code` in three days, each greedy, on the same nodes (D-52)."""
    alice, gid = group["alice"], served
    _run(alice, gid)
    answering(app.state.scheduler.replica_runtime, {k: v + " Hope this helps." for k, v in ANSWERS.items()})
    seen = _regressions(app)
    with caplog.at_level(logging.INFO, logger="idlemesh_coord.canary"):
        runs = _run(alice, gid)
    assert {r["outcome"] for r in runs} == {"drift"} and all(r["matches"] == 0 for r in runs)
    assert "Hope this helps" in runs[0]["output"]  # kept for diagnosis (synthetic prompts only)
    assert seen == [] and alice.get(f"/api/v1/groups/{gid}/alerts").json()["alerts"] == []
    assert not any(getattr(r, "error_code", None) == "CANARY_REGRESSION" for r in caplog.records)
    assert any("still right" in r.getMessage() for r in caplog.records)
    # After a deliberate change, an administrator resets the references and the next run is the new one.
    assert alice.delete(f"/api/v1/groups/{gid}/canaries/references").json()["removed"] == PROMPTS
    assert {r["outcome"] for r in _run(alice, gid)} == {"reference"}
    assert {r["outcome"] for r in _run(alice, gid)} == {"ok"}


def test_a_wrong_answer_raises_a_regression_and_keeps_its_text(group, served, app, caplog):
    alice, gid = group["alice"], served
    _run(alice, gid)
    answering(app.state.scheduler.replica_runtime, {"count": "one, two, three, five", "capital": "Lyon.",
                                                    "code": "square = lambda x: x * x"})
    seen = _regressions(app)
    with caplog.at_level(logging.WARNING, logger="idlemesh_coord.canary"):
        runs = _run(alice, gid)
    assert {r["outcome"] for r in runs} == {"wrong"}
    assert [r["output"] for r in runs] == ["one, two, three, five", "Lyon.", "square = lambda x: x * x"]
    assert len(seen) == PROMPTS and seen[0][0] == gid and "wrong or empty answer to prompt count" in seen[0][2]
    assert any(getattr(r, "error_code", None) == "CANARY_REGRESSION" for r in caplog.records)


def test_an_empty_answer_is_wrong_and_never_becomes_the_reference(group, served, app):
    """A reasoning model that spends the whole budget thinking shows nothing: that once passed as a match."""
    alice, gid = group["alice"], served
    rt = app.state.scheduler.replica_runtime

    async def silent(*args, **kw):
        if False:
            yield ""
    rt.generate_stream = silent
    assert {r["outcome"] for r in _run(alice, gid)} == {"wrong"}
    assert app.state.store.one("SELECT COUNT(*) AS n FROM canary_refs")["n"] == 0
    answering(rt)
    assert {r["outcome"] for r in _run(alice, gid)} == {"reference"}


def test_a_stored_reference_that_fails_its_check_is_replaced(group, served, app):
    """References taken before the checks existed (an empty `capital`, a cut-off `count`) start afresh."""
    alice, gid = group["alice"], served
    _run(alice, gid)
    with app.state.store.tx() as c:
        c.execute("UPDATE canary_refs SET output = '', output_hash = 'x' WHERE prompt_id = 'capital'")
    runs = {r["prompt_id"]: r["outcome"] for r in _run(alice, gid)}
    assert runs == {"count": "ok", "capital": "reference", "code": "ok"}


@pytest.mark.parametrize("prompt_id, text, right", [
    ("count", "One, two, three, four, five, six, seven, eight, nine, ten, eleven, twelve, thirteen, fourteen,"
              " fifteen, sixteen, seventeen, eighteen, nineteen, twenty.", True),
    ("count", "one, two, three, four, five, six, seven, eight, nine, ten", False),
    ("count", "twenty, nineteen, eighteen, seventeen, sixteen, fifteen, fourteen, thirteen, twelve, eleven, ten,"
              " nine, eight, seven, six, five, four, three, two, one", False),
    ("capital", "Paris is the capital of France.", True), ("capital", "", False), ("capital", "Lyon.", False),
    ("code", "```python\ndef square(x):\n    return x * x\n```", True), ("code", "def square(x):", False),
    ("code", "square = lambda x: x ** 2  # return it", False),
])
def test_each_golden_prompt_checks_its_answer(prompt_id, text, right):
    [prompt] = [p for p in canary.GOLDEN if p["id"] == prompt_id]
    assert prompt["check"](text) is right


def test_a_slower_deployment_is_flagged_once_there_is_a_baseline(group, served, app):
    alice, gid = group["alice"], served
    for _ in range(3):  # the reference plus two good runs: canary_min_runs
        assert {r["outcome"] for r in _run(alice, gid)} <= {"reference", "ok"}
    app.state.scheduler.replica_runtime.token_delay_s = 0.06
    runs = _run(alice, gid)
    assert {r["outcome"] for r in runs} == {"slow"}
    r = runs[0]
    assert r["tokens_per_s"] < 0.7 * r["baseline_tokens_per_s"]


def test_a_busy_deployment_is_skipped_and_its_request_is_untouched(group, served, app):
    alice, gid = group["alice"], served
    app.state.scheduler.replica_runtime.token_delay_s = 0.1  # the reply outlasts the canary's 0.5 s wait
    rid = alice.post("/api/v1/requests", json={"model": MODEL, "visibility": "private", "max_output_tokens": 400,
                                               "messages": [{"role": "user", "content": "long"}]}).json()["request_id"]
    deadline = time.time() + 5
    while not app.state.scheduler.group(gid).serving.get(rid) and time.time() < deadline:
        time.sleep(0.01)
    assert {r["outcome"] for r in _run(alice, gid)} == {"skipped"}
    events = alice.get(f"/api/v1/requests/{rid}/events")
    assert '"completed"' in events.text


def test_a_running_canary_holds_its_slot(group, served, app):
    """While a canary generates, a student's request waits for the slot instead of sharing the batch."""
    alice, gid = group["alice"], served
    app.state.scheduler.replica_runtime.token_delay_s = 0.02
    t = threading.Thread(target=_run, args=(alice, gid))
    t.start()
    dep = next(iter(app.state.scheduler.group(gid).deployments.values()))
    deadline = time.time() + 5
    while not any(r.startswith("canary_") for r in dep.running) and time.time() < deadline:
        time.sleep(0.005)
    assert not dep.free()
    t.join(30)
    assert dep.free() and not dep.running


def test_only_administrators_run_or_reset_canaries(group, served):
    bob, gid = group["bob"], served
    assert bob.post(f"/api/v1/groups/{gid}/canaries/run").status_code == 403
    assert bob.delete(f"/api/v1/groups/{gid}/canaries/references").status_code == 403
    assert bob.get("/api/v1/metrics/canaries").status_code == 403


def test_the_schedule_starts_a_pass_when_due(group, served, app):
    """The liveness monitor starts a pass once one is due, and schedules the next."""
    app.state.canary["next_run"] = 0
    deadline = time.time() + 15
    while app.state.store.one("SELECT COUNT(*) AS n FROM canary_runs")["n"] < PROMPTS and time.time() < deadline:
        time.sleep(0.1)
    assert app.state.store.one("SELECT COUNT(*) AS n FROM canary_runs")["n"] == PROMPTS
    assert app.state.canary["next_run"] > time.monotonic() + 3000  # canary_every_s, an hour by default


def test_a_wrong_answer_becomes_an_alert_for_the_administrator(group, served, app):
    alice, gid = group["alice"], served
    _run(alice, gid)
    rt = app.state.scheduler.replica_runtime
    orig = answering(rt, {k: "I am not sure." for k in ANSWERS})
    _run(alice, gid)
    [a] = alice.get(f"/api/v1/groups/{gid}/alerts").json()["alerts"]
    assert a["kind"] == "canary_regression" and a["count"] == PROMPTS and "wrong" in a["message"]
    rt.generate_stream = orig  # back to normal: the next pass matches, and the rule check resolves it
    _run(alice, gid)
    from idlemesh_coord.api import alerts
    alerts.evaluate(app)
    assert alice.get(f"/api/v1/groups/{gid}/alerts").json()["alerts"] == []
