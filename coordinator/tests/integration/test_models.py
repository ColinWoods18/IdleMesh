"""A group's own models (S7.5, D-10): the licence is shown and must be accepted, the file is checked, and its
placement spec comes from its own header."""
import hashlib
import http.server
import socket
import struct
import threading
import time

import pytest

from idlemesh_coord import gguf
from idlemesh_coord.api.app import create_app
from idlemesh_coord.config import Settings
from idlemesh_coord.models import SourceError, parse_source, spec_from_gguf


def _str(s: str) -> bytes:
    b = s.encode()
    return struct.pack("<Q", len(b)) + b


def tiny_gguf(license: str | None = "apache-2.0", layers: int = 2) -> bytes:
    """A valid GGUF header and tensor table for a two-layer model, with small F32 tensors."""
    kv = [("general.architecture", 8, _str("llama")), ("llama.block_count", 4, struct.pack("<I", layers)),
          ("llama.attention.head_count", 4, struct.pack("<I", 4)),
          ("llama.attention.head_count_kv", 4, struct.pack("<I", 2)),
          ("llama.embedding_length", 4, struct.pack("<I", 64)),
          ("llama.context_length", 4, struct.pack("<I", 2048))]
    if license:
        kv.append(("general.license", 8, _str(license)))
    tensors = [(f"blk.{i}.attn_q.weight", (64, 64)) for i in range(layers)] + [("output.weight", (64, 100)),
                                                                                ("token_embd.weight", (64, 100))]
    out = b"GGUF" + struct.pack("<IQQ", 3, len(tensors), len(kv))
    for k, t, v in kv:
        out += _str(k) + struct.pack("<I", t) + v
    offset = 0
    for name, shape in tensors:
        out += _str(name) + struct.pack("<I", len(shape)) + b"".join(struct.pack("<Q", d) for d in shape)
        out += struct.pack("<IQ", 0, offset)  # type 0 = F32
        offset += 4 * shape[0] * shape[1]
    out += bytes(-len(out) % 32)
    return out + bytes(offset)


@pytest.fixture
def model_dir(tmp_path):
    d = tmp_path / "models"
    d.mkdir()
    return d


@pytest.fixture
def app(tmp_path, runtime, model_dir):
    return create_app(Settings(db_path=str(tmp_path / "idlemesh.sqlite3"), model_dir=str(model_dir)), runtime)


@pytest.fixture
def web(tmp_path):
    """A loopback HTTP server standing in for Hugging Face."""
    root = tmp_path / "web"
    root.mkdir()

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(root), **k)

        def log_message(self, *a):
            pass
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield root, f"http://127.0.0.1:{port}"
    server.shutdown()


def _wait(user, gid, name, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        m = user.get(f"/api/v1/groups/{gid}/models/{name}").json()
        if m.get("state") in ("ready", "failed"):
            return m
        time.sleep(0.05)
    raise AssertionError(f"{name} did not finish")


def _add(user, gid, **kw):
    body = {"name": "tiny", "source": "local:tiny.gguf", "license": "apache-2.0", "accept_license": True} | kw
    return user.post(f"/api/v1/groups/{gid}/models", json=body)


def test_adding_needs_the_licence_accepted_and_nothing_is_fetched_before(client, group, app, web):
    alice, gid = group["alice"], group["group"]["group_id"]
    root, base = web
    (root / "tiny.gguf").write_bytes(tiny_gguf())
    r = _add(alice, gid, source=f"{base}/tiny.gguf", accept_license=False,
             license_url="https://www.apache.org/licenses/LICENSE-2.0")
    assert r.status_code == 409 and r.json()["error"]["code"] == "LICENSE_NOT_ACCEPTED"
    assert "apache-2.0" in r.json()["error"]["message"] and "LICENSE-2.0" in r.json()["error"]["message"]
    assert app.state.model_pulls == {} and not any(app.state.settings.model_dir and
                                                   __import__("pathlib").Path(app.state.settings.model_dir).iterdir())
    assert group["bob"].post(f"/api/v1/groups/{gid}/models", json={"name": "x", "source": "local:x.gguf",
                                                                   "license": "mit", "accept_license": True}
                             ).status_code == 403  # administrators only


def test_a_model_from_a_url_is_checked_recorded_audited_and_deployable(client, group, app, web, model_dir,
                                                                        reference_devices):
    alice, gid = group["alice"], group["group"]["group_id"]
    root, base = web
    blob = tiny_gguf()
    (root / "tiny.gguf").write_bytes(blob)
    r = _add(alice, gid, source=f"{base}/tiny.gguf", sha256=hashlib.sha256(blob).hexdigest())
    assert r.status_code == 202, r.text
    m = _wait(alice, gid, "tiny")
    assert m["state"] == "ready" and m["sha256"] == hashlib.sha256(blob).hexdigest() and m["size"] == len(blob)
    assert (model_dir / "tiny.gguf").read_bytes() == blob and not list(model_dir.glob(".*.part"))
    actions = [a["operation"] for a in app.state.store.all("SELECT operation FROM audit WHERE object_id = 'tiny'")]
    assert actions == ["model.license_accepted", "model.add"]
    assert _add(alice, gid, source=f"{base}/tiny.gguf").json()["error"]["code"] == "MODEL_EXISTS"

    dep = alice.post(f"/api/v1/groups/{gid}/deployment", json={"model": "tiny"})
    assert dep.status_code == 200, dep.text
    assert dep.json()["explanation"]["model"]["layers"] == 2
    rid = alice.post("/api/v1/requests", json={"model": "tiny", "visibility": "private", "max_output_tokens": 4,
                                               "messages": [{"role": "user", "content": "hi"}]})
    assert rid.status_code == 202, rid.text


def test_a_wrong_hash_or_a_different_declared_licence_keeps_nothing(client, group, app, web, model_dir):
    alice, gid = group["alice"], group["group"]["group_id"]
    root, base = web
    (root / "tiny.gguf").write_bytes(tiny_gguf())
    _add(alice, gid, source=f"{base}/tiny.gguf", sha256="0" * 64)
    m = _wait(alice, gid, "tiny")
    assert (m["state"], m["code"]) == ("failed", "MODEL_PULL_FAILED") and "SHA-256" in m["error"]
    (root / "other.gguf").write_bytes(tiny_gguf(license="llama3"))
    _add(alice, gid, name="other", source=f"{base}/other.gguf", license="apache-2.0")
    m = _wait(alice, gid, "other")
    assert (m["state"], m["code"]) == ("failed", "LICENSE_NOT_ACCEPTED") and "llama3" in m["error"]
    assert list(model_dir.iterdir()) == []
    assert app.state.store.one("SELECT COUNT(*) AS n FROM models")["n"] == 0


def test_a_file_already_on_the_coordinator_and_removal(client, group, app, model_dir):
    alice, gid = group["alice"], group["group"]["group_id"]
    (model_dir / "tiny.gguf").write_bytes(tiny_gguf())
    assert _add(alice, gid).status_code == 202
    assert _wait(alice, gid, "tiny")["state"] == "ready"
    names = {m["name"]: m["origin"] for m in alice.get(f"/api/v1/groups/{gid}/models").json()["models"]}
    assert names["tiny"] == "group" and names["qwen2.5-0.5b-q8"] == "catalog"
    assert alice.delete(f"/api/v1/groups/{gid}/models/tiny").status_code == 204
    assert "tiny" not in {m["name"] for m in alice.get(f"/api/v1/groups/{gid}/models").json()["models"]}


def test_sources():
    assert parse_source("hf.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF:qwen2.5-0.5b-instruct-q8_0.gguf").url == (
        "https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/qwen2.5-0.5b-instruct-q8_0.gguf")
    assert parse_source("local:m.gguf").kind == "local"
    assert parse_source("https://example.org/a/m.gguf").file == "m.gguf"
    for bad in ("http://example.org/m.gguf", "local:../m.gguf", "file:///etc/passwd", "https://example.org/m.bin",
                "hf.co/a/b"):
        with pytest.raises(SourceError):
            parse_source(bad)


def test_spec_from_a_header(tmp_path):
    p = tmp_path / "t.gguf"
    p.write_bytes(tiny_gguf())
    meta, tensors = gguf.read(p)
    s = spec_from_gguf("t", meta, tensors, 4096, "rev")
    assert (s.layers, s.bytes_per_layer, s.head_bytes) == (2, 4 * 64 * 64, 4 * 64 * 100)
    assert s.kv_bytes_per_token_per_layer == 2 * 2 * 16 * 2 and s.max_context_tokens == 2048
    assert (s.embedding_length, s.vocab_size) == (64, 100)  # per-token traffic sizes (D-41)
