"""Make signed IdleMesh releases for pushed updates (D-53, docs/design/updates.md).

    python scripts/release.py keygen                      # once: the release key, kept on this PC only
    python scripts/release.py make --platform linux-x86_64 --version 2026.12.28-1 --from build/linux \\
        --llama-commit 5f7397193 --llama-build 13760 [--sequence N] [--key PATH] [--out DIR]

`make` copies every file of `--from` (no folders) into `--out/<platform>/<version>/`, writes manifest.json and
manifest.sig (Ed25519 over the manifest's exact bytes). Publish and roll it out with `pilot release publish` and
`pilot release roll`. The private key never goes to the coordinator: nodes trust only what it signed.
"""
import argparse
import base64
import hashlib
import json
import os
import shutil
import stat
import sys
import time
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

PLATFORMS = ("linux-x86_64", "windows-x86_64", "macos-aarch64")
DEFAULT_KEY = Path(os.environ.get("IDLEMESH_RELEASE_KEY", Path.home() / ".local" / "share" / "idlemesh-release"
                                  / "release-key.pem"))


def public_b64(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode()


def load_key(path: Path) -> Ed25519PrivateKey:
    return serialization.load_pem_private_key(path.read_bytes(), password=None)


def cmd_keygen(a) -> None:
    path = Path(a.key)
    if path.exists():
        sys.exit(f"{path} exists: one release key is enough (rotation goes through a signed manifest).")
    path.parent.mkdir(parents=True, exist_ok=True)
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    print(f"release key written to {path} (keep it here; back it up offline)")
    print(f"public key: {public_b64(key)}")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


DATA = {".txt", ".json", ".md", ".sig", ".pem", ".yaml"}


def executable(p: Path, platform: str) -> bool:
    """Whether the node marks the file runnable. Built on Windows, Linux programs have no run bit to go by."""
    if platform.startswith("windows"):
        return p.suffix.lower() == ".exe"
    return bool(p.stat().st_mode & stat.S_IXUSR) or p.suffix.lower() not in DATA


def make(src: Path, out: Path, platform: str, version: str, key: Ed25519PrivateKey, llama_commit: str | None,
         llama_build: int | None, sequence: int | None = None) -> Path:
    """Build one signed release folder. Returns it."""
    if platform not in PLATFORMS:
        raise ValueError(f"platform must be one of {PLATFORMS}")
    dest = out / platform / version
    if dest.exists():
        raise ValueError(f"{dest} exists: a release never changes; make a new version")
    files = sorted(p for p in src.iterdir() if p.is_file())
    if not files:
        raise ValueError(f"{src} has no files")
    dest.mkdir(parents=True)
    entries = []
    for p in files:
        shutil.copy2(p, dest / p.name)
        entries.append({"name": p.name, "size": p.stat().st_size, "sha256": sha256(p),
                        "executable": executable(p, platform)})
    manifest = {"format": 1, "version": version, "platform": platform,
                "sequence": sequence if sequence is not None else int(time.time()),
                "made_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "llama_cpp": {"commit": llama_commit, "build": llama_build} if llama_commit else None,
                "files": entries}
    text = json.dumps(manifest, indent=1, sort_keys=True) + "\n"
    (dest / "manifest.json").write_bytes(text.encode())
    (dest / "manifest.sig").write_text(base64.b64encode(key.sign(text.encode())).decode() + "\n")
    return dest


def cmd_make(a) -> None:
    dest = make(Path(a.src), Path(a.out), a.platform, a.version, load_key(Path(a.key)), a.llama_commit,
                a.llama_build, a.sequence)
    print(f"release {a.platform}/{a.version} in {dest}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--key", default=str(DEFAULT_KEY), help=f"the release key (default {DEFAULT_KEY})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("keygen")
    m = sub.add_parser("make")
    m.add_argument("--platform", required=True, choices=PLATFORMS)
    m.add_argument("--version", required=True)
    m.add_argument("--from", dest="src", required=True, help="folder with the built files of this platform")
    m.add_argument("--out", default="releases")
    m.add_argument("--llama-commit")
    m.add_argument("--llama-build", type=int)
    m.add_argument("--sequence", type=int, help="rises with every release (default: the time)")
    a = ap.parse_args()
    {"keygen": cmd_keygen, "make": cmd_make}[a.cmd](a)


if __name__ == "__main__":
    main()
