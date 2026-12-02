"""Federation between network coordinators (S8.10, D-24, D-38): identity, peers, capacity summaries, and the
runtime that runs a request on a peer's cluster. Design: docs/design/federation.md.

Trust is set up by administrators only. Each coordinator's identity is its HTTPS control certificate, the one its
agents already pin. An administrator lists each peer with its address and that certificate's fingerprint, and a
peer is trusted only when both sides list each other:

- **This coordinator checks the peer** by fetching the peer's certificate, comparing its SHA-256 with the
  listed fingerprint, and then trusting only that certificate for the connection (TLS, pinned).
- **The peer checks this coordinator** by a signature on every call: method, path, time, a nonce and the body's
  hash, signed with this coordinator's control key. The call carries the certificate; the peer accepts it only
  if its fingerprint is one it lists, and only within two minutes, each nonce once.

On this side, each peer model appears to the scheduler as a deployment of route `peer` (kept apart from the
group's own deployments), whose runtime is `PeerRuntime`. A request goes to a peer only when no local deployment
of its model is free and either the model has no local deployment or the request has waited `forward_after_s`.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import ssl
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from . import obs
from .domain.ledger import Ledger
from .runtime.base import Cancelled, Generation, RuntimeFailure
from .transport import cert_fingerprint

log = logging.getLogger("idlemesh_coord.federation")

API = "/federation/v1"
MAX_SKEW_S = 120
H_CERT, H_TIME, H_NONCE, H_SIG = "X-IdleMesh-Cert", "X-IdleMesh-Time", "X-IdleMesh-Nonce", "X-IdleMesh-Signature"


def normalize(fingerprint: str) -> str:
    """A fingerprint as administrators may type it ('sha256:', spaces, colons, any case) in one form."""
    f = fingerprint.strip().lower()
    f = f[7:] if f.startswith("sha256:") else f
    return "".join(ch for ch in f if ch in "0123456789abcdef")


class FederationError(Exception):
    def __init__(self, code: str, message: str, status: int = 403):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


@dataclass
class Peer:
    name: str
    url: str
    fingerprint: str
    ctx: ssl.SSLContext | None = None
    summary: dict | None = None
    summary_at: float | None = None       # monotonic time of the last good summary
    failures: int = 0
    skip_until: float = 0.0
    error: str | None = None

    def state(self, stale_s: float) -> str:
        if self.summary_at is None:
            return "unreachable" if self.error else "connecting"
        return "stale" if time.monotonic() - self.summary_at > stale_s else "ok"


@dataclass
class Federation:
    """This coordinator's federation state: its identity, its peers, and the nonces it has seen."""
    name: str
    cert_pem: str
    key: ec.EllipticCurvePrivateKey
    peers: dict[str, Peer] = field(default_factory=dict)
    seen: dict[str, float] = field(default_factory=dict)
    allow_http: bool = False   # tests only: a peer URL may be plain http (no TLS pinning; signatures still apply)

    @property
    def fingerprint(self) -> str:
        return cert_fingerprint(self.cert_pem)

    def peer_by_fingerprint(self, fp: str) -> Peer | None:
        return next((p for p in self.peers.values() if p.fingerprint == fp), None)

    # --- signing ----------------------------------------------------------------------------------------------
    def sign(self, method: str, path: str, body: bytes) -> dict[str, str]:
        ts, nonce = str(int(time.time())), secrets.token_urlsafe(16)
        sig = self.key.sign(_canonical(method, path, ts, nonce, body), ec.ECDSA(hashes.SHA256()))
        der = x509.load_pem_x509_certificate(self.cert_pem.encode()).public_bytes(serialization.Encoding.DER)
        return {H_CERT: base64.b64encode(der).decode(), H_TIME: ts, H_NONCE: nonce,
                H_SIG: base64.b64encode(sig).decode()}

    def verify(self, method: str, path: str, headers, body: bytes) -> Peer:
        """The listed peer that signed this call, or FederationError."""
        try:
            der = base64.b64decode(headers[H_CERT])
            ts, nonce, sig = headers[H_TIME], headers[H_NONCE], base64.b64decode(headers[H_SIG])
        except (KeyError, ValueError):
            raise FederationError("FEDERATION_UNTRUSTED", "Federation calls must be signed.", 401) from None
        peer = self.peer_by_fingerprint(hashlib.sha256(der).hexdigest())
        if peer is None:
            raise FederationError("FEDERATION_UNTRUSTED", "This coordinator is not listed as a peer here.")
        try:
            if abs(time.time() - int(ts)) > MAX_SKEW_S:
                raise FederationError("FEDERATION_UNTRUSTED", "The call's time is too far from this clock.", 401)
            x509.load_der_x509_certificate(der).public_key().verify(sig, _canonical(method, path, ts, nonce, body),
                                                                    ec.ECDSA(hashes.SHA256()))
        except (InvalidSignature, ValueError, TypeError):
            raise FederationError("FEDERATION_UNTRUSTED", "The call's signature does not verify.", 401) from None
        now_ = time.monotonic()
        for n in [n for n, t in self.seen.items() if now_ - t > 2 * MAX_SKEW_S]:
            del self.seen[n]
        if nonce in self.seen:
            raise FederationError("FEDERATION_UNTRUSTED", "This call was already received (replay).", 401)
        self.seen[nonce] = now_
        return peer

    # --- calling a peer ---------------------------------------------------------------------------------------
    async def context(self, peer: Peer) -> ssl.SSLContext | bool:
        """A TLS context that trusts only the peer's listed certificate, fetched once and checked."""
        u = urlparse(peer.url)
        if u.scheme == "http":
            if not self.allow_http:
                raise FederationError("FEDERATION_UNTRUSTED", f"{peer.name}: federation needs https.")
            return False
        if peer.ctx is None:
            pem = await asyncio.to_thread(ssl.get_server_certificate, (u.hostname, u.port or 443))
            if cert_fingerprint(pem) != peer.fingerprint:
                raise FederationError("FEDERATION_UNTRUSTED",
                                      f"{peer.name}: its certificate does not match the listed fingerprint.")
            ctx = ssl.create_default_context(cadata=pem)
            ctx.check_hostname = False  # identity is the pinned certificate, not a host name
            peer.ctx = ctx
        return peer.ctx

    async def client(self, peer: Peer, timeout: float = 30) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=peer.url, verify=await self.context(peer), timeout=timeout)

    async def get_summary(self, peer: Peer) -> dict:
        path = f"{API}/summary"
        async with await self.client(peer, 10) as c:
            r = await c.get(path, headers=self.sign("GET", path, b""))
        if r.status_code != 200:
            raise FederationError(_code(r), f"{peer.name}: summary refused ({r.status_code}).", r.status_code)
        return r.json()

    def pseudonym(self, peer: str, member_id: str) -> str:
        """The name a student goes by on a peer: stable, so fairness holds, but not their ID."""
        secret = hashlib.sha256(self.key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption())).digest()
        return hmac.new(secret, f"{peer}:{member_id}".encode(), hashlib.sha256).hexdigest()[:24]


def _canonical(method: str, path: str, ts: str, nonce: str, body: bytes) -> bytes:
    return "\n".join([method.upper(), path, ts, nonce, hashlib.sha256(body).hexdigest()]).encode()


def _code(r: httpx.Response) -> str:
    try:
        return r.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return "FEDERATION_UNAVAILABLE"


def load(settings) -> Federation | None:
    """This coordinator's federation, from settings; None when federation is off (no peers or no identity)."""
    if not settings.federation_peers:
        return None
    if not settings.control_cert:
        log.warning("federation is configured but the coordinator has no control certificate; federation is off",
                    extra={"error_code": "FEDERATION_DISABLED"})
        return None
    key_path = settings.control_key or settings.control_cert.rsplit(".", 1)[0] + ".key"
    with open(key_path, "rb") as f:
        key = serialization.load_pem_private_key(f.read(), password=None)
    fed = Federation(settings.federation_name or "coordinator", open(settings.control_cert).read(), key,
                     allow_http=settings.federation_allow_http)
    for p in settings.federation_peers:
        fed.peers[p["name"]] = Peer(p["name"], p["url"].rstrip("/"), normalize(p["fingerprint"]))
    return fed


# --- the scheduler's side -----------------------------------------------------------------------------------
def peer_deployment_id(peer: str, model: str) -> str:
    return f"peer:{peer}:{model}"


def sync_peers(app, group_id: str) -> None:
    """Bring the group's peer deployments in line with the peers' latest summaries: one per model a fresh peer
    offers, with as many slots as it offers this coordinator. A peer gone stale is dropped, and requests running
    there move (S8.3)."""
    from .api import replicas
    fed, sched, s = app.state.federation, app.state.scheduler, app.state.settings
    g = sched.group(group_id)
    wanted = {}
    for peer in fed.peers.values():
        if peer.state(s.federation_stale_s) != "ok":
            continue
        for m in peer.summary.get("models", []):
            local = replicas.model_entry(app, group_id, m["name"])
            if local and local[1].get("sha256") and m.get("sha256") and local[1]["sha256"] != m["sha256"]:
                continue  # same name, different file: not the same model
            wanted[peer_deployment_id(peer.name, m["name"])] = (peer, m)
    for dep_id in [d for d in g.peers if d not in wanted]:
        sched.remove_peer(group_id, dep_id)
    for dep_id, (peer, m) in wanted.items():
        served = g.peers.get(dep_id)
        if served is None:
            placement = {"route": "peer", "peer": peer.name, "model": {"name": m["name"]},
                         "model_sha256": m.get("sha256"), "stages": [], "reservation_bytes": {},
                         "route_reason": f"forwarded to {peer.name}: busy here or not served here"}
            from .scheduler import Served
            served = g.peers[dep_id] = Served(dep_id, placement, 0, Ledger({}))
        served.slots = len(served.running) + max(0, int(m.get("offer", 0)))
    sched._wake.set()


class PeerRuntime:
    """Runs a request on a peer's cluster: the adapter contract (spec 9.4), over the federation API."""
    protocol_version = "1"
    backend_digest = "federation"
    capabilities = {"offloadModes": [], "conversationCache": False, "speculativeDecode": False}

    def __init__(self, app):
        self.app = app

    async def load_deployment(self, deployment_id, placement):
        return {"manifest_digest": "peer", "partition_map": []}

    async def unload_deployment(self, deployment_id, worker_lost=None):
        return None

    def partition_map(self, deployment_id):
        return []

    async def health(self):
        return {"ok": True}

    async def generate_stream(self, deployment_id, messages, max_tokens, seed, cancel: asyncio.Event,
                              result: Generation):
        app, fed = self.app, self.app.state.federation
        _, peer_name, model = deployment_id.split(":", 2)
        peer = fed.peers.get(peer_name) if fed else None
        if peer is None:
            raise RuntimeFailure("FEDERATION_UNAVAILABLE", "That peer is no longer listed.")
        rid = obs.request_id.get()
        req = app.state.store.one("SELECT member_id FROM requests WHERE id = ?", (rid,)) if rid else None
        served = next((g.peers[deployment_id] for g in app.state.scheduler.groups.values()
                       if deployment_id in g.peers), None)
        body = json.dumps({"origin_request_id": rid, "model": model,
                           "model_sha256": served.placement.get("model_sha256") if served else None,
                           "messages": messages, "max_output_tokens": max_tokens, "seed": seed,
                           "user": fed.pseudonym(peer_name, req["member_id"] if req else "unknown")}).encode()
        path = f"{API}/requests"
        try:
            async with await fed.client(peer, timeout=app.state.settings.active_deadline_s) as c:
                async with c.stream("POST", path, content=body, headers={
                        **fed.sign("POST", path, body), "Content-Type": "application/json"}) as resp:
                    if resp.status_code != 200:
                        await resp.aread()
                        code = _code(resp)
                        if served is not None and code == "FEDERATION_BUSY":
                            served.slots = len(served.running)  # take no more there until the next summary
                        raise RuntimeFailure(code if code == "FEDERATION_BUSY" else "FEDERATION_UNAVAILABLE",
                                             f"{peer_name} refused the request ({resp.status_code}).")
                    async for line in resp.aiter_lines():
                        if cancel.is_set():
                            raise Cancelled()
                        if not line.startswith("data: "):
                            continue
                        ev = json.loads(line[6:])
                        if ev["type"] == "token":
                            result.completion_tokens += 1
                            yield ev["payload"]["text"]
                        elif ev["type"] == "completed":
                            result.finish_reason = ev["payload"].get("finish_reason") or "stop"
                            return
                        elif ev["type"] in ("failed", "cancelled"):
                            p = ev["payload"]
                            code = p.get("code") or "FEDERATION_UNAVAILABLE"
                            # The peer's own loss of nodes (after its own recovery) is a loss here too.
                            raise RuntimeFailure("FEDERATION_UNAVAILABLE" if code in ("WORKER_LOST",
                                                                                      "MODEL_UNAVAILABLE") else code,
                                                 f"{peer_name}: {p.get('message', 'the request ended')}",
                                                 p.get("retryable", True))
        except (httpx.HTTPError, ssl.SSLError, OSError, json.JSONDecodeError, FederationError) as e:
            peer.ctx = None  # fetch and check its certificate again next time
            raise RuntimeFailure("FEDERATION_UNAVAILABLE", f"{peer_name} stopped responding: {type(e).__name__}.")
        if cancel.is_set():
            raise Cancelled()
        raise RuntimeFailure("FEDERATION_UNAVAILABLE", f"{peer_name}: the reply ended without finishing.")


async def refresh(app) -> None:
    """Fetch each peer's summary (skipping one whose circuit is open), then update the peer deployments."""
    fed, s = app.state.federation, app.state.settings
    for peer in fed.peers.values():
        if time.monotonic() < peer.skip_until:
            continue
        try:
            peer.summary = await fed.get_summary(peer)
            peer.summary_at, peer.failures, peer.error = time.monotonic(), 0, None
        except (FederationError, httpx.HTTPError, ssl.SSLError, OSError, ValueError) as e:
            peer.failures += 1
            peer.error = getattr(e, "message", None) or f"{type(e).__name__}: {e}"[:200]
            peer.ctx = None
            if peer.failures >= 3:
                peer.skip_until = time.monotonic() + 60
            obs.log(log, logging.WARNING, "peer summary failed", error_code=getattr(e, "code", "FEDERATION_UNAVAILABLE"),
                    peer=peer.name, failures=peer.failures, detail=peer.error)
    if s.federation_group:
        sync_peers(app, s.federation_group)
