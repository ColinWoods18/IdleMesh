"""Mutual-TLS tunnels from the coordinator to remote inference workers (interim answer to DEV 08).

llama.cpp RPC is unencrypted and unauthenticated, so llama-server only ever talks to loopback. For each
remote stage the coordinator opens a local forwarder on 127.0.0.1 that carries the RPC stream over TLS
1.3 to the device agent's tunnel. Both ends pin certificates exchanged at enrollment: the device's
certificate is its enrolled public key, and the coordinator's certificate is sent in the enrollment
reply. A node's tunnel either listens for the coordinator (`host:port`), or dials out to it (`dial:<device>`,
D-46) where the network drops connections to nodes. The forwarders run on their own event loop thread so request handling cannot delay token
round trips.
"""
import asyncio
import datetime
import hashlib
import ipaddress
import re
import socket
import ssl
import statistics
import struct
import threading
import time
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from .fsperm import write_private

CERT_HEADER = "-----BEGIN CERTIFICATE-----"


def cert_fingerprint(pem: str) -> str:
    """SHA-256 of the certificate's DER bytes, shown to owners so they can compare devices."""
    der = x509.load_pem_x509_certificate(pem.encode()).public_bytes(serialization.Encoding.DER)
    return hashlib.sha256(der).hexdigest()


def grouped(fingerprint: str, digits: int = 64) -> str:
    """Fingerprint in groups of four hex digits, for people to read out and type."""
    return " ".join(fingerprint[i:i + 4] for i in range(0, digits, 4))


def is_certificate(pem: str) -> bool:
    if not pem.startswith(CERT_HEADER):
        return False
    try:
        x509.load_pem_x509_certificate(pem.encode())
        return True
    except ValueError:
        return False


class CoordinatorIdentity:
    """A coordinator key and self-signed certificate, created once per data directory.

    Two are used: `coordinator-tunnel` (client certificate for worker tunnels) and `coordinator-control`
    (server certificate for the HTTPS control API, which agents pin by fingerprint at enrollment).
    """

    def __init__(self, directory: str, stem: str = "coordinator-tunnel", common_name: str = "DIFA coordinator tunnel"):
        d = Path(directory)
        d.mkdir(parents=True, exist_ok=True)
        self.key_path, self.cert_path = d / f"{stem}.key", d / f"{stem}.crt"
        if not (self.key_path.exists() and self.cert_path.exists()):
            self._create(common_name)
        self.cert_pem = self.cert_path.read_text()
        self.fingerprint = cert_fingerprint(self.cert_pem)

    def _create(self, common_name: str) -> None:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
        start = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)
        san = [x509.DNSName("difa-coordinator"), x509.DNSName("localhost"),
               x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(start)
                .not_valid_after(start + datetime.timedelta(days=825))
                .add_extension(x509.SubjectAlternativeName(san), critical=False)
                .sign(key, hashes.SHA256()))
        write_private(self.key_path, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()))
        self.cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    def client_context(self, device_cert_pem: str) -> ssl.SSLContext:
        """TLS 1.3 client that presents our certificate and trusts only this one device certificate."""
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.check_hostname = False          # identity is the pinned certificate, not a host name
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cadata=device_cert_pem)
        ctx.load_cert_chain(self.cert_path, self.key_path)
        return ctx


class TunnelError(Exception):
    pass


# llama.cpp RPC framing (ggml-rpc.cpp, v0.9.0, protocol 8.0.x). Request: command byte, little-endian
# u64 payload size, payload. Reply: u64 size, payload.
RPC_CMD_HELLO, RPC_CMD_DEVICE_COUNT = 14, 15
RPC_CONN_CAPS_SIZE = 24
RPC_PROTO_MAJOR = 8


# Built-in bandwidth test served by the agent's tunnel (S5.2; agent/src/bulk.rs has the protocol). The first
# byte cannot be an RPC command, so the agent knows not to forward the connection to the worker.
BULK_MAGIC, BULK_VERSION = 0xB7, 1
BULK_DONE, BULK_UPLOAD, BULK_DOWNLOAD = 0, 1, 2
BULK_MAX_BYTES = 64 << 20
BULK_WARMUP_BYTES = 1 << 20
BULK_DEFAULT_BYTES = 8 << 20


# A node that dials out (D-46; agent/src/tunnel.rs): it sends this line with its device ID, then both ends run the
# same handshake as ever, with the coordinator as the TLS client. Verified connections wait, parked, until needed.
# A ping on a parked connection shows that the node's agent still answers. Like BULK_MAGIC, it is no RPC command.
DIAL_PREFIX = "dial:"
DIAL_HELLO = re.compile(rb"IDLEMESH-DIAL/1 ([A-Za-z0-9_]{1,64})\n")
DIAL_PING = 0xB8
DIAL_MAX_PARKED = 6       # per node; the agent keeps 3
DIAL_MAX_HANDSHAKES = 64  # unverified connections at once


class _DialProtocol(asyncio.StreamReaderProtocol):
    """Streams over an accepted connection on which this side is the TLS client. asyncio.start_server cannot do
    that: StreamWriter.start_tls takes the server side on every connection that has a connected callback."""

    def __init__(self, handler):
        self.reader = asyncio.StreamReader()  # kept here: the base class only holds a weak reference
        super().__init__(self.reader)
        self.handler = handler

    def connection_made(self, transport) -> None:
        super().connection_made(transport)
        loop = asyncio.get_running_loop()
        self.task = loop.create_task(self.handler(self.reader, asyncio.StreamWriter(transport, self, self.reader, loop)))


class _Parked:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, der: bytes):
        self.reader, self.writer, self.der = reader, writer, der

    @property
    def open(self) -> bool:
        return not (self.reader.at_eof() or self.writer.is_closing())


def rpc_command(cmd: int, payload: bytes) -> bytes:
    return bytes([cmd]) + struct.pack("<Q", len(payload)) + payload


async def rpc_reply(r: asyncio.StreamReader, limit: int = 4096) -> bytes:
    (size,) = struct.unpack("<Q", await r.readexactly(8))
    if size > limit:
        raise OSError(f"unexpected RPC reply of {size} bytes")
    return await r.readexactly(size)


def rtt_summary(times_ms: list[float]) -> dict:
    """Mean is the planning value: a token pays every round trip, so jitter counts at its average."""
    s = sorted(times_ms)
    return {"mean_ms": round(statistics.fmean(s), 2), "median_ms": round(statistics.median(s), 2),
            "min_ms": round(s[0], 2), "p90_ms": round(s[min(len(s) - 1, int(0.9 * len(s)))], 2),
            "p95_ms": round(s[min(len(s) - 1, int(0.95 * len(s)))], 2),
            "samples": len(s)}


# A stage of a split (D-51): its connection must outlive a short cut, as llama.cpp never reconnects one and the model
# would have to load again. About 47 s, a little more than the longest `split_wait_s`; the node's own end gives up after
# 50 to 60 s. Probes and heartbeats still notice a node that is gone long before.
STAGE_KEEPALIVE = {"idle_s": 2, "interval_s": 5, "count": 9, "unacked_s": 47}


def keepalive(sock: socket.socket, idle_s: int = 2, interval_s: int = 1, count: int = 3,
              unacked_s: int | None = None) -> None:
    """TCP keepalive on a tunnel connection (D-43): a peer that vanished without a word (powered off, cut off) is
    noticed by the OS in about idle + interval x count seconds, so a connection never hangs for ever even if
    nothing else checks it. That says nothing while sent data waits to be acknowledged, which the OS retries for up to
    15 minutes; `unacked_s` ends the connection sooner (Linux). Best effort: an OS without these options keeps its
    defaults."""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        return
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)  # Linux, Windows / macOS
    for opt, value in ((idle, idle_s), (getattr(socket, "TCP_KEEPINTVL", None), interval_s),
                       (getattr(socket, "TCP_KEEPCNT", None), count),
                       (getattr(socket, "TCP_USER_TIMEOUT", None), 1000 * unacked_s if unacked_s else None)):
        if opt is not None and value is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, opt, value)
            except OSError:
                pass


class _Forwarder:
    def __init__(self, remote: str, ctx: ssl.SSLContext, expected_der: bytes, connect, on_drop=None):
        # connect(remote, ctx, expected_der) -> (reader, writer): TunnelManager._connect
        self.remote, self.connect = remote, connect
        self.ctx, self.expected_der = ctx, expected_der
        self.server: asyncio.AbstractServer | None = None
        self.local_port = 0
        self.connections = 0
        self.bytes_to_device = 0
        self.writers: set[asyncio.StreamWriter] = set()
        # Called when the device's side of a connection ends first while the forwarder is open (D-43): llama.cpp
        # never reconnects a stage, so the deployment is broken even if the node is back by now.
        self.on_drop = on_drop
        self.stopping = False

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.local_port = self.server.sockets[0].getsockname()[1]

    async def _pipe(self, r: asyncio.StreamReader, w: asyncio.StreamWriter, outbound: bool = False,
                    ended: list | None = None) -> None:
        try:
            while data := await r.read(1 << 16):
                if outbound:
                    self.bytes_to_device += len(data)
                w.write(data)
                await w.drain()
        except (ConnectionError, ssl.SSLError, OSError):
            pass
        finally:
            if ended is not None and not ended:
                ended.append("local" if outbound else "device")  # before closing: that ends the other pipe too
            w.close()

    async def _handle(self, lr: asyncio.StreamReader, lw: asyncio.StreamWriter) -> None:
        try:
            rr, rw = await asyncio.wait_for(self.connect(self.remote, self.ctx, self.expected_der), 10)
        except (OSError, ssl.SSLError, asyncio.TimeoutError):
            lw.close()
            return
        peer = rw.get_extra_info("ssl_object").getpeercert(binary_form=True)
        if peer != self.expected_der:  # trust store holds only this certificate; check anyway
            rw.close()
            lw.close()
            return
        self.connections += 1
        for w in (lw, rw):
            sock = w.get_extra_info("socket")
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock = rw.get_extra_info("socket")
        if sock is not None:
            keepalive(sock, **(STAGE_KEEPALIVE if self.on_drop is not None else {}))
        self.writers.update((lw, rw))
        ended: list[str] = []
        await asyncio.gather(self._pipe(lr, rw, outbound=True, ended=ended), self._pipe(rr, lw, ended=ended),
                             return_exceptions=True)
        self.writers.difference_update((lw, rw))
        # The device's side ended first (keepalive gave up, the worker exited): not llama-server closing it.
        if ended[:1] == ["device"] and not self.stopping and self.on_drop is not None:
            try:
                self.on_drop()
            except Exception:  # noqa: BLE001 - a callback must never break the tunnel thread
                pass

    async def stop(self) -> None:
        self.stopping = True
        if self.server:
            self.server.close()
        for w in list(self.writers):
            w.close()
        if self.server:
            await self.server.wait_closed()


def probe_waits(connect_s: float, timeout: float) -> float:
    """How long a liveness probe waits for the TLS handshake after a TCP connect that took `connect_s` (D-43):
    the handshake needs about one more round trip, so three times the connect, and at least `timeout`."""
    return max(timeout, 3 * connect_s)


class TunnelManager:
    """Opens and closes per-deployment forwarders on a dedicated event loop thread."""

    def __init__(self, identity: CoordinatorIdentity):
        self.identity = identity
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="difa-tunnels", daemon=True)
        self.thread.start()
        self._open: dict[str, list[_Forwarder]] = {}
        # on_drop(owner, remote): a stage connection of deployment `owner` was dropped by the device's side. Called
        # on the tunnel thread; the coordinator sets it (liveness.tunnel_dropped).
        self.on_drop = None
        # Nodes that dial out (D-46): device ID -> verified connections waiting for use. Tunnel loop only.
        self._parked: dict[str, list[_Parked]] = {}
        self._arrived: dict[str, asyncio.Event] = {}
        self._handshakes = 0
        self._dial_server: asyncio.AbstractServer | None = None

    def _call(self, coro, timeout: float = 15):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def listen(self, host: str, port: int, cert_for) -> int:
        """Accept nodes that dial out (D-46); returns the port. `cert_for(device_id)` gives an enrolled device's
        certificate, or None; it is called on a worker thread."""
        async def go():
            self._dial_server = await self.loop.create_server(
                lambda: _DialProtocol(lambda r, w: self._dialed(r, w, cert_for)), host, port)
            return self._dial_server.sockets[0].getsockname()[1]
        return self._call(go())

    async def _dialed(self, r: asyncio.StreamReader, w: asyncio.StreamWriter, cert_for) -> None:
        if self._handshakes >= DIAL_MAX_HANDSHAKES:
            w.close()
            return
        self._handshakes += 1
        kept = False
        try:
            async with asyncio.timeout(15):
                hello = DIAL_HELLO.fullmatch(await r.readuntil(b"\n"))
                if not hello:
                    return
                device = hello.group(1).decode()
                pem = await self.loop.run_in_executor(None, cert_for, device)
                if not pem or not is_certificate(pem):
                    return
                der = x509.load_pem_x509_certificate(pem.encode()).public_bytes(serialization.Encoding.DER)
                sock = w.get_extra_info("socket")
                await w.start_tls(self.identity.client_context(pem), server_hostname="idlemesh-node")
                if w.get_extra_info("ssl_object").getpeercert(binary_form=True) != der:
                    return
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                keepalive(sock)
            self._park(device, _Parked(r, w, der))
            kept = True
        except (OSError, ssl.SSLError, asyncio.TimeoutError, TimeoutError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError):
            pass
        finally:
            self._handshakes -= 1
            if not kept:
                w.close()

    def _park(self, device: str, conn: _Parked) -> None:
        pool = [c for c in self._parked.get(device, []) if c.open] + [conn]
        for old in pool[:-DIAL_MAX_PARKED]:  # the newest are the likeliest to work after a network change
            old.writer.close()
        self._parked[device] = pool[-DIAL_MAX_PARKED:]
        self._arrived.setdefault(device, asyncio.Event()).set()

    async def _take(self, device: str, der: bytes, timeout: float) -> _Parked:
        """A connection on which the node's agent has just answered a ping."""
        deadline = self.loop.time() + timeout
        while (left := deadline - self.loop.time()) > 0:
            pool = self._parked.get(device) or []
            if not pool:
                arrived = self._arrived.setdefault(device, asyncio.Event())
                arrived.clear()
                try:
                    await asyncio.wait_for(arrived.wait(), left)
                except (asyncio.TimeoutError, TimeoutError):
                    break
                continue
            conn = pool.pop()
            ok = False
            try:
                if conn.open and conn.der == der:
                    conn.writer.write(bytes([DIAL_PING]))
                    ok = await asyncio.wait_for(conn.reader.readexactly(1), left) == bytes([DIAL_PING])
                if ok:
                    return conn
            except (OSError, ssl.SSLError, asyncio.TimeoutError, TimeoutError, asyncio.IncompleteReadError):
                pass
            finally:
                if not ok:
                    conn.writer.close()
        raise OSError("the node has no working connection to this coordinator")

    async def _connect(self, remote: str, ctx: ssl.SSLContext, der: bytes, timeout: float = 9):
        """A verified connection to a node's tunnel: dialled now, or one the node dialled earlier (D-46)."""
        if remote.startswith(DIAL_PREFIX):
            conn = await self._take(remote[len(DIAL_PREFIX):], der, timeout)
            return conn.reader, conn.writer
        host, _, port = remote.rpartition(":")
        return await asyncio.wait_for(asyncio.open_connection(host.strip("[]"), int(port), ssl=ctx), timeout)

    async def _connect_pem(self, remote: str, device_cert_pem: str, timeout: float):
        der = x509.load_pem_x509_certificate(device_cert_pem.encode()).public_bytes(serialization.Encoding.DER)
        return await self._connect(remote, self.identity.client_context(device_cert_pem), der, timeout)

    def open(self, owner: str, remote: str, device_cert_pem: str, report_drops: bool = True) -> str:
        """Start a forwarder for one remote stage of deployment `owner`; returns its loopback endpoint.

        `report_drops` is for llama.cpp RPC stages, whose one connection lasts as long as the deployment. A
        replica's llama-server speaks HTTP and closes idle keep-alive connections itself (after 5 s), so its
        forwarder must not call that a lost worker; heartbeats and liveness probes catch a lost replica node."""
        if not is_certificate(device_cert_pem):
            raise TunnelError("device has no enrolled certificate; re-enroll it with a current agent")
        der = x509.load_pem_x509_certificate(device_cert_pem.encode()).public_bytes(serialization.Encoding.DER)
        fwd = _Forwarder(remote, self.identity.client_context(device_cert_pem), der, self._connect,
                         on_drop=(lambda: self.on_drop and self.on_drop(owner, remote)) if report_drops else None)
        self._call(fwd.start())
        self._open.setdefault(owner, []).append(fwd)
        return f"127.0.0.1:{fwd.local_port}"

    def _give_back(self, remote: str, device_cert_pem: str, r, w) -> None:
        """Park a pinged connection again; close one this side dialled."""
        if remote.startswith(DIAL_PREFIX):
            der = x509.load_pem_x509_certificate(device_cert_pem.encode()).public_bytes(serialization.Encoding.DER)
            self._park(remote[len(DIAL_PREFIX):], _Parked(r, w, der))
        else:
            w.close()

    def probe(self, remote: str, device_cert_pem: str, timeout: float = 5) -> None:
        """Complete one handshake to check reachability and identity before a deployment loads."""
        async def go():
            r, w = await self._connect_pem(remote, device_cert_pem, timeout)
            self._give_back(remote, device_cert_pem, r, w)
        try:
            self._call(go(), timeout + 1)
        except ssl.SSLError as e:
            raise TunnelError(f"TLS handshake with {remote} failed: {e.reason or e}") from None
        except (OSError, asyncio.TimeoutError, TimeoutError) as e:
            raise TunnelError(f"cannot reach the worker tunnel at {remote}: {str(e) or 'no answer in time'}") from None

    def alive(self, remote: str, device_cert_pem: str, timeout: float = 0.5, tries: int = 2) -> bool:
        """Whether a node's agent completes a TLS handshake (D-43). Its own process must answer, so a frozen or
        powered-off machine fails, even where a kernel would still accept the TCP connection.

        A slow link must not look dead: a handshake takes two round trips, and a node behind 500 ms of delay each
        way needs 2 s. So the connect and the handshake are timed apart (`probe_waits`): the connect may take
        `timeout * (tries + 1)` (1.5 s by default: a powered-off node never connects), and the handshake then
        gets three times what the connect took, at least `timeout`. A frozen machine connects at once and never
        answers: it fails after `tries` handshakes of `timeout`. A refused connection fails at once."""
        connect_wait = timeout * (tries + 1)

        async def once() -> bool:
            if remote.startswith(DIAL_PREFIX):  # the node's agent answers a ping on a connection it opened
                try:
                    r, w = await self._connect_pem(remote, device_cert_pem, connect_wait)
                except (OSError, ssl.SSLError, ValueError):
                    return False
                self._give_back(remote, device_cert_pem, r, w)
                return True
            host, _, port = remote.rpartition(":")
            host = host.strip("[]")
            for _ in range(max(1, tries)):
                t0 = time.perf_counter()
                try:
                    _, w = await asyncio.wait_for(asyncio.open_connection(host, int(port)), connect_wait)
                except (OSError, asyncio.TimeoutError, TimeoutError):
                    return False  # powered off, cut off, or refused: no point trying again
                try:
                    await asyncio.wait_for(w.start_tls(self.identity.client_context(device_cert_pem),
                                                       server_hostname=host),
                                           probe_waits(time.perf_counter() - t0, timeout))
                    return True
                except (asyncio.TimeoutError, TimeoutError):
                    continue  # connected but silent: frozen, or busy for a moment
                except (OSError, ssl.SSLError):
                    return False
                finally:
                    w.close()
            return False

        try:
            return self._call(once(), max(1, tries) * (connect_wait + probe_waits(connect_wait, timeout)) + 1)
        except Exception:  # noqa: BLE001 - a probe answers yes or no
            return False

    def measure_rtt(self, remote: str, device_cert_pem: str, samples: int = 16, timeout: float = 5) -> dict:
        """Time llama.cpp RPC round trips to an idle worker through its tunnel (spec 7.2 RTT input).

        This is the path every generated token takes: TLS to the agent, the agent's forwarder, the worker,
        and back. After the HELLO handshake it sends `samples` back-to-back DEVICE_COUNT commands (the
        smallest request that gets a reply) and times each. Back-to-back sampling matches the token
        stream, so Wi-Fi power-save wake-ups are not counted. The worker serves one client at a time, so
        call this only while no deployment is connected to it.
        """
        async def go():
            r, w = await self._connect_pem(remote, device_cert_pem, timeout)
            sock = w.get_extra_info("socket")
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                w.write(rpc_command(RPC_CMD_HELLO, bytes(RPC_CONN_CAPS_SIZE)))
                hello = await asyncio.wait_for(rpc_reply(r), timeout)
                if len(hello) < 3 or hello[0] != RPC_PROTO_MAJOR:
                    raise TunnelError(f"worker at {remote} speaks RPC protocol {'.'.join(map(str, hello[:3]))}, "
                                      f"expected {RPC_PROTO_MAJOR}.x")
                times = []
                for _ in range(samples):
                    t0 = time.perf_counter()
                    w.write(rpc_command(RPC_CMD_DEVICE_COUNT, b""))
                    await asyncio.wait_for(rpc_reply(r), timeout)
                    times.append((time.perf_counter() - t0) * 1000)
                return times
            finally:
                w.close()
        try:
            times = self._call(go(), timeout * (samples + 2))
        except ssl.SSLError as e:
            raise TunnelError(f"TLS handshake with {remote} failed: {e.reason or e}") from None
        except (OSError, asyncio.TimeoutError, TimeoutError, asyncio.IncompleteReadError) as e:
            raise TunnelError(f"no RPC reply through the tunnel at {remote}: {str(e) or 'no answer in time'}") from None
        return rtt_summary(times)

    def measure_bandwidth(self, remote: str, device_cert_pem: str, nbytes: int = BULK_DEFAULT_BYTES,
                          timeout: float = 60) -> dict:
        """Time bulk transfers both ways through a node's tunnel, served by the agent itself (S5.2).

        The agent answers the test without involving its worker, so it can run while the worker is idle or
        stopped. A 1 MiB transfer each way first opens the TCP window; then `nbytes` goes up and `nbytes` comes
        down. Each side times what it receives from its first byte, so the start-up round trip is not counted.
        The planning figure is the slower direction: a token's traffic goes both ways.
        """
        if not 0 < nbytes <= BULK_MAX_BYTES:
            raise ValueError(f"nbytes must be between 1 and {BULK_MAX_BYTES}")

        async def upload(r, w, n: int) -> float:
            w.write(bytes([BULK_UPLOAD]) + struct.pack("<Q", n))
            chunk = bytes(1 << 16)
            left = n
            while left:
                w.write(chunk[:min(left, len(chunk))])
                left -= min(left, len(chunk))
                await w.drain()
            got, micros = struct.unpack("<QQ", await r.readexactly(16))
            if got != n:
                raise TunnelError(f"agent received {got} of {n} bytes")
            return n * 8 / max(micros, 1)  # bits per microsecond = Mbps

        async def download(r, w, n: int) -> float:
            w.write(bytes([BULK_DOWNLOAD]) + struct.pack("<Q", n))
            await w.drain()
            left, first, timed = n, None, 0
            while left:
                data = await r.read(min(left, 1 << 16))
                if not data:
                    raise TunnelError(f"connection closed with {left} of {n} bytes still to come")
                left -= len(data)
                if first is None:  # the first read starts the clock, so its bytes are not counted
                    first = time.perf_counter()
                else:
                    timed += len(data)
            seconds = time.perf_counter() - first
            if not timed or seconds <= 0:
                raise TunnelError("transfer too small to time; use more bytes")
            return timed * 8 / 1e6 / seconds

        async def go():
            r, w = await self._connect_pem(remote, device_cert_pem, 10)
            try:
                w.write(bytes([BULK_MAGIC, BULK_VERSION]))
                await w.drain()
                try:
                    hello = await asyncio.wait_for(r.readexactly(2), 10)
                except asyncio.IncompleteReadError:
                    # An agent closes without answering when it is still serving another test (it allows one
                    # at a time, up to 120 s), and an agent older than S5.2 does the same.
                    raise TunnelError(f"the agent at {remote} closed the connection without answering: it may be "
                                      "finishing another test (wait two minutes), or it predates the built-in "
                                      "bandwidth test (update the agent)") from None
                if hello != bytes([BULK_MAGIC, BULK_VERSION]):
                    raise TunnelError(f"the agent at {remote} answered the bandwidth test with {hello.hex()}")
                warm = min(BULK_WARMUP_BYTES, nbytes)
                await upload(r, w, warm)
                await download(r, w, warm)
                t0 = time.perf_counter()
                up = await upload(r, w, nbytes)
                down = await download(r, w, nbytes)
                w.write(bytes([BULK_DONE]))
                await w.drain()
                return up, down, (time.perf_counter() - t0) * 1000
            finally:
                w.close()
        try:
            up, down, ms = self._call(asyncio.wait_for(go(), timeout), timeout + 5)
        except ssl.SSLError as e:
            raise TunnelError(f"TLS handshake with {remote} failed: {e.reason or e}") from None
        except TunnelError:
            raise
        except (asyncio.TimeoutError, TimeoutError):
            raise TunnelError(f"bandwidth test through the tunnel at {remote} failed: no answer within "
                              f"{timeout:g} s") from None
        except (OSError, asyncio.IncompleteReadError, struct.error) as e:
            raise TunnelError(f"bandwidth test through the tunnel at {remote} failed: "
                              f"{str(e) or type(e).__name__}") from None
        return {"up_mbps": round(up, 1), "down_mbps": round(down, 1), "mbps": round(min(up, down), 1),
                "bytes": nbytes, "duration_ms": round(ms, 1)}

    def close(self, owner: str) -> None:
        for fwd in self._open.pop(owner, []):
            try:
                self._call(fwd.stop(), 5)
            except Exception:  # noqa: BLE001 - best effort on teardown
                pass

    def close_all(self) -> None:
        async def stop_dialing():
            if self._dial_server:
                self._dial_server.close()
                self._dial_server = None
            for pool in self._parked.values():
                for c in pool:
                    c.writer.close()
            self._parked.clear()
        try:
            self._call(stop_dialing(), 5)
        except Exception:  # noqa: BLE001 - best effort on teardown
            pass
        for owner in list(self._open):
            self.close(owner)

    def connections(self, owner: str) -> int:
        return sum(f.connections for f in self._open.get(owner, []))

    def bytes_to_devices(self, owner: str) -> int:
        """Bytes llama-server sent to the remote workers of this deployment (weights, graphs, inputs)."""
        return sum(f.bytes_to_device for f in self._open.get(owner, []))
