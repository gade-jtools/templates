"""The admin console's routes, for a tenant's own admins. `admin` is the kernel's one role.

GET   /api/_admin/people                 everyone who can sign in, their roles, and what each role may do
POST  /api/_admin/people                 add someone; the answer holds their temporary password, once
PATCH /api/_admin/people/{id}            name, email, roles, or whether they can sign in
POST  /api/_admin/people/{id}/password   a new temporary password, shown once
GET   /api/_admin/settings               the working calendar and every setting the templates declare
PATCH /api/_admin/settings               change some; checked together
GET   /api/_admin/audit                  the audit log, newest first

Being an admin gives no access to business records. The audit log shows who changed which one and
when, but what was in it only to an admin whose other roles let them read that kind of record.
Workflows are in the templates, which only the platform team edits. Every change is audited in the
same transaction; changes in one tenant run one at a time, so two admins cannot remove each other.
"""
from __future__ import annotations

import datetime as dt
from contextlib import contextmanager
from typing import Annotated

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, StringConstraints

from . import tenant_settings as ts
from .auth import ADMIN, Caller, CallerDep
from .config import settings
from .keycloak import keycloak_manage
from .people import People, PeopleError
from .permissions import Permissions
from .spec import Spec, per_choices

# How the audit log names a person; no template can use it for a record of its own.
PERSON = "_person"

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Email = Annotated[str, StringConstraints(strip_whitespace=True, max_length=255, pattern=r"^[^@\s]+@[^@\s]+$")]
Username = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9._@+-]{2,99}$")]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewPerson(_Body):
    username: Username
    email: Email
    first_name: Name
    last_name: Name
    roles: list[str] = []


class PersonChange(_Body):
    email: Email | None = None
    first_name: Name | None = None
    last_name: Name | None = None
    enabled: bool | None = None
    roles: list[str] | None = None


class SettingsChange(_Body):
    tz: str | None = None
    days: str | None = None
    hours: str | None = None
    sets: dict[str, str] = {}          # NAME or NAME.CHOICE -> value as written, e.g. 1,000.00 or 4h


def connect(caller: Caller) -> psycopg.Connection:
    return psycopg.connect(settings.dsn(caller.tenant.db_name), row_factory=dict_row)


def audit(conn, actor: str, action: str, entity: str, entity_id: str | None, before=None, after=None) -> None:
    conn.execute("INSERT INTO audit_log (actor, action, entity, entity_id, before, after) VALUES (%s,%s,%s,%s,%s,%s)",
                 (actor, action, entity, entity_id, Jsonb(before) if before is not None else None,
                  Jsonb(after) if after is not None else None))


def build_admin_router(spec: Spec, roles: list[str], names, forget) -> APIRouter:
    """`names(realm, ids)` gives shown names; `forget(realm, id)` drops one that has changed."""
    router = APIRouter(prefix="/api/_admin")
    perms = Permissions(spec)

    def only_admins(caller: Caller = CallerDep) -> Caller:
        if ADMIN not in caller.roles:
            with connect(caller) as conn:
                audit(conn, caller.user_id, "auth.denied", None, None,
                      after={"tried": "admin", "why": "not an admin", "roles": sorted(caller.roles)})
            raise HTTPException(403, "only an admin may do this")
        return caller

    Admin = Depends(only_admins)

    def people_of(kc, caller: Caller) -> People:
        return People(kc, caller.tenant.realm, roles)

    @contextmanager
    def changing(caller: Caller):
        """One change at a time per tenant, by someone who is an admin now, not only when they signed in.
        If anything fails, its audit entry goes too."""
        with keycloak_manage() as kc, connect(caller) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('admin console'))")
            people = people_of(kc, caller)
            if not people.is_admin(caller.user_id):
                raise HTTPException(403, "you are no longer an admin")
            try:
                yield conn, people
            except PeopleError as e:
                raise HTTPException(e.status, e.detail) from None

    # -- people ------------------------------------------------------------

    def role_list() -> list[dict]:
        return [{"name": r, "may": {k: list(v or []) for k, v in (spec.roles.get(r) or {}).items()},
                 "about": "people, settings and the audit log; no business records" if r == ADMIN else None}
                for r in roles]

    @router.get("/people")
    def list_people(caller: Caller = Admin) -> dict:
        with keycloak_manage() as kc:
            return {"items": people_of(kc, caller).all(), "roles": role_list()}

    @router.post("/people", status_code=201)
    def add_person(body: NewPerson, response: Response, caller: Caller = Admin) -> dict:
        with changing(caller) as (conn, people):
            person, password = people.add(body.username, body.email, body.first_name, body.last_name, body.roles)
            audit(conn, caller.user_id, "person.added", PERSON, person["id"], after=_kept(person))
        response.headers["Cache-Control"] = "no-store"
        return {**person, "temporary_password": password}

    @router.patch("/people/{uid}")
    def change_person(uid: str, body: PersonChange, caller: Caller = Admin) -> dict:
        asked = body.model_dump(exclude_none=True)
        if not asked:
            raise HTTPException(422, "nothing to change")
        with changing(caller) as (conn, people):
            before = people.one(uid)
            details = {k: v for k, v in asked.items() if k in ("email", "first_name", "last_name")}
            after = people.change(uid, details, body.enabled, body.roles)
            old, new = _kept(before), _kept(after)
            changed = [k for k in new if old[k] != new[k]]
            if changed:
                audit(conn, caller.user_id, "person.changed", PERSON, uid,
                      {k: old[k] for k in changed}, {k: new[k] for k in changed})
        forget(caller.tenant.realm, uid)
        return after

    @router.post("/people/{uid}/password")
    def reset_password(uid: str, response: Response, caller: Caller = Admin) -> dict:
        with changing(caller) as (conn, people):
            password = people.new_password(uid)
            audit(conn, caller.user_id, "person.password_reset", PERSON, uid)
        response.headers["Cache-Control"] = "no-store"
        return {"temporary_password": password}

    # -- settings ------------------------------------------------------------

    def _written(name: str, value):
        """A setting as an admin would type it, not as it is stored (cents, minutes)."""
        s = spec.settings.get(name)
        if s is None:
            return value
        show = ts.show_money if s.type == "money" else ts.show_duration
        return {c: show(v) for c, v in value.items()} if isinstance(value, dict) else show(value)

    def shown_settings(current: dict) -> dict:
        wh = current.get("working_hours") or {}
        out = []
        for name, s in spec.settings.items():
            value = current.get(name)
            choices = per_choices(spec, s) if s.per else None
            out.append({"name": name, "about": s.about, "type": s.type, "partial": s.partial, "choices": choices,
                        "value": {c: _written(name, (value or {}).get(c)) for c in choices} if choices else _written(name, value)})
        return {"calendar": {"tz": wh.get("tz", "UTC"), "days": ts.show_days(wh.get("days", [0, 1, 2, 3, 4])),
                             "hours": f"{wh.get('start', '09:00')}-{wh.get('end', '17:00')}"}, "settings": out}

    @router.get("/settings")
    def read_settings(caller: Caller = Admin) -> dict:
        with connect(caller) as conn:
            return shown_settings(ts.read(conn))

    @router.patch("/settings")
    def change_settings(body: SettingsChange, caller: Caller = Admin) -> dict:
        with changing(caller) as (conn, _):
            try:
                changes = ts.plan(ts.read(conn), spec, tz=body.tz, days=body.days, hours=body.hours,
                                  sets=[f"{k}={v}" for k, v in body.sets.items()])
            except ts.SettingsError as e:
                raise HTTPException(422, str(e)) from None
            ts.write(conn, changes, actor=caller.user_id)
            return shown_settings(ts.read(conn))

    # -- audit log ------------------------------------------------------------

    @router.get("/audit")
    def read_audit(caller: Caller = Admin, action: str | None = None, actor: str | None = None,
                   entity_id: str | None = None, since: dt.date | None = None, until: dt.date | None = None,
                   before: int | None = Query(None, ge=1, le=2**63 - 1), limit: int = Query(50, ge=1, le=200)) -> dict:
        """`since` and `until` are whole days on the tenant's clock."""
        where, params = ["TRUE"], []
        for clause, value in (("action = %s", action), ("actor = %s", actor), ("entity_id = %s", entity_id),
                              ("id < %s", before)):
            if value is not None:
                where.append(clause)
                params.append(value)
        with connect(caller) as conn:
            tz = (ts.read(conn).get("working_hours") or {}).get("tz", "UTC")
            for clause, day in (("at >= (%s::date)::timestamp AT TIME ZONE %s", since),
                                ("at < (%s::date + 1)::timestamp AT TIME ZONE %s", until)):
                if day is not None:
                    where.append(clause)
                    params += [day, tz]
            rows = conn.execute(f"SELECT * FROM audit_log WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT %s",
                                (*params, limit + 1)).fetchall()
            actions = [r["action"] for r in conn.execute("SELECT DISTINCT action FROM audit_log ORDER BY action")]
        rows, more = rows[:limit], len(rows) > limit
        ids = {r["actor"] for r in rows} | {r["entity_id"] for r in rows if r["entity"] == PERSON}
        known = names(caller.tenant.realm, sorted(i for i in ids if _is_uuid(i)))
        return {"more": more, "actions": actions, "items": [_shown(r, caller, known) for r in rows]}

    def _shown(r: dict, caller: Caller, known: dict[str, str]) -> dict:
        business = r["entity"] in spec.entities and r["action"] != "auth.denied"
        hidden = business and perms.read_filter(caller, r["entity"]).clause is None
        out = {"id": r["id"], "at": r["at"].isoformat(), "actor": known.get(r["actor"], r["actor"]),
               "actor_id": r["actor"], "action": r["action"], "entity": r["entity"], "entity_id": r["entity_id"],
               "subject": known.get(r["entity_id"]) if r["entity"] == PERSON else None,
               "before": r["before"], "after": r["after"], "hidden": hidden}
        if r["action"] == "settings.changed":
            for side in ("before", "after"):
                out[side] = {k: _written(k, v) for k, v in (r[side] or {}).items()}
        if hidden:
            out["fields"] = sorted(set(r["before"] or {}) | set(r["after"] or {}))
            out["before"] = out["after"] = None
        return out

    return router


def _kept(person: dict) -> dict:
    """What the audit log keeps of a person."""
    return {k: person[k] for k in ("username", "name", "email", "enabled", "roles")}


def _is_uuid(text: str | None) -> bool:
    import uuid
    try:
        return bool(uuid.UUID(text or ""))
    except ValueError:
        return False
