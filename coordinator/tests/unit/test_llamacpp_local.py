"""The coordinator's own machine's stage in the llama.cpp runtime (D-42): which backend serves it."""
import pytest

from idlemesh_coord.runtime.llamacpp import LlamaCppRuntime


def test_local_backend_defaults_to_metal_and_takes_rpc_or_a_device_name(monkeypatch, tmp_path):
    monkeypatch.setenv("IDLEMESH_LLAMACPP_BIN", str(tmp_path))
    monkeypatch.setenv("IDLEMESH_MODEL_DIR", str(tmp_path))
    monkeypatch.setenv("IDLEMESH_LLAMACPP_LOCAL_DEVICE", "coord")
    assert LlamaCppRuntime.from_env().local_backend == "MTL0"
    monkeypatch.setenv("IDLEMESH_LLAMACPP_LOCAL_BACKEND", "rpc")
    assert LlamaCppRuntime.from_env().local_backend == "rpc"
    assert LlamaCppRuntime(str(tmp_path), str(tmp_path), "coord", {}, local_backend="CUDA0").local_backend == "CUDA0"


def test_local_backend_that_is_not_a_device_name_is_refused(tmp_path):
    with pytest.raises(ValueError, match="llama.cpp device name"):
        LlamaCppRuntime(str(tmp_path), str(tmp_path), "coord", {}, local_backend="MTL0,RPC0")


def test_a_group_model_is_found_from_the_pin_the_plan_carries(tmp_path):
    """A split of a model a group added (S7.5) is not in the built-in catalog: the plan carries its file and hash
    (2026-12-09, Qwen2.5-7B was refused with "has no pinned model file")."""
    import hashlib

    from idlemesh_coord.runtime.base import RuntimeFailure
    f = tmp_path / "own.gguf"
    f.write_bytes(b"GGUF test bytes")
    pin = {"file": "own.gguf", "sha256": hashlib.sha256(f.read_bytes()).hexdigest()}
    rt = LlamaCppRuntime(str(tmp_path), str(tmp_path), "coord", {})
    with pytest.raises(RuntimeFailure, match="no pinned model file"):
        rt._model_path("own-model")
    assert rt._model_path("own-model", pin) == f
    with pytest.raises(RuntimeFailure) as e:
        rt._model_path("own-model", {**pin, "sha256": "0" * 64})
    assert e.value.code == "MODEL_HASH_MISMATCH"


def test_the_load_limit_grows_with_the_weights_sent_to_other_machines():
    from idlemesh_coord.runtime.llamacpp import load_limit_s
    assert load_limit_s(0) == 120
    assert load_limit_s(3 * 10**9) >= 1500  # a 7B spread over three machines, 3 GB of it over Wi-Fi
