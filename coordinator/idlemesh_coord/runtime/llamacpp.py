"""llama.cpp runtime adapter (Phase 1 feasibility only; spec 6.2).

The coordinator host runs llama-server with its own Metal device for the stage it owns and llama.cpp
RPC devices for remote stages. Layer counts from the placement pipeline become --tensor-split shares,
and the adapter verifies from llama.cpp's own load log that every stage actually received weights.

NOT a release backend. Upstream documents llama.cpp RPC as fragile and insecure, so this adapter only
connects to loopback or explicitly configured research endpoints, binds llama-server to 127.0.0.1 with a
random API key, and must only be used with synthetic prompts (spec 6.2).
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import threading
from pathlib import Path

import httpx

from .. import gguf, obs
from ..catalog import MODEL_FILES
from .base import Cancelled, Generation, RuntimeFailure

LOOPBACK_PREFIXES = ("127.", "localhost", "[::1]")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_model_buffers(log_text: str) -> dict[str, float]:
    """MiB of weights per backend device from llama.cpp load_tensors lines; RPC keyed by endpoint."""
    out: dict[str, float] = {}
    for m in re.finditer(r"load_tensors:\s+(\S+?)(?:\[([^\]]*)\])?(?:_Mapped)? model buffer size =\s+([\d.]+) MiB",
                         log_text):
        key = f"rpc:{m.group(2)}" if m.group(2) else m.group(1)
        out[key] = round(out.get(key, 0) + float(m.group(3)), 2)
    return out


# llama-server output that is safe and useful in the structured log: problems and load summaries.
# Everything else (including verbose request detail, which can contain prompt text) stays only in the
# local per-deployment file (D-11: prompt and response text never reach logs or telemetry).
_FORWARD = re.compile(r"(?i)\b(error|failed|failure|warn|warning|abort|assert|crash|exception)\b|load_tensors:.*buffer size")
_worker_log = logging.getLogger("idlemesh_coord.worker.llama_server")


def capture_output(proc: subprocess.Popen, log_path: Path, deployment_id: str) -> threading.Thread:
    """Copy a worker's output to its log file, and forward problem lines to the JSON log with IDs."""
    def pump():
        with obs.bound(deployment_id=deployment_id), open(log_path, "w", encoding="utf-8") as f:
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                f.write(line + "\n")
                f.flush()
                if _FORWARD.search(line):
                    level = logging.WARNING if re.search(r"(?i)error|fail|abort|assert|crash", line) else logging.INFO
                    obs.log(_worker_log, level, line[:500], source="llama-server")
    t = threading.Thread(target=pump, name=f"capture-{deployment_id}", daemon=True)
    t.start()
    return t


def load_limit_s(remote_bytes: int) -> float:
    """How long a split may take to load: 2 minutes, plus what its remote weights need at 2 MB/s. llama-server
    pushes to each worker the weights its cache lacks (2026-12-09: a 7B spread over Wi-Fi passed a fixed 2 minutes)."""
    return 120.0 + remote_bytes / 2e6


def digest_from_version(text: str) -> str | None:
    """The backend digest in `llama-server --version` output: `llama.cpp-<first 7 of the commit>`, the name the
    agent (update.rs) and the release manifests use; v0.9.0 (cd959ba) keeps the name the fleet always used."""
    m = re.search(r"commit ([0-9a-fA-F]{7,})", text)
    if not m:
        return None
    commit = m.group(1)[:7]
    return "llama.cpp-v0.9.0" if commit == "cd959ba" else f"llama.cpp-{commit}"


def read_digest(bin_dir: str | os.PathLike) -> str | None:
    """Ask the llama-server in `bin_dir` for its commit. None when it cannot be run or prints none."""
    exe = Path(bin_dir) / ("llama-server.exe" if os.name == "nt" else "llama-server")
    try:
        out = subprocess.run([str(exe), "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return digest_from_version(out.stdout + out.stderr)


class LlamaCppRuntime:
    protocol_version = "difa-adapter/0"
    capabilities = {"offloadModes": [], "conversationCache": True, "speculativeDecode": False}

    def __init__(self, bin_dir: str, model_dir: str, local_device: str, rpc_endpoints: dict[str, str],
                 backend_digest: str = "llama.cpp-v0.9.0", allow_remote_rpc: bool = False, log_dir: str | None = None,
                 local_backend: str = "MTL0"):
        self.bin = Path(bin_dir)
        self.model_dir = Path(model_dir)
        # The device on this machine (D-42). Its stage runs in llama-server on `local_backend` (MTL0: this Mac's
        # Metal), or with "rpc" through that device's own agent worker on loopback (any OS, CPU or GPU).
        self.local_device = local_device
        if local_backend != "rpc" and not re.fullmatch(r"[A-Za-z]+[0-9]*", local_backend):
            raise ValueError(f"local backend {local_backend!r}: a llama.cpp device name such as MTL0, or rpc")
        self.local_backend = local_backend
        self.rpc_endpoints = dict(rpc_endpoints)    # device name -> host:port of its rpc-server
        self.backend_digest = backend_digest
        self.allow_remote_rpc = allow_remote_rpc
        self.log_dir = Path(log_dir or Path.home() / ".cache" / "difa-phase1" / "adapter-logs")
        for name, ep in self.rpc_endpoints.items():
            if not allow_remote_rpc and not ep.startswith(LOOPBACK_PREFIXES):
                raise ValueError(f"{name}: non-loopback RPC endpoint {ep} refused; llama.cpp RPC is insecure")
        self._deployments: dict[str, dict] = {}
        self._verified: dict[str, str] = {}
        self._tables: dict[str, tuple[dict, list]] = {}

    @classmethod
    def from_env(cls) -> "LlamaCppRuntime":
        # The backend digest is read from the build itself, as the agent reads its own (S10.6): a coordinator
        # moved to a new llama.cpp by hand must not keep calling it v0.9.0, or every updated node is incompatible.
        bin_dir = os.environ["IDLEMESH_LLAMACPP_BIN"]
        return cls(bin_dir=bin_dir, model_dir=os.environ["IDLEMESH_MODEL_DIR"],
                   local_device=os.environ["IDLEMESH_LLAMACPP_LOCAL_DEVICE"],
                   local_backend=os.environ.get("IDLEMESH_LLAMACPP_LOCAL_BACKEND", "MTL0"),
                   rpc_endpoints=json.loads(os.environ.get("IDLEMESH_LLAMACPP_RPC", "{}")),
                   backend_digest=read_digest(bin_dir) or "llama.cpp-v0.9.0")

    def model_path(self, name: str, pinned: dict | None = None) -> Path:
        return self._model_path(name, pinned)

    def tensor_table(self, path: Path) -> tuple[dict, list]:
        key = str(path)
        if key not in self._tables:
            self._tables[key] = gguf.read(path)
        return self._tables[key]

    def stage_tensors(self, model_name: str, stages: list[dict], pinned: dict | None = None) -> list[list[dict]]:
        """File ranges each stage will hold, in execution order (exactly as llama.cpp will place them)."""
        meta, tensors = self.tensor_table(self._model_path(model_name, pinned))
        n_layer = int(meta[f"{meta['general.architecture']}.block_count"])
        shares = gguf.tensor_split([tuple(st["layers"]) for st in stages], n_layer)
        return gguf.stage_tensors(tensors, n_layer, shares)

    def _model_path(self, name: str, pinned: dict | None = None) -> Path:
        """The verified file of `name`. `pinned` ({"file", "sha256"}) comes from the plan for a group's own model
        (S7.5), which the built-in catalog does not list; without it the catalog's pin is used."""
        meta = pinned if pinned and pinned.get("file") and pinned.get("sha256") else MODEL_FILES.get(name)
        if not meta:
            raise RuntimeFailure("UNSUPPORTED_MODEL", f"{name} has no pinned model file.", retryable=False)
        path = self.model_dir / meta["file"]
        if not path.exists():
            raise RuntimeFailure("MODEL_MISSING", f"Model file {meta['file']} is not downloaded.", retryable=False)
        if self._verified.get(str(path)) != meta["sha256"]:
            if _sha256(path) != meta["sha256"]:
                raise RuntimeFailure("MODEL_HASH_MISMATCH", "Model file failed hash verification.", retryable=False)
            self._verified[str(path)] = meta["sha256"]
        return path

    async def load_deployment(self, deployment_id: str, placement: dict) -> dict:
        model_name = placement["model"]["name"]
        pinned = placement.get("model_file")
        path = await asyncio.to_thread(self._model_path, model_name, pinned)
        devs, rpc, owners = [], [], {}
        for st in placement["stages"]:
            if st["name"] == self.local_device and self.local_backend != "rpc":
                devs.append(self.local_backend)
                owners[self.local_backend] = st
            elif st["name"] in self.rpc_endpoints or st.get("endpoint"):
                # A tunnelled stage is reached through its loopback forwarder (idlemesh_coord.transport).
                ep = self.rpc_endpoints.get(st["name"]) or st.get("rpc_endpoint") or st["endpoint"]
                if not self.allow_remote_rpc and not ep.startswith(LOOPBACK_PREFIXES):
                    raise RuntimeFailure("ENDPOINT_REFUSED", f"Non-loopback worker {ep} refused: llama.cpp RPC "
                                         "is insecure outside a restricted research network.", False)
                devs.append(f"RPC{len(rpc)}")
                rpc.append(ep)
                owners[f"rpc:{ep}"] = st
            else:
                raise RuntimeFailure("NO_ENDPOINT", f"No llama.cpp endpoint configured for {st['name']}.", False)
        meta, _ = await asyncio.to_thread(self.tensor_table, path)
        n_layer = int(meta[f"{meta['general.architecture']}.block_count"])
        try:  # exact split points: raw layer counts would shift boundaries by the output slot
            shares = gguf.tensor_split([tuple(st["layers"]) for st in placement["stages"]], n_layer)
        except ValueError as e:
            raise RuntimeFailure("PLACEMENT_UNSUPPORTED", str(e), retryable=False) from None
        expected = self.stage_tensors(model_name, placement["stages"], pinned)
        port, key = _free_port(), secrets.token_urlsafe(24)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_dir / f"{deployment_id}.log"
        slots = int((placement.get("policy") or {}).get("active_sequences") or 1)  # S8.1: one per planned sequence
        ctx = int(placement["model"].get("max_context_tokens", 4096))
        args = [str(self.bin / "llama-server"), "-m", str(path), "--host", "127.0.0.1", "--port", str(port),
                "--api-key", key, "-c", str(ctx * slots), "-np", str(slots),
                "--no-webui", "-lv", "4", "-fit", "off", "-ngl", "999"]
        if rpc:  # must precede -dev: llama-server registers RPC devices when it parses --rpc
            args += ["--rpc", ",".join(rpc)]
        args += ["-dev", ",".join(devs), "-ts", ",".join(repr(s) for s in shares)]
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        capture_output(proc, log_path, deployment_id)
        client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers={"Authorization": f"Bearer {key}"},
                                   timeout=httpx.Timeout(300, connect=5))
        try:
            remote = sum(t["nbytes"] for st, ts in zip(placement["stages"], expected) if st["name"] != self.local_device
                         for t in ts)
            deadline = asyncio.get_running_loop().time() + load_limit_s(remote)
            while asyncio.get_running_loop().time() < deadline:
                if proc.poll() is not None:
                    raise RuntimeFailure("LOAD_FAILED", "The inference server exited while loading.")
                try:
                    if (await client.get("/health")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.2)
            else:
                raise RuntimeFailure("LOAD_TIMEOUT", "The inference server did not become ready.")
            buffers = parse_model_buffers(log_path.read_text(errors="replace"))
            partition_map = []
            index = {st["device_id"]: i for i, st in enumerate(placement["stages"])}
            for dev_key, st in owners.items():
                mib = buffers.get(dev_key, 0.0)
                want = round(sum(t["nbytes"] for t in expected[index[st["device_id"]]]) / (1 << 20), 2)
                partition_map.append({"device_id": st["device_id"], "layers": st["layers"], "model_mib": mib,
                                      "expected_mib": want})
            missing = [p["device_id"] for p in partition_map if p["model_mib"] <= 0]
            if missing:
                raise RuntimeFailure("PARTITION_MISMATCH", f"Devices received no weights: {', '.join(missing)}.")
            # llama.cpp pads buffers slightly; anything beyond 2% means the plan and the backend disagree.
            off = [p["device_id"] for p in partition_map if abs(p["model_mib"] - p["expected_mib"]) >
                   max(1.0, 0.02 * p["expected_mib"])]
            if off:
                raise RuntimeFailure("PARTITION_MISMATCH", f"Weights on {', '.join(off)} differ from the plan.")
        except BaseException:
            proc.terminate()
            await client.aclose()
            raise
        order = {st["device_id"]: i for i, st in enumerate(placement["stages"])}
        partition_map.sort(key=lambda p: order[p["device_id"]])
        self._deployments[deployment_id] = {"proc": proc, "client": client, "partition_map": partition_map,
                                            "log": str(log_path), "model": model_name}
        digest = self._verified[str(path)]  # the hash _model_path checked: the catalog's or the plan's pin
        return {"manifest_digest": digest[:16], "partition_map": partition_map,
                "backend_digest": self.backend_digest}

    def partition_map(self, deployment_id: str) -> list[dict]:
        return self._deployments[deployment_id]["partition_map"]

    async def unload_deployment(self, deployment_id: str, worker_lost: str | None = None) -> None:
        """Stop llama-server. After a drain, a remote worker is already gone, and llama-server's normal
        cleanup would abort on the dead RPC connection (ggml-rpc.cpp: "Remote RPC server crashed"). Its
        state is all in memory, so stop it without cleanup instead and say why in its log; any abort
        that still appears in a log then means a real crash."""
        dep = self._deployments.pop(deployment_id, None)
        if not dep:
            return
        proc = dep["proc"]
        note = (f"difa: drain ({worker_lost}); stopping llama-server without cleanup because a remote worker "
                f"has already left" if worker_lost else "difa: planned unload; stopping llama-server")
        try:
            with open(dep["log"], "a") as f:
                f.write(f"\n{note}\n")
        except OSError:
            pass
        if proc.poll() is None:
            proc.kill() if worker_lost else proc.terminate()
            try:
                await asyncio.to_thread(proc.wait, 10)
            except subprocess.TimeoutExpired:
                proc.kill()
                await asyncio.to_thread(proc.wait)
        await dep["client"].aclose()

    async def health(self) -> dict:
        return {"ok": all(d["proc"].poll() is None for d in self._deployments.values()),
                "deployments": list(self._deployments)}

    async def generate_stream(self, deployment_id, messages, max_tokens, seed, cancel: asyncio.Event,
                              result: Generation, temperature: float = 0, reuse: bool = True):
        dep = self._deployments.get(deployment_id)
        if not dep or dep["proc"].poll() is not None:
            raise RuntimeFailure("MODEL_UNAVAILABLE", "The inference server is not running.")
        async for piece in stream_chat(dep["client"], messages, max_tokens, seed, cancel, result, temperature,
                                       reuse):
            yield piece


# Silence allowed while a reply is generated: reading a long prompt on slow machines can take many minutes. A dead
# node or server is noticed long before, by the stall watchdog (D-43) and the closed connection.
GENERATE_TIMEOUT = httpx.Timeout(3600, connect=5)
TIMING_KEYS = ("prompt_n", "prompt_ms", "predicted_n", "predicted_ms", "predicted_per_token_ms", "cache_n")


async def stream_chat(client: httpx.AsyncClient, messages, max_tokens, seed, cancel: asyncio.Event,
                      result: Generation, temperature: float = 0, reuse: bool = True):
    """Stream one chat completion from a llama-server (the split head, or a replica on a node, S7.1). Fills
    `result`, including llama-server's own timings when it sends them (S7.6).

    With `reuse`, llama-server reads only the part of the conversation it has not read before (D-50), so a
    follow-up question does not wait for the whole history again; `cache_n` in the timings says how much it kept."""
    body = {"messages": messages, "max_tokens": max_tokens, "stream": True, "temperature": temperature,
            "cache_prompt": reuse, "timings_per_token": False}
    if seed is not None:
        body["seed"] = seed
    try:
        async with client.stream("POST", "/v1/chat/completions", json=body, timeout=GENERATE_TIMEOUT) as resp:
            if resp.status_code != 200:
                raise RuntimeFailure("BACKEND_ERROR", f"Inference server returned {resp.status_code}.")
            async for line in resp.aiter_lines():
                if cancel.is_set():
                    raise Cancelled()
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                chunk = json.loads(line[6:])
                if isinstance(chunk.get("timings"), dict):
                    result.timings = {k: chunk["timings"][k] for k in TIMING_KEYS if k in chunk["timings"]}
                for choice in chunk.get("choices", []):
                    delta = choice.get("delta") or {}
                    if piece := delta.get("content"):
                        result.completion_tokens += 1
                        yield piece
                    elif delta.get("reasoning_content"):
                        yield ""  # hidden reasoning: progress, but nothing to show
                    if choice.get("finish_reason"):
                        result.finish_reason = "length" if choice["finish_reason"] == "length" else "stop"
    except (httpx.HTTPError, json.JSONDecodeError):
        raise RuntimeFailure("WORKER_LOST", "The inference server or a required device stopped responding.")
    if cancel.is_set():
        raise Cancelled()
    if result.finish_reason is None:
        raise RuntimeFailure("WORKER_LOST", "Generation ended without a finish reason.")
