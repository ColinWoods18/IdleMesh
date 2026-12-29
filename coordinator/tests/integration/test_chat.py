"""The web chat (S9.3) and its privacy rules (S9.5, D-26): the page, guests, temporary chats and retention."""
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from conftest import User
from idlemesh_coord.api import chat
from idlemesh_coord.api.app import create_app
from idlemesh_coord.config import Settings
from idlemesh_coord.store import iso, now
from test_api import ask, run


@pytest.fixture
def app(tmp_path, runtime):
    """Guests allowed, at most three guest sign-ins an hour from one address."""
    settings = Settings(db_path=str(tmp_path / "idlemesh.sqlite3"), chat_guests=True, guests_per_ip_hour=3)
    return create_app(settings, runtime)


def guest(client: TestClient) -> User:
    r = client.post("/api/v1/auth/guest")
    assert r.status_code == 201, r.text
    sid = r.cookies.get("idlemesh_session")
    client.cookies.clear()
    return User(client, r.json(), sid)


def store(client):
    return client.app.state.store


# --- The page -----------------------------------------------------------------------------------
def test_the_page_is_served_with_a_strict_content_policy(client, group):
    r = client.get("/chat", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/chat/"
    page = client.get("/chat/")
    assert page.status_code == 200 and "<title>IdleMesh</title>" in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert "font-src 'self'" in page.headers["content-security-policy"]
    for name in ("app.js", "style.css", "tokens.css", "brand/fonts/Arimo.woff2"):
        assert client.get(f"/chat/{name}").status_code == 200
    mark = client.get("/chat/brand/fair-wordmark.svg")  # its own dark-mode style, and nothing else
    assert mark.status_code == 200 and mark.headers["content-security-policy"].startswith("default-src 'none'")
    assert client.get("/chat/missing.js").status_code == 404


def test_config_names_the_only_group_without_signing_in(client, group):
    cfg = client.get("/api/v1/chat/config").json()
    assert cfg["group_id"] == group["group"]["group_id"] and cfg["group_name"] == "Test Group"
    assert cfg["guests"] is True and cfg["history_days"] == 30 and cfg["guest_idle_min"] == 30


def test_config_has_no_group_when_there_are_several(client, group):
    r = client.post("/api/v1/groups", json={"name": "Second", "owner_login": "zed", "owner_display_name": "Zed",
                                            "passphrase": "a long enough second passphrase"})
    assert r.status_code == 201
    assert client.get("/api/v1/chat/config").json()["group_id"] is None
    r = client.post("/api/v1/auth/guest")
    assert r.status_code == 404 and r.json()["error"]["code"] == "NO_CHAT_GROUP"


def test_the_session_gives_the_page_its_csrf_token_after_a_reload(group):
    alice = group["alice"]
    s = alice.get("/api/v1/auth/session").json()
    assert s["csrf_token"] == alice.csrf and s["guest"] is False


# --- Guests (D-26) ------------------------------------------------------------------------------
def test_guests_are_off_unless_the_site_allows_them(tmp_path, runtime):
    with TestClient(create_app(Settings(db_path=str(tmp_path / "off.sqlite3")), runtime)) as c:
        c.post("/api/v1/groups", json={"name": "G", "owner_login": "o", "owner_display_name": "O",
                                       "passphrase": "a long enough owner passphrase"})
        assert c.get("/api/v1/chat/config").json()["guests"] is False
        r = c.post("/api/v1/auth/guest")
        assert r.status_code == 403 and r.json()["error"]["code"] == "GUESTS_DISABLED"


def test_a_guest_chats_privately_and_everything_goes_when_it_signs_out(client, group, deployed):
    g = guest(client)
    s = g.get("/api/v1/auth/session").json()
    assert s["guest"] is True and s["csrf_token"] == g.csrf
    conv = g.post("/api/v1/conversations", json={"visibility": "private"}).json()
    assert conv["temporary"] is True
    admitted, events = run(g, ask("guest question", branch_id=conv["branch_id"]))
    assert events[-1]["type"] == "completed"
    assert len(g.get(f"/api/v1/conversations/{conv['branch_id']}").json()["messages"]) == 2
    # A guest shares nothing, makes no API key, and is not listed as a member.
    shared = g.post("/api/v1/conversations", json={"visibility": "group"})
    assert shared.status_code == 403
    assert g.post("/api/v1/credentials", json={"name": "k"}).status_code == 403
    members = group["alice"].get(f"/api/v1/groups/{group['group']['group_id']}/members").json()["members"]
    assert g.member_id not in {m["member_id"] for m in members}

    assert g.post("/api/v1/auth/logout").status_code == 204
    assert not store(client).all("SELECT * FROM messages WHERE branch_id = ?", (conv["branch_id"],))
    assert store(client).one("SELECT deleted_at FROM branches WHERE id = ?", (conv["branch_id"],))["deleted_at"]
    assert store(client).one("SELECT status FROM members WHERE id = ?", (g.member_id,))["status"] == "revoked"
    assert g.get("/api/v1/auth/session").status_code == 401


def test_an_idle_guest_is_deleted_by_the_retention_pass(client, group, deployed):
    g = guest(client)
    conv = g.post("/api/v1/conversations", json={"visibility": "private"}).json()
    run(g, ask("will be forgotten", branch_id=conv["branch_id"]))
    keep = guest(client)  # still active: untouched
    old = iso(now() - timedelta(minutes=31))
    with store(client).tx() as c:
        c.execute("UPDATE sessions SET last_seen = ? WHERE member_id = ?", (old, g.member_id))
    assert chat.purge(client.app)["guests"] == 1
    assert not store(client).all("SELECT * FROM messages WHERE branch_id = ?", (conv["branch_id"],))
    assert not store(client).one("SELECT 1 FROM guests WHERE member_id = ?", (g.member_id,))
    assert keep.get("/api/v1/auth/session").status_code == 200


def test_one_address_may_start_only_so_many_guest_chats_an_hour(client, group):
    for _ in range(3):
        guest(client)
    r = client.post("/api/v1/auth/guest")
    assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"


# --- Temporary chats and retention (S9.5) -------------------------------------------------------
def test_a_temporary_chat_is_not_history_and_expires_within_a_day(client, group, deployed):
    bob = group["bob"]
    temp = bob.post("/api/v1/conversations", json={"visibility": "private", "temporary": True}).json()
    kept = bob.post("/api/v1/conversations", json={"visibility": "private", "title": "keep me"}).json()
    assert temp["temporary"] is True and kept["temporary"] is False
    listed = {c["branch_id"] for c in bob.get("/api/v1/conversations").json()["conversations"]}
    assert kept["branch_id"] in listed and temp["branch_id"] not in listed
    from idlemesh_coord.store import parse
    assert parse(temp["keep_until"]) <= now() + timedelta(hours=24, minutes=1)
    assert parse(kept["keep_until"]) >= now() + timedelta(days=29)
    # The owner leaving the chat deletes it at once.
    assert bob.delete(f"/api/v1/conversations/{temp['branch_id']}").status_code == 204


def test_conversations_past_their_retention_are_deleted(client, group, deployed):
    bob = group["bob"]
    old = bob.post("/api/v1/conversations", json={"visibility": "private", "title": "old"}).json()
    new = bob.post("/api/v1/conversations", json={"visibility": "private", "title": "new"}).json()
    run(bob, ask("old question", branch_id=old["branch_id"]))
    run(bob, ask("new question", branch_id=new["branch_id"]))
    with store(client).tx() as c:
        c.execute("UPDATE branches SET retention_deadline = ? WHERE id = ?", (iso(now() - timedelta(seconds=1)),
                                                                            old["branch_id"]))
    assert chat.purge(client.app)["conversations"] == 1
    assert bob.get(f"/api/v1/conversations/{old['branch_id']}").status_code == 404
    assert len(bob.get(f"/api/v1/conversations/{new['branch_id']}").json()["messages"]) == 2
    audit = store(client).one("SELECT * FROM audit WHERE operation = 'conversation.expire'")
    assert audit["object_id"] == old["branch_id"]


def test_the_site_sets_how_long_signed_in_chats_are_kept(tmp_path, runtime):
    with TestClient(create_app(Settings(db_path=str(tmp_path / "h.sqlite3"), chat_history_days=7), runtime)) as c:
        g = c.post("/api/v1/groups", json={"name": "G", "owner_login": "o", "owner_display_name": "O",
                                           "passphrase": "a long enough owner passphrase"}).json()
        r = c.post("/api/v1/auth/login", json={"group_id": g["group_id"], "login": "o",
                                               "passphrase": "a long enough owner passphrase"})
        o = User(c, r.json(), r.cookies.get("idlemesh_session"))
        c.cookies.clear()
        conv = o.post("/api/v1/conversations", json={"visibility": "private"}).json()
        from idlemesh_coord.store import parse
        assert now() + timedelta(days=6) < parse(conv["keep_until"]) <= now() + timedelta(days=7, minutes=1)
        assert c.get("/api/v1/chat/config").json()["history_days"] == 7


def test_the_site_file_chat_section_reaches_the_settings():
    from idlemesh_coord import site_config
    site = site_config.SiteConfig.model_validate({
        "site": {"org_id": "uni", "site_id": "main", "name": "Main"},
        "chat": {"guests": True, "guest_idle_min": 10, "guests_per_ip_per_hour": 5, "history_days": 14,
                 "temporary_hours": 2}})
    s = Settings.from_site(site)
    assert (s.chat_guests, s.guest_idle_s, s.guests_per_ip_hour, s.chat_history_days, s.temporary_hours) == \
        (True, 600, 5, 14, 2)


def test_a_chat_takes_one_question_at_a_time(client, group, deployed):
    """Colin, 2026-12-29: no sending again before the answer; a new chat may ask something else."""
    bob = group["bob"]
    conv = bob.post("/api/v1/conversations", json={"visibility": "private"}).json()
    first = bob.post("/api/v1/requests", json=ask("first", branch_id=conv["branch_id"]))
    assert first.status_code == 202
    again = bob.post("/api/v1/requests", json=ask("second", branch_id=conv["branch_id"]))
    assert again.status_code == 409 and again.json()["error"]["code"] == "REQUEST_IN_PROGRESS"
    # A reopened or reloaded chat finds the question it is waiting on.
    pending = bob.get(f"/api/v1/conversations/{conv['branch_id']}").json()["pending_request"]
    assert pending["request_id"] == first.json()["request_id"] and pending["events_url"] == first.json()["events_url"]
    other =bob.post("/api/v1/conversations", json={"visibility": "private"}).json()
    assert bob.post("/api/v1/requests", json=ask("elsewhere", branch_id=other["branch_id"])).status_code == 202
    with bob.client.stream("GET", first.json()["events_url"], headers=bob._h()) as s:
        list(s.iter_lines())  # the first answer finishes
    _, events = run(bob, ask("follow-up", branch_id=conv["branch_id"]))
    assert events[-1]["type"] == "completed"
    assert bob.get(f"/api/v1/conversations/{conv['branch_id']}").json()["pending_request"] is None


def test_leaving_the_queue_cancels_the_question_and_moves_the_rest_up(client, group, deployed, runtime):
    """Colin, 2026-12-29: someone who sees a long wait can back out and cancel their question."""
    runtime.token_delay_s = 0.05
    alice, bob = group["alice"], group["bob"]
    busy = alice.post("/api/v1/requests", json=ask("keep the computer busy")).json()
    for _ in range(200):
        if alice.get(busy["status_url"]).json()["status"] == "running":
            break
        time.sleep(0.02)
    first = bob.post("/api/v1/requests", json=ask("first in line")).json()
    second = alice.post("/api/v1/requests", json=ask("second in line")).json()
    ahead = alice.get(second["status_url"]).json()
    assert ahead["status"] == "queued" and bob.get(first["status_url"]).json()["status"] == "queued"
    assert bob.post(f"/api/v1/requests/{first['request_id']}/cancel").status_code == 200
    assert bob.get(first["status_url"]).json()["status"] == "cancelled"
    assert alice.get(second["status_url"]).json()["position"] == ahead["position"] - 1
    # The chat no longer waits on it: the person can ask again there.
    assert bob.get(f"/api/v1/conversations/{first['branch_id']}").json()["pending_request"] is None
    assert bob.post("/api/v1/requests", json=ask("asked again", branch_id=first["branch_id"])).status_code == 202
