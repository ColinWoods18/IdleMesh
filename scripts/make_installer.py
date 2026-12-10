"""Make IdleMeshSetup.exe, the one-click Windows installer (D-07, D-48). Run on a Windows build machine.

  python scripts/make_installer.py build                  compile everything into one program (no setup code in it)
  python scripts/make_installer.py make --uses 8 --days 7 add a setup code for 8 computers, valid for 7 days
  python scripts/make_installer.py revoke CODE_ID         stop that installer from adding more computers

`build` needs Rust, the Visual Studio C++ build tools (with CMake) and llama.cpp's source; the computers it is
installed on need nothing. `make` and `revoke` sign in with the saved scripts/pilot.py session of an administrator.

The finished file lets whoever holds it add a computer to the group, so it is written outside the repository
(--out), and its code expires.
"""
import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
CACHE = Path.home() / ".cache" / "idlemesh-installer"
LLAMA = Path.home() / ".cache" / "difa-phase1" / "llama.cpp"
PROGRAM = CACHE / "IdleMesh.exe"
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


def build(a) -> None:
    payload, llama = CACHE / "payload", CACHE / "llama-build"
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
    shutil.copy2(cargo(ROOT / "agent", "agent-target") / "idlemesh-agent.exe", payload)
    for f in payload.glob("*.exe"):
        if m := NOT_ON_WINDOWS.search(f.read_bytes()):
            sys.exit(f"{f.name} needs {m.group().decode()}, which a fresh Windows computer may not have.")
    notices = "IdleMesh includes llama.cpp:\n\n" + (a.llama / "LICENSE").read_text(encoding="utf-8")
    notices += "\n\nAnd the packages listed here:\n\n" + (ROOT / "docs" / "licenses.md").read_text(encoding="utf-8")
    (payload / "THIRD-PARTY-NOTICES.txt").write_text(notices, encoding="utf-8")
    print("the installer:")
    built = cargo(ROOT / "installer" / "windows", "setup-target", IDLEMESH_PAYLOAD=str(payload)) / "IdleMesh.exe"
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
    if not PROGRAM.exists():
        sys.exit("Run `build` first.")
    if ROOT in a.out.resolve().parents:
        sys.exit("--out must be outside the repository: the file holds a secret code.")
    state = pilot.load()
    c = pilot.check(pilot.client(state).post("/api/v1/devices/enrollment-codes", json={
        "uses": a.uses, "valid_minutes": round(a.days * 24 * 60)}))
    finish(a.out, {"coordinator": state["base"], "fingerprint": c["coordinator_fingerprint"],
                   "node_address": f"{urlsplit(state['base']).hostname}:{a.node_port}", "code": c["code"],
                   "backend_digest": a.backend_digest})
    print(f"{a.out}\nfor {c['uses']} computers, until {c['expires_at']}\nto cancel it: revoke {c['code_id']}")


def revoke(a) -> None:
    import pilot
    pilot.check(pilot.client(pilot.load()).delete(f"/api/v1/devices/enrollment-codes/{a.code_id}"))
    print("revoked: that installer can add no more computers")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(required=True)
    b = sub.add_parser("build")
    b.add_argument("--llama", type=Path, default=LLAMA, help="llama.cpp source, at the version every node runs")
    b.set_defaults(f=build)
    m = sub.add_parser("make")
    m.add_argument("--uses", type=int, default=1)
    m.add_argument("--days", type=float, default=7)
    m.add_argument("--node-port", type=int, default=8770)
    m.add_argument("--backend-digest", default="llama.cpp-v0.9.0")
    m.add_argument("--out", type=Path, default=CACHE / "IdleMeshSetup.exe")
    m.set_defaults(f=make)
    r = sub.add_parser("revoke")
    r.add_argument("code_id")
    r.set_defaults(f=revoke)
    a = p.parse_args()
    a.f(a)


if __name__ == "__main__":
    main()
