"""Long answers (D-47): the limits a request meets, hidden reasoning, and a reply left on a returning owner's machine."""
import asyncio
import json

import httpx
from test_replicas import MODEL, _events, app, own_model, tunnels  # noqa: F401 - fixtures
from test_yield import _ask, _owner, _setup, _until

from idlemesh_coord.api import ollama
from idlemesh_coord.runtime.base import Generation
from idlemesh_coord.runtime.llamacpp import stream_chat


def _post(user, **kw):
    return user.post("/api/v1/requests", json={"model": MODEL, "visibility": "private",
                                               "messages": [{"role": "user", "content": "hi"}], **kw})


def _stored(app, r):  # noqa: F811
    return app.state.store.one("SELECT max_output_tokens FROM requests WHERE id = ?",
                               (r.json()["request_id"],))["max_output_tokens"]


def test_the_output_limit_and_its_default(client, group, app, own_model, tunnels):  # noqa: F811
    alice, gid, _, _ = _setup(client, group, app, 1)
    s = app.state.settings
    s.max_context_tokens, s.max_output_tokens, s.default_output_tokens = 4000, 2000, 1500
    model = app.state.scheduler.group(gid).default().placement["model"]
    model["max_context_tokens"] = 4000
    r = _post(alice, max_output_tokens=2000)
    assert r.status_code == 202 and _stored(app, r) == 2000
    alice.post(f"/api/v1/requests/{r.json()['request_id']}/cancel")
    assert _post(alice, max_output_tokens=2001).status_code == 400
    r = _post(alice)
    assert r.status_code == 202 and _stored(app, r) == 1500
    alice.post(f"/api/v1/requests/{r.json()['request_id']}/cancel")

    model["max_context_tokens"] = 1000  # a model added with a smaller context: its own limit counts
    assert _post(alice, max_output_tokens=1200).json()["error"]["code"] == "CONTEXT_TOO_LONG"
    r = _post(alice)
    assert r.status_code == 202 and 900 < _stored(app, r) < 1000


def test_hidden_reasoning_comes_through_as_empty_pieces():
    lines = [{"choices": [{"delta": {"reasoning_content": "hm"}}]}, {"choices": [{"delta": {"content": "Hi"}}]},
             {"choices": [{"delta": {}, "finish_reason": "stop"}]}]
    text = "".join(f"data: {json.dumps(x)}\n\n" for x in lines)

    async def go():
        async with httpx.AsyncClient(base_url="http://x", transport=httpx.MockTransport(
                lambda r: httpx.Response(200, text=text))) as c:
            return [p async for p in stream_chat(c, [], 10, None, asyncio.Event(), Generation())]
    assert asyncio.run(go()) == ["", "Hi"]


def test_a_reply_reuses_the_conversation_unless_told_not_to():
    sent = []

    def answer(r):
        sent.append(json.loads(r.content)["cache_prompt"])
        return httpx.Response(200, text='data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n\n')

    async def go(**kw):
        async with httpx.AsyncClient(base_url="http://x", transport=httpx.MockTransport(answer)) as c:
            return [p async for p in stream_chat(c, [], 10, None, asyncio.Event(), Generation(), **kw)]
    asyncio.run(go())
    asyncio.run(go(reuse=False))
    assert sent == [True, False]


def test_hidden_reasoning_is_not_a_stall_and_shows_nothing(client, group, app, own_model, tunnels):  # noqa: F811
    alice, gid, _, _ = _setup(client, group, app, 1)
    sched = app.state.scheduler
    app.state.settings.stall_after_s = 0.3
    silences = []

    async def watchdog(*a):
        silences.append(a)
        return True
    sched.watchdog = watchdog

    async def thinking(deployment_id, messages, max_tokens, seed, cancel, result):
        for _ in range(12):
            await asyncio.sleep(0.1)
            yield ""
        yield "done"
        result.finish_reason = "stop"
    app.state.replica_runtime.generate_stream = thinking
    events = _events(alice, _ask(alice))
    assert [e["payload"]["text"] for e in events if e["type"] == "token"] == ["done"]
    assert events[-1]["payload"]["usage"]["completion_tokens"] == 1 and not silences


def test_a_reply_does_not_hold_a_returned_owners_machine(client, group, app, own_model, tunnels):  # noqa: F811
    alice, gid, nodes, deps = _setup(client, group, app, 1)
    app.state.settings.yield_finish_s = 0.5
    g = app.state.scheduler.group(gid)

    async def endless(deployment_id, messages, max_tokens, seed, cancel, result):
        while not cancel.is_set():
            await asyncio.sleep(0.05)
            yield "x"
    app.state.replica_runtime.generate_stream = endless
    rid = _ask(alice)
    assert _until(lambda: rid in g.serving)
    _owner(client, nodes[0], True, deps[0])
    assert _until(lambda: deps[0] not in g.deployments)
    assert _events(alice, rid)[-1]["type"] == "failed"  # nowhere else here; a split is re-planned without the node
    assert app.state.store.one("SELECT kind FROM departures WHERE deployment_id = ?", (deps[0],))["kind"] == "drained"


def test_a_silent_ollama_stream_is_kept_alive(client, group, app, own_model, tunnels, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ollama, "KEEPALIVE_S", 0.1)
    alice, _, _, _ = _setup(client, group, app, 1)

    async def slow(deployment_id, messages, max_tokens, seed, cancel, result):
        await asyncio.sleep(0.5)
        yield "hi"
        result.finish_reason = "stop"
    app.state.replica_runtime.generate_stream = slow
    key = alice.post("/api/v1/credentials", json={"name": "t"}).json()["secret"]
    r = client.post("/api/chat", json={"model": MODEL, "messages": [{"role": "user", "content": "x"}]},
                    headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 200, (r.text, key)
    out = [json.loads(x) for x in r.text.splitlines()]
    assert sum(not x["done"] for x in out) >= 3 and "".join(x["message"]["content"] for x in out) == "hi"


def test_a_plan_records_the_context_its_memory_was_reserved_for(client, group, app, own_model, tunnels):  # noqa: F811
    """llama-server takes its context from the plan; left out, it silently fell back to 4096 (2026-12-10)."""
    from idlemesh_coord.api.replicas import model_entry
    _, gid, nodes, deps = _setup(client, group, app, 1)
    want = model_entry(app, gid, MODEL)[0].max_context_tokens
    placement = app.state.scheduler.group(gid).default().placement
    assert placement["model"]["max_context_tokens"] == want
    assert _owner(client, nodes[0], False, deps[0])["assignment"]["replica"]["ctx"] == want * placement["slots"]


def test_only_a_listed_model_gets_a_temperature(client, group, app, own_model, tunnels, monkeypatch):  # noqa: F811
    from idlemesh_coord.config import Settings
    monkeypatch.setenv("IDLEMESH_MODEL_TEMPERATURES", "gpt-oss-*=1.8")
    s = Settings()
    assert s.temperature_of("gpt-oss-120b") == 1.8 and s.temperature_of("qwen2.5-7b-q4km") == 0

    alice, _, _, _ = _setup(client, group, app, 1)
    seen = []

    async def gen(deployment_id, messages, max_tokens, seed, cancel, result, temperature=0):
        seen.append(temperature)
        yield "hi"
        result.finish_reason = "stop"
    app.state.replica_runtime.generate_stream = gen
    for temps in ({}, {MODEL: 1.8}):
        app.state.settings.model_temperatures = temps
        assert _events(alice, _ask(alice))[-1]["type"] == "completed"
    assert seen == [0, 1.8]
