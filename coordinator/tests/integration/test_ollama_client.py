"""The official Ollama Python client against the Ollama-compatible endpoints (S7.4).

The client is not a dependency of IdleMesh; this test runs only where it is installed
(`python -m pip install ollama`). It talks to the app in process, through the test client's transport.
"""
import pytest

ollama = pytest.importorskip("ollama")


@pytest.fixture
def oc(client, group, deployed):
    key = group["bob"].post("/api/v1/credentials", json={"name": "ollama"}).json()["secret"]
    return ollama.Client(host="http://testserver", headers={"Authorization": f"Bearer {key}"},
                         transport=client._transport)


def test_list_ps_and_show(oc):
    names = {m.model for m in oc.list().models}
    assert {"fixture-small:latest", "qwen2.5-0.5b-q8:latest"} <= names
    assert [m.model for m in oc.ps().models] == ["fixture-small:latest"]
    show = oc.show("qwen2.5-0.5b-q8")
    assert show.license == "apache-2.0" and show.modelinfo["block_count"] == 24


def test_chat_streaming_and_not(oc):
    parts = list(oc.chat(model="fixture-small", messages=[{"role": "user", "content": "hello"}], stream=True,
                         options={"num_predict": 6}))
    assert parts[-1].done and parts[-1].eval_count == 6 and parts[-1].done_reason == "length"
    assert "".join(p.message.content or "" for p in parts[:-1])
    out = oc.chat(model="fixture-small", messages=[{"role": "user", "content": "hi"}])
    assert out.done and out.message.role == "assistant" and out.message.content


def test_generate(oc):
    out = oc.generate(model="fixture-small", prompt="Why is the sky blue?", options={"num_predict": 5})
    assert out.done and out.response and out.eval_count == 5


def test_errors_reach_the_client_as_response_errors(client, deployed):
    with pytest.raises(ollama.ResponseError) as e:
        ollama.Client(host="http://testserver", transport=client._transport).list()  # no credential
    assert e.value.status_code == 401
