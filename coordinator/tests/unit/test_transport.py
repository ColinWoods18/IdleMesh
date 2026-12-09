"""Coordinator side of the worker tunnel: pinning, refusal of impostors, and byte-exact forwarding."""
import asyncio
import socket
import ssl
import struct
import threading

import pytest

from idlemesh_coord.fsperm import describe_acl, is_owner_only
from idlemesh_coord.transport import (CoordinatorIdentity, TunnelError, TunnelManager, cert_fingerprint, is_certificate,
                            probe_waits, rpc_command, rtt_summary)


class EchoTLSServer:
    """Stands in for a device tunnel: presents `device`'s certificate and requires `client_cert_pem`."""

    def __init__(self, device: CoordinatorIdentity, client_cert_pem: str):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(device.cert_path, device.key_path)
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cadata=client_cert_pem)
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.writers: set = set()

        async def handle(r, w):
            self.writers.add(w)
            try:
                while data := await r.read(65536):
                    w.write(data)
                    await w.drain()
            except (ConnectionError, ssl.SSLError):
                pass
            w.close()

        async def start():
            return await asyncio.start_server(handle, "127.0.0.1", 0, ssl=ctx)
        self.server = asyncio.run_coroutine_threadsafe(start(), self.loop).result(5)
        self.endpoint = f"127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    def close(self):
        self.loop.call_soon_threadsafe(self.server.close)

    def drop_all(self):
        """The device's side ends every connection (its worker exited, or its link was cut)."""
        for w in list(self.writers):
            self.loop.call_soon_threadsafe(w.close)


@pytest.fixture
def ids(tmp_path):
    return (CoordinatorIdentity(str(tmp_path / "coord")), CoordinatorIdentity(str(tmp_path / "device")),
            CoordinatorIdentity(str(tmp_path / "impostor")))


def test_identity_is_created_once_with_a_private_key(tmp_path):
    a = CoordinatorIdentity(str(tmp_path))
    b = CoordinatorIdentity(str(tmp_path))
    assert a.cert_pem == b.cert_pem and is_certificate(a.cert_pem)
    assert is_owner_only(a.key_path), describe_acl(a.key_path)  # 0600 on POSIX, owner-only ACL on Windows
    assert len(cert_fingerprint(a.cert_pem)) == 64
    assert not is_certificate("k") and not is_certificate("-----BEGIN CERTIFICATE-----\nnot base64\n")


def test_forwarder_carries_bytes_to_the_pinned_device(ids):
    coord, device, _ = ids
    server = EchoTLSServer(device, coord.cert_pem)
    tunnels = TunnelManager(coord)
    try:
        tunnels.probe(server.endpoint, device.cert_pem)
        local = tunnels.open("dep_1", server.endpoint, device.cert_pem)
        host, port = local.split(":")
        payload = bytes(range(256)) * 1024
        with socket.create_connection((host, int(port)), timeout=5) as s:
            s.sendall(payload)
            got = b""
            while len(got) < len(payload):
                got += s.recv(65536)
        assert got == payload and tunnels.connections("dep_1") == 1
    finally:
        tunnels.close_all()
        server.close()


def test_impostor_device_is_refused(ids):
    coord, device, impostor = ids
    server = EchoTLSServer(impostor, coord.cert_pem)  # right address, wrong certificate
    tunnels = TunnelManager(coord)
    try:
        with pytest.raises(TunnelError, match="handshake"):
            tunnels.probe(server.endpoint, device.cert_pem)
    finally:
        server.close()


def test_device_that_does_not_trust_us_is_refused(ids):
    coord, device, impostor = ids
    server = EchoTLSServer(device, impostor.cert_pem)  # device pinned a different coordinator
    tunnels = TunnelManager(coord)
    try:
        local = tunnels.open("dep_2", server.endpoint, device.cert_pem)
        host, port = local.split(":")
        with socket.create_connection((host, int(port)), timeout=5) as s:
            s.sendall(b"hello")
            s.settimeout(5)
            # The forwarder closes, so nothing reaches the worker. Windows may report that close as an
            # abort or reset rather than a clean end of stream; either way no bytes come back.
            try:
                assert s.recv(16) == b""
            except (ConnectionAbortedError, ConnectionResetError):
                pass
    finally:
        tunnels.close_all()
        server.close()


def test_unreachable_tunnel_and_missing_certificate(ids):
    coord, device, _ = ids
    tunnels = TunnelManager(coord)
    with pytest.raises(TunnelError, match="cannot reach"):
        tunnels.probe("127.0.0.1:1", device.cert_pem, timeout=1)
    with pytest.raises(TunnelError, match="no enrolled certificate"):
        tunnels.open("dep_3", "127.0.0.1:1", "placeholder")


class FakeRpcWorker(EchoTLSServer):
    """A device tunnel in front of a llama.cpp RPC worker that answers HELLO and DEVICE_COUNT after `delay_s`."""

    def __init__(self, device: CoordinatorIdentity, client_cert_pem: str, delay_s: float, major: int = 8):
        super().__init__(device, client_cert_pem)
        self.server.close()
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(device.cert_path, device.key_path)
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cadata=client_cert_pem)

        async def handle(r, w):
            try:
                while True:
                    cmd = (await r.readexactly(1))[0]
                    (size,) = struct.unpack("<Q", await r.readexactly(8))
                    await r.readexactly(size)
                    await asyncio.sleep(delay_s)
                    reply = bytes([major, 0, 1, 0]) + bytes(24) if cmd == 14 else struct.pack("<I", 1)
                    w.write(struct.pack("<Q", len(reply)) + reply)
                    await w.drain()
            except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
                pass
            w.close()

        async def start():
            return await asyncio.start_server(handle, "127.0.0.1", 0, ssl=ctx)
        self.server = asyncio.run_coroutine_threadsafe(start(), self.loop).result(5)
        self.endpoint = f"127.0.0.1:{self.server.sockets[0].getsockname()[1]}"


def test_rpc_framing_matches_llama_cpp():
    assert rpc_command(14, bytes(24)) == b"\x0e" + struct.pack("<Q", 24) + bytes(24)
    assert rpc_command(15, b"") == b"\x0f" + bytes(8)
    s = rtt_summary([10.0, 12.0, 11.0, 40.0])
    assert s["mean_ms"] == 18.25 and s["median_ms"] == 11.5 and s["min_ms"] == 10.0 and s["samples"] == 4


def test_measure_rtt_times_rpc_round_trips_through_the_tunnel(ids):
    coord, device, _ = ids
    worker = FakeRpcWorker(device, coord.cert_pem, delay_s=0.02)
    try:
        m = TunnelManager(coord).measure_rtt(worker.endpoint, device.cert_pem, samples=8)
        assert m["samples"] == 8 and 19 <= m["min_ms"] and m["mean_ms"] < 60, m
    finally:
        worker.close()


def test_measure_rtt_rejects_another_rpc_protocol_and_impostors(ids):
    coord, device, impostor = ids
    old = FakeRpcWorker(device, coord.cert_pem, delay_s=0, major=3)
    fake = FakeRpcWorker(impostor, coord.cert_pem, delay_s=0)
    try:
        with pytest.raises(TunnelError, match="RPC protocol 3.0.1"):
            TunnelManager(coord).measure_rtt(old.endpoint, device.cert_pem, samples=2)
        with pytest.raises(TunnelError, match="handshake"):
            TunnelManager(coord).measure_rtt(fake.endpoint, device.cert_pem, samples=2)
    finally:
        old.close()
        fake.close()


def test_liveness_probe_tells_an_answering_agent_from_a_silent_or_absent_one(ids):
    """D-43: the agent must answer the TLS handshake; a machine whose kernel accepts TCP but whose agent is frozen
    fails after the handshake tries, and a closed port fails at once."""
    import time
    coord, device, _ = ids
    tunnels = TunnelManager(coord)
    up = EchoTLSServer(device, coord.cert_pem)
    assert tunnels.alive(up.endpoint, device.cert_pem, timeout=0.2, tries=2)

    frozen = socket.socket()
    frozen.bind(("127.0.0.1", 0))
    frozen.listen(8)  # the kernel completes the connect; nothing ever speaks TLS
    t0 = time.perf_counter()
    assert not tunnels.alive(f"127.0.0.1:{frozen.getsockname()[1]}", device.cert_pem, timeout=0.2, tries=2)
    assert 0.35 < time.perf_counter() - t0 < 1.5
    frozen.close()

    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    t0 = time.perf_counter()
    assert not tunnels.alive(f"127.0.0.1:{port}", device.cert_pem, timeout=0.2, tries=2)
    assert time.perf_counter() - t0 < 1.0
    up.close()


def test_a_slow_connect_buys_the_handshake_more_time():
    """A node behind 500 ms each way connects after about 1 s; its handshake needs about 1 s more. It gets 3 s
    instead of the 0.5 s that would call it lost. A fast connect keeps the short wait, so a frozen node on a
    fast link is still caught quickly."""
    assert probe_waits(1.0, 0.5) == 3.0
    assert probe_waits(0.002, 0.5) == 0.5


def test_forwarder_reports_a_stage_connection_the_device_dropped(ids):
    """D-43: llama.cpp never reconnects a stage, so a connection the device's side ends breaks the deployment.
    llama-server closing its side, or the coordinator closing the tunnel, is not a drop."""
    import time
    coord, device, _ = ids
    tunnels = TunnelManager(coord)
    drops = []
    tunnels.on_drop = lambda owner, remote: drops.append((owner, remote))
    srv = EchoTLSServer(device, coord.cert_pem)
    host, port = tunnels.open("dep_a", srv.endpoint, device.cert_pem).split(":")

    def connected():
        s = socket.create_connection((host, int(port)), timeout=5)
        s.sendall(b"x")
        assert s.recv(1) == b"x"
        return s

    def wait_for(n):
        t0 = time.perf_counter()
        while len(drops) < n and time.perf_counter() - t0 < 3:
            time.sleep(0.02)
        time.sleep(0.2)

    connected().close()  # llama-server closes first: not a drop
    wait_for(1)
    assert drops == []

    s = connected()
    srv.drop_all()  # the device ends it
    wait_for(1)
    assert drops == [("dep_a", srv.endpoint)]
    s.close()

    s = connected()
    tunnels.close("dep_a")  # an unload: not a drop
    wait_for(2)
    assert drops == [("dep_a", srv.endpoint)]
    s.close()
    srv.close()


def test_a_replica_forwarder_does_not_report_the_device_closing(ids):
    """A replica's llama-server closes idle HTTP keep-alive connections after 5 s. On the machines (2026-12-09)
    each close was taken as a lost worker and the fleet replaced the replica every few seconds."""
    import time
    coord, device, _ = ids
    tunnels = TunnelManager(coord)
    drops = []
    tunnels.on_drop = lambda owner, remote: drops.append((owner, remote))
    srv = EchoTLSServer(device, coord.cert_pem)
    host, port = tunnels.open("dep_r", srv.endpoint, device.cert_pem, report_drops=False).split(":")
    s = socket.create_connection((host, int(port)), timeout=5)
    s.sendall(b"x")
    assert s.recv(1) == b"x"
    srv.drop_all()  # the device ends it, as llama-server does with an idle connection
    time.sleep(0.5)
    assert drops == []
    s.close()
    tunnels.close("dep_r")
    srv.close()
