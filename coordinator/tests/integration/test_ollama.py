"""Ollama-compatible endpoints (S7.4), against Ollama's wire format: NDJSON streams, "done" objects with
nanosecond durations, ":latest" tags, and /api/pull refusing anything nobody accepted (D-10)."""
import json

import pytest


@pytest.fixture
def key(group):
    return group["bob"].post("/api/v1/credentials", json={"name": "ollama"}).json()["secret"]


def _h(key):
    return {"Authorization": f"Bearer {key}"}


def _lines(r):
    return [json.loads(line) for line in r.text.splitlines() if line.strip()]


def test_version_tags_ps_and_show(client, group, deployed, key):
    assert client.get("/api/version").json()["version"]  # asked before anything else; no credential needed
    assert client.get("/api/tags").status_code == 401
    assert group["alice"].get("/api/tags").status_code == 401  # a session is not an application credential
    tags = client.get("/api/tags", headers=_h(key)).json()["models"]
    names = {m["name"] for m in tags}
    assert {"fixture-small:latest", "qwen2.5-0.5b-q8:latest"} <= names
    assert all(m["details"]["format"] == "gguf" for m in tags)
    assert [m["name"] for m in client.get("/api/ps", headers=_h(key)).json()["models"]] == ["fixture-small:latest"]
    show = client.post("/api/show", json={"model": "qwen2.5-0.5b-q8"}, headers=_h(key)).json()
    assert show["license"] == "apache-2.0" and show["model_info"]["block_count"] == 24
    assert client.post("/api/show", json={"model": "nope"}, headers=_h(key)).status_code == 404


def test_chat_streams_ndjson_and_ends_with_the_counts(client, deployed, key):
    r = client.post("/api/chat", headers=_h(key), json={
        "model": "fixture-small:latest", "messages": [{"role": "user", "content": "hello"}],
        "options": {"num_predict": 6}})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    lines = _lines(r)
    assert all(not x["done"] for x in lines[:-1]) and lines[-1]["done"] is True
    text = "".join(x["message"]["content"] for x in lines[:-1])
    assert text and all(x["message"]["role"] == "assistant" for x in lines)
    last = lines[-1]
    assert last["eval_count"] == 6 and last["done_reason"] == "length"
    assert last["total_duration"] > 0 and last["prompt_eval_count"] > 0 and last["created_at"].endswith("Z")


def test_chat_and_generate_without_streaming(client, deployed, key):
    out = client.post("/api/chat", headers=_h(key), json={
        "model": "fixture-small", "stream": False, "messages": [{"role": "user", "content": "hi"}]}).json()
    assert out["done"] and out["message"]["content"] and out["eval_count"] > 0
    gen = client.post("/api/generate", headers=_h(key), json={
        "model": "fixture-small", "prompt": "Why is the sky blue?", "system": "Be brief.", "stream": False,
        "options": {"num_predict": 5}}).json()
    assert gen["done"] and gen["response"] and gen["eval_count"] == 5
    streamed = _lines(client.post("/api/generate", headers=_h(key), json={
        "model": "fixture-small", "prompt": "count", "options": {"num_predict": 3}}))
    assert "".join(x.get("response", "") for x in streamed) and streamed[-1]["done"]
    # An empty prompt only loads the model, as in Ollama.
    assert client.post("/api/generate", headers=_h(key), json={"model": "fixture-small", "prompt": ""}
                       ).json()["done_reason"] == "load"


def test_unsupported_and_unknown_inputs_are_refused(client, deployed, key):
    for body in ({"model": "fixture-small", "messages": [{"role": "user", "content": "x", "images": ["aGk="]}]},
                 {"model": "fixture-small", "messages": [{"role": "user", "content": "x"}], "format": "json"},
                 {"model": "fixture-small", "messages": [{"role": "user", "content": "x"}],
                  "tools": [{"type": "function", "function": {"name": "f"}}]}):
        r = client.post("/api/chat", headers=_h(key), json=body)
        assert r.status_code == 400 and r.json()["error"]["code"] == "UNSUPPORTED_FIELD"
    # Empty values ask for nothing (the official client sends "tools": [] on every chat).
    assert client.post("/api/chat", headers=_h(key), json={
        "model": "fixture-small", "stream": False, "messages": [{"role": "user", "content": "x"}], "tools": [],
        "format": "", "images": None}).status_code == 200
    r = client.post("/api/chat", headers=_h(key), json={"model": "qwen2.5-0.5b-q8",
                                                        "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 503 and r.json()["error"]["code"] == "MODEL_UNAVAILABLE"  # known, not deployed


def test_pull_never_fetches_what_nobody_accepted(client, group, app, deployed, key):
    assert _lines(client.post("/api/pull", headers=_h(key), json={"model": "fixture-small"})) == [{"status": "success"}]
    assert client.post("/api/pull", headers=_h(key), json={"model": "qwen2.5-0.5b-q8", "stream": False}
                       ).json() == {"status": "success"}
    r = client.post("/api/pull", headers=_h(key), json={"model": "llama3:8b"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "LICENSE_NOT_ACCEPTED"
    assert "accept_license" in r.json()["error"]["message"]

    # An add an administrator started (and accepted) can be followed from an Ollama client.
    gid = group["group"]["group_id"]
    app.state.model_pulls[(gid, "mine")] = {"state": "ready", "bytes_done": 10, "bytes_total": 10,
                                            "source": "local:m.gguf", "license": "mit"}
    assert client.post("/api/pull", headers=_h(key), json={"model": "mine", "stream": False}
                       ).json() == {"status": "success"}
    app.state.model_pulls[(gid, "broken")] = {"state": "failed", "error": "source answered 404", "bytes_done": 0,
                                              "source": "x", "license": "mit"}
    lines = _lines(client.post("/api/pull", headers=_h(key), json={"model": "broken"}))
    assert lines == [{"error": "source answered 404"}]
