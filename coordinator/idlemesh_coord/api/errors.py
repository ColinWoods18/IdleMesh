"""Error envelope (spec 9.3): error.code, error.message, error.retryable; never stack traces or inputs.

Every error a person can see also carries `error.reference` (S9.4): a short ID such as `IM-7K3Q-9M2X` that support
looks up (`GET /api/v1/support/references/{ref}`) to find the request, its trace and every log line of both. A
reference is recorded in `error_refs` with the code, status, path (no query string) and IDs, never any text the
person sent, and its line is logged with the trace ID already bound.
"""
import logging
import re
import secrets

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import obs
from ..store import iso, now

log = logging.getLogger("idlemesh_coord.errors")

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32: no I, L, O or U, so it reads aloud and types well
_TYPED = str.maketrans({"O": "0", "I": "1", "L": "1"})


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, retryable: bool = False,
                 headers: dict | None = None, extra: dict | None = None, reference: str | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.retryable = status, code, message, retryable
        self.headers, self.extra = headers, extra
        self.reference = reference  # already issued, e.g. by the request that failed: shown again, not issued anew


def envelope(code: str, message: str, retryable: bool = False, request_id: str | None = None, **extra) -> dict:
    body = {"error": {"code": code, "message": message, "retryable": retryable, **extra}}
    if request_id:
        body["request_id"] = request_id
    return body


def new_reference() -> str:
    """`IM-` and 8 Crockford base32 characters: 40 random bits."""
    n = secrets.randbits(40)
    s = "".join(ALPHABET[(n >> (5 * i)) & 31] for i in range(8))
    return f"IM-{s[:4]}-{s[4:]}"


def normalize_reference(text: str) -> str | None:
    """A reference as a person may type it (lower case, no dashes, O for 0), or None if it cannot be one."""
    s = re.sub(r"[\s-]", "", text.upper())
    s = s[2:] if s.startswith("IM") else s
    s = s.translate(_TYPED)
    if len(s) != 8 or any(ch not in ALPHABET for ch in s):
        return None
    return f"IM-{s[:4]}-{s[4:]}"


def issue(store, code: str, status: int | None, *, path: str | None = None, request_id: str | None = None,
          group_id: str | None = None, member_id: str | None = None) -> str:
    """Issue and record a reference for an error about to be shown. A failed write never stops the response."""
    ref = new_reference()
    trace = obs.trace_id.get()
    request_id = request_id or obs.request_id.get()
    try:
        with store.tx() as c:
            c.execute("INSERT INTO error_refs (reference, ts, code, status, path, trace_id, request_id, group_id,"
                      " member_id) VALUES (?,?,?,?,?,?,?,?,?)",
                      (ref, iso(now()), code, status, path, trace, request_id, group_id, member_id))
    except Exception:  # noqa: BLE001 - the person still gets the error, and the log line still has the reference
        log.exception("cannot record an error reference", extra={"error_code": "INTERNAL"})
    with obs.bound(request_id=request_id):
        obs.log(log, logging.INFO, "error reference issued", reference=ref, code=code, status=status)
    return ref


def respond(request: Request, status: int, code: str, message: str, retryable: bool = False,
            headers: dict | None = None, reference: str | None = None, **extra) -> JSONResponse:
    """The JSON error response, with its reference (issued here unless given)."""
    request.state.error_code = code
    if reference is None:
        p = getattr(request.state, "principal", None)
        reference = issue(request.app.state.store, code, status, path=request.url.path,
                          group_id=getattr(p, "group_id", None), member_id=getattr(p, "member_id", None))
    request.state.error_reference = reference
    return JSONResponse(envelope(code, message, retryable, reference=reference, **extra), status, headers=headers)


def not_found() -> ApiError:
    return ApiError(404, "NOT_FOUND", "Not found.")


def install(app) -> None:
    @app.exception_handler(ApiError)
    async def _api(request: Request, e: ApiError):
        return respond(request, e.status, e.code, e.message, e.retryable, e.headers, e.reference, **(e.extra or {}))

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, e: RequestValidationError):
        problems = []
        for err in e.errors():
            loc = ".".join(str(x) for x in err.get("loc", ()) if x != "body")
            kind = "unknown field" if err.get("type") == "extra_forbidden" else err.get("msg", "invalid")
            problems.append(f"{loc}: {kind}")
        return respond(request, 400, "INVALID_FIELDS", "; ".join(problems) or "Invalid request.")

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, e: StarletteHTTPException):
        code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(e.status_code, "HTTP_ERROR")
        return respond(request, e.status_code, code, str(e.detail))
