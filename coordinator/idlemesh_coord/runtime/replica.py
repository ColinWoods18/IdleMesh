"""Whole-model replicas on nodes (S7.1, D-05, D-31; docs/design/replica-serving.md).

A replica deployment has one stage: a node whose agent runs llama-server with the whole model. The coordinator
reaches it through the node's mutual-TLS tunnel, by way of a loopback forwarder (`stage["rpc_endpoint"]`, the
same forwarder a split stage uses), and authenticates with the deployment's API key. Loading means waiting
until llama-server answers /health; generation streams /v1/chat/completions.
"""
import asyncio

import httpx

from .base import Generation, RuntimeFailure
from .llamacpp import LOOPBACK_PREFIXES, stream_chat


class ReplicaRuntime:
    protocol_version = "difa-adapter/0"
    capabilities = {"offloadModes": [], "conversationCache": True, "speculativeDecode": False}

    def __init__(self, backend_digest: str = "llama.cpp-v0.9.0", ready_timeout_s: float = 300):
        self.backend_digest = backend_digest
        self.ready_timeout_s = ready_timeout_s
        self._deployments: dict[str, dict] = {}

    async def load_deployment(self, deployment_id: str, placement: dict) -> dict:
        [stage] = placement["stages"]
        endpoint, key = stage.get("rpc_endpoint") or stage.get("endpoint"), placement.get("api_key")
        if not endpoint or not endpoint.startswith(LOOPBACK_PREFIXES):
            raise RuntimeFailure("ENDPOINT_REFUSED", "A replica is reached only through its tunnel's loopback "
                                 "forwarder.", False)
        client = httpx.AsyncClient(base_url=f"http://{endpoint}", headers={"Authorization": f"Bearer {key}"},
                                   timeout=httpx.Timeout(300, connect=5))
        deadline = asyncio.get_running_loop().time() + self.ready_timeout_s
        try:
            while True:  # llama-server answers 503 while it loads the model
                try:
                    if (await client.get("/health")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                if asyncio.get_running_loop().time() > deadline:
                    raise RuntimeFailure("LOAD_TIMEOUT", "The replica's inference server did not become ready.")
                await asyncio.sleep(0.5)
        except BaseException:
            await client.aclose()
            raise
        partition_map = [{"device_id": stage["device_id"], "layers": stage["layers"]}]
        self._deployments[deployment_id] = {"client": client, "partition_map": partition_map}
        return {"manifest_digest": placement.get("model_sha256", "")[:16], "partition_map": partition_map,
                "backend_digest": self.backend_digest}

    def partition_map(self, deployment_id: str) -> list[dict]:
        return self._deployments[deployment_id]["partition_map"]

    async def unload_deployment(self, deployment_id: str, worker_lost: str | None = None) -> None:
        dep = self._deployments.pop(deployment_id, None)
        if dep:
            await dep["client"].aclose()

    async def health(self) -> dict:
        return {"ok": True, "deployments": list(self._deployments)}

    async def generate_stream(self, deployment_id, messages, max_tokens, seed, cancel: asyncio.Event,
                              result: Generation, temperature: float = 0, reuse: bool = True):
        dep = self._deployments.get(deployment_id)
        if not dep:
            raise RuntimeFailure("MODEL_UNAVAILABLE", "The replica is not loaded.")
        async for piece in stream_chat(dep["client"], messages, max_tokens, seed, cancel, result, temperature,
                                       reuse):
            yield piece
