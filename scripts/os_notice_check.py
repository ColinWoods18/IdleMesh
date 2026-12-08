"""Windows check for D-43 part D: an agent told by Windows that it is shutting down or going to sleep tells the
coordinator at once, and the coordinator takes the node's deployment out of service in about a second (without
the notice, the 15 s heartbeat timeout).

It starts a local coordinator (fake runtime, plain HTTP on loopback, a throwaway data folder), enrolls three
simulated agents built for Windows, deploys a model split across them, then sends one agent's hidden window the
message Windows sends: WM_QUERYENDSESSION (shutdown), then, once the node is back, WM_POWERBROADCAST with
PBT_APMSUSPEND (sleep). Everything it starts is stopped, and its folder deleted, at the end.

Usage (Windows): python scripts/os_notice_check.py --agent path\\to\\idlemesh-agent.exe
"""
import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PASS = "notice check passphrase long enough"
WM_QUERYENDSESSION, WM_POWERBROADCAST, PBT_APMSUSPEND = 0x0011, 0x0218, 0x0004
CLASS = "IdleMeshAgentNotices"


class Api:
    def __init__(self, base):
        self.base, self.cookie, self.csrf = base, None, None

    def call(self, method, path, body=None):
        headers = {"Content-Type": "application/json"}
        if self.cookie:
            headers["Cookie"], headers["X-CSRF-Token"] = self.cookie, self.csrf
        req = urllib.request.Request(self.base + path, method=method, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                cookie = r.headers.get("Set-Cookie")
                if cookie:
                    self.cookie = cookie.split(";")[0]
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")


def window_of(pid: int) -> int | None:
    """The agent's hidden notice window (os_notice.rs), found by its class and process."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    found = []
    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def each(hwnd, _):
        name = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, name, 64)
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if name.value == CLASS and owner.value == pid:
            found.append(hwnd)
        return True

    user32.EnumWindows(proc(each), 0)
    return found[0] if found else None


def send(hwnd: int, msg: int, wparam: int) -> int:
    """SendMessageTimeout, as Windows itself does: the agent's handler holds it while the message goes out."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    result = ctypes.c_size_t()
    user32.SendMessageTimeoutW(wintypes.HWND(hwnd), msg, wparam, 0, 0x0002, 5000, ctypes.byref(result))  # ABORTIFHUNG
    return result.value


def wait(cond, timeout, step=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(step)
    return False


def main() -> int:
    if sys.platform != "win32":
        sys.exit("Windows only: it sends the agent's window the messages Windows sends at shutdown and sleep.")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--agent", required=True, help="idlemesh-agent.exe built for Windows")
    ap.add_argument("--port", type=int, default=18899)
    a = ap.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="idlemesh-notice-"))
    base = f"http://127.0.0.1:{a.port}"
    env = dict(os.environ, IDLEMESH_DATA_DIR=str(tmp))
    server = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "dev_server.py"), "--insecure-http", "--fresh",
                               "--port", str(a.port)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    agents: list[subprocess.Popen] = []
    logs = []
    failed = []

    def check(ok, label):
        print(("PASS " if ok else "FAIL ") + label, flush=True)
        if not ok:
            failed.append(label)
        return ok

    try:
        s = Api(base)
        if not wait(lambda: _up(base), 30, 0.25):
            return check(False, "coordinator started") or 1
        st, g = s.call("POST", "/api/v1/groups", {"name": "Notice check", "owner_login": "owner",
                                                  "owner_display_name": "Owner", "passphrase": PASS})
        gid = g["group_id"]
        st, info = s.call("POST", "/api/v1/auth/login", {"group_id": gid, "login": "owner", "passphrase": PASS})
        s.csrf = info["csrf_token"]
        devices = []
        for name, profile, cap in [("Mac Studio", "mac-studio", 64), ("HP EliteBook", "hp-elitebook", 8),
                                   ("Ubuntu VM", "ubuntu-vm", 4.5)]:
            code = s.call("POST", "/api/v1/devices/enrollment-codes", {})[1]["code"]
            state = tmp / f"{profile}.json"
            out = subprocess.run([a.agent, "enroll", "--coordinator", base, "--code", code, "--name", name,
                                  "--memory-cap-gb", str(cap), "--state", str(state), "--simulate", profile],
                                 capture_output=True, text=True)
            if not check(out.returncode == 0, f"enrolled {name}"):
                print(out.stderr[-800:])
                return 1
            log = open(tmp / f"{profile}.log", "w")
            logs.append(log)
            agents.append(subprocess.Popen([a.agent, "run", "--state", str(state)], stdout=log,
                                           stderr=subprocess.STDOUT))
            devices.append(name)

        def ready():
            ds = s.call("GET", f"/api/v1/groups/{gid}/devices")[1]["devices"]
            return len(ds) == 3 and all(d["state"] == "ready" for d in ds)

        check(wait(ready, 20, 0.5), "three agents heartbeating and ready")
        for notice, msg, wparam, words in [("shutdown", WM_QUERYENDSESSION, 0, "shutting down"),
                                           ("sleep", WM_POWERBROADCAST, PBT_APMSUSPEND, "going to sleep")]:
            st, dep = s.call("POST", f"/api/v1/groups/{gid}/deployment", {"model": "pilot-test-c"})
            if not check(st == 200, f"[{notice}] model split across the three agents"):
                print(dep)
                break
            dep_id = dep["deployment_id"]
            time.sleep(6)  # one heartbeat, so the agent holds its assignment
            target = 2  # the Ubuntu VM agent
            hwnd = window_of(agents[target].pid)
            if not check(hwnd is not None, f"[{notice}] found the agent's notice window"):
                break
            t0 = time.perf_counter()
            answered = send(hwnd, msg, wparam)
            held = time.perf_counter() - t0
            check(answered == 1, f"[{notice}] the agent let Windows go ahead (after {held:.2f} s)")

            def gone():
                d = s.call("GET", f"/api/v1/groups/{gid}/deployment")[1]
                return d.get("deployment_id") != dep_id or d.get("state") == "unavailable"

            check(wait(gone, 15), f"[{notice}] deployment out of service")
            took = time.perf_counter() - t0
            check(took < 3, f"[{notice}] out of service {took:.2f} s after the notice (heartbeat timeout: 15 s)")
            text = (tmp / "ubuntu-vm.log").read_text(errors="replace")
            check(f"told the coordinator this node is going ({notice})" in text,
                  f"[{notice}] agent log: told the coordinator")
            # Not really shutting down: its next heartbeat brings it back.
            check(wait(ready, 30, 0.5), f"[{notice}] the node is back on its next heartbeat")
            _ = words
    finally:
        for p in agents:
            p.terminate()
        server.terminate()
        for p in agents + [server]:
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        for f in logs:
            f.close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("os notice check: " + ("FAILED: " + "; ".join(failed) if failed else "all passed"))
    return 1 if failed else 0


def _up(base):
    try:
        with urllib.request.urlopen(base + "/api/v1/health", timeout=2) as r:
            return r.status < 500
    except urllib.error.HTTPError as e:
        return e.code < 500
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(main())
