"""Views: a list a person sets up for themselves, of any kind of record they may read, with a chart.

GET    /api/_views          the caller's saved views and those shared with a role they have
POST   /api/_views          save one
PUT    /api/_views/{id}     change one's own
DELETE /api/_views/{id}     delete one's own, or a shared one the caller could have shared
POST   /api/_views/run      the records and chart for a definition, saved or not

A saved view is only a question. Whoever opens it gets the answer from the records they may read
themselves, chart included, so sharing one shows nobody anything new. It is private unless shared
with a role, which an admin may do, and a role whose template says `share: [roles]`.
Days are the tenant's own, on its clock.
"""
from __future__ import annotations

import datetime as dt
import decimal
import uuid
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

import httpx
import psycopg
from fastapi import APIRouter, HTTPException
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StringConstraints

from . import tenant_settings as ts
from .auth import ADMIN, Caller
from .config import settings
from .permissions import Permissions
from .search import Search, find_people, like
from .spec import Field as SpecField
from .spec import Spec
from .standins import caller_dep, own_roles

TIME_LIMIT = "10s"
MAX_GROUPS = 20          # bars in a chart by kind; the rest are added up as "others"
MAX_BUCKETS = 400        # days, weeks or months in a chart over time
TEXT = {"text", "long_text", "auto"}
AMOUNT = {"number", "money"}
TIME = {"date", "datetime"}
VIEW = "_view"           # how the audit log names one; no template can use it for a record of its own

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00]*$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80, pattern=r"^[^\x00]*$")]
Days = Annotated[int, Field(ge=1, le=3660)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Filter(_Body):
    """One condition on one field; which keys it takes depends on the field's type."""
    field: str
    in_: list[Text] | None = Field(None, alias="in", min_length=1, max_length=100)   # choice, status, linked record
    contains: Text | None = None                         # text, or a person's name
    me: Literal[True] | None = None                      # a person: whoever is looking
    is_: bool | None = Field(None, alias="is")           # yes or no
    min: FiniteFloat | None = None                       # amounts, both ends included; money in minor units
    max: FiniteFloat | None = None
    from_: dt.date | None = Field(None, alias="from")    # days, both ends included
    to: dt.date | None = None
    last_days: Days | None = None                        # counting today
    next_days: Days | None = None
    past: Literal[True] | None = None                    # before now


class Sort(_Body):
    field: str
    desc: bool = False


class Chart(_Body):
    kind: Literal["bar", "line"]
    by: str
    each: Literal["day", "week", "month"] | None = None  # for a day or time
    sum: str | None = None                               # add up this field; without it, count records


class Definition(_Body):
    entity: str
    columns: list[str] = Field(min_length=1, max_length=40)
    filters: list[Filter] = Field([], max_length=20)
    sort: Sort | None = None
    chart: Chart | None = None


class Saved(_Body):
    name: Name
    shared_with: str | None = None
    definition: Definition


class Run(_Body):
    definition: Definition
    limit: int = Field(50, ge=1, le=200)
    offset: int = Field(0, ge=0, le=1_000_000)


def _bad(why: str) -> HTTPException:
    return HTTPException(422, why)


class Views:
    def __init__(self, spec: Spec, names):
        self.spec, self.names = spec, names
        self.perms, self.search = Permissions(spec), Search(spec)

    # -- definitions --------------------------------------------------------

    def fields(self, entity: str) -> dict[str, SpecField]:
        """Everything a view may use: the entity's fields, its status, and when it was made and changed."""
        wf = self.spec.workflows.get(entity)
        return {**({"status": SpecField("status", "choice", of=tuple(wf.states))} if wf else {}),
                **self.spec.entities[entity],
                **{n: SpecField(n, "datetime") for n in ("created_at", "updated_at")}}

    def check(self, d: Definition) -> dict[str, SpecField]:
        """Refuse a definition that does not fit the spec, as one saved before a template changed may not."""
        if d.entity not in self.spec.entities:
            raise _bad(f"there are no records of kind '{d.entity}'")
        fields = self.fields(d.entity)

        def known(name: str) -> SpecField:
            if name not in fields:
                raise _bad(f"{d.entity} has no field '{name}'")
            return fields[name]
        for c in d.columns:
            known(c)
        if len(set(d.columns)) < len(d.columns):
            raise _bad("a column is there twice")
        for f in d.filters:
            self._check_filter(known(f.field), f)
        if d.sort and known(d.sort.field).type in ("ref", "list", "file"):
            raise _bad(f"cannot sort by {d.sort.field}")
        if d.chart:
            by = known(d.chart.by)
            if by.type in TIME:
                if d.chart.each is None:
                    raise _bad("a chart over time needs each: day, week or month")
            elif by.type not in ("choice", "bool", "ref"):
                raise _bad(f"cannot make a chart by {by.name}")
            elif d.chart.each or d.chart.kind == "line":
                raise _bad("a line chart is for a day or time")
            if d.chart.sum and known(d.chart.sum).type not in AMOUNT:
                raise _bad(f"cannot add up {d.chart.sum}")
        return fields

    @staticmethod
    def _check_filter(spec_field: SpecField, f: Filter) -> None:
        used = set(f.model_dump(exclude_none=True)) - {"field"}
        t = spec_field.type
        one_of: list[set[str]] = [{"in_"}] if t == "choice" else [{"is_"}] if t == "bool" \
            else [{"contains"}] if t in TEXT else [{"min", "max"}] if t in AMOUNT \
            else [{"from_", "to"}, {"last_days"}, {"next_days"}, {"past"}] if t in TIME \
            else [{"me"}, {"contains"}] if t == "ref" and spec_field.to == "user" \
            else [{"in_"}] if t == "ref" else []
        if not used or not any(used <= keys for keys in one_of):
            raise _bad(f"that is not a condition for {f.field}")
        if t == "choice" and (unknown := set(f.in_) - set(spec_field.of)):
            raise _bad(f"{f.field} is never '{', '.join(sorted(unknown))}'")
        if t == "ref" and f.in_:
            try:
                [uuid.UUID(i) for i in f.in_]
            except ValueError:
                raise _bad(f"{f.field}: not a record's id") from None

    # -- running one --------------------------------------------------------

    def _condition(self, caller: Caller, spec_field: SpecField, f: Filter, tz: str,
                   today: dt.date) -> tuple[sql.Composable, list]:
        col = sql.SQL("t.{}").format(sql.Identifier(f.field))
        if f.in_ is not None:
            cast = "%s::uuid[]" if spec_field.type == "ref" else "%s"
            return sql.SQL("{} = ANY(" + cast + ")").format(col), [f.in_]
        if f.is_ is not None:
            return sql.SQL("coalesce({}, false) = %s").format(col), [f.is_]
        if f.me:
            return sql.SQL("{} = %s").format(col), [caller.user_id]
        if f.contains is not None:
            if spec_field.type in TEXT:
                return sql.SQL("{} ILIKE %s").format(col), [like(f.contains)]
            try:
                each_word = [set(found) for found in find_people(caller.tenant.realm, f.contains.split())]
            except httpx.HTTPError:
                raise HTTPException(503, "people's names cannot be looked up just now") from None
            return sql.SQL("{} = ANY(%s)").format(col), [sorted(set.intersection(*each_word))]
        if f.past:
            return (sql.SQL("{} < %s").format(col), [today]) if spec_field.type == "date" \
                else (sql.SQL("{} < now()").format(col), [])
        if spec_field.type in AMOUNT:
            low, high = (None if v is None else decimal.Decimal(str(v)) for v in (f.min, f.max))
            day, params = col, []
        else:
            low, high = f.from_, f.to
            if f.last_days:
                low, high = today - dt.timedelta(days=f.last_days - 1), today
            elif f.next_days:
                low, high = today, today + dt.timedelta(days=f.next_days - 1)
            day, params = self._day(spec_field, tz)
        parts, values = [], []
        for op, v in ((">=", low), ("<=", high)):
            if v is not None:
                parts.append(sql.SQL("{} " + op + " %s").format(day))
                values += [*params, v]
        return sql.SQL(" AND ").join(parts), values

    @staticmethod
    def _day(f: SpecField, tz: str) -> tuple[sql.Composable, list]:
        """The day a date or time falls on, on the tenant's clock."""
        col = sql.SQL("t.{}").format(sql.Identifier(f.name))
        return (col, []) if f.type == "date" else (sql.SQL("({} AT TIME ZONE %s)::date").format(col), [tz])

    def run(self, conn, caller: Caller, d: Definition, limit: int, offset: int) -> dict:
        fields = self.check(d)
        flt = self.perms.read_filter(caller, d.entity)
        if flt.clause is None:
            raise HTTPException(403, f"you may not read {d.entity}")
        tz = (ts.read(conn).get("working_hours") or {}).get("tz", "UTC")
        today = dt.datetime.now(ZoneInfo(tz)).date()
        where, params = [flt.clause], list(flt.params)
        for f in d.filters:
            clause, values = self._condition(caller, fields[f.field], f, tz, today)
            where.append(clause)
            params += values
        source = sql.SQL("FROM {} t WHERE {}").format(sql.Identifier(d.entity), sql.SQL(" AND ").join(where))

        order = sql.SQL("t.created_at DESC")
        if d.sort:
            order = sql.SQL("t.{} " + ("DESC" if d.sort.desc else "ASC") + " NULLS LAST").format(sql.Identifier(d.sort.field))
        cols = sql.SQL(", ").join(sql.SQL("t.{}").format(sql.Identifier(c)) for c in d.columns)
        rows = conn.execute(sql.SQL("SELECT t.id, {} {} ORDER BY {}, t.id DESC LIMIT %s OFFSET %s").format(
            cols, source, order), (*params, limit, offset)).fetchall()
        total = conn.execute(sql.SQL("SELECT count(*) AS n {}").format(source), params).fetchone()["n"]
        named = {c: self._labels(conn, caller, fields[c], {r[c] for r in rows if r[c] is not None})
                 for c in d.columns if fields[c].type == "ref"}
        return {"total": total, "items": [{k: _json(v) for k, v in r.items()} for r in rows], "names": named,
                "chart": self._chart(conn, caller, d.chart, fields, source, params, tz) if d.chart else None}

    def _labels(self, conn, caller: Caller, f: SpecField, ids: set) -> dict[str, str]:
        """What to call the people or records a field points at; records the caller may not read are left out."""
        def people(wanted) -> dict[str, str]:
            try:
                return self.names(caller.tenant.realm, sorted(wanted)) if wanted else {}
            except httpx.HTTPError:
                return {}
        if f.to == "user":
            return people(ids)
        found = self.search.by_id(conn, caller, f.to, ids)
        users = {r[n] for r in found.values() for n, x in self.spec.entities[f.to].items()
                 if x.type == "ref" and x.to == "user" and r[n]}
        names = people(users)
        return {str(i): self.search.label(f.to, r, names) for i, r in found.items()}

    def _chart(self, conn, caller: Caller, c: Chart, fields: dict, source, params: list, tz: str) -> dict:
        by = fields[c.by]
        value = sql.SQL("coalesce(sum(t.{}), 0)").format(sql.Identifier(c.sum)) if c.sum else sql.SQL("count(*)")
        out = {"kind": c.kind, "by": c.by, "each": c.each, "sum": c.sum,
               "type": fields[c.sum].type if c.sum else "number", "others": None, "left_out": 0}
        if by.type in TIME:
            day, first = self._day(by, tz)
            rows = conn.execute(sql.SQL("SELECT date_trunc(%s, ({})::timestamp)::date AS key, {} AS value, count(*) AS n {} "
                                        "GROUP BY 1 ORDER BY 1").format(day, value, source),
                                (c.each, *first, *params)).fetchall()
            out["left_out"] = sum(r["n"] for r in rows if r["key"] is None)      # records with no such day
            found = {r["key"]: r["value"] for r in rows if r["key"] is not None}
            out["points"] = [{"key": k.isoformat(), "label": None, "value": _json(found.get(k, 0))}
                             for k in _every(c.each, min(found), max(found))] if found else []
            return out
        rows = conn.execute(sql.SQL("SELECT t.{} AS key, {} AS value {} GROUP BY 1 ORDER BY 2 DESC, 1").format(
            sql.Identifier(c.by), value, source), params).fetchall()
        points = []
        if by.type == "ref":
            # Records the caller may not read are one bar without a name, not one each.
            names = self._labels(conn, caller, by, {r["key"] for r in rows if r["key"] is not None})
            unnamed = [r for r in rows if r["key"] is not None and str(r["key"]) not in names]
            rows = [r for r in rows if r not in unnamed]
            if unnamed:
                rows.append({"key": "hidden", "value": sum(r["value"] for r in unnamed)})
                rows.sort(key=lambda r: -r["value"])
        for r in rows:
            label = names.get(str(r["key"])) if by.type == "ref" else None
            points.append({"key": _json(r["key"]), "label": label, "value": _json(r["value"])})
        rest = rows[MAX_GROUPS:]
        if rest:
            out["others"] = {"count": len(rest), "value": _json(sum(r["value"] for r in rest))}
        out["points"] = points[:MAX_GROUPS]
        return out

    # -- sharing ------------------------------------------------------------

    def may_share(self, caller: Caller, entity: str | None = None) -> list[str]:
        """The roles this caller may share with, by a role of their own and not one lent to them;
        given an entity, those of them that can read any of it."""
        me = own_roles(caller)
        return [r for r in self.spec.roles if (ADMIN in me.roles or self.perms.can(me, "share", r))
                and (entity is None or self._role_reads(caller, r, entity))]

    def _role_reads(self, caller: Caller, role: str, entity: str) -> bool:
        return self.perms.read_filter(Caller(caller.tenant, "", "", frozenset({role})), entity).clause is not None

    def reads(self, caller: Caller, entity: str) -> bool:
        return entity in self.spec.entities and self.perms.read_filter(caller, entity).clause is not None


def _every(each: str, first: dt.date, last: dt.date) -> list[dt.date]:
    """Each day, week or month from first to last, so that empty ones show as nothing and not as a gap."""
    out, at = [], first
    while at <= last:
        if len(out) == MAX_BUCKETS:
            raise _bad(f"that is more than {MAX_BUCKETS} {each}s: choose a longer step, or filter by date")
        out.append(at)
        at = at + dt.timedelta(days=7 if each == "week" else 1) if each != "month" \
            else dt.date(at.year + at.month // 12, at.month % 12 + 1, 1)
    return out


def _json(v):
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    return v


def build_views_router(spec: Spec, names) -> APIRouter:
    """`names(realm, user ids)` gives people's shown names."""
    router = APIRouter(prefix="/api/_views")
    views = Views(spec, names)
    Me = caller_dep(spec)

    def connect(caller: Caller):
        return psycopg.connect(settings.dsn(caller.tenant.db_name), row_factory=dict_row)

    def audit(conn, caller: Caller, action: str, vid, before: dict | None, after: dict | None) -> None:
        def kept(v):
            return Jsonb({"name": v["name"], "entity": v["definition"]["entity"], "shared_with": v["shared_with"]}) if v else None
        conn.execute("INSERT INTO audit_log (actor, action, entity, entity_id, before, after) VALUES (%s,%s,%s,%s,%s,%s)",
                     (caller.user_id, action, VIEW, str(vid), kept(before), kept(after)))

    def shown(v: dict, caller: Caller, owners: dict) -> dict:
        mine = v["owner"] == caller.user_id
        return {"id": str(v["id"]), "name": v["name"], "shared_with": v["shared_with"], "definition": v["definition"],
                "mine": mine, "owner": None if mine else owners.get(v["owner"]),
                "can_delete": mine or v["shared_with"] in views.may_share(caller)}

    def checked(body: Saved, caller: Caller) -> dict:
        """The definition to store, once it fits the spec and the caller may read and share it."""
        views.check(body.definition)
        if not views.reads(caller, body.definition.entity):
            raise HTTPException(403, f"you may not read {body.definition.entity}")
        if body.shared_with is not None and body.shared_with not in views.may_share(caller, body.definition.entity):
            raise HTTPException(403, f"you may not share this with '{body.shared_with}'")
        return body.definition.model_dump(mode="json", by_alias=True, exclude_none=True)

    def find(conn, vid: uuid.UUID, caller: Caller) -> dict:
        v = conn.execute("SELECT * FROM saved_views WHERE id = %s FOR UPDATE", (vid,)).fetchone()
        if v is None or not (v["owner"] == caller.user_id
                             or v["shared_with"] in {*caller.roles, *views.may_share(caller)} - {None}):
            raise HTTPException(404, "no such view")
        return v

    @router.get("")
    def my_views(caller: Caller = Me) -> dict:
        with connect(caller) as conn:
            rows = conn.execute("SELECT * FROM saved_views WHERE owner = %s OR shared_with = ANY(%s) "
                                "ORDER BY lower(name), created_at",
                                (caller.user_id, [*caller.roles, *views.may_share(caller)])).fetchall()
        rows = [v for v in rows if v["owner"] == caller.user_id or views.reads(caller, v["definition"]["entity"])]
        try:
            owners = names(caller.tenant.realm, sorted({v["owner"] for v in rows} - {caller.user_id}))
        except httpx.HTTPError:
            owners = {}
        return {"items": [shown(v, caller, owners) for v in rows],
                "share_with": {e: roles for e in spec.entities
                               if views.reads(caller, e) and (roles := views.may_share(caller, e))}}

    @router.post("/run")
    def run(body: Run, caller: Caller = Me) -> dict:
        with connect(caller) as conn:
            conn.read_only = True
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ   # the chart and the list agree
            conn.execute(f"SET LOCAL statement_timeout = '{TIME_LIMIT}'")
            try:
                return views.run(conn, caller, body.definition, body.limit, body.offset)
            except psycopg.errors.QueryCanceled:
                raise HTTPException(503, "that took too long; add a filter to narrow it down") from None

    @router.post("", status_code=201)
    def save(body: Saved, caller: Caller = Me) -> dict:
        definition = checked(body, caller)
        with connect(caller) as conn:
            try:
                v = conn.execute("INSERT INTO saved_views (owner, name, shared_with, definition) VALUES (%s,%s,%s,%s) RETURNING *",
                                 (caller.user_id, body.name, body.shared_with, Jsonb(definition))).fetchone()
            except psycopg.errors.UniqueViolation:
                raise HTTPException(409, "you already have a view with that name") from None
            if v["shared_with"]:
                audit(conn, caller, "view.shared", v["id"], None, v)
        return shown(v, caller, {})

    @router.put("/{vid}")
    def change(vid: uuid.UUID, body: Saved, caller: Caller = Me) -> dict:
        definition = checked(body, caller)
        with connect(caller) as conn:
            old = find(conn, vid, caller)
            if old["owner"] != caller.user_id:
                raise HTTPException(403, "only its owner may change a view; save it as your own instead")
            try:
                v = conn.execute("UPDATE saved_views SET name = %s, shared_with = %s, definition = %s, updated_at = now() "
                                 "WHERE id = %s RETURNING *", (body.name, body.shared_with, Jsonb(definition), vid)).fetchone()
            except psycopg.errors.UniqueViolation:
                raise HTTPException(409, "you already have a view with that name") from None
            if old["shared_with"] or v["shared_with"]:
                audit(conn, caller, "view.changed" if old["shared_with"] == v["shared_with"]
                      else "view.shared" if v["shared_with"] else "view.unshared", vid, old, v)
        return shown(v, caller, {})

    @router.delete("/{vid}", status_code=204)
    def delete(vid: uuid.UUID, caller: Caller = Me) -> None:
        with connect(caller) as conn:
            v = find(conn, vid, caller)
            if v["owner"] != caller.user_id and v["shared_with"] not in views.may_share(caller):
                raise HTTPException(403, "only its owner may delete this view")
            conn.execute("DELETE FROM saved_views WHERE id = %s", (vid,))
            if v["shared_with"]:
                audit(conn, caller, "view.deleted", vid, v, None)

    return router
