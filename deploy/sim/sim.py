"""Simulated fleet: one coordinator and many agents in Docker, on several subnets with shaped links.

For the Sprint 5 checks (docs/runbooks/sprint5-hardware-checks.md) without the real machines. See README.md.

  python deploy/sim/sim.py check               up, the runbook's checks (network, bandwidth, deploy, bench), then down
  python deploy/sim/sim.py up [--hours 2]      build, start the coordinator, enroll and start every node; every
                                               container stops itself after --hours (0: no limit)
  python deploy/sim/sim.py status              containers, then `pilot devices` and `pilot network`
  python deploy/sim/sim.py pilot network       any scripts/pilot.py command, against the simulated coordinator
  python deploy/sim/sim.py netem wifi-1 delay 20ms rate 10mbit     change a node's link now, both ways ("off" removes it)
  python deploy/sim/sim.py pause lab-a-1       also: unpause, stop, start, restart, kill (churn)
  python deploy/sim/sim.py move wifi-1 lab-a   move a node to another subnet (it restarts, like a laptop)
  python deploy/sim/sim.py logs wifi-1 [-f]    a node's or the coordinator's output
  python deploy/sim/sim.py down                stop everything and delete what the run wrote (node disks,
                                               database, enrollments; --keep-data keeps them); also stops Docker
                                               Desktop's VM (vmmemWSL) if nothing else runs in Docker: --release
                                               stops it anyway, --keep-docker never
  python deploy/sim/sim.py clean               down, plus the fleet's images, build cache and agent test volumes

Everything it generates (compose file, node configs, the owner passphrase, the pilot session, the model) is
kept in deploy/sim/.data/, which git ignores. Nothing here starts at boot (D-21), and nothing outlives --hours.
"""
import argparse
import hashlib
import json
import os
import secrets
import shutil
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DATA = HERE / ".data"
PILOT_DIR = DATA / "pilot"              # IDLEMESH_DATA_DIR for scripts/pilot.py: certificate and session
NODES_DIR = DATA / "nodes"              # one node.yaml per node, mounted read-only into the agents
MODELS_DIR = DATA / "models"
COMPOSE = DATA / "compose.yml"
PASSPHRASE = DATA / "owner-passphrase"
PROJECT = "idlemesh-sim"
IMAGES = {"coordinator": f"{PROJECT}/coordinator:latest", "agent": f"{PROJECT}/agent:latest"}
LOGIN = "owner"

sys.path.insert(0, str(ROOT / "coordinator"))
from idlemesh_coord.catalog import MODEL_FILES, PROBE_MODEL  # noqa: E402


def run(*args: str, check: bool = True, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), check=check, **kw)


def compose(*args: str, check: bool = True, **kw) -> subprocess.CompletedProcess:
    if not COMPOSE.exists():
        sys.exit("No simulated fleet yet. Run: python deploy/sim/sim.py up")
    return run("docker", "compose", "-p", PROJECT, "-f", str(COMPOSE), *args, check=check, **kw)


def load_fleet(path: Path) -> dict:
    fleet = yaml.safe_load(path.read_text())
    host = fleet.get("coordinator_host")
    if host:  # an agent on the coordinator's own machine (D-42): it shares the coordinator's network
        fleet["coordinator_host"] = {**host, "subnet": None, "host": True}
    names = [n["name"] for n in all_nodes(fleet)]
    if len(set(names)) != len(names):
        sys.exit("fleet: node names must be unique")
    if host and host["cap_gb"] >= host["memory_gb"]:
        sys.exit(f"fleet: {host['name']}: cap_gb must be below memory_gb (the worker needs headroom)")
    for n in fleet["nodes"]:
        if n["subnet"] not in fleet["subnets"]:
            sys.exit(f"fleet: {n['name']} is on unknown subnet {n['subnet']!r}")
        if n["cap_gb"] >= n["memory_gb"]:
            sys.exit(f"fleet: {n['name']}: cap_gb must be below memory_gb (the worker needs headroom)")
    total = fleet_memory_gb(fleet)
    budget = float(fleet.get("memory_budget_gb", DEFAULT_BUDGET_GB))
    if total > budget + 1e-9:
        sys.exit(f"fleet: the containers' memory limits add up to {total:.2f} GB, over memory_budget_gb "
                 f"({budget:g} GB). Shrink nodes in fleet.yaml; the budget keeps the PC usable for other work.")
    return fleet


DEFAULT_BUDGET_GB = 4.0   # hard limits of every container together, coordinator included (README, Sizing)
HEADROOM_GB = 1.0         # free memory Windows must keep beyond the fleet's limits before `up` starts it
LF = "\n"                 # files the Linux containers read are written with Unix line ends, on Windows too
# Disk (2026-12-08: Docker's disk file filled C: and Docker's VM died). Builds run in a builder of their own, so
# their cache is capped and never mixed with other projects'; a run's containers and disks go at `down`.
BUILDER = f"{PROJECT}-builder"
BUILDER_MEMORY = "2g"     # the builder container's memory limit (compiling llama.cpp with 1 job needs ~1 GB)
BUILD_CACHE_GB = 6        # the builder's cache is trimmed to this after every build
MIN_FREE_DISK_GB = 20     # no build or `up` with less free space on the disk Docker keeps its data on
LABEL = "org.idlemesh.sim=1"


def fleet_memory_gb(fleet: dict) -> float:
    """The sum of every container's hard memory limit: the most the fleet can ever use."""
    return float(fleet.get("coordinator_memory_gb", 0.75)) + sum(n["memory_gb"] for n in all_nodes(fleet))


def free_memory_gb() -> float | None:
    """Free physical memory on this machine (Windows), or None where it cannot be read."""
    if sys.platform != "win32":
        return None
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                    ("avail", ctypes.c_ulonglong), ("total_page", ctypes.c_ulonglong),
                    ("avail_page", ctypes.c_ulonglong), ("total_virtual", ctypes.c_ulonglong),
                    ("avail_virtual", ctypes.c_ulonglong), ("avail_ext", ctypes.c_ulonglong)]
    st = Status()
    st.length = ctypes.sizeof(Status)
    return st.avail / 1e9 if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)) else None


def vm_running() -> bool:
    """Whether Docker's WSL VM runs. `wsl -d docker-desktop ...` would start it, so ask first."""
    r = run("wsl", "-l", "--running", check=False, capture_output=True)
    return "docker-desktop" in r.stdout.decode("utf-16-le", errors="ignore").replace("\x00", "")


def reclaim_vm_memory(quiet: bool = False) -> None:
    """Hand Docker's VM page cache (model files, images) back to Windows. Safe with other containers running:
    only clean cache is dropped. Without it vmmemWSL kept 2.8 GB after a run (2026-12-08). Never starts the VM."""
    if sys.platform != "win32" or not vm_running():
        return
    r = run("wsl", "-d", "docker-desktop", "sh", "-c",
            "sync; echo 3 > /proc/sys/vm/drop_caches; echo 1 > /proc/sys/vm/compact_memory",
            check=False, capture_output=True)
    if not quiet:
        print("Docker's VM cache handed back to Windows" if r.returncode == 0
              else "could not reach Docker's VM to hand back its cache (wsl -d docker-desktop)")


VM_LIMIT_GB = float(os.environ.get("IDLEMESH_SIM_VM_LIMIT_GB", 4.5))  # vmmemWSL (Docker's whole VM, other projects' containers
# included) above this stops the work; 4.5 suits a 16 GB laptop, and a bigger machine may set more
GUARD_EVERY_S = 15


def vm_memory_gb() -> float | None:
    """vmmemWSL's memory on Windows (what Task Manager shows), or None if it cannot be read."""
    if sys.platform != "win32":
        return None
    r = run("powershell", "-NoProfile", "-Command",
            "(Get-Process vmmemWSL -ErrorAction SilentlyContinue | Measure-Object WorkingSet64 -Sum).Sum",
            check=False, capture_output=True, text=True)
    try:
        return int(r.stdout.strip() or 0) / 1e9
    except ValueError:
        return None


class MemoryGuard(threading.Thread):
    """While a build or a run goes on (2026-12-08: vmmemWSL reached 5.5 GB during a build): every GUARD_EVERY_S it
    hands the VM's file cache back to Windows, and if vmmemWSL is still over `limit_gb` at two checks in a row it
    calls `stop` once. `peak_gb` is the highest seen."""

    def __init__(self, stop, limit_gb: float = VM_LIMIT_GB, what: str = "work"):
        super().__init__(daemon=True, name="memory-guard")
        self.stop_work, self.limit, self.what = stop, limit_gb, what
        self.done = threading.Event()
        self.peak_gb, self.tripped, self._over = 0.0, False, 0

    def run(self) -> None:
        while not self.done.wait(GUARD_EVERY_S):
            gb = vm_memory_gb()
            reclaim_vm_memory(quiet=True)
            if gb is None:
                continue
            self.peak_gb = max(self.peak_gb, gb)
            self._over = self._over + 1 if gb > self.limit else 0
            if self._over >= 2 and not self.tripped:
                self.tripped = True
                print(f"\nmemory guard: vmmemWSL at {gb:.1f} GB, over {self.limit:g} GB after handing its cache "
                      f"back: stopping the {self.what}", flush=True)
                self.stop_work()

    def __enter__(self) -> "MemoryGuard":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.done.set()
        print(f"memory guard: vmmemWSL peaked at {self.peak_gb:.1f} GB (limit {self.limit:g} GB)", flush=True)


def all_nodes(fleet: dict) -> list[dict]:
    """The fleet's nodes, and the coordinator's own machine's agent if fleet.yaml has one."""
    return fleet["nodes"] + ([fleet["coordinator_host"]] if fleet.get("coordinator_host") else [])


def host_name(fleet: dict) -> str | None:
    return (fleet.get("coordinator_host") or {}).get("name")


def coordinator_ip(cidr: str) -> str:
    base = cidr.split("/")[0].rsplit(".", 1)[0]
    return f"{base}.2"


# The coordinator image's command (sim.Dockerfile); restated because the lifetime wrapper replaces the entrypoint.
COORDINATOR_CMD = ["python", "scripts/dev_server.py", "--llamacpp", "--model-source", "coordinator",
                   "--host", "0.0.0.0", "--port", "8765", "--site-config", "/sim/site.yaml"]
AGENT_ENTRYPOINT = "/usr/local/bin/agent-entrypoint.sh"


def lifetime(hours: float) -> list[str]:
    """Run a container's process under `timeout`: after `hours` it gets SIGTERM (a clean stop), then SIGKILL 30 s
    later, and the container exits (restart: no). A fleet left running cannot keep Docker busy for days."""
    return ["timeout", "--kill-after=30s", f"{int(hours * 3600)}s"] if hours > 0 else []


def write_compose(fleet: dict, hours: float) -> None:
    networks = {s: {"name": f"{PROJECT}-{s}", "ipam": {"config": [{"subnet": cidr}]}}
                for s, cidr in fleet["subnets"].items()}
    services = {"coordinator": {
        "image": IMAGES["coordinator"],
        "ports": [f"127.0.0.1:{fleet.get('coordinator_port', 18765)}:8765"],
        "volumes": ["coord-data:/data", f"{MODELS_DIR}:/models:ro", f"{HERE / 'site.yaml'}:/sim/site.yaml:ro"],
        "networks": {s: {"ipv4_address": coordinator_ip(c)} for s, c in fleet["subnets"].items()},
        # The coordinator's own machine's device holds the output layer (D-42), through its agent's worker on
        # loopback ("rpc"); without one, every stage is remote.
        "environment": {"IDLEMESH_LLAMACPP_LOCAL_DEVICE": host_name(fleet) or "none",
                        "IDLEMESH_LLAMACPP_LOCAL_BACKEND": "rpc"},
        "entrypoint": lifetime(hours) + COORDINATOR_CMD,
        "restart": "no",
        "mem_limit": f"{int(float(fleet.get('coordinator_memory_gb', 0.75)) * 1024)}m",
        "memswap_limit": f"{int(float(fleet.get('coordinator_memory_gb', 0.75)) * 1024)}m",
    }}
    volumes = {"coord-data": {}}
    for n in all_nodes(fleet):
        vol = f"node-{n['name']}"
        volumes[vol] = {}
        mem = f"{int(n['memory_gb'] * 1024)}m"
        services[n["name"]] = {
            "image": IMAGES["agent"],
            "entrypoint": lifetime(hours) + [AGENT_ENTRYPOINT],
            "hostname": n["name"],
            "cap_add": ["NET_ADMIN"],                     # tc netem and an ifb device on its own interface
            "cpus": n["cpus"],
            "mem_limit": mem,
            "memswap_limit": mem,                         # no swap: a real out-of-memory, like a full laptop
            "environment": {
                "IDLEMESH_NODE": n["name"],
                "NETEM": n.get("netem") or "",
                "WORKER_THREADS": str(max(1, -(-int(n["cpus"] * 10) // 10))),
                "ASSUME_IDLE": "1" if n.get("assume_idle", True) else "0",
                **({"NETEM_IN": n["netem_in"] or ""} if "netem_in" in n else {}),
            },
            "volumes": [f"{vol}:/node", f"{NODES_DIR}:/sim/nodes:ro"],
            "networks": [n["subnet"]],
            "depends_on": ["coordinator"],
            "restart": "no",
        }
        if n.get("host"):  # same network namespace as the coordinator: loopback is shared, no link to shape
            svc = services[n["name"]]
            for k in ("hostname", "networks", "cap_add"):
                svc.pop(k)
            svc["network_mode"] = "service:coordinator"
            svc["environment"].update({"HOST_NODE": "1", "NETEM": ""})
    DATA.mkdir(parents=True, exist_ok=True)
    COMPOSE.write_text("# Generated by deploy/sim/sim.py from fleet.yaml. Edit fleet.yaml instead.\n"
                       + yaml.safe_dump({"name": PROJECT, "services": services, "networks": networks,
                                         "volumes": volumes}, sort_keys=False))


def ensure_model() -> None:
    """The test model (also the decode-probe reference), checked against the catalog's pinned hash."""
    meta = MODEL_FILES[PROBE_MODEL]
    path = MODELS_DIR / meta["file"]
    if path.exists():
        return
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    print(f"downloading {meta['file']} (about 530 MB, once) from {meta['source']}")
    part = path.with_suffix(".part")
    for attempt in range(1, 11):  # resume after a dropped connection
        have = part.stat().st_size if part.exists() else 0
        try:
            with httpx.stream("GET", meta["url"], follow_redirects=True, timeout=60,
                              headers={"Range": f"bytes={have}-"} if have else {}) as r:
                if r.status_code == 416:  # already complete
                    break
                r.raise_for_status()
                mode = "ab" if have and r.status_code == 206 else "wb"
                with open(part, mode) as f:
                    for chunk in r.iter_bytes(1 << 20):
                        f.write(chunk)
            break
        except httpx.HTTPError as e:
            print(f"  download interrupted ({e.__class__.__name__}); resuming, attempt {attempt}")
            time.sleep(min(30, 2 * attempt))
    else:
        sys.exit("The model download kept failing; run `up` again to resume it.")
    h = hashlib.sha256()
    with open(part, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    if h.hexdigest() != meta["sha256"]:
        part.unlink()
        sys.exit(f"{meta['file']}: hash mismatch; download again")
    part.replace(path)


def free_disk_gb() -> float:
    """Free space on the disk that holds Docker's data (on Windows, the user's local app data drive)."""
    where = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) if sys.platform == "win32" else Path("/var/lib")
    return shutil.disk_usage(where if where.exists() else Path.home()).free / 1e9


def require_free_disk() -> None:
    free = free_disk_gb()
    if free < MIN_FREE_DISK_GB:
        sys.exit(f"Only {free:.1f} GB of disk is free; builds and the fleet need {MIN_FREE_DISK_GB} GB. Docker's disk "
                 "file only grows: see README, Disk.")


def ensure_builder() -> None:
    """A builder of the fleet's own (a BuildKit container with a memory limit), so its cache can be capped without
    touching other projects' build cache."""
    if run("docker", "buildx", "inspect", BUILDER, check=False, capture_output=True).returncode == 0:
        return
    run("docker", "buildx", "create", "--name", BUILDER, "--driver", "docker-container",
        "--driver-opt", f"memory={BUILDER_MEMORY}", "--driver-opt", f"memory-swap={BUILDER_MEMORY}")


def build(native: bool, jobs: int) -> None:
    require_free_disk()
    ensure_builder()
    current: list[subprocess.Popen] = []

    def stop() -> None:
        for p in current:
            p.terminate()
        run("docker", "buildx", "stop", BUILDER, check=False, capture_output=True)

    try:
        with MemoryGuard(stop, what="build") as guard:
            for target, tag in IMAGES.items():
                print(f"building {tag} with {jobs} compile jobs (the first build compiles llama.cpp and the agent: "
                      "several minutes)")
                p = subprocess.Popen(["docker", "buildx", "build", "--builder", BUILDER, "--load",
                                      "-f", str(HERE / "sim.Dockerfile"), "--target", target, "-t", tag,
                                      "--build-arg", f"LLAMA_NATIVE={'ON' if native else 'OFF'}",
                                      "--build-arg", f"BUILD_JOBS={jobs}", str(ROOT)])
                current[:] = [p]
                if p.wait() != 0 or guard.tripped:
                    sys.exit("build stopped by the memory guard" if guard.tripped else f"build of {tag} failed")
    finally:
        tidy_builds()
        reclaim_vm_memory()   # a build leaves ~4 GB of file cache in Docker's VM (2026-12-08)


def tidy_builds() -> None:
    """After a build: the previous images, now untagged, go; the builder's cache is trimmed to BUILD_CACHE_GB and
    the builder stopped (it holds memory while it runs)."""
    run("docker", "image", "prune", "-f", "--filter", f"label={LABEL}", check=False, capture_output=True)
    run("docker", "buildx", "prune", "--builder", BUILDER, "-f", "--keep-storage", f"{BUILD_CACHE_GB}gb",
        check=False, capture_output=True)
    run("docker", "buildx", "stop", BUILDER, check=False, capture_output=True)


# ---- the coordinator API, as scripts/pilot.py uses it ----

def base_url(fleet: dict) -> str:
    return f"https://127.0.0.1:{fleet.get('coordinator_port', 18765)}"


def tls() -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(PILOT_DIR / "coordinator-control.crt"))
    ctx.check_hostname = False                          # pinned: the coordinator's own certificate only
    return ctx


def wait_for_coordinator(base: str, timeout: float = 120) -> None:
    end = time.time() + timeout
    while time.time() < end:
        try:
            httpx.get(f"{base}/api/v1/federation", verify=False, timeout=3)  # any answer means it is up
            return
        except httpx.HTTPError:
            time.sleep(1)
    compose("logs", "--tail", "40", "coordinator", check=False)
    sys.exit("The coordinator did not start (its last output is above).")


def fetch_certificate() -> None:
    PILOT_DIR.mkdir(parents=True, exist_ok=True)
    for _ in range(30):  # written at startup, before the server listens; retry briefly anyway
        if compose("cp", "coordinator:/data/coordinator-control.crt", str(PILOT_DIR / "coordinator-control.crt"),
                   check=False, capture_output=True).returncode == 0:
            return
        time.sleep(1)
    sys.exit("Could not copy the coordinator's certificate out of its container.")


def session_file() -> Path:
    return PILOT_DIR / "pilot-session.json"


def sign_in(base: str) -> dict | None:
    """Sign in to the saved group with the saved passphrase; None if there is none or it no longer exists."""
    if not (session_file().exists() and PASSPHRASE.exists()):
        return None
    state = json.loads(session_file().read_text())
    state["base"] = base
    r = httpx.post(f"{base}/api/v1/auth/login", verify=tls(), timeout=60,
                   json={"group_id": state["group_id"], "login": LOGIN, "passphrase": PASSPHRASE.read_text().strip()})
    if r.status_code >= 400:
        return None
    state["cookie"], state["csrf"] = r.cookies.get("idlemesh_session"), r.json()["csrf_token"]
    save_session(state)
    return state


def save_session(state: dict) -> None:
    fd = os.open(session_file(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=2)


# Run inside the coordinator container: groups are created only from the coordinator computer (FR 01), and a
# request through Docker's published port arrives from the bridge gateway, not loopback.
_CREATE_GROUP_IN_CONTAINER = """
import json, ssl, sys, urllib.request, urllib.error
ctx = ssl.create_default_context(cafile="/data/coordinator-control.crt")
ctx.check_hostname = False
req = urllib.request.Request("https://127.0.0.1:8765/api/v1/groups", data=sys.stdin.buffer.read(),
                             headers={"Content-Type": "application/json"}, method="POST")
try:
    with urllib.request.urlopen(req, context=ctx, timeout=60) as r:
        print(r.status); print(r.read().decode())
except urllib.error.HTTPError as e:
    print(e.code); print(e.read().decode())
"""


def create_group(base: str) -> dict:
    passphrase = secrets.token_urlsafe(24)
    body = json.dumps({"name": "Simulated fleet", "owner_login": LOGIN, "owner_display_name": "Sim owner",
                       "passphrase": passphrase})
    p = compose("exec", "-T", "coordinator", "python", "-c", _CREATE_GROUP_IN_CONTAINER, input=body,
                capture_output=True, text=True, check=False)
    status, _, text = p.stdout.partition("\n")
    if p.returncode != 0 or not status.strip().isdigit() or int(status) >= 400:
        sys.exit(f"creating the group failed: {status.strip() or p.returncode} {(text or p.stderr)[:300]}")
    g = json.loads(text)
    PASSPHRASE.write_text(passphrase + "\n")
    (DATA / "recovery-code").write_text(g["recovery_code"] + "\n")
    save_session({"base": base, "login": LOGIN, "group_id": g["group_id"]})
    print(f"group {g['group_id']} created; owner passphrase in {PASSPHRASE}")
    state = sign_in(base)
    if not state:
        sys.exit("signing in to the new group failed")
    return state


def api(state: dict) -> httpx.Client:
    c = httpx.Client(base_url=state["base"], timeout=60, verify=tls())
    c.cookies.set("idlemesh_session", state["cookie"])
    c.headers["X-CSRF-Token"] = state["csrf"]
    return c


def volume_exists(node: str) -> bool:
    return run("docker", "volume", "inspect", f"{PROJECT}_node-{node}", check=False,
               capture_output=True).returncode == 0


def enroll_new_nodes(fleet: dict, state: dict) -> None:
    """A fresh code for every node the coordinator does not know yet (or whose disk was wiped)."""
    c = api(state)
    r = c.get(f"/api/v1/groups/{state['group_id']}/devices")
    r.raise_for_status()
    known = {d["name"] for d in r.json()["devices"]}
    for n in all_nodes(fleet):
        path = NODES_DIR / n["name"] / "node.yaml"
        if n["name"] in known and volume_exists(n["name"]) and path.exists():
            cfg = yaml.safe_load(path.read_text())
            if cfg.get("memory_cap_gb") != n["cap_gb"]:  # fleet.yaml edited: the owner's cap follows on restart
                cfg["memory_cap_gb"] = n["cap_gb"]
                path.write_text(yaml.safe_dump(cfg, sort_keys=False), newline=LF)
                print(f"{n['name']}: memory cap now {n['cap_gb']} GB")
            continue
        r = c.post("/api/v1/devices/enrollment-codes")
        r.raise_for_status()
        code = r.json()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(newline=LF, data=yaml.safe_dump({
            # Docker DNS gives the coordinator's address on the node's subnet; the host node shares its loopback.
            "coordinator": "https://127.0.0.1:8765" if n.get("host") else "https://coordinator:8765",
            "coordinator_fingerprint": code["coordinator_fingerprint"],
            "enrollment_code": code["code"],
            "name": n["name"],
            "memory_cap_gb": n["cap_gb"],
            "backend_digest": "llama.cpp-v0.9.0",        # the images' llama.cpp build; the agent's default is the fake one
            "consent": {"idle_data": True, "diagnostics": True},
            "state": "/node/state.json",
        }, sort_keys=False))
        print(f"{n['name']}: enrollment code written (valid 10 minutes)")


# ---- commands ----

def cmd_up(a) -> None:
    fleet = load_fleet(Path(a.fleet))
    require_free_disk()
    need, free = fleet_memory_gb(fleet) + HEADROOM_GB, free_memory_gb()
    running = run("docker", "compose", "-p", PROJECT, "ps", "-q", check=False, capture_output=True,
                  text=True).stdout.strip() if COMPOSE.exists() else ""
    if free is not None and not running and free < need:
        sys.exit(f"Only {free:.1f} GB of memory is free; the fleet may use {fleet_memory_gb(fleet):.2f} GB and "
                 f"{HEADROOM_GB:g} GB must stay free. Close something, or shrink fleet.yaml.")
    ensure_model()
    write_compose(fleet, a.hours)
    if not a.no_build:
        build(native=not a.portable, jobs=a.jobs)
    compose("up", "-d", "coordinator")
    base = base_url(fleet)
    wait_for_coordinator(base)
    fetch_certificate()
    state = sign_in(base) or create_group(base)
    enroll_new_nodes(fleet, state)
    compose("up", "-d", "--remove-orphans")
    host = f" plus {host_name(fleet)} on the coordinator's machine" if host_name(fleet) else ""
    print(f"\nfleet up: {len(fleet['nodes'])} nodes on {len(fleet['subnets'])} subnets{host}; coordinator {base}")
    if a.hours > 0:
        print(f"Every container stops itself after {a.hours:g} h (--hours); `sim.py down` stops it all sooner.")
    print("Wait until every worker is running:  python deploy/sim/sim.py pilot devices")
    print("then follow the runbook with `sim.py pilot ...` in place of `python scripts/pilot.py ...`.")


def pilot(fleet: dict, *args: str, capture: bool = False) -> subprocess.CompletedProcess:
    base = base_url(fleet)
    if not sign_in(base):
        sys.exit("No simulated group to sign in to. Run: python deploy/sim/sim.py up")
    env = dict(os.environ, IDLEMESH_DATA_DIR=str(PILOT_DIR), IDLEMESH_BENCH_NAME="sim-pilot-docker")
    return run(sys.executable, str(ROOT / "scripts" / "pilot.py"), "--base", base, *args, check=False, env=env,
               capture_output=capture, text=capture)


def cmd_pilot(a) -> None:
    sys.exit(pilot(load_fleet(Path(a.fleet)), *a.args).returncode)


def cmd_status(a) -> None:
    compose("ps", "--format", "table {{.Service}}\t{{.State}}\t{{.Status}}")
    for sub in (["devices"], ["network"]):
        print()
        a.args = sub
        try:
            cmd_pilot(a)
        except SystemExit as e:
            if e.code:
                print(f"(pilot {sub[0]} exited {e.code})")


def refuse_host(fleet: dict, node: str) -> None:
    if node == host_name(fleet):
        sys.exit(f"{node} is the coordinator's own machine: it shares the coordinator's network and has no link")


def cmd_netem(a) -> None:
    """Both directions at once, as at start (sim-link): the download takes the rate, or --down."""
    refuse_host(load_fleet(Path(a.fleet)), a.node)
    spec = " ".join(a.spec)
    if not spec:
        sys.exit("give netem arguments, e.g. `delay 6ms rate 20mbit`, or `off`")
    args = [spec] if a.down is None else [spec, a.down]
    compose("exec", "-T", a.node, "sim-link", *args)


def cmd_churn(a) -> None:
    compose(a.cmd, *a.nodes)


def cmd_move(a) -> None:
    fleet = load_fleet(Path(a.fleet))
    refuse_host(fleet, a.node)
    if a.subnet not in fleet["subnets"]:
        sys.exit(f"unknown subnet {a.subnet!r}; subnets: {', '.join(fleet['subnets'])}")
    cid = compose("ps", "-q", a.node, capture_output=True, text=True).stdout.strip()
    if not cid:
        sys.exit(f"{a.node} is not running")
    info = json.loads(run("docker", "inspect", cid, capture_output=True, text=True).stdout)[0]
    for net in info["NetworkSettings"]["Networks"]:
        run("docker", "network", "disconnect", net, cid)
    run("docker", "network", "connect", f"{PROJECT}-{a.subnet}", cid)
    run("docker", "restart", cid)  # the entrypoint finds the new address, re-applies netem, and the agent rejoins
    print(f"{a.node} moved to {a.subnet}. `sim.py up` puts it back where fleet.yaml says.")


def cmd_logs(a) -> None:
    compose("logs", "--tail", str(a.tail), *(["-f"] if a.follow else []), a.node, check=False)


def cmd_down(a) -> None:
    """Stop the fleet. Unless --keep-data, everything the run wrote goes with it: the containers, every node's disk
    (its enrollment and model copy), the coordinator's database, and the enrollments and session kept here. The
    next `up` starts afresh. The model download and the images are kept."""
    if COMPOSE.exists():
        compose("down", *([] if a.keep_data else ["-v"]), "--remove-orphans")
    if not a.keep_data:
        for p in [session_file(), PASSPHRASE, DATA / "recovery-code"]:
            p.unlink(missing_ok=True)
        for f in NODES_DIR.glob("*/node.yaml"):
            f.unlink()
        # Anything a crashed run left behind under the project's name.
        left = run("docker", "volume", "ls", "-q", "--filter", f"name={PROJECT}_", check=False, capture_output=True,
                   text=True).stdout.split()
        if left:
            run("docker", "volume", "rm", *left, check=False, capture_output=True)
        print("deleted: node disks, the coordinator's database and the enrollments (--keep-data keeps them)")
    if not a.keep_docker:
        release_docker(force=a.release)
    if docker_running():
        reclaim_vm_memory()


def cmd_guard(a) -> None:
    """Watch Docker's VM while the fleet runs (run it beside tests): hand the cache back every 15 s, and take the
    fleet down if vmmemWSL stays over --limit-gb. Returns when the fleet is down."""
    def running() -> bool:
        return bool(run("docker", "compose", "-p", PROJECT, "ps", "-q", check=False, capture_output=True,
                        text=True).stdout.strip())

    def stop() -> None:
        compose("kill", check=False)
        cmd_down(argparse.Namespace(keep_data=False, release=False, keep_docker=True))

    with MemoryGuard(stop, limit_gb=a.limit_gb, what="fleet") as guard:
        while running() and not guard.tripped:
            time.sleep(GUARD_EVERY_S)


def cmd_clean(a) -> None:
    """Everything the simulated fleet put in Docker: the run's data, its images, its builder and build cache, and
    the agent test volumes (idlemesh-cargo-*). The next `up` builds from scratch."""
    cmd_down(argparse.Namespace(keep_data=False, release=False, keep_docker=True))
    run("docker", "image", "rm", "-f", *IMAGES.values(), check=False, capture_output=True)
    run("docker", "image", "prune", "-f", "--filter", f"label={LABEL}", check=False, capture_output=True)
    run("docker", "buildx", "rm", "-f", BUILDER, check=False, capture_output=True)
    run("docker", "volume", "rm", "idlemesh-cargo-target", "idlemesh-cargo-registry", check=False,
        capture_output=True)
    print("deleted: the fleet's images, builder and build cache, and the agent test volumes")
    if not a.keep_docker:
        release_docker(force=a.release)
    if docker_running():
        reclaim_vm_memory()


def docker_running() -> bool:
    try:
        return run("docker", "info", check=False, capture_output=True, timeout=30).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def release_docker(force: bool) -> None:
    """Stop Docker Desktop's VM (vmmemWSL on Windows) once the fleet is down, so it gives its memory and CPU back.
    Other projects' containers keep it running unless `force`; they are named either way."""
    if not docker_running():
        return
    others = run("docker", "ps", "--format", "{{.Names}}", check=False, capture_output=True,
                 text=True).stdout.split()
    if others and not force:
        print(f"Docker Desktop keeps running for other containers: {', '.join(others)}. "
              "`sim.py down --release` stops its VM (vmmemWSL) and them with it.")
        return
    if others:
        print(f"stopping Docker Desktop, and with it: {', '.join(others)}")
    try:  # the command can stay attached after the VM has stopped; the check below decides
        run("docker", "desktop", "stop", check=False, timeout=120)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass
    if docker_running():
        print("Docker Desktop is still running: quit it from its tray icon to stop vmmemWSL.")
    else:
        print("Docker Desktop's VM is stopped (vmmemWSL exits). Start Docker Desktop before the next `sim.py up`.")


def wait_ready(fleet: dict, timeout_s: float = 600) -> None:
    want = len(all_nodes(fleet))
    end = time.time() + timeout_s
    while time.time() < end:
        out = pilot(fleet, "devices", capture=True).stdout or ""
        ready = sum(1 for line in out.splitlines() if " ready " in f" {line} " and "worker=running" in line)
        if ready >= want:
            print(f"all {want} workers running")
            return
        time.sleep(10)
    sys.exit(f"workers not all running after {timeout_s:.0f} s:\n{out}")


def cmd_check(a) -> None:
    """The runbook's checks end to end, then down: the fleet (and Docker's VM) never outlive the run."""
    fleet = load_fleet(Path(a.fleet))
    steps = [["network"], *[["bandwidth-test", n["name"]] for n in fleet["nodes"]], ["network"],
             ["deploy"], ["bench", "--n", str(a.n), "--network", "simulated fleet (deploy/sim/fleet.yaml)"]]
    failed = 0
    try:
        cmd_up(a)
        wait_ready(fleet)
        for step in steps:
            print(f"\n== sim.py pilot {' '.join(step)}", flush=True)
            failed = pilot(fleet, *step).returncode
            if failed:
                print(f"== failed (exit {failed}); stopping the checks")
                break
    finally:
        if a.keep:
            print("\nThe fleet is still running (--keep). Stop it with: python deploy/sim/sim.py down")
        else:
            print("\n== sim.py down", flush=True)
            cmd_down(argparse.Namespace(keep_data=False, release=a.release, keep_docker=a.keep_docker))
    sys.exit(failed)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fleet", default=str(HERE / "fleet.yaml"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    def up_options(parser):
        parser.add_argument("--no-build", action="store_true", help="use the images already built")
        parser.add_argument("--portable", action="store_true", help="build llama.cpp without CPU-specific tuning")
        parser.add_argument("--jobs", type=int, default=1,
                            help="parallel compile jobs (default 1: each can use ~1 GB of the memory budget)")
        parser.add_argument("--hours", type=float, default=2.0,
                            help="every container stops itself after this long (default 2; 0: no limit)")

    def down_options(parser):
        parser.add_argument("--release", action="store_true",
                            help="stop Docker Desktop's VM even if other containers are running")
        parser.add_argument("--keep-docker", action="store_true", help="leave Docker Desktop running")

    up = sub.add_parser("up", help="build, start, enroll")
    up_options(up)
    up.set_defaults(fn=cmd_up)
    ck = sub.add_parser("check", help="up, the runbook checks, then down (always)")
    up_options(ck)
    down_options(ck)
    ck.add_argument("--n", type=int, default=10, help="bench requests (default 10)")
    ck.add_argument("--keep", action="store_true", help="leave the fleet running afterwards")
    ck.set_defaults(fn=cmd_check)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    p = sub.add_parser("pilot", help="run scripts/pilot.py against the simulated coordinator")
    p.add_argument("args", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_pilot)
    n = sub.add_parser("netem", help="change a node's link: netem arguments, or off")
    n.add_argument("--down", metavar="NETEM",
                   help='netem arguments for the download (default: the same rate; "" for unshaped)')
    n.add_argument("node")
    n.add_argument("spec", nargs=argparse.REMAINDER)
    n.set_defaults(fn=cmd_netem)
    for verb in ("pause", "unpause", "stop", "start", "restart", "kill"):
        c = sub.add_parser(verb, help=f"docker compose {verb} for nodes (churn)")
        c.add_argument("nodes", nargs="+")
        c.set_defaults(fn=cmd_churn)
    m = sub.add_parser("move", help="move a node to another subnet")
    m.add_argument("node")
    m.add_argument("subnet")
    m.set_defaults(fn=cmd_move)
    lg = sub.add_parser("logs")
    lg.add_argument("node", help="a node name, or coordinator")
    lg.add_argument("-f", "--follow", action="store_true")
    lg.add_argument("--tail", type=int, default=100)
    lg.set_defaults(fn=cmd_logs)
    d = sub.add_parser("down", help="stop, and delete everything the run wrote")
    d.add_argument("--keep-data", action="store_true",
                   help="keep the database, enrollments and node disks for the next `up`")
    down_options(d)
    d.set_defaults(fn=cmd_down)
    gd = sub.add_parser("guard", help="watch Docker's VM memory while the fleet runs; take it down if over")
    gd.add_argument("--limit-gb", type=float, default=VM_LIMIT_GB)
    gd.set_defaults(fn=cmd_guard)
    cl = sub.add_parser("clean", help="down, then delete the fleet's images and build cache too")
    down_options(cl)
    cl.set_defaults(fn=cmd_clean)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
