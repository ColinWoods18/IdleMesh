"""Pushed updates (D-53, Sprint 10): releases, one rollout at a time, stage and switch, the version inventory.
The design is docs/design/updates.md; in short:

- A **release** is one version for one platform: a manifest (files with size and SHA-256, the llama.cpp commit),
  its Ed25519 signature by the release key, and the files. The coordinator checks the signature against
  `release_keys` when it is published, and nodes check it again: the private key never comes here.
- A **rollout** carries one version to every platform that has it. Nodes **stage** it (download and verify, no
  restart) as soon as they are in the rollout's stage, then **switch** (restart into it): a node that serves no
  deployment at once; a deployment's nodes together, once all of them staged and the deployment is idle, after
  which the deployment loads once more (with the release's llama.cpp when it changes).
- **Canary** first: the free nodes (or, with none, the smallest deployment's), then everyone once they confirmed
  and stayed healthy for `update_soak_min`. A canary that does not confirm in `update_confirm_min`, crashes, or
  comes back on its old version (the launcher's rollback) halts the rollout.
"""
import asyncio
import base64
import hashlib
import json
import logging
import re
import time
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from .. import obs
from ..store import iso, now, parse
from .auth import current, device_by_token, require_admin, require_group
from .errors import ApiError, not_found

log = logging.getLogger("idlemesh_coord.updates")

PLATFORMS = ("linux-x86_64", "windows-x86_64", "macos-aarch64")
VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z.\-]{0,39}$")
FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,99}$")
MAX_FILE_BYTES = 2 << 30
SWITCH_EXIT_S = 120  # a node told to switch that is still on the old version after this is treated as not coming


def platform_of(caps: dict) -> str | None:
    os_, arch = (caps.get("os") or "").lower(), (caps.get("arch") or "").lower()
    os_ = {"darwin": "macos", "mac": "macos"}.get(os_, os_)
    arch = {"amd64": "x86_64", "x64": "x86_64", "arm64": "aarch64"}.get(arch, arch)
    p = f"{os_}-{arch}"
    return p if p in PLATFORMS else None


def digest_of(manifest: dict) -> str | None:
    """The backend digest a release's llama.cpp gives: `llama.cpp-<first 7 of the commit>`, as the agent reads it
    (v0.9.0, cd959ba, keeps the name the fleet has always used)."""
    commit = ((manifest.get("llama_cpp") or {}).get("commit") or "")[:7]
    if len(commit) < 7:
        return None
    return "llama.cpp-v0.9.0" if commit == "cd959ba" else f"llama.cpp-{commit}"


def verify(manifest_text: str, signature_b64: str, keys: list[str]) -> dict:
    """The manifest, if one of `keys` (base64 Ed25519 public keys) signed its exact bytes. Raises ApiError."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    if not keys:
        raise ApiError(409, "RELEASE_UNSIGNED", "This coordinator has no release key configured (release_keys).")
    try:
        sig = base64.b64decode(signature_b64.strip(), validate=True)  # manifest.sig ends with a newline
    except ValueError:
        raise ApiError(400, "RELEASE_UNSIGNED", "The signature is not base64.")
    for k in keys:
        try:
            Ed25519PublicKey.from_public_bytes(base64.b64decode(k)).verify(sig, manifest_text.encode())
        except (InvalidSignature, ValueError):
            continue
        return json.loads(manifest_text)
    raise ApiError(400, "RELEASE_UNSIGNED", "The manifest's signature does not match the release key.")


def _dir(app, platform: str, version: str) -> Path:
    s = app.state.settings
    base = Path(s.release_dir) if s.release_dir else Path(s.db_path).resolve().parent / "releases"
    return base / platform / version


def init(app) -> None:
    app.state.switching = {}       # device id -> (version, since): told to restart into the version
    app.state.update_reloads = {}  # old deployment id -> what to load once its nodes run the new version
    app.state.update_task = None


def _rollout(store) -> dict | None:
    r = store.one("SELECT * FROM rollouts WHERE stage IN ('canary', 'all') ORDER BY started_at DESC")
    return dict(r) if r else None


def _release(store, version: str, platform: str) -> dict | None:
    r = store.one("SELECT * FROM releases WHERE version = ? AND platform = ?", (version, platform))
    return dict(r) if r else None


def _status(caps: dict) -> dict:
    return caps.get("update") or {}


def _running(caps: dict) -> str | None:
    return _status(caps).get("release")


def _devices(store) -> list[dict]:
    out = []
    for d in store.all("SELECT id, group_id, name, capabilities, last_seen FROM devices"):
        out.append({**dict(d), "caps": json.loads(d["capabilities"] or "{}")})
    return out


def _in_stage(ro: dict, device_id: str) -> bool:
    return ro["stage"] == "all" or device_id in json.loads(ro["canary"] or "[]")


def _deployments_of(app, device_id: str) -> list:
    """(group id, served) for every deployment with a stage, or a replica, on the device."""
    out = []
    for gid, g in app.state.scheduler.groups.items():
        for served in g.deployments.values():
            if device_id in {st["device_id"] for st in served.placement.get("stages", [])}:
                out.append((gid, served))
    return out


def offer(app, device_id: str, caps: dict) -> dict | None:
    """The `update` part of a heartbeat reply, or None."""
    store = app.state.store
    ro = _rollout(store)
    platform = platform_of(caps)
    if not ro or not platform or not _in_stage(ro, device_id):
        return None
    version, st = ro["version"], _status(caps)
    if st.get("release") == version:
        return None
    if version in (st.get("failed") or []):
        return None  # the launcher went back from it: the monitor halts the rollout
    rel = _release(store, version, platform)
    if not rel:
        return None
    files = json.loads(rel["manifest"])["files"]
    return {"version": version, "platform": platform, "manifest": rel["manifest"], "signature": rel["signature"],
            "files": [{"name": f["name"], "url": f"/api/v1/devices/{device_id}/releases/{platform}/{version}/files/"
                                                 f"{f['name']}"} for f in files],
            "older": bool(ro["older"]),
            "switch": device_id in app.state.switching and app.state.switching[device_id][0] == version}


def _in_window(window: str | None) -> bool:
    if not window:
        return True
    a, b = window.split("-")
    t = time.strftime("%H:%M", time.localtime())
    return a <= t < b if a <= b else (t >= a or t < b)


async def _switch_deployment(app, gid: str, served, version: str) -> None:
    """All of a deployment's nodes staged `version` and it is idle: take it down on purpose, switch its nodes, and
    load it again once they run the new version (`tick`)."""
    from .app import mark_unavailable
    nodes = [st["device_id"] for st in served.placement.get("stages", [])]
    g = app.state.scheduler.group(gid)
    g.reloading.add(served.model)  # requests waiting for the model wait through the switch, as through a reload
    app.state.update_reloads[served.deployment_id] = {
        "group_id": gid, "model": served.model, "request": served.placement.get("request", {}), "nodes": nodes,
        "version": version, "since": time.monotonic()}
    for d in nodes:
        app.state.switching[d] = (version, time.monotonic())
    obs.log(log, logging.INFO, "update: switching a deployment's nodes", deployment_id=served.deployment_id,
            model=served.model, version=version, nodes=nodes)
    await mark_unavailable(app, gid, served.deployment_id, f"update to {version}", kind="update")


def _use_backend(app, version: str) -> None:
    """Point this coordinator's own llama.cpp at the release's, for its platform, before a reload uses it."""
    import platform as _pf
    rt = app.state.runtime
    me = platform_of({"os": {"Linux": "linux", "Windows": "windows", "Darwin": "macos"}.get(_pf.system(), ""),
                      "arch": _pf.machine()})
    rel = _release(app.state.store, version, me) if me else None
    if not rel or not hasattr(rt, "bin"):
        return
    digest = digest_of(json.loads(rel["manifest"]))
    if digest and digest != rt.backend_digest:
        # A build of the same commit made for this machine (native, or with its GPU) beats the portable one.
        builds = app.state.settings.llama_builds
        own = Path(builds) / digest if builds else None
        exe = "llama-server.exe" if me.startswith("windows") else "llama-server"
        rt.bin = own if own and (own / exe).exists() else _dir(app, me, version)
        rt.backend_digest = digest
        if getattr(app.state, "replica_runtime", None) is not None:
            app.state.replica_runtime.backend_digest = digest
        obs.log(log, logging.INFO, "update: the coordinator's llama.cpp follows the release", version=version,
                backend_digest=digest, bin=str(rt.bin))


async def tick(app) -> None:
    """Once a second from the liveness monitor: start switches, load deployments back, advance or halt."""
    store, s = app.state.store, app.state.settings
    ro = _rollout(store)
    devs = {d["id"]: d for d in _devices(store)}
    # A node that came back on the new version is no longer switching.
    for d, (version, since) in list(app.state.switching.items()):
        dev = devs.get(d)
        if (dev and _running(dev["caps"]) == version) or time.monotonic() - since > s.update_confirm_min * 60:
            app.state.switching.pop(d, None)
    # Load back each deployment whose nodes all run the new version (or stopped trying).
    for old, r in list(app.state.update_reloads.items()):
        done = all(_running(devs.get(d, {}).get("caps", {})) == r["version"] for d in r["nodes"])
        late = time.monotonic() - r["since"] > s.update_confirm_min * 60
        if done or late:
            app.state.update_reloads.pop(old)
            app.state.scheduler.group(r["group_id"]).reloading.discard(r["model"])
            _use_backend(app, r["version"])
            from . import standby
            t = asyncio.get_running_loop().create_task(standby.deploy_split(
                app, r["group_id"], r["model"], r["request"], standby=False, kind="update", t0=time.perf_counter(),
                reason=f"after the update to {r['version']}" + ("" if done else " (some nodes did not come back)"),
                lost=old))
            standby.track(app, r["group_id"], t)
    if not ro:
        return
    version = ro["version"]
    stage = [d for d in devs.values() if _in_stage(ro, d["id"]) and platform_of(d["caps"])
             and _release(store, version, platform_of(d["caps"]))]
    # Halt: a node went back from the version, or a canary did not confirm in time.
    bad = [d["name"] for d in stage if version in (_status(d["caps"]).get("failed") or [])]
    if bad:
        return _halt(app, ro, f"went back to the old version on {', '.join(bad)}")
    # Switch free nodes at once; a deployment's nodes together, when all staged and the deployment is idle.
    if _in_window(s.update_window):
        for d in stage:
            st = _status(d["caps"])
            if st.get("staged") != version or d["id"] in app.state.switching or st.get("release") == version:
                continue
            deps = _deployments_of(app, d["id"])
            if not deps:
                app.state.switching[d["id"]] = (version, time.monotonic())
                continue
            for gid, served in deps:
                nodes = [st_["device_id"] for st_ in served.placement.get("stages", [])]
                ready = all(_status(devs.get(n, {}).get("caps", {})).get("staged") == version
                            or _running(devs.get(n, {}).get("caps", {})) == version for n in nodes)
                in_stage = all(_in_stage(ro, n) for n in nodes)
                if not (ready and in_stage):
                    continue
                served.updating = True  # no new reply starts here; the switch waits for the running ones
                if not served.running:
                    await _switch_deployment(app, gid, served, version)
    if ro["stage"] == "canary":
        canary = json.loads(ro["canary"] or "[]")
        confirmed = [d for d in canary if _running(devs.get(d, {}).get("caps", {})) == version]
        switched_at = ro["stage_at"]
        if len(confirmed) < len(canary):
            # A canary told to switch long ago that still has not come back on the version halts the rollout.
            stuck = [d for d in canary if d not in confirmed and d in app.state.switching
                     and time.monotonic() - app.state.switching[d][1] > s.update_confirm_min * 60]
            if stuck:
                return _halt(app, ro, f"{', '.join(devs[d]['name'] for d in stuck if d in devs)} did not confirm"
                                      f" within {s.update_confirm_min:g} min")
            return
        crashed = store.one("SELECT COUNT(*) AS n FROM crash_reports WHERE device_id IN (%s) AND received_at >= ?"
                            % ",".join("?" * len(canary)), (*canary, switched_at)) if canary else None
        if crashed and crashed["n"]:
            return _halt(app, ro, "a canary node sent a crash report")
        first = ro.get("confirmed_at")
        if not first:
            with store.tx() as c:
                c.execute("UPDATE rollouts SET confirmed_at = ? WHERE id = ?", (iso(now()), ro["id"]))
            return
        if (now() - parse(first)).total_seconds() >= s.update_soak_min * 60:
            with store.tx() as c:
                c.execute("UPDATE rollouts SET stage = 'all', stage_at = ? WHERE id = ?", (iso(now()), ro["id"]))
                store.audit(c, None, None, "rollout.all", version, "canaries confirmed and stayed healthy")
            obs.log(log, logging.INFO, "update: canaries healthy, rolling out to every node", version=version)
    elif all(_running(d["caps"]) == version for d in stage) and not app.state.update_reloads:
        with store.tx() as c:
            c.execute("UPDATE rollouts SET stage = 'done', ended_at = ? WHERE id = ?", (iso(now()), ro["id"]))
            store.audit(c, None, None, "rollout.done", version, f"{len(stage)} nodes")
        obs.log(log, logging.INFO, "update: every node runs the version", version=version, nodes=len(stage))


def _halt(app, ro: dict, why: str) -> None:
    store = app.state.store
    with store.tx() as c:
        c.execute("UPDATE rollouts SET stage = 'halted', ended_at = ?, reason = ? WHERE id = ?",
                  (iso(now()), why[:300], ro["id"]))
        store.audit(c, None, None, "rollout.halted", ro["version"], why[:200])
    for d, (v, _) in list(app.state.switching.items()):
        if v == ro["version"]:
            app.state.switching.pop(d)
    for gid, g in app.state.scheduler.groups.items():
        for served in g.deployments.values():
            served.updating = False
    obs.log(log, logging.WARNING, "update: rollout halted", error_code="UPDATE_HALTED", version=ro["version"],
            reason=why)
    hook = getattr(app.state, "on_update_halted", None)
    if hook:
        hook(ro, why)


def maybe_tick(app) -> None:
    t = app.state.update_task
    if t and not t.done():
        return

    async def guarded():
        try:
            await tick(app)
        except Exception:  # noqa: BLE001 - updates must never stop the coordinator
            log.exception("update tick failed", extra={"error_code": "INTERNAL"})
    app.state.update_task = asyncio.get_running_loop().create_task(guarded())


def inventory(app, group_id: str) -> list[dict]:
    ro = _rollout(app.state.store)
    out = []
    for d in _devices(app.state.store):
        if d["group_id"] != group_id:
            continue
        c, st = d["caps"], _status(d["caps"])
        out.append({"device_id": d["id"], "name": d["name"], "platform": platform_of(c), "last_seen": d["last_seen"],
                    "release": st.get("release"), "agent_version": c.get("agent_version"),
                    "backend_digest": c.get("backend_digest"), "staged": st.get("staged"),
                    "update_state": st.get("state"), "update_error": st.get("error"),
                    "failed_versions": st.get("failed") or [], "switching": d["id"] in app.state.switching,
                    "in_rollout": bool(ro and _in_stage(ro, d["id"]))})
    return out


def register(app: FastAPI) -> None:
    @app.put("/api/v1/releases/{platform}/{version}/files/{name}", tags=["updates"])
    async def release_file(platform: str, version: str, name: str, request: Request, p=Depends(current)):
        """Upload one file of a release (D-53). Publish the release when all its files are here."""
        require_admin(p)
        if platform not in PLATFORMS or not VERSION_RE.match(version) or not FILE_RE.match(name):
            raise ApiError(400, "INVALID_FIELDS", "Unknown platform, or a version or file name not allowed.")
        if _release(request.app.state.store, version, platform):
            raise ApiError(409, "RELEASE_EXISTS", "This release is published; a release never changes.")
        d = _dir(request.app, platform, version)
        d.mkdir(parents=True, exist_ok=True)
        part, size, h = d / f".{name}.part", 0, hashlib.sha256()
        with open(part, "wb") as f:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    f.close()
                    part.unlink(missing_ok=True)
                    raise ApiError(413, "BODY_TOO_LARGE", "A release file may be at most 2 GiB.")
                h.update(chunk)
                f.write(chunk)
        part.replace(d / name)
        return {"name": name, "size": size, "sha256": h.hexdigest()}

    @app.post("/api/v1/releases/{platform}/{version}", tags=["updates"])
    async def release_publish(platform: str, version: str, body: dict, request: Request, p=Depends(current)):
        """Publish a release: its signed manifest, once every file it lists is uploaded and matches (D-53)."""
        require_admin(p)
        store = request.app.state.store
        text, sig = body.get("manifest"), body.get("signature")
        if not isinstance(text, str) or not isinstance(sig, str):
            raise ApiError(400, "INVALID_FIELDS", "manifest (the exact text) and signature (base64) are required.")
        m = verify(text, sig, request.app.state.settings.release_keys)
        if m.get("platform") != platform or m.get("version") != version:
            raise ApiError(400, "INVALID_FIELDS", "The manifest is for another platform or version.")
        if _release(store, version, platform):
            raise ApiError(409, "RELEASE_EXISTS", "This release is published; a release never changes.")
        d = _dir(request.app, platform, version)

        def check():
            for f in m["files"]:
                path = d / f["name"]
                if not FILE_RE.match(f["name"]) or not path.is_file() or path.stat().st_size != f["size"]:
                    return f"{f['name']} is missing or has another size"
                h = hashlib.sha256()
                with open(path, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                if h.hexdigest() != f["sha256"]:
                    return f"{f['name']} does not match its SHA-256"
            return None
        problem = await run_in_threadpool(check)
        if problem:
            raise ApiError(409, "RELEASE_INCOMPLETE", problem)
        with store.tx() as c:
            c.execute("INSERT INTO releases (version, platform, sequence, manifest, signature, published_at)"
                      " VALUES (?,?,?,?,?,?)", (version, platform, int(m.get("sequence", 0)), text, sig, iso(now())))
            store.audit(c, p.group_id, p.member_id, "release.published", f"{platform}/{version}")
        obs.log(log, logging.INFO, "release published", version=version, platform=platform,
                files=len(m["files"]), llama_cpp=digest_of(m))
        return {"version": version, "platform": platform, "files": len(m["files"]), "backend_digest": digest_of(m)}

    @app.get("/api/v1/releases", tags=["updates"])
    async def releases(request: Request, p=Depends(current)):
        require_admin(p)
        return [{"version": r["version"], "platform": r["platform"], "sequence": r["sequence"],
                 "published_at": r["published_at"], "backend_digest": digest_of(json.loads(r["manifest"]))}
                for r in request.app.state.store.all("SELECT * FROM releases ORDER BY published_at DESC")]

    @app.post("/api/v1/rollouts", tags=["updates"])
    async def rollout(body: dict, request: Request, p=Depends(current)):
        """Start rolling `version` out: canary nodes first (D-53). One rollout at a time. Body: version, and
        optionally canary (node names or IDs) and older."""
        require_admin(p)
        version = body.get("version")
        if not isinstance(version, str) or not VERSION_RE.match(version):
            raise ApiError(400, "INVALID_FIELDS", "version is required.")
        store = request.app.state.store
        rels = store.all("SELECT * FROM releases WHERE version = ?", (version,))
        if not rels:
            raise not_found()
        if _rollout(store):
            raise ApiError(409, "ROLLOUT_ACTIVE", "Another rollout is in progress; halt it first.")
        newest = store.one("SELECT MAX(sequence) AS s FROM releases r JOIN rollouts o ON o.version = r.version"
                           " WHERE o.stage = 'done'")
        seq = max(r["sequence"] for r in rels)
        if newest and newest["s"] is not None and seq < newest["s"] and not body.get("older"):
            raise ApiError(409, "RELEASE_OLDER", "This release is older than the one rolled out; pass older: true.")
        platforms = {r["platform"] for r in rels}
        devs = [d for d in _devices(store) if platform_of(d["caps"]) in platforms]
        names = body.get("canary")
        if names:
            by = {d["name"]: d["id"] for d in devs} | {d["id"]: d["id"] for d in devs}
            missing = [n for n in names if n not in by]
            if missing:
                raise ApiError(400, "INVALID_FIELDS", f"Unknown or unsupported nodes: {', '.join(missing)}")
            canary = [by[n] for n in names]
        else:
            busy = {st["device_id"] for g in request.app.state.scheduler.groups.values()
                    for sv in g.deployments.values() for st in sv.placement.get("stages", [])}
            canary = [d["id"] for d in devs if d["id"] not in busy and d["last_seen"]
                      and (now() - parse(d["last_seen"])).total_seconds() < 3600]
            if not canary:  # every node serves something: the smallest deployment is the canary
                deps = sorted((sv for g in request.app.state.scheduler.groups.values()
                               for sv in g.deployments.values()), key=lambda sv: len(sv.placement.get("stages", [])))
                canary = [st["device_id"] for st in deps[0].placement.get("stages", [])] if deps else []
        rid = f"rol_{int(time.time() * 1000)}"
        with store.tx() as c:
            c.execute("INSERT INTO rollouts (id, version, stage, canary, older, started_at, stage_at)"
                      " VALUES (?,?,?,?,?,?,?)", (rid, version, "canary", json.dumps(canary),
                                                  int(bool(body.get("older"))), iso(now()), iso(now())))
            store.audit(c, p.group_id, p.member_id, "rollout.started", version, json.dumps(canary))
        obs.log(log, logging.INFO, "update: rollout started", version=version, canary=canary,
                platforms=sorted(platforms))
        return {"rollout_id": rid, "version": version, "stage": "canary", "canary": canary,
                "platforms": sorted(platforms)}

    @app.post("/api/v1/rollouts/halt", tags=["updates"])
    async def rollout_halt(request: Request, p=Depends(current)):
        require_admin(p)
        ro = _rollout(request.app.state.store)
        if not ro:
            raise not_found()
        _halt(request.app, ro, f"halted by {p.member_id}")
        return {"version": ro["version"], "stage": "halted"}

    @app.get("/api/v1/rollouts", tags=["updates"])
    async def rollouts(request: Request, p=Depends(current)):
        require_admin(p)
        return [dict(r) for r in request.app.state.store.all(
            "SELECT * FROM rollouts ORDER BY started_at DESC LIMIT 20")]

    @app.get("/api/v1/groups/{group_id}/versions", tags=["updates"])
    async def versions(group_id: str, request: Request, p=Depends(current)):
        """What each node runs: release, agent and llama.cpp versions, and its update state (S10.6)."""
        require_group(p, group_id)
        require_admin(p)
        return {"rollout": _rollout(request.app.state.store), "devices": inventory(request.app, group_id)}

    @app.get("/api/v1/devices/{device_id}/releases/{platform}/{version}/files/{name}", tags=["updates"])
    async def release_download(device_id: str, platform: str, version: str, name: str, request: Request):
        """A node downloads a file of a published release (device token; ranges supported)."""
        device_by_token(request, device_id)
        rel = _release(request.app.state.store, version, platform) if FILE_RE.match(name) else None
        if not rel or name not in {f["name"] for f in json.loads(rel["manifest"])["files"]}:
            raise not_found()
        return FileResponse(_dir(request.app, platform, version) / name, media_type="application/octet-stream")
