"""Make the one-click installers (D-07, D-48): IdleMeshSetup.exe for Windows, IdleMeshSetup.run for Linux.

  python scripts/make_installer.py build                  compile everything into one program (no setup code in it)
  python scripts/make_installer.py make --uses 8 --days 7 add a setup code for 8 computers, valid for 7 days
  python scripts/make_installer.py make --offline --coordinator https://HOST:8765 --fingerprint FP
                                                          the same, with no coordinator at hand: the code is made
                                                          here and works once `register` gives the coordinator its hash
  python scripts/make_installer.py register               send the hashes of offline codes to the coordinator
  python scripts/make_installer.py revoke CODE_ID         stop that installer from adding more computers

Add `--linux` to `build` and `make` for the Linux one. `build` also makes the signed release of what it built
(D-53): the installer carries it as the node's first version, and the same folder is what `pilot release publish`
sends to the coordinator for nodes already installed. Builds need the release key (scripts/release.py keygen). `build` needs llama.cpp's source, and for Windows: a Windows
machine with Rust and the Visual Studio C++ build tools (with CMake); for Linux: Docker. The computers it is installed
on need nothing. `make` and `revoke` sign in with the saved scripts/pilot.py session of an administrator.

The finished file lets whoever holds it add a computer to the group, so it is written outside the repository
(--out), and its code expires.
"""
import argparse
import datetime as dt
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import release

ROOT = Path(__file__).resolve().parents[1]
CACHE = Path.home() / ".cache" / "idlemesh-installer"
LLAMA = Path.home() / ".cache" / "difa-phase1" / "llama.cpp"
PROGRAM = CACHE / "IdleMesh.exe"
LINUX = ROOT / "installer" / "linux"
LINUX_PAYLOAD = CACHE / "linux-payload"
RELEASES = CACHE / "releases"
PENDING = CACHE / "pending-codes.json"  # offline codes waiting for `register`: their hashes only, never the secret
LINUX_IMAGE = "rust:1-bullseye"  # an old glibc (2.31), so the programs run on Ubuntu 20.04 and later
MAGIC = b"IDLEMESH-SETUP-1"  # as in installer/windows/src/config.rs
LLAMA_PROGRAMS = ("ggml-rpc-server", "llama-bench", "llama-server")
# Libraries a fresh Windows computer may lack: nothing in the installer may need them.
NOT_ON_WINDOWS = re.compile(rb"(vcruntime\d+\w*|msvcp\d+\w*|vcomp\d+|api-ms-win-crt-[\w-]+)\.dll", re.I)


def run(args: list, **env) -> None:
    print("  " + " ".join(str(a) for a in args[:4]) + " ...", flush=True)
    r = subprocess.run([str(a) for a in args], env={**os.environ, **env}, capture_output=True, text=True,
                       errors="replace")
    if r.returncode:
        sys.exit(f"failed:\n{r.stdout[-3000:]}\n{r.stderr[-3000:]}")


def cmake() -> str:
    found = shutil.which("cmake")
    inside = r"Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe"
    for base in (os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", "")):
        for vs in sorted((Path(base) / "Microsoft Visual Studio").glob("2*/*"), reverse=True):
            if not found and (vs / inside).exists():
                found = str(vs / inside)
    return found or sys.exit("CMake not found: install the Visual Studio C++ build tools.")


def cargo(folder: Path, target: str, **env) -> Path:
    exe = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo.exe")
    out = CACHE / target
    run([exe, "build", "--release", "--locked", "--manifest-path", folder / "Cargo.toml"],
        CARGO_TARGET_DIR=str(out), RUSTFLAGS="-C target-feature=+crt-static", **env)
    return out / "release"


KEYS_FILE = ROOT / "contracts" / "release-keys.txt"


def keys() -> str:
    """The release public keys the agent is built to trust (contracts/release-keys.txt). Where the private key is
    at hand, it must be one of them: a build that could not take this PC's releases is refused."""
    listed = [ln.strip() for ln in KEYS_FILE.read_text(encoding="utf-8").splitlines()
              if ln.strip() and not ln.startswith("#")]
    if release.DEFAULT_KEY.exists() and release.public_b64(release.load_key(release.DEFAULT_KEY)) not in listed:
        sys.exit(f"The release key at {release.DEFAULT_KEY} is not in {KEYS_FILE}.")
    return ",".join(listed)


def llama_version(llama: Path) -> tuple[str | None, int | None]:
    """llama.cpp's commit and build number (its release tags are b<build>)."""
    def git(*args):
        r = subprocess.run(["git", "-C", str(llama), *args], capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else ""
    commit = git("rev-parse", "--short=9", "HEAD") or None
    tag = git("describe", "--tags", "--abbrev=0")
    return commit, int(tag[1:]) if re.fullmatch(r"b\d+", tag) else None


def make_release(a, src: Path, platform: str) -> Path:
    """The signed release of what was just built; its path is remembered for `make`."""
    commit, number = llama_version(a.llama)
    dest = release.make(src, RELEASES, platform, a.version, release.load_key(release.DEFAULT_KEY), commit, number,
                        a.sequence)
    (CACHE / f"{platform}.release").write_text(str(dest), encoding="utf-8")
    print(f"release {platform}/{a.version} in {dest}")
    return dest


def built_release(platform: str) -> Path:
    marker = CACHE / f"{platform}.release"
    if not marker.exists():
        sys.exit("Run `build` first.")
    return Path(marker.read_text(encoding="utf-8").strip())


def notices(llama: Path) -> str:
    return ("IdleMesh includes llama.cpp:\n\n" + (llama / "LICENSE").read_text(encoding="utf-8")
            + "\n\nAnd the packages listed here:\n\n" + (ROOT / "docs" / "licenses.md").read_text(encoding="utf-8"))


def build_linux(a) -> None:
    shutil.rmtree(LINUX_PAYLOAD, ignore_errors=True)
    LINUX_PAYLOAD.mkdir(parents=True)
    print("llama.cpp and the agent, in a container:")
    run(["docker", "run", "--rm", "-v", f"{ROOT / 'agent'}:/agent:ro", "-v", f"{a.llama}:/llama:ro",
         "-v", f"{LINUX}:/installer:ro", "-v", f"{LINUX_PAYLOAD}:/out", "-v", f"idlemesh-linux-build-{Path(a.llama).name}:/build",
         "-e", f"IDLEMESH_RELEASE_KEYS={keys()}", LINUX_IMAGE, "sh", "-c", "tr -d '\\r' < /installer/build.sh | sh"])
    (LINUX_PAYLOAD / "idlemesh").write_bytes(script("idlemesh"))  # the control script travels with the programs
    (LINUX_PAYLOAD / "THIRD-PARTY-NOTICES.txt").write_text(notices(a.llama), encoding="utf-8", newline="\n")
    print(f"built {LINUX_PAYLOAD}")
    if not a.programs_only:
        make_release(a, LINUX_PAYLOAD, "linux-x86_64")


def script(name: str) -> bytes:
    """A shell script, with Linux line ends whatever git did to them."""
    return (LINUX / name).read_bytes().replace(b"\r\n", b"\n")


def finish_linux(out: Path, setup: dict) -> None:
    """The setup script, with what to join filled in and the programs on the end: the launcher, which never changes,
    and the release this build made as the first version (D-53)."""
    rel = built_release("linux-x86_64")
    manifest = json.loads((rel / "manifest.json").read_text(encoding="utf-8"))
    run_bits = {f["name"]: f["executable"] for f in manifest["files"]}
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        files = {"idlemesh": (script("launcher"), True), "current": (rel.name.encode() + b"\n", False)}
        for f in sorted(rel.iterdir()):
            files[f"versions/{rel.name}/{f.name}"] = (f.read_bytes(), run_bits.get(f.name, False))
        for name, (data, executable) in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755 if executable else 0o644
            tar.addfile(info, io.BytesIO(data))
    payload = packed.getvalue()
    values = {k.upper(): shlex.quote(v) for k, v in setup.items()}
    values |= {"PAYLOAD_BYTES": str(len(payload)), "PAYLOAD_SHA256": hashlib.sha256(payload).hexdigest()}
    text = re.sub("@([A-Z0-9_]+)@", lambda m: values[m.group(1)], script("setup.sh").decode())
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(text.encode() + payload)


def same_llama(a, platform: str) -> None:
    """A new release keeps the llama.cpp commit of the newest one already made, unless `--new-llama` says it
    moves: old and new llama.cpp cannot share a split, and the default source is the old v0.9.0 checkout
    (the first 2026.12.30-1 build took it by mistake)."""
    made = sorted((RELEASES / platform).glob("*/manifest.json"), key=lambda m: m.stat().st_mtime)
    if not made or a.new_llama:
        return
    last = (json.loads(made[-1].read_text(encoding="utf-8")).get("llama_cpp") or {}).get("commit") or ""
    commit, _ = llama_version(a.llama)
    if last and (commit or "")[:7] != last[:7]:
        sys.exit(f"{a.llama} is llama.cpp {commit}, but {made[-1].parent.name} runs {last[:9]}: pass --llama with "
                 "that source, or --new-llama to move every node to this one.")


def build(a) -> None:
    same_llama(a, "linux-x86_64" if a.linux else "windows-x86_64")
    if a.linux:
        return build_linux(a)
    payload, llama = CACHE / "payload", CACHE / f"llama-build-{Path(a.llama).name}"  # one per source: CMake ties them
    shutil.rmtree(payload, ignore_errors=True)
    payload.mkdir(parents=True)
    print("llama.cpp, for any 64-bit processor with AVX2:")
    tool = cmake()
    run([tool, "-S", a.llama, "-B", llama, "-A", "x64", "-DBUILD_SHARED_LIBS=OFF", "-DGGML_NATIVE=OFF",
         "-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded", "-DCMAKE_POLICY_DEFAULT_CMP0091=NEW", "-DGGML_AVX=ON",
         "-DGGML_AVX2=ON", "-DGGML_FMA=ON", "-DGGML_F16C=ON", "-DGGML_BMI2=ON", "-DGGML_SSE42=ON",
         "-DGGML_OPENMP=OFF", "-DGGML_RPC=ON", "-DLLAMA_OPENSSL=OFF", "-DLLAMA_BUILD_TESTS=OFF",
         "-DLLAMA_BUILD_EXAMPLES=OFF", "-DLLAMA_BUILD_UI=OFF", "-DLLAMA_USE_PREBUILT_UI=OFF"])
    run([tool, "--build", llama, "--config", "Release", "-j", "8", "--target", *LLAMA_PROGRAMS])
    for name in LLAMA_PROGRAMS:
        shutil.copy2(llama / "bin" / "Release" / f"{name}.exe", payload)
    print("the agent:")
    shutil.copy2(cargo(ROOT / "agent", "agent-target", IDLEMESH_RELEASE_KEYS=keys()) / "idlemesh-agent.exe", payload)
    print("the control window, which travels with the programs:")
    shutil.copy2(cargo(ROOT / "installer" / "windows", "control-target") / "IdleMesh.exe", payload)
    for f in payload.glob("*.exe"):
        if m := NOT_ON_WINDOWS.search(f.read_bytes()):
            sys.exit(f"{f.name} needs {m.group().decode()}, which a fresh Windows computer may not have.")
    (payload / "THIRD-PARTY-NOTICES.txt").write_text(notices(a.llama), encoding="utf-8")
    if a.programs_only:
        return print(f"built {payload}")
    rel = make_release(a, payload, "windows-x86_64")
    # The installer carries the release as the first version; installed, it is the launcher (D-53).
    first = CACHE / "first-version"
    shutil.rmtree(first, ignore_errors=True)
    shutil.copytree(rel, first / "versions" / rel.name)
    (first / "current").write_text(rel.name + "\n", encoding="utf-8", newline="\n")
    print("the installer:")
    built = cargo(ROOT / "installer" / "windows", "setup-target", IDLEMESH_PAYLOAD=str(first)) / "IdleMesh.exe"
    if m := NOT_ON_WINDOWS.search(built.read_bytes()):
        sys.exit(f"the installer needs {m.group().decode()}")
    shutil.copy2(built, PROGRAM)
    print(f"built {PROGRAM} ({PROGRAM.stat().st_size / 1e6:.0f} MB)")


def finish(out: Path, setup: dict) -> None:
    """The program with its setup record on the end."""
    record = json.dumps(setup).encode()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(PROGRAM.read_bytes() + record + struct.pack("<I", len(record)) + MAGIC)


def make(a) -> None:
    import pilot
    built_release("linux-x86_64" if a.linux else "windows-x86_64")
    if not a.linux and not PROGRAM.exists():
        sys.exit("Run `build` first.")
    a.out = a.out or CACHE / ("IdleMeshSetup.run" if a.linux else "IdleMeshSetup.exe")
    if ROOT in a.out.resolve().parents:
        sys.exit("--out must be outside the repository: the file holds a secret code.")
    if a.offline:
        if not (a.coordinator and a.fingerprint):
            sys.exit("--offline needs --coordinator and --fingerprint.")
        import secrets
        base, fp = a.coordinator, a.fingerprint
        cid, secret = f"enr_{secrets.token_hex(8)}", secrets.token_urlsafe(24)  # as the coordinator makes them
        expires = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=a.days)).isoformat(timespec="seconds")
        c = {"code": f"{cid}.{secret}", "code_id": cid, "uses": a.uses, "expires_at": expires}
    else:
        import pilot
        state = pilot.load()
        base = state["base"]
        c = pilot.check(pilot.client(state).post("/api/v1/devices/enrollment-codes", json={
            "uses": a.uses, "valid_minutes": round(a.days * 24 * 60)}))
        fp = c["coordinator_fingerprint"]
    setup = {"coordinator": base, "fingerprint": fp, "node_address": f"{urlsplit(base).hostname}:{a.node_port}",
             "code": c["code"], "backend_digest": a.backend_digest}
    (finish_linux if a.linux else finish)(a.out, setup)
    if a.offline:
        pending = json.loads(PENDING.read_text(encoding="utf-8")) if PENDING.exists() else []
        pending.append({"code_id": c["code_id"], "verifier": hashlib.sha256(c["code"].split(".", 1)[1].encode())
                        .hexdigest(), "uses": a.uses, "expires_at": c["expires_at"], "installer": str(a.out)})
        PENDING.write_text(json.dumps(pending, indent=1), encoding="utf-8")
        print("not usable until `register` gives the coordinator its hash")
    print(f"{a.out}\nfor {c['uses']} computers, until {c['expires_at']}\nto cancel it: revoke {c['code_id']}")


def register(a) -> None:
    import pilot
    pending = json.loads(a.pending.read_text(encoding="utf-8")) if a.pending.exists() else []
    if not pending:
        sys.exit("No offline codes waiting.")
    c, left = pilot.client(pilot.load()), []
    for p in pending:
        r = c.post("/api/v1/devices/enrollment-codes/register", json={k: p[k] for k in
                                                                       ("code_id", "verifier", "uses", "expires_at")})
        if r.status_code in (201, 409):
            print(f"{p['code_id']} ({Path(p['installer']).name}): "
                  f"{'registered' if r.status_code == 201 else 'was registered already'}")
        else:
            left.append(p)
            print(f"{p['code_id']}: {r.status_code} {r.text[:200]}")
    a.pending.write_text(json.dumps(left, indent=1), encoding="utf-8")


def revoke(a) -> None:
    import pilot
    pilot.check(pilot.client(pilot.load()).delete(f"/api/v1/devices/enrollment-codes/{a.code_id}"))
    print("revoked: that installer can add no more computers")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(required=True)
    b = sub.add_parser("build")
    b.add_argument("--llama", type=Path, default=LLAMA, help="llama.cpp source, at the version every node runs")
    b.add_argument("--linux", action="store_true")
    b.add_argument("--version", default=time.strftime("%Y.%m.%d") + "-1",
                   help="the release's name (default: today, -1); a new name for every build")
    b.add_argument("--sequence", type=int, help="rises with every release (default: the time)")
    b.add_argument("--new-llama", action="store_true",
                   help="allow a llama.cpp commit other than the newest release's (every node moves together)")
    b.add_argument("--programs-only", action="store_true",
                   help="only the programs (CI, S10.1): no release, no installer; sign them with release.py make")
    b.set_defaults(f=build)
    m = sub.add_parser("make")
    m.add_argument("--uses", type=int, default=100, help="how many computers it can add (up to 100)")
    m.add_argument("--days", type=float, default=365, help="how long the installer can add computers (up to 366)")
    m.add_argument("--node-port", type=int, default=8770)
    m.add_argument("--backend-digest", default="llama.cpp-v0.9.0",
                   help="only for agents that cannot read it from llama.cpp itself (all from D-53 on can)")
    m.add_argument("--linux", action="store_true")
    m.add_argument("--out", type=Path)
    m.add_argument("--offline", action="store_true", help="make the code here; `register` it later")
    m.add_argument("--coordinator", help="with --offline: https://HOST:PORT the nodes join")
    m.add_argument("--fingerprint", help="with --offline: the coordinator's control certificate fingerprint")
    m.set_defaults(f=make)
    g = sub.add_parser("register")
    g.add_argument("--pending", type=Path, default=PENDING, help="the offline codes file (copy it where pilot runs)")
    g.set_defaults(f=register)
    r = sub.add_parser("revoke")
    r.add_argument("code_id")
    r.set_defaults(f=revoke)
    a = p.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
