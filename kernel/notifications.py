"""In-app notifications: what the caller has been told, and which of it they have read.

GET  /api/notifications        newest first; `unread` is how many are unread in all
POST /api/notifications/read   {"ids": [...]} or {"up_to": id}: read, for the caller only

A notification goes to one person, or to a role. Everyone with the role sees the same one
(stand-ins too, on their days), so each reader's own mark is kept in notification_reads.
"""
from __future__ import annotations

import psycopg
from fastapi import APIRouter, Body, HTTPException, Query
from psycopg.rows import dict_row

from .auth import Caller
from .config import settings
from .spec import Spec
from .standins import caller_dep

MAX_ID = 2**63 - 1

# Those addressed to the caller, with the caller's own mark; params: user, user, roles.
MINE = ("FROM notifications n LEFT JOIN notification_reads r ON r.notification_id = n.id AND r.user_id = %s "
        "WHERE (n.to_user = %s OR n.to_role = ANY(%s))")


def screen_for(spec: Spec, entity: str | None, role: str | None) -> str | None:
    """The list screen where someone with `role` opens a record of `entity`, if they have one."""
    return next((n for n, f in spec.forms.items()
                 if f.get("kind") == "list" and f.get("entity") == entity and f.get("role") == role), None)


def build_notifications_router(spec: Spec) -> APIRouter:
    router = APIRouter(prefix="/api/notifications")
    Me = caller_dep(spec)

    def connect(caller: Caller):
        return psycopg.connect(settings.dsn(caller.tenant.db_name), row_factory=dict_row)

    def who(caller: Caller) -> tuple:
        return caller.user_id, caller.user_id, list(caller.roles)

    def count_unread(conn, caller: Caller) -> int:
        return conn.execute(f"SELECT count(*) AS n {MINE} AND r.read_at IS NULL", who(caller)).fetchone()["n"]

    def screen(caller: Caller, row: dict) -> str | None:
        """Where the caller opens the record: on the screen of the role told, else of any role they have."""
        told = row["to_role"] or row["link_role"]
        roles = [r for r in [told, *sorted(caller.roles)] if r in caller.roles]
        return next((s for s in (screen_for(spec, row["entity"], r) for r in roles) if s), None)

    @router.get("")
    def my_notifications(caller: Caller = Me, unread: bool = True, limit: int = Query(100, ge=1, le=100),
                         before: int = Query(MAX_ID, ge=1, le=MAX_ID)) -> dict:
        """Notifications to the caller, or to any role the caller has. `before` pages to older ones."""
        with connect(caller) as conn:
            rows = conn.execute(
                "SELECT n.id, n.at, n.entity, n.entity_id, n.message, n.to_role, n.link_role, r.read_at "
                f"{MINE} AND n.id < %s AND (NOT %s OR r.read_at IS NULL) ORDER BY n.id DESC LIMIT %s",
                (*who(caller), before, unread, limit + 1)).fetchall()
            total = count_unread(conn, caller)
        return {"unread": total, "more": len(rows) > limit, "items": [
            {"id": r["id"], "at": r["at"].isoformat(), "message": r["message"], "entity": r["entity"],
             "entity_id": str(r["entity_id"]) if r["entity_id"] else None,
             "screen": screen(caller, r) if r["entity_id"] else None,
             "read_at": r["read_at"].isoformat() if r["read_at"] else None} for r in rows[:limit]]}

    @router.post("/read")
    def mark_read(caller: Caller = Me, ids: list[int] | None = Body(None, max_length=100),
                  up_to: int | None = Body(None, ge=1, le=MAX_ID)) -> dict:
        """Mark some as read, or every one up to an id (so one that has just arrived stays unread).
        Ids that are not the caller's own are ignored."""
        if (ids is None) == (up_to is None):
            raise HTTPException(422, "send either ids or up_to")
        if any(not 1 <= i <= MAX_ID for i in ids or []):
            raise HTTPException(422, "not a notification id")
        pick, value = ("n.id = ANY(%s::bigint[])", ids) if up_to is None else ("n.id <= %s", up_to)
        with connect(caller) as conn:
            conn.execute(f"INSERT INTO notification_reads (notification_id, user_id) SELECT n.id, %s {MINE} "
                         f"AND r.read_at IS NULL AND {pick} ON CONFLICT DO NOTHING",
                         (caller.user_id, *who(caller), value))
            return {"unread": count_unread(conn, caller)}

    return router
