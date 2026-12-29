"""Roles (user, professor, admin) and priority levels that skip the queue (S9.2, D-56)."""
import time

import pytest

from conftest import MEMBER_PASS, login
from idlemesh_coord.runtime.fake import FakeRuntime
from idlemesh_coord.store import Store, iso, now
from test_api import ask


@pytest.fixture
def runtime():
    return FakeRuntime(token_delay_s=0.05)  # slow enough to hold the one generation slot while others queue


def invite(client, admin, gid, login_name, role=None):
    body = {"role": role} if role else {}
    code = admin.post(f"/api/v1/groups/{gid}/invites", json=body).json()["code"]
    r = client.post("/api/v1/invitations/redeem", json={"code": code, "login": login_name,
                                                        "display_name": login_name.title(), "passphrase": MEMBER_PASS})
    assert r.status_code == 201, r.text
    return login(client, gid, login_name, MEMBER_PASS)


def test_the_founder_is_an_admin_and_invited_people_are_users_unless_told(client, group):
    alice, bob, gid = group["alice"], group["bob"], group["group"]["group_id"]
    assert alice.get("/api/v1/auth/session").json()["role"] == "admin"
    assert bob.get("/api/v1/auth/session").json()["role"] == "user"
    prof = invite(client, alice, gid, "carol", "professor")
    assert prof.get("/api/v1/auth/session").json()["role"] == "professor"
    old_client = invite(client, alice, gid, "dave", "member")  # clients from before S9.2
    assert old_client.get("/api/v1/auth/session").json()["role"] == "user"
    # A professor or user cannot invite or change anyone.
    assert prof.post(f"/api/v1/groups/{gid}/invites", json={}).status_code == 403
    assert prof.patch(f"/api/v1/groups/{gid}/members/{bob.member_id}", json={"role": "admin"}).status_code == 403


def test_an_admin_sets_roles_and_priority_levels_and_it_is_audited(client, group):
    alice, bob, gid = group["alice"], group["bob"], group["group"]["group_id"]
    assert alice.get(f"/api/v1/groups/{gid}/priority-levels").json() == {
        "levels": ["Superintendent", "General"], "roles": ["user", "professor", "admin"]}
    r = alice.patch(f"/api/v1/groups/{gid}/members/{bob.member_id}", json={"priority": "General"})
    assert r.status_code == 200 and r.json()["priority"] == "General" and r.json()["role"] == "user"
    assert bob.get("/api/v1/auth/session").json()["priority"] == "General"
    r = alice.patch(f"/api/v1/groups/{gid}/members/{bob.member_id}", json={"role": "professor"})
    assert r.json()["role"] == "professor" and r.json()["priority"] == "General"  # one field at a time
    bad = alice.patch(f"/api/v1/groups/{gid}/members/{bob.member_id}", json={"priority": "Admiral"})
    assert bad.status_code == 400 and "Superintendent" in bad.json()["error"]["message"]
    assert alice.patch(f"/api/v1/groups/{gid}/members/{bob.member_id}", json={"role": "owner"}).status_code == 400
    r = alice.patch(f"/api/v1/groups/{gid}/members/{bob.member_id}", json={"priority": None})
    assert r.json()["priority"] is None
    ops = [a["operation"] for a in client.app.state.store.all(
        "SELECT operation FROM audit WHERE object_id = ? ORDER BY id", (bob.member_id,))]
    assert ops[-3:] == ["member.priority", "member.role", "member.priority"]
    # Admins see logins and levels; others see names and roles only.
    rows = {m["member_id"]: m for m in alice.get(f"/api/v1/groups/{gid}/members").json()["members"]}
    assert rows[bob.member_id]["login"] == "bob" and "priority" in rows[bob.member_id]
    seen = {m["member_id"]: m for m in bob.get(f"/api/v1/groups/{gid}/members").json()["members"]}
    assert "login" not in seen[alice.member_id] and seen[alice.member_id]["role"] == "admin"


def test_the_last_admin_can_be_neither_demoted_nor_removed(client, group):
    alice, bob, gid = group["alice"], group["bob"], group["group"]["group_id"]
    r = alice.patch(f"/api/v1/groups/{gid}/members/{alice.member_id}", json={"role": "user"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "LAST_ADMIN"
    r = alice.delete(f"/api/v1/groups/{gid}/members/{alice.member_id}")
    assert r.status_code == 409 and r.json()["error"]["code"] == "LAST_ADMIN"
    # With a second admin, either may step down, and the new admin can do admin work.
    assert alice.patch(f"/api/v1/groups/{gid}/members/{bob.member_id}", json={"role": "admin"}).status_code == 200
    assert alice.patch(f"/api/v1/groups/{gid}/members/{alice.member_id}", json={"role": "user"}).status_code == 200
    assert bob.post(f"/api/v1/groups/{gid}/invites", json={}).status_code == 201
    assert alice.post(f"/api/v1/groups/{gid}/invites", json={}).status_code == 403


def test_a_priority_request_skips_ahead_of_people_already_waiting(client, group, deployed):
    alice, bob, gid = group["alice"], group["bob"], group["group"]["group_id"]
    carol = invite(client, alice, gid, "carol")
    general = invite(client, alice, gid, "gen")
    sup = invite(client, alice, gid, "sup")
    alice.patch(f"/api/v1/groups/{gid}/members/{general.member_id}", json={"priority": "General"})
    alice.patch(f"/api/v1/groups/{gid}/members/{sup.member_id}", json={"priority": "Superintendent"})

    first = bob.post("/api/v1/requests", json=ask("holds the slot")).json()["request_id"]
    for _ in range(100):  # wait until it runs, so the next ones queue behind it
        if bob.get(f"/api/v1/requests/{first}").json()["status"] == "running":
            break
        time.sleep(0.02)
    waiting = carol.post("/api/v1/requests", json=ask("waiting first")).json()["request_id"]
    g_req = general.post("/api/v1/requests", json=ask("general")).json()["request_id"]
    s_req = sup.post("/api/v1/requests", json=ask("superintendent")).json()["request_id"]
    queued = [q["request_id"] for q in alice.get(f"/api/v1/groups/{gid}/queue").json()["queued"]]
    assert queued == [s_req, g_req, waiting]
    assert sup.get(f"/api/v1/requests/{s_req}").json()["position"] == 1
    assert carol.get(f"/api/v1/requests/{waiting}").json()["position"] == 3
    for user, rid in ((bob, first), (carol, waiting), (general, g_req), (sup, s_req)):
        user.post(f"/api/v1/requests/{rid}/cancel", json={})


def test_an_older_database_moves_owner_to_admin_and_member_to_user(tmp_path):
    path = str(tmp_path / "old.sqlite3")
    s = Store(path)
    with s.tx() as c:
        c.execute("INSERT INTO groups (id, display_name, fingerprint, created_at) VALUES ('g', 'G', 'f', ?)",
                  (iso(now()),))
        for mid, role in (("m1", "owner"), ("m2", "member"), ("m3", "admin")):
            c.execute("INSERT INTO members VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (mid, "g", mid, mid, "h", "v", role, "active", iso(now()), None))
        c.execute("UPDATE schema_version SET version = 9")
    s.close()
    s = Store(path)
    roles = {r["id"]: r["role"] for r in s.all("SELECT id, role FROM members")}
    assert roles == {"m1": "admin", "m2": "user", "m3": "admin"}
    assert s.one("SELECT version FROM schema_version")[0] == 10
    s.close()


def test_the_site_file_names_the_priority_levels():
    from idlemesh_coord import site_config
    from idlemesh_coord.config import Settings
    site = site_config.SiteConfig.model_validate({"site": {"org_id": "u", "site_id": "s", "name": "S"},
                                                  "priority": {"levels": ["Dean", "Chair"]}})
    assert Settings.from_site(site).priority_levels == ("Dean", "Chair")
    with pytest.raises(Exception):
        site_config.SiteConfig.model_validate({"site": {"org_id": "u", "site_id": "s", "name": "S"},
                                               "priority": {"levels": ["Dean", "dean"]}})
