"""A group's own models (S7.5, D-10): add one from Hugging Face, a URL or a file already on the coordinator, with
its licence shown and accepted, and an audit record of who accepted what and when.

Adding a model is an administrator's act. Without `accept_license: true` the coordinator refuses and shows the
licence, so nothing is downloaded that nobody accepted. The download runs in the background: it is checked
against the SHA-256 given, or pinned to the one it produced, and its GGUF header is read to make the placement
spec. If the file declares a different licence than the one accepted, the add fails and nothing is kept.
"""
import asyncio
import hashlib
import json
import logging
import time
from dataclasses import asdict
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from .. import gguf, obs
from ..catalog import CATALOG, MODEL_FILES
from ..domain.access import Principal
from ..models import SourceError, check_name, declared_license, parse_source, spec_from_gguf
from ..store import iso, now
from .auth import current, require_admin, require_group
from .errors import ApiError, not_found
from .schemas import Strict

log = logging.getLogger("idlemesh_coord.models")
MAX_MODEL_BYTES = 400 * 10**9


class ModelAddIn(Strict):
    name: str = Field(max_length=64)
    source: str = Field(max_length=500)
    license: str = Field(min_length=1, max_length=100)     # the licence the administrator was shown, e.g. apache-2.0
    license_url: str | None = Field(default=None, max_length=500)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    accept_license: bool = False


def init(app) -> None:
    app.state.model_pulls = {}   # (group id, name) -> progress of a background add


def model_dir(app) -> Path:
    d = getattr(app.state.runtime, "model_dir", None) or app.state.settings.model_dir
    if not d:
        raise ApiError(409, "MODEL_DIR_UNSET", "This coordinator has no model directory (set IDLEMESH_MODEL_DIR).")
    path = Path(d)
    path.mkdir(parents=True, exist_ok=True)
    return path


def listing(app, group_id: str) -> list[dict]:
    """The group's own models and the catalog's real ones, with any add in progress."""
    out = []
    for r in app.state.store.all("SELECT * FROM models WHERE group_id = ? AND removed_at IS NULL ORDER BY name",
                                 (group_id,)):
        out.append({"name": r["name"], "origin": "group", "source": r["source"], "file": r["file"],
                    "sha256": r["sha256"], "size": r["nbytes"], "license": r["license"],
                    "license_url": r["license_url"], "added_at": r["added_at"], "state": "ready"})
    for name, meta in MODEL_FILES.items():
        out.append({"name": name, "origin": "catalog", "source": meta.get("source"), "file": meta["file"],
                    "sha256": meta["sha256"], "size": None, "license": meta.get("license"),
                    "license_url": None, "added_at": None, "state": "ready"})
    for (gid, name), pull in app.state.model_pulls.items():
        if gid == group_id and pull["state"] != "ready":
            out.append({"name": name, "origin": "group", "source": pull["source"], "state": pull["state"],
                        "bytes_done": pull["bytes_done"], "bytes_total": pull["bytes_total"],
                        "error": pull.get("error"), "code": pull.get("code"), "license": pull["license"]})
    return out


async def _download(url: str, part: Path, pull: dict) -> str:
    h = hashlib.sha256()
    async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(60, connect=15)) as client:
        async with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                raise SourceError(f"the source answered {resp.status_code}")
            total = int(resp.headers.get("content-length") or 0) or None
            if total and total > MAX_MODEL_BYTES:
                raise SourceError(f"the file is {total} bytes, more than the {MAX_MODEL_BYTES} allowed")
            pull["bytes_total"] = total
            with open(part, "wb") as f:
                async for chunk in resp.aiter_bytes(1 << 20):
                    pull["bytes_done"] += len(chunk)
                    if pull["bytes_done"] > MAX_MODEL_BYTES:
                        raise SourceError("the file is larger than allowed")
                    h.update(chunk)
                    await asyncio.to_thread(f.write, chunk)
    return h.hexdigest()


def _hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 22):
            h.update(chunk)
    return h.hexdigest()


async def pull(app, group_id: str, member_id: str, body: ModelAddIn, src) -> None:
    """Fetch, check and record one model. Progress and errors are kept in app.state.model_pulls."""
    key = (group_id, body.name)
    pull_ = app.state.model_pulls[key]
    directory = model_dir(app)
    dest, part = directory / src.file, directory / f".{src.file}.part"
    try:
        if src.kind == "local":
            if not dest.is_file():
                raise SourceError(f"{src.file} is not in the coordinator's model directory")
            pull_["state"] = "verifying"
            digest = await run_in_threadpool(_hash, dest)
        else:
            digest = await _download(src.url, part, pull_)
            pull_["state"] = "verifying"
        if body.sha256 and digest != body.sha256:
            raise SourceError(f"the file's SHA-256 is {digest}, not the {body.sha256} given")
        meta, tensors = await run_in_threadpool(gguf.read, part if src.kind != "local" else dest)
        declared = declared_license(meta)
        if declared and declared.lower() != body.license.lower():
            raise PermissionError(f"the file declares licence {declared!r}, not the {body.license!r} accepted; "
                                  f"add it again accepting {declared!r}")
        spec = spec_from_gguf(body.name, meta, tensors, app.state.settings.max_context_tokens,
                              f"{body.source}@{digest[:12]}")
        if src.kind != "local":
            part.replace(dest)
        with app.state.store.tx() as c:
            c.execute("INSERT INTO models VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(group_id, name) DO UPDATE SET"
                      " file = excluded.file, sha256 = excluded.sha256, nbytes = excluded.nbytes,"
                      " source = excluded.source, license = excluded.license, license_url = excluded.license_url,"
                      " spec = excluded.spec, added_by = excluded.added_by, added_at = excluded.added_at,"
                      " removed_at = NULL",
                      (group_id, body.name, src.file, digest, dest.stat().st_size, body.source, body.license,
                       body.license_url, json.dumps(asdict(spec)), member_id, iso(now()), None))
            app.state.store.audit(c, group_id, member_id, "model.add", body.name,
                                  f"licence {body.license} accepted; sha256 {digest}")
        pull_.update(state="ready", sha256=digest)
        app.state.verified_files[str(dest)] = digest
        obs.log(log, logging.INFO, "model added", model=body.name, sha256=digest, license=body.license)
    except PermissionError as e:
        pull_.update(state="failed", error=str(e), code="LICENSE_NOT_ACCEPTED")
        obs.log(log, logging.WARNING, "model refused", error_code="LICENSE_NOT_ACCEPTED", model=body.name)
    except (SourceError, gguf.GGUFError, httpx.HTTPError, OSError) as e:
        pull_.update(state="failed", error=str(e)[:300], code="MODEL_PULL_FAILED")
        obs.log(log, logging.WARNING, "model add failed", error_code="MODEL_PULL_FAILED", model=body.name,
                detail=str(e)[:300])
    finally:
        if pull_["state"] != "ready":
            part.unlink(missing_ok=True)


def register(app: FastAPI) -> None:
    @app.get("/api/v1/groups/{group_id}/models", tags=["models"])
    async def list_models(group_id: str, request: Request, p: Principal = Depends(current)):
        """The models this group can deploy: its own (S7.5) and the catalog's, with any add in progress."""
        require_group(p, group_id)
        return {"models": await run_in_threadpool(listing, request.app, group_id)}

    @app.post("/api/v1/groups/{group_id}/models", tags=["models"])
    async def add_model(group_id: str, body: ModelAddIn, request: Request, p: Principal = Depends(current)):
        """Add a model (D-10). Refused, showing the licence, unless `accept_license` is true."""
        require_group(p, group_id)
        require_admin(p)
        try:
            check_name(body.name)
            src = parse_source(body.source)
        except SourceError as e:
            raise ApiError(400, "INVALID_FIELDS", str(e))
        if not body.accept_license:
            raise ApiError(409, "LICENSE_NOT_ACCEPTED",
                           f"Adding {body.name} needs its licence accepted: {body.license}"
                           + (f" ({body.license_url})" if body.license_url else "")
                           + ". Read it, then send accept_license: true.",
                           extra={"license": body.license, "license_url": body.license_url})
        a = request.app
        if body.name in CATALOG or a.state.store.one(
                "SELECT 1 FROM models WHERE group_id = ? AND name = ? AND removed_at IS NULL", (group_id, body.name)):
            raise ApiError(409, "MODEL_EXISTS", "A model with that name already exists in this group.")
        running = a.state.model_pulls.get((group_id, body.name))
        if running and running["state"] in ("downloading", "verifying"):
            raise ApiError(409, "MODEL_EXISTS", "That model is already being added.", True)
        model_dir(a)
        a.state.model_pulls[(group_id, body.name)] = {
            "state": "downloading", "bytes_done": 0, "bytes_total": None, "source": body.source,
            "license": body.license, "started": time.monotonic()}
        with a.state.store.tx() as c:
            a.state.store.audit(c, group_id, p.member_id, "model.license_accepted", body.name, body.license)
        task = asyncio.get_running_loop().create_task(pull(a, group_id, p.member_id, body, src))
        a.state.model_pulls[(group_id, body.name)]["task"] = task
        return JSONResponse({"name": body.name, "state": "downloading", "source": body.source,
                             "license": body.license}, status_code=202)

    @app.get("/api/v1/groups/{group_id}/models/{name}", tags=["models"])
    async def get_model(group_id: str, name: str, request: Request, p: Principal = Depends(current)):
        require_group(p, group_id)
        for m in await run_in_threadpool(listing, request.app, group_id):
            if m["name"] == name:
                return m
        failed = request.app.state.model_pulls.get((group_id, name))
        if failed:
            return {"name": name, "state": failed["state"], "error": failed.get("error"), "code": failed.get("code")}
        raise not_found()

    @app.delete("/api/v1/groups/{group_id}/models/{name}", status_code=204, tags=["models"])
    async def remove_model(group_id: str, name: str, request: Request, p: Principal = Depends(current)):
        """Stop offering a model. Running deployments keep it until they are replaced; the file stays."""
        require_group(p, group_id)
        require_admin(p)
        store = request.app.state.store
        with store.tx() as c:
            n = c.execute("UPDATE models SET removed_at = ? WHERE group_id = ? AND name = ? AND removed_at IS NULL",
                          (iso(now()), group_id, name)).rowcount
            if not n:
                raise not_found()
            store.audit(c, group_id, p.member_id, "model.remove", name)
        request.app.state.model_pulls.pop((group_id, name), None)
