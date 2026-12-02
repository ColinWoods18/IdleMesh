"""A real agent keeps reaching its coordinator after the network silently drops its connection.

A relay sits between the agent and the coordinator. At a moment the test chooses, the relay freezes every
connection open at that moment (it keeps them open and forwards nothing, as a Wi-Fi drop or a sleeping
router does) while new connections work. The agent must be heartbeating again within a few intervals.

Found on the MacBook on campus Wi-Fi (2026-12-01): heartbeats failed for minutes until the agent restarted.
The agent now logs every cause of a failed heartbeat and replaces its client after two failures in a row.
"""
import socket
import subprocess
import threading
import time

import pytest
from live import AGENT, coordinator, enroll_agent, owner_client, until

from idlemesh_coord.runtime.fake import FakeRuntime
from idlemesh_coord.store import parse

pytestmark = pytest.mark.skipif(not AGENT.exists(), reason="agent not built")


class FreezingRelay:
    """TCP relay to `target`; `freeze()` silences the connections open now and leaves new ones working."""

    def __init__(self, target_port: int):
        self.target = ("127.0.0.1", target_port)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.generation = 0
        self.lock = threading.Lock()
        self.socks: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def freeze(self) -> None:
        with self.lock:
            self.generation += 1

    def close(self) -> None:
        self.listener.close()
        with self.lock:
            for s in self.socks:
                s.close()

    def _accept(self) -> None:
        while True:
            try:
                a, _ = self.listener.accept()
            except OSError:
                return
            b = socket.create_connection(self.target)
            with self.lock:
                gen = self.generation
                self.socks += [a, b]
            for src, dst in ((a, b), (b, a)):
                threading.Thread(target=self._pump, args=(src, dst, gen), daemon=True).start()

    def _pump(self, src: socket.socket, dst: socket.socket, gen: int) -> None:
        try:
            while data := src.recv(65536):
                if self.generation == gen:  # a frozen connection swallows what it is sent
                    dst.sendall(data)
        except OSError:
            pass


def test_agent_heartbeats_again_after_its_connection_freezes(tmp_path):
    with coordinator(tmp_path, FakeRuntime(0)) as (base, app):
        relay = FreezingRelay(int(base.rsplit(":", 1)[1]))
        via = f"http://127.0.0.1:{relay.port}"
        c, gid = owner_client(base)
        state = enroll_agent(c, via, tmp_path, "Wi-Fi laptop", "hp-elitebook")
        log = tmp_path / "agent.log"
        agent = subprocess.Popen([str(AGENT), "run", "--state", str(state)], stdout=open(log, "w"),
                                 stderr=subprocess.STDOUT)
        try:
            def last_seen():
                return parse(app.state.store.one("SELECT last_seen FROM devices WHERE group_id = ?",
                                                 (gid,))["last_seen"])
            until(lambda: "heartbeat ok" in log.read_text(), 20, "first heartbeat")
            time.sleep(6)  # a pooled connection exists and is idle between heartbeats
            relay.freeze()
            frozen_at = last_seen()
            until(lambda: last_seen() > frozen_at, 45, "a heartbeat after the freeze")
            text = log.read_text()
            assert "heartbeat ok" in text.split("coordinator unreachable")[-1], text[-2000:]
        finally:
            agent.terminate()
            agent.wait(15)
            relay.close()
