"""Remote node configuration and the kill switch (S10.8, D-54).

A group's node settings are a numbered list of versions. Each version overrides some of the site's defaults
(site.yaml) for every node of the group; a version never changes, so the list is the history. A change or a
rollback adds a version; every one is audited. Nodes get the current version in their heartbeat reply and report
the version they applied (S10.6).

`sharing: false` is the kill switch: every node of the group is told it is paused, through the same policy field
an administrator's per-node pause uses, which every agent already obeys. Per-node policies are left as they were,
so turning sharing back on restores them.
"""
import json
import logging
from typing import Literal

from fastapi import Depends, FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field

from .. import obs
from ..store import iso, now
from .auth import current, require_admin, require_group, require_session
from .errors import ApiError, not_found

log = logging.getLogger("idlemesh.node_config")


class NodeSettings(BaseModel):
    """What a version may set. Anything left out follows the site's defaults."""
    model_config = ConfigDict(extra="forbid")
    sharing: bool | None = None                                  # false: the kill switch
    idle_after_s: int | None = Field(None, ge=10, le=86_400)     # idle this long before contributing
    ramp_s: int | None = Field(None, ge=0, le=3_600)
    yield_level: float | None = Field(None, ge=0, le=1)          # contribution while the owner is back
    max_cpu_fraction: float | None = Field(None, gt=0, le=1)
    telemetry_interval_s: int | None = Field(None, ge=5, le=3_600)
    log_level: Literal["error", "warn", "info", "debug"] | None = None  # the agent's base level


class ConfigIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    settings: NodeSettings
    note: str = Field("", max_length=300)


class RollbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=0)
    note: str = Field("", max_length=300)


class KillIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sharing: bool
    note: str = Field("", max_length=300)


def current_version(store, group_id: str) -> dict:
    """The group's current version: number 0 (the site's defaults) until an administrator changes something."""
    row = store.one("SELECT * FROM node_configs WHERE group_id = ? ORDER BY version DESC LIMIT 1", (group_id,))
    if not row:
        return {"version": 0, "settings": {}}
    return {"version": row["version"], "settings": json.loads(row["settings"])}


def apply(reply: dict, cfg: dict) -> dict:
    """Fold a version into a heartbeat reply (built from the site's defaults)."""
    s = cfg["settings"]
    if s.get("sharing") is False:
        reply["policy"] = {**reply["policy"], "paused": True}
    for k in ("idle_after_s", "ramp_s", "yield_level", "max_cpu_fraction"):
        if s.get(k) is not None:
            reply["contribution"][k] = s[k]
    if s.get("idle_after_s") is not None:
        reply["telemetry"]["idle_after_s"] = s["idle_after_s"]
    if s.get("telemetry_interval_s") is not None:
        reply["telemetry"]["interval_s"] = s["telemetry_interval_s"]
    reply["config"] = {"version": cfg["version"], "sharing": s.get("sharing", True), "log_level": s.get("log_level")}
    return reply


def _add(request: Request, p, settings: dict, operation: str, note: str) -> dict:
    store = request.app.state.store
    with store.tx() as c:
        row = c.execute("SELECT MAX(version) AS v FROM node_configs WHERE group_id = ?", (p.group_id,)).fetchone()
        version = (row["v"] or 0) + 1
        c.execute("INSERT INTO node_configs (group_id, version, settings, created_at, member_id, note)"
                  " VALUES (?,?,?,?,?,?)", (p.group_id, version, json.dumps(settings, sort_keys=True), iso(now()),
                                            p.member_id, note))
        store.audit(c, p.group_id, p.member_id, operation, str(version))
    obs.log(log, logging.WARNING if settings.get("sharing") is False else logging.INFO,
            f"node configuration version {version}: {operation}", version=version, settings=settings)
    return {"version": version, "settings": settings}


def _check(p, group_id: str) -> None:
    require_session(p)
    require_group(p, group_id)
    require_admin(p)


def register(app: FastAPI) -> None:
    @app.get("/api/v1/groups/{group_id}/node-config", tags=["devices"])
    async def node_config(group_id: str, request: Request, p=Depends(current)):
        """The current version, the history, and which version each node has applied (S10.6)."""
        require_group(p, group_id)
        require_admin(p)
        store = request.app.state.store
        rows = store.all("SELECT * FROM node_configs WHERE group_id = ? ORDER BY version DESC LIMIT 50", (group_id,))
        nodes = [{"device_id": d["id"], "name": d["name"],
                  "applied": json.loads(d["capabilities"] or "{}").get("config_version")}
                 for d in store.all("SELECT id, name, capabilities FROM devices WHERE group_id = ?"
                                    " AND status != 'revoked'", (group_id,))]
        return {**current_version(store, group_id), "nodes": nodes,
                "history": [{"version": r["version"], "settings": json.loads(r["settings"]), "at": r["created_at"],
                             "by": r["member_id"], "note": r["note"]} for r in rows]}

    @app.put("/api/v1/groups/{group_id}/node-config", tags=["devices"])
    async def set_node_config(group_id: str, body: ConfigIn, request: Request, p=Depends(current)):
        """A new version: exactly these settings (anything left out follows the site's defaults)."""
        _check(p, group_id)
        return _add(request, p, body.settings.model_dump(exclude_none=True), "node_config.set", body.note)

    @app.post("/api/v1/groups/{group_id}/node-config/rollback", tags=["devices"])
    async def rollback_node_config(group_id: str, body: RollbackIn, request: Request, p=Depends(current)):
        """A new version with the settings of an earlier one (0: the site's defaults)."""
        _check(p, group_id)
        if body.version == 0:
            settings = {}
        else:
            row = request.app.state.store.one("SELECT settings FROM node_configs WHERE group_id = ? AND version = ?",
                                              (group_id, body.version))
            if not row:
                raise not_found()
            settings = json.loads(row["settings"])
        return _add(request, p, settings, "node_config.rollback", body.note or f"back to version {body.version}")

    @app.post("/api/v1/groups/{group_id}/kill-switch", tags=["devices"])
    async def kill_switch(group_id: str, body: KillIn, request: Request, p=Depends(current)):
        """Stop (sharing: false) or restart every node of the group at its next heartbeat; other settings stay."""
        _check(p, group_id)
        settings = dict(current_version(request.app.state.store, group_id)["settings"])
        if settings.get("sharing", True) == body.sharing:
            raise ApiError(409, "INVALID_FIELDS", f"Sharing is already {'on' if body.sharing else 'off'}.")
        if body.sharing:
            settings.pop("sharing", None)
        else:
            settings["sharing"] = False
        return _add(request, p, settings, "kill_switch.off" if not body.sharing else "kill_switch.on", body.note)
