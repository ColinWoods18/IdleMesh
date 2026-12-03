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
