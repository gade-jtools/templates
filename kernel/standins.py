"""Stand-ins: an approver away lends their role to someone for a date range.

The spec's `stand_ins` section names the record and its fields. For each request the
caller's roles are worked out again: a stand-in whose dates include today (in the
tenant's time zone) holds the lent role for that request, its screens and moves too.
The role is marked as delegated, so it cannot be used to name further stand-ins.
"""
from __future__ import annotations

import dataclasses

import psycopg
from fastapi import Depends
from psycopg import sql
from psycopg.rows import dict_row

from .auth import Caller, CallerDep
from .config import settings
from .spec import Spec

TODAY = sql.SQL("(now() AT TIME ZONE coalesce((SELECT value->>'tz' FROM tenant_config "
                "WHERE key = 'working_hours'), 'UTC'))::date")


def active_for(conn, spec: Spec, user_id: str) -> list[dict]:
    """The stand-ins `user_id` holds today: who they cover and until when."""
    s = spec.stand_ins
    if s is None:
        return []
    q = sql.SQL("SELECT {for_} AS covering, {until} AS until FROM {tbl} "
                "WHERE {by} = %s AND {start} <= {today} AND {until} >= {today} ORDER BY {until}").format(
        for_=sql.Identifier(s.for_), until=sql.Identifier(s.until), tbl=sql.Identifier(s.entity),
        by=sql.Identifier(s.by), start=sql.Identifier(s.start), today=TODAY)
    return conn.execute(q, (user_id,)).fetchall()


def effective(caller: Caller, spec: Spec) -> Caller:
    if spec.stand_ins is None:
        return caller
    with psycopg.connect(settings.dsn(caller.tenant.db_name), row_factory=dict_row) as conn:
        rows = active_for(conn, spec, caller.user_id)
    if not rows:
        return caller
    role = spec.stand_ins.role
    lent = frozenset() if role in caller.roles else frozenset({role})
    return dataclasses.replace(
        caller, roles=caller.roles | lent, delegated=lent,
        standing_in_for=tuple({"user": str(r["covering"]), "until": r["until"].isoformat()} for r in rows))


def own_roles(caller: Caller) -> Caller:
    """The caller with only the roles they hold themselves."""
    return dataclasses.replace(caller, roles=caller.roles - caller.delegated, delegated=frozenset())


def caller_dep(spec: Spec):
    def dep(caller: Caller = CallerDep) -> Caller:
        return effective(caller, spec)
    return Depends(dep)
