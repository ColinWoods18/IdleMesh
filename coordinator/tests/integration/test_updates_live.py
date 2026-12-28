"""Pushed updates end to end (D-53): a real agent in a versions/ layout and a real coordinator over HTTP. The agent
verifies, downloads and stages a published release, exits with 42 when told to switch, and the new version
confirms itself and removes nothing it still needs.

The release key is built into the agent, so this needs an agent built with a known key:

    python scripts/release.py --key K.pem keygen
    IDLEMESH_RELEASE_KEYS=<its public key> cargo build   (in agent/, into its own target folder)
    IDLEMESH_TEST_RELEASE_KEY=K.pem IDLEMESH_UPDATE_AGENT_BIN=<that idlemesh-agent> pytest this file

The stand-in launcher below does what installer/linux/launcher and the Windows runner do (both tested on their
own): `next` becomes `current`, exit 42 starts it at once.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from live import EXE, coordinator, owner_client, until

from idlemesh_coord.runtime.fake import FakeRuntime

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("release", ROOT / "scripts" / "release.py")
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)

KEY = os.environ.get("IDLEMESH_TEST_RELEASE_KEY")
AGENT = os.environ.get("IDLEMESH_UPDATE_AGENT_BIN")
PLATFORM = {"win32": "windows-x86_64", "linux": "linux-x86_64", "darwin": "macos-aarch64"}[sys.platform]
pytestmark = pytest.mark.skipif(not (KEY and AGENT and Path(AGENT).exists()),
                                reason="needs IDLEMESH_TEST_RELEASE_KEY and an agent built with its public key")


def _release(tmp_path, version, sequence):
    src = tmp_path / f"build-{version}"
    src.mkdir()
    shutil.copy2(AGENT, src / f"idlemesh-agent{EXE}")
    (src / "NOTES.txt").write_text(f"release {version}\n", encoding="utf-8")
    return release.make(src, tmp_path / "releases", PLATFORM, version, release.load_key(Path(KEY)), None, None,
                        sequence)


def _launch(app_dir: Path, state: Path, log: Path, running: dict):
    """The launcher's loop: returns the exit codes it saw, one per run. running["p"] is the agent now."""
    codes = []
    while not running.get("stop"):
        nxt = app_dir / "next"
        if nxt.exists():
            (app_dir / "previous").write_text((app_dir / "current").read_text())
            (app_dir / "current").write_text(nxt.read_text())
            nxt.unlink()
        v = (app_dir / "current").read_text().strip()
        with open(log, "a") as out:
            p = running["p"] = subprocess.Popen([str(app_dir / "versions" / v / f"idlemesh-agent{EXE}"), "run",
                                                 "--state", str(state), "--assume-idle"],
                                                stdout=out, stderr=subprocess.STDOUT)
            codes.append(p.wait())
        if codes[-1] != 42:
            return codes
    return codes


def test_a_published_release_is_staged_switched_to_and_confirmed(tmp_path):
    keys = [release.public_b64(release.load_key(Path(KEY)))]
    with coordinator(tmp_path, FakeRuntime(), release_keys=keys, update_soak_min=0.05,
                     update_confirm_min=5) as (base, app):
        c, gid = owner_client(base)
        v1, v2 = _release(tmp_path, "2026.12.28-1", 1), _release(tmp_path, "2026.12.28-2", 2)
        app_dir = tmp_path / "app"
        shutil.copytree(v1, app_dir / "versions" / v1.name)
        (app_dir / "current").write_text(v1.name + "\n")
        # Publish v2 the way `pilot release publish` does.
        m = json.loads((v2 / "manifest.json").read_text())
        for f in m["files"]:
            r = c.put(f"/api/v1/releases/{PLATFORM}/{v2.name}/files/{f['name']}", content=(v2 / f["name"]).read_bytes())
            assert r.status_code == 200, r.text
        r = c.post(f"/api/v1/releases/{PLATFORM}/{v2.name}",
                   json={"manifest": (v2 / "manifest.json").read_text(), "signature": (v2 / "manifest.sig").read_text()})
        assert r.status_code == 200, r.text

        code = c.post("/api/v1/devices/enrollment-codes").json()["code"]
        state = tmp_path / "state.json"
        agent = app_dir / "versions" / v1.name / f"idlemesh-agent{EXE}"
        out = subprocess.run([str(agent), "enroll", "--coordinator", base, "--code", code, "--name", "updater",
                              "--memory-cap-gb", "1", "--state", str(state)], capture_output=True, text=True)
        assert out.returncode == 0, out.stderr
        assert c.post("/api/v1/rollouts", json={"version": v2.name}).status_code == 200

        log = tmp_path / "agent.log"
        result, running = {}, {}
        t = threading.Thread(target=lambda: result.setdefault("codes", _launch(app_dir, state, log, running)),
                             daemon=True)
        t.start()
        try:
            _follow(c, gid, app_dir, v1, v2, log, app, t, result)
        finally:
            running["stop"] = True
            if running.get("p") and running["p"].poll() is None:
                running["p"].kill()
                running["p"].wait()


def _follow(c, gid, app_dir, v1, v2, log, app, t, result):
    """Stage, switch, confirm, and the rollout going on."""
    def versions():
        return c.get(f"/api/v1/groups/{gid}/versions").json()["devices"]
    until(lambda: any(d["release"] == v2.name for d in versions()), 180, "the node to run v2")
    assert (app_dir / "current").read_text().strip() == v2.name
    until(lambda: (app_dir / "versions" / v2.name / "confirmed").exists(), 60, "v2 to confirm itself")
    assert (app_dir / "versions" / v1.name).is_dir(), "the previous version is kept"
    got = json.loads((app_dir / "versions" / v2.name / "manifest.json").read_text())
    assert got["version"] == v2.name and not list((app_dir / "versions").glob("*.part"))
    until(lambda: c.get("/api/v1/rollouts").json()[0]["stage"] in ("all", "done"), 60, "the rollout to go on")
    text = log.read_text(errors="replace")
    assert "update staged" in text and "switching to the staged release" in text, text[-3000:]
    # Stop the agent: a revoked device exits 2, which ends the launcher.
    dev = versions()[0]["device_id"]
    with app.state.store.tx() as tx:
        tx.execute("UPDATE devices SET status = 'revoked' WHERE id = ?", (dev,))
    t.join(120)
    assert result["codes"][0] == 42, result
