"""Nodes that dial out to the coordinator (D-46): verified before they count, pinged before use."""
import socket
import ssl
import threading
import time

import pytest

from idlemesh_coord.transport import CoordinatorIdentity, TunnelError, TunnelManager

PING = 0xB8


class Dialer:
    """Stands in for an agent: dials the coordinator, then acts as the TLS server, as agent/src/tunnel.rs does."""

    def __init__(self, port: int, device: CoordinatorIdentity, coord_pem: str, name: str = "dev_a",
                 answers: bool = True):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(device.cert_path, device.key_path)
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cadata=coord_pem)
        raw = socket.create_connection(("127.0.0.1", port), timeout=5)
        raw.sendall(f"IDLEMESH-DIAL/1 {name}\n".encode())
        raw.settimeout(10)
        self.answers, self.error, self.sock = answers, None, raw
        self.thread = threading.Thread(target=self._run, args=(ctx,), daemon=True)
        self.thread.start()

    def _run(self, ctx):
        try:
            self.sock = ctx.wrap_socket(self.sock, server_side=True)
            used = False
            while data := self.sock.recv(65536):
                if not used and data[0] == PING:
                    if not self.answers:
                        continue
                    self.sock.sendall(data[:1])
                    data = data[1:]
                if data:
                    used = True
                    self.sock.sendall(data)  # the "worker" echoes
        except (OSError, ssl.SSLError) as e:
            self.error = e

    def close(self):
        self.sock.close()


@pytest.fixture
def setup(tmp_path):
    coord, device = CoordinatorIdentity(str(tmp_path / "coord")), CoordinatorIdentity(str(tmp_path / "device"))
    tm = TunnelManager(coord)
    port = tm.listen("127.0.0.1", 0, {"dev_a": device.cert_pem}.get)
    made = []

    def dial(identity=device, **kw):
        d = Dialer(port, identity, coord.cert_pem, **kw)
        made.append(d)
        return d
    yield tm, device, dial, port, tmp_path
    for d in made:
        d.close()
    tm.close_all()


def _parked(tm) -> int:
    return len(tm._parked.get("dev_a", []))


def _until(pred, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _echo(local: str, payload: bytes) -> bytes:
    host, port = local.split(":")
    with socket.create_connection((host, int(port)), timeout=5) as s:
        s.sendall(payload)
        out = b""
        while len(out) < len(payload):
            data = s.recv(65536)
            if not data:
                break
            out += data
        return out


def test_bytes_flow_over_a_connection_the_node_opened(setup):
    tm, device, dial, _, _ = setup
    dial()
    tm.probe("dial:dev_a", device.cert_pem)
    assert _until(lambda: _parked(tm) == 1)  # a probe gives its connection back
    local = tm.open("dep_1", "dial:dev_a", device.cert_pem)
    payload = bytes(range(1, 180)) * 4000
    assert _echo(local, payload) == payload
    assert _parked(tm) == 0  # in use: no longer spare


def test_a_node_that_connects_later_is_waited_for(setup):
    tm, device, dial, _, _ = setup
    threading.Timer(0.5, dial).start()
    tm.probe("dial:dev_a", device.cert_pem, timeout=4)


def test_an_impostor_or_unknown_node_is_never_parked(setup):
    tm, device, dial, port, tmp_path = setup
    dial(CoordinatorIdentity(str(tmp_path / "impostor")))  # right ID, wrong certificate
    dial(name="dev_unknown")
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(b"GET / HTTP/1.1\r\n\r\n")
    time.sleep(1)
    assert not any(tm._parked.values())
    with pytest.raises(TunnelError, match="no working connection"):
        tm.probe("dial:dev_a", device.cert_pem, timeout=0.5)
    dial()  # the real one still gets through
    tm.probe("dial:dev_a", device.cert_pem)


def test_a_frozen_or_vanished_node_is_not_alive_and_a_fresh_connection_is_preferred(setup):
    tm, device, dial, _, _ = setup
    assert not tm.alive("dial:dev_a", device.cert_pem, timeout=0.2)
    frozen = dial(answers=False)
    assert _until(lambda: _parked(tm) == 1)
    assert not tm.alive("dial:dev_a", device.cert_pem, timeout=0.2)
    gone = dial()
    assert _until(lambda: _parked(tm) == 1)
    gone.close()
    dial()
    assert _until(lambda: tm.alive("dial:dev_a", device.cert_pem, timeout=0.5))
    frozen.close()


def test_a_dropped_stage_is_reported(setup):
    tm, device, dial, _, _ = setup
    dropped = []
    tm.on_drop = lambda owner, remote: dropped.append((owner, remote))
    d = dial()
    local = tm.open("dep_1", "dial:dev_a", device.cert_pem)
    host, port = local.split(":")
    with socket.create_connection((host, int(port)), timeout=5) as s:
        s.sendall(b"x")
        assert s.recv(1) == b"x"
        d.sock.shutdown(socket.SHUT_RDWR)
        assert _until(lambda: dropped == [("dep_1", "dial:dev_a")])


def test_spare_connections_are_capped_and_the_newest_are_kept(setup):
    tm, device, dial, _, _ = setup
    for _ in range(9):
        dial()
    assert _until(lambda: _parked(tm) == 6)
    tm.probe("dial:dev_a", device.cert_pem)
