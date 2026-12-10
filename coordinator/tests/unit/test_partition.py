"""partition.py: per-tensor hashes with a cache in the data folder, and per-device prefetch manifests (FR 30)."""
import hashlib
import json

import pytest

from idlemesh_coord import partition

DATA = bytes(range(256)) * 64  # 16 KiB of known bytes


def _tensor(name, offset, nbytes, rpc_cached=True):
    return {"name": name, "offset": offset, "nbytes": nbytes, "rpc_cached": rpc_cached}


@pytest.fixture
def model(tmp_path):
    p = tmp_path / "models" / "m.gguf"
    p.parent.mkdir()
    p.write_bytes(DATA)
    return p


@pytest.fixture
def cache(tmp_path):
    return tmp_path / "data" / "tensor-hashes"  # not created yet: the first write makes it


def test_hashes_cover_exactly_the_byte_range(model, cache):
    t = [_tensor("a", 0, 100), _tensor("b", 1000, 5000)]
    h = partition.tensor_hashes(model, "file-hash", t, cache)
    assert h == {"0:100": hashlib.sha256(DATA[:100]).hexdigest(),
                 "1000:5000": hashlib.sha256(DATA[1000:6000]).hexdigest()}


def test_cache_is_reused_and_kept_per_file_hash(model, cache):
    t = [_tensor("a", 0, 100)]
    partition.tensor_hashes(model, "v1", t, cache)
    side = partition.cache_file(cache, "v1")
    stored = json.loads(side.read_text())
    assert stored["file_sha256"] == "v1" and "0:100" in stored["tensors"]
    # A planted value proves a second call reads the cache instead of rehashing.
    stored["tensors"]["0:100"] = "cached"
    side.write_text(json.dumps(stored))
    assert partition.tensor_hashes(model, "v1", t, cache)["0:100"] == "cached"
    # A different file hash has its own cache: hashed afresh, and v1's is untouched.
    assert partition.tensor_hashes(model, "v2", t, cache)["0:100"] == hashlib.sha256(DATA[:100]).hexdigest()
    assert json.loads(side.read_text())["tensors"]["0:100"] == "cached"


def test_corrupt_cache_is_ignored_and_rewritten(model, cache):
    side = partition.cache_file(cache, "v1")
    side.parent.mkdir(parents=True)
    side.write_text("{not json")
    want = hashlib.sha256(DATA[:10]).hexdigest()
    assert partition.tensor_hashes(model, "v1", [_tensor("a", 0, 10)], cache)["0:10"] == want
    assert json.loads(side.read_text())["tensors"]["0:10"] == want


def test_read_only_model_folder_still_gets_a_cache(model, cache):
    """Nothing is written beside the model (a shared disk, a container's :ro mount)."""
    before = sorted(model.parent.iterdir())
    partition.tensor_hashes(model, "v1", [_tensor("a", 0, 10)], cache)
    assert sorted(model.parent.iterdir()) == before
    assert partition.cache_file(cache, "v1").exists()
    assert not [p for p in cache.iterdir() if p.suffix == ".tmp"]  # the temporary file was renamed into place


def test_hash_that_cannot_name_a_file_is_refused(model, cache):
    with pytest.raises(ValueError, match="cannot name a cache file"):
        partition.tensor_hashes(model, "../escape", [_tensor("a", 0, 10)], cache)


def test_range_past_the_end_of_the_file_is_an_error(model, cache):
    with pytest.raises(ValueError, match="ends inside tensor big"):
        partition.tensor_hashes(model, "v1", [_tensor("big", len(DATA) - 10, 100)], cache)


class _Runtime:
    def __init__(self, path, per_stage):
        self.path, self.per_stage = path, per_stage

    def model_path(self, name, pinned=None):
        return self.path

    def stage_tensors(self, name, stages, pinned=None):
        return self.per_stage


def test_manifest_lists_only_cacheable_tensors_per_device(model, cache):
    per_stage = [[_tensor("tok_embd", 0, 4000), _tensor("norm", 4000, 64, rpc_cached=False)],
                 [_tensor("blk.1", 4064, 8000), _tensor("output", 12064, 4000)]]
    stages = [{"device_id": "dev_a"}, {"device_id": "dev_b"}]
    meta = {"sha256": "file-hash", "license": "apache-2.0"}
    out = partition.build(_Runtime(model, per_stage), "m", meta, stages, "https://example.invalid/m.gguf", cache)
    a, b = out["dev_a"], out["dev_b"]
    assert [t["name"] for t in a["tensors"]] == ["tok_embd"]
    assert a["bytes_prefetch"] == 4000 and a["bytes_stage"] == 4064  # the small norm still travels over RPC
    assert [t["name"] for t in b["tensors"]] == ["blk.1", "output"] and b["bytes_prefetch"] == b["bytes_stage"]
    assert b["tensors"][0]["sha256"] == hashlib.sha256(DATA[4064:12064]).hexdigest()
    assert a["license"] == "apache-2.0" and a["file_sha256"] == "file-hash" and a["model"] == "m"
