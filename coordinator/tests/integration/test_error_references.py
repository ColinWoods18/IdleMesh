"""User-facing error references (S9.4): every error a person sees carries a short reference, and support finds the
request, its trace and its log lines from that reference alone."""
import json
import logging
import re

import pytest
from test_api import ask, run

from idlemesh_coord import obs
from idlemesh_coord.api import errors

REF = re.compile(r"^IM-[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$")
SECRET = "my private essay text 4417"


@pytest.fixture
def log_file(tmp_path, monkeypatch):
    """The coordinator's JSON log written to a file, as on a site (setup_logging would drop pytest's handlers)."""
    path = tmp_path / "coordinator.log"
    h = logging.FileHandler(path, encoding="utf-8")
    h.setFormatter(obs.JsonFormatter())
    root = logging.getLogger()
    old = root.level
    root.addHandler(h)
    root.setLevel(logging.INFO)
    monkeypatch.setitem(obs.LOG_FILES, "file", str(path))
    monkeypatch.setitem(obs.LOG_FILES, "backups", 0)
    yield path
    root.removeHandler(h)
    root.setLevel(old)
    h.close()


def _lookup(user, ref):
    return user.get(f"/api/v1/support/references/{ref}")


def test_references_are_short_and_forgiving_when_typed():
    refs = {errors.new_reference() for _ in range(2000)}
    assert len(refs) == 2000 and all(REF.match(r) for r in refs)
    r = errors.new_reference()
    assert errors.normalize_reference(r.lower().replace("-", "")) == r
    assert errors.normalize_reference("im-0o1l-abcd") == "IM-0011-ABCD"
    assert errors.normalize_reference("IM-1234") is None and errors.normalize_reference("IM-UUUU-UUUU") is None


def test_an_http_error_has_a_reference_that_leads_to_its_trace_and_log_lines(client, group, log_file):
    alice, gid = group["alice"], group["group"]["group_id"]
    r = alice.post("/api/v1/requests", json={"model": "no-such-model", "messages": []})
    assert r.status_code >= 400
    ref = r.json()["error"]["reference"]
    assert REF.match(ref)
    found = _lookup(alice, ref.lower().replace("-", ""))  # typed loosely by the person quoting it
    assert found.status_code == 200, found.text
    f = found.json()
    assert (f["reference"], f["code"], f["status"]) == (ref, r.json()["error"]["code"], r.status_code)
    assert f["trace_id"] == r.headers["x-trace-id"] and f["member_id"] == alice.member_id
    assert f["path"] == "/api/v1/requests" and f["log_file"] is True
    lines = f["log_lines"]
    assert lines and all(ln["trace_id"] == f["trace_id"] for ln in lines)
    assert any(ln.get("fields", {}).get("reference") == ref for ln in lines)  # the access line names it too


def test_a_failed_reply_has_one_reference_in_its_event_row_and_lookup(client, group, deployed, runtime, log_file):
    alice = group["alice"]
    runtime.fail_after_tokens = 3
    admitted, events = run(alice, ask(SECRET))
    failed = events[-1]
    assert failed["type"] == "failed" and failed["payload"]["code"] == "WORKER_LOST"
    ref = failed["payload"]["reference"]
    assert REF.match(ref)
    status = alice.get(f"/api/v1/requests/{admitted['request_id']}").json()
    assert status["error_reference"] == ref and status["error_code"] == "WORKER_LOST"
    f = _lookup(alice, ref).json()
    assert f["request_id"] == admitted["request_id"] and f["request"]["status"] == "failed"
    assert any(ln.get("request_id") == admitted["request_id"] and "request failed" in ln["message"]
               for ln in f["log_lines"])
    # Only IDs and codes are kept: never the text the person sent.
    row = client.app.state.store.one("SELECT * FROM error_refs WHERE reference = ?", (ref,))
    assert SECRET not in json.dumps(dict(row)) and SECRET not in json.dumps(f)


def test_openai_and_ollama_clients_see_the_same_reference(client, group, deployed, runtime):
    key = group["bob"].post("/api/v1/credentials", json={"name": "refs"}).json()["secret"]
    auth = {"Authorization": f"Bearer {key}"}
    runtime.fail_after_tokens = 2
    body = {"model": "fixture-small", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 16}
    r = client.post("/v1/chat/completions", json=body, headers=auth)
    assert r.status_code >= 500 and REF.match(r.json()["error"]["reference"])
    with client.stream("POST", "/v1/chat/completions", json={**body, "stream": True}, headers=auth) as s:
        last = [json.loads(ln[6:]) for ln in s.iter_lines() if ln.startswith("data: {")][-1]
    assert REF.match(last["error"]["reference"])
    lines = [json.loads(ln) for ln in client.post("/api/chat", headers=auth, json={
        "model": "fixture-small:latest", "messages": [{"role": "user", "content": "hi"}]}).text.splitlines() if ln]
    assert REF.match(lines[-1]["reference"])
    # Each reference is the one the request recorded, not a second one made for the response.
    rows = client.app.state.store.all("SELECT reference, request_id FROM error_refs WHERE code = 'WORKER_LOST'")
    assert len(rows) == 3 and all(r["request_id"] for r in rows)


def test_an_unexpected_crash_quotes_its_reference(client, group, monkeypatch):
    from idlemesh_coord.api import support

    async def boom(*a, **kw):
        raise RuntimeError("bug")
    monkeypatch.setattr(support, "run_in_threadpool", boom)
    alice = group["alice"]
    r = alice.post("/api/v1/requests", json={"model": "no-such-model", "messages": []})
    crashed = alice.get(f"/api/v1/support/references/{r.json()['error']['reference']}")
    assert crashed.status_code == 500
    err = crashed.json()["error"]
    assert err["code"] == "INTERNAL" and REF.match(err["reference"]) and err["reference"] in err["message"]


def test_only_administrators_of_its_group_look_a_reference_up(client, group):
    alice, bob = group["alice"], group["bob"]
    ref = bob.post("/api/v1/requests", json={"model": "no-such-model", "messages": []}).json()["error"]["reference"]
    assert _lookup(bob, ref).status_code == 403
    assert _lookup(alice, ref).status_code == 200
    with client.app.state.store.tx() as c:
        c.execute("UPDATE error_refs SET group_id = 'grp_other' WHERE reference = ?", (ref,))
    assert _lookup(alice, ref).status_code == 404
    assert _lookup(alice, "IM-0000-0000").status_code == 404 and _lookup(alice, "not-a-ref").status_code == 404


def test_references_follow_telemetry_retention(client, group):
    from idlemesh_coord import telemetry
    alice = group["alice"]
    alice.post("/api/v1/requests", json={"model": "no-such-model", "messages": []})
    store = client.app.state.store
    with store.tx() as c:
        c.execute("UPDATE error_refs SET ts = '2000-01-01T00:00:00+00:00'")
    telemetry.prune(store, 30)
    assert store.one("SELECT COUNT(*) AS n FROM error_refs WHERE ts < '2001'")["n"] == 0
