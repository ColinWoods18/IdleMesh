"""The web chat (S9.3) and its privacy rules (S9.5, D-26).

The page is static files in `idlemesh_coord/chat/`, served at /chat/. It uses the same API as every other
client: sign-in, conversations, requests and their event stream. This module adds what only the page needs:

- `GET /api/v1/chat/config`: the group people sign in to, and whether guests may chat. No sign-in needed.
- `POST /api/v1/auth/guest`: a guest session when the site allows it (`chat.guests`). A guest is a member row
  listed in `guests`; it can only make private chats, cannot make API keys, and is deleted with its chats when
  it signs out or says nothing for `chat.guest_idle_min` (D-26: without sign-in a chat is gone when the person
  leaves).
- `purge(app)`: run every minute by the liveness monitor. It ends idle guests, deletes temporary chats past
  their deadline ("Don't save this chat", at most `chat.temporary_hours`) and every conversation past its
  retention deadline.
"""
import logging
import time
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from ..security import new_id, new_secret, verifier
from ..store import Store, iso, now, parse
from .auth import SESSION_COOKIE
from .errors import ApiError

log = logging.getLogger("idlemesh.chat")

PAGE_DIR = Path(__file__).resolve().parent.parent / "chat"
# The FAIR marks are SVG images with an inline style (white ink in dark mode); as images they run no script.
SVG_POLICY = "default-src 'none'; style-src 'unsafe-inline'"
# The page loads only its own files and talks only to this coordinator; model text is never run as HTML.
PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                               "font-src 'self'; "
                               "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


def is_guest(store: Store, member_id: str) -> bool:
    return store.one("SELECT 1 FROM guests WHERE member_id = ?", (member_id,)) is not None


def chat_group(store: Store, settings) -> dict | None:
    """The group the page signs people in to: chat.group_id, or the only group there is."""
    if settings.chat_group_id:
        return store.one("SELECT id, display_name FROM groups WHERE id = ?", (settings.chat_group_id,))
    rows = store.all("SELECT id, display_name FROM groups LIMIT 2")
    return rows[0] if len(rows) == 1 else None


def end_guest(app: FastAPI, member_id: str, why: str) -> None:
    """Delete a guest: its chats, sessions and membership. Its queued or running replies are cancelled first."""
    store = app.state.store
    m = store.one("SELECT group_id FROM members WHERE id = ?", (member_id,))
    if not m:
        return
    scheduler = getattr(app.state, "scheduler", None)
    if scheduler:
        scheduler.cancel_member(m["group_id"], member_id)
    with store.tx() as c:
        for b in c.execute("SELECT id FROM branches WHERE owner_id = ?", (member_id,)).fetchall():
            store.purge_branch(c, b["id"])
        c.execute("DELETE FROM sessions WHERE member_id = ?", (member_id,))
        c.execute("UPDATE members SET status = 'revoked', revoked_at = ? WHERE id = ?", (iso(now()), member_id))
        c.execute("DELETE FROM guests WHERE member_id = ?", (member_id,))
        store.audit(c, m["group_id"], member_id, "guest.end", member_id, why)
    log.info("guest chat deleted", extra={"reason": why})


def purge(app: FastAPI) -> dict:
    """End idle guests; delete temporary chats and conversations past their deadline (S9.5). Returns counts."""
    store, settings = app.state.store, app.state.settings
    t = now()
    idle_guests = []
    for g in store.all("SELECT g.member_id, g.created_at, MAX(s.last_seen) AS seen FROM guests g "
                       "LEFT JOIN sessions s ON s.member_id = g.member_id GROUP BY g.member_id"):
        last = parse(g["seen"] or g["created_at"])
        if (t - last).total_seconds() > settings.guest_idle_s:
            idle_guests.append(g["member_id"])
    for mid in idle_guests:
        end_guest(app, mid, "idle")
    expired = store.all("SELECT id, group_id FROM branches WHERE deleted_at IS NULL AND retention_deadline <= ?",
                        (iso(t),))
    with store.tx() as c:
        for b in expired:
            store.purge_branch(c, b["id"])
            store.audit(c, b["group_id"], None, "conversation.expire", b["id"])
    if idle_guests or expired:
        log.info("chat retention ran", extra={"guests": len(idle_guests), "conversations": len(expired)})
    return {"guests": len(idle_guests), "conversations": len(expired)}


def history_days(store: Store, settings, group_id: str) -> int:
    """How long a signed-in person's conversation is kept: chat.history_days, else the group's retention."""
    if settings.chat_history_days:
        return settings.chat_history_days
    return store.one("SELECT retention_days FROM groups WHERE id = ?", (group_id,))["retention_days"]


def register(app: FastAPI) -> None:
    settings = app.state.settings
    app.state.guest_starts = {}  # client address -> guest sign-ins in the last hour

    @app.get("/api/v1/chat/config", tags=["chat"])
    async def chat_config(request: Request):
        """What the sign-in page needs. Names the group, so people need not type its ID."""
        g = chat_group(request.app.state.store, settings)
        return {"group_id": g["id"] if g else None, "group_name": g["display_name"] if g else None,
                "guests": settings.chat_guests, "guest_idle_min": round(settings.guest_idle_s / 60),
                "temporary_hours": settings.temporary_hours,
                "history_days": history_days(request.app.state.store, settings, g["id"]) if g else None}

    @app.post("/api/v1/auth/guest", status_code=201, tags=["auth"])
    async def guest(request: Request, response: Response):
        """A session for someone who does not sign in (D-26). Its chats are deleted when it ends."""
        if not settings.chat_guests:
            raise ApiError(403, "GUESTS_DISABLED", "Chatting without signing in is off here. Please sign in.")
        store = request.app.state.store
        g = chat_group(store, settings)
        if not g:
            raise ApiError(404, "NO_CHAT_GROUP", "The chat has no group to sign in to. Ask an administrator.")
        host = request.client.host if request.client else ""
        starts = [s for s in request.app.state.guest_starts.get(host, []) if s > time.time() - 3600]
        if len(starts) >= settings.guests_per_ip_hour:
            raise ApiError(429, "RATE_LIMITED", "Too many guest chats from this computer. Try again later.", True,
                           headers={"Retry-After": "3600"})
        request.app.state.guest_starts[host] = starts + [time.time()]
        mid, sid, csrf = new_id("mem"), new_secret(), new_secret(16)
        login = "guest-" + mid.split("_", 1)[-1][:12]
        with store.tx() as c:
            # An empty passphrase hash never verifies, so nobody can sign in as a guest (security.Passwords).
            c.execute("INSERT INTO members VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (mid, g["id"], login, "Guest", "", verifier(new_secret()), "user", "active", iso(now()), None))
            c.execute("INSERT INTO guests VALUES (?,?)", (mid, iso(now())))
            c.execute("INSERT INTO sessions VALUES (?,?,?,?,?)", (verifier(sid), mid, csrf, iso(now()), iso(now())))
            store.audit(c, g["id"], mid, "guest.start", mid)
        # No max_age: the browser forgets the cookie when it closes, and purge() deletes what is left.
        response.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="strict", secure=settings.cookie_secure,
                            path="/")
        return {"member_id": mid, "group_id": g["id"], "role": "user", "guest": True, "csrf_token": csrf}

    @app.get("/chat", include_in_schema=False)
    async def chat_root():
        return RedirectResponse("/chat/", status_code=307)

    @app.middleware("http")
    async def page_headers(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/chat/") or request.url.path == "/chat":
            for k, v in PAGE_HEADERS.items():
                response.headers[k] = v
            if request.url.path.endswith(".svg"):
                response.headers["Content-Security-Policy"] = SVG_POLICY
        return response

    app.mount("/chat", StaticFiles(directory=PAGE_DIR, html=True), name="chat")


async def tick(app: FastAPI) -> None:
    """Called by the liveness monitor; runs purge() at most once a minute. It runs on the event loop, not a worker
    thread: ending a guest cancels its replies, and the scheduler's events may only be set from the loop."""
    due = getattr(app.state, "chat_purge_due", 0.0)
    if time.monotonic() < due:
        return
    app.state.chat_purge_due = time.monotonic() + 60
    purge(app)
