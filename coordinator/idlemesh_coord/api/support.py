"""Support lookups (S9.4): from the reference a person quotes to everything needed to follow their error.

`GET /api/v1/support/references/{ref}` (administrators) returns the recorded error, the request it belongs to,
and every line of the coordinator's own log that carries its trace ID or request ID, oldest first. The reference
may be typed loosely: lower case, without dashes, or with O for 0. An error recorded in another group is not
found; one recorded before anyone signed in (no group) is visible to any administrator.
"""
from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool

from .. import obs
from . import errors
from .auth import current, require_admin
from .errors import not_found

LOG_LINES = 500


def register(app: FastAPI) -> None:
    @app.get("/api/v1/support/references/{reference}", tags=["support"])
    async def support_reference(reference: str, request: Request, p=Depends(current)):
        """The error behind a reference, its request, and its log lines (S9.4)."""
        require_admin(p)
        store = request.app.state.store
        ref = errors.normalize_reference(reference)
        row = store.one("SELECT * FROM error_refs WHERE reference = ?", (ref,)) if ref else None
        if not row or (row["group_id"] and row["group_id"] != p.group_id):
            raise not_found()
        req = None
        if row["request_id"]:
            r = store.one("SELECT id, attempt, status, model, deployment_id, error_code, finish_reason, created_at,"
                          " updated_at FROM requests WHERE id = ?", (row["request_id"],))
            req = dict(r) if r else None
        ids = {i for i in (row["trace_id"], row["request_id"]) if i}
        lines = await run_in_threadpool(obs.log_lines, ids, LOG_LINES)
        return {"reference": row["reference"], "ts": row["ts"], "code": row["code"], "status": row["status"],
                "path": row["path"], "trace_id": row["trace_id"], "request_id": row["request_id"],
                "member_id": row["member_id"], "request": req, "log_lines": lines,
                "log_file": bool(obs.LOG_FILES["file"])}
