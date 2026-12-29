"""Roles and priority levels (S9.2, D-56).

Roles: user, professor, admin. Administrators manage people, machines, models and settings; users and
professors chat and use the API (professors have no extra rights yet). The last administrator of a group can be
neither removed nor demoted, so a group always has someone who can manage it.

Priority levels are separate from roles: an administrator gives a person one of the site's levels
(`priority.levels`, highest first, e.g. Superintendent then General). Their requests are queued ahead of everyone
with a lower level (domain/fairqueue.py); people at the same level take turns.
"""
from fastapi import Depends, FastAPI, Request

from ..domain.access import Principal, Role
from ..store import Store, iso, now
from .auth import current, require_admin, require_group
from .errors import ApiError, not_found
from .schemas import MemberUpdateIn


def priority_of(store: Store, member_id: str) -> str | None:
    row = store.one("SELECT level FROM priorities WHERE member_id = ?", (member_id,))
    return row["level"] if row else None


def rank_of(store: Store, settings, member_id: str) -> int:
    """The queue rank of a member's requests: 0 without a level; the highest level ranks highest. A level no
    longer in the site's list counts as none."""
    level = priority_of(store, member_id)
    levels = list(settings.priority_levels)
    return len(levels) - levels.index(level) if level in levels else 0


def admins_left(c, group_id: str, without: str) -> int:
    return c.execute("SELECT COUNT(*) FROM members WHERE group_id = ? AND role = 'admin' AND status = 'active' "
                     "AND id != ?", (group_id, without)).fetchone()[0]


def register(app: FastAPI) -> None:
    settings = app.state.settings

    @app.get("/api/v1/groups/{group_id}/priority-levels", tags=["groups"])
    async def priority_levels(group_id: str, request: Request, p: Principal = Depends(current)):
        """The levels an administrator may give, highest first."""
        require_group(p, group_id)
        return {"levels": list(settings.priority_levels), "roles": [r.value for r in Role]}

    @app.patch("/api/v1/groups/{group_id}/members/{member_id}", tags=["groups"])
    async def update_member(group_id: str, member_id: str, body: MemberUpdateIn, request: Request,
                            p: Principal = Depends(current)):
        """Change a person's role or priority level (administrators). `priority: null` takes the level away."""
        require_group(p, group_id)
        require_admin(p)
        store: Store = request.app.state.store
        m = store.one("SELECT * FROM members WHERE id = ? AND group_id = ? AND status = 'active' "
                      "AND id NOT IN (SELECT member_id FROM guests)", (member_id, group_id))
        if not m:
            raise not_found()
        fields = body.model_fields_set
        if "priority" in fields and body.priority is not None and body.priority not in settings.priority_levels:
            raise ApiError(400, "INVALID_FIELDS", "Unknown priority level. Use one of: "
                           + ", ".join(settings.priority_levels) + ", or null for none.")
        with store.tx() as c:
            if "role" in fields and body.role and body.role != Role(m["role"]).value:
                if Role(m["role"]) is Role.ADMIN and admins_left(c, group_id, member_id) == 0:
                    raise ApiError(409, "LAST_ADMIN", "This is the group's last administrator. Make someone "
                                   "else an administrator first.")
                c.execute("UPDATE members SET role = ? WHERE id = ?", (body.role, member_id))
                store.audit(c, group_id, p.member_id, "member.role", member_id, body.role)
            if "priority" in fields:
                if body.priority is None:
                    c.execute("DELETE FROM priorities WHERE member_id = ?", (member_id,))
                else:
                    c.execute("INSERT INTO priorities VALUES (?,?,?,?) ON CONFLICT(member_id) DO UPDATE SET "
                              "level = excluded.level, set_by = excluded.set_by, set_at = excluded.set_at",
                              (member_id, body.priority, p.member_id, iso(now())))
                store.audit(c, group_id, p.member_id, "member.priority", member_id, body.priority or "none")
        r = store.one("SELECT id, display_name, login, role FROM members WHERE id = ?", (member_id,))
        return {"member_id": r["id"], "display_name": r["display_name"], "login": r["login"],
                "role": Role(r["role"]).value, "priority": priority_of(store, member_id)}
