"""Search across every kind of record the caller may read.

GET /api/_search?q=laptop+hq      records matching every word, at most PER_KIND of each kind

A word matches, anywhere and in any case, a record's own text and numbers; an amount of money
written as in 1200 or 1,200.00; the name of a record it points at (a job by its site or asset);
and the name of a person it points at, directly or through a person record. Linked records count
only if the caller may read them, so a match never gives away one they may not.
A record under another, such as a part on a job, matches on its own text only and names its parent.
"""
from __future__ import annotations

import datetime as dt
import logging
import re

import httpx
import psycopg
from fastapi import APIRouter, HTTPException, Query
from psycopg import sql
from psycopg.rows import dict_row

from .auth import Caller
from .config import settings
from .keycloak import display_name, keycloak_lookup
from .notifications import screen_for
from .permissions import Permissions
from .spec import Spec, name_field, person_user_field
from .standins import caller_dep

PER_KIND = 10
MAX_WORDS = 6
TIME_LIMIT = "5s"
TEXT = {"text", "long_text", "auto"}
# How a record raised by another points back at it: the kernel's own bookkeeping, not words to find.
INTERNAL = {"subject_type", "subject_id"}
AND, OR = sql.SQL(" AND "), sql.SQL(" OR ")


def like(word: str) -> str:
    """The word as an ILIKE pattern for anywhere in a text; its own % _ and \\ mean themselves."""
    return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def minor_units(word: str) -> int | None:
    """An amount as money is stored: 1200 and 1,200.00 are both 120000."""
    m = re.fullmatch(r"([0-9]{1,15})(?:\.([0-9]{1,2}))?", word.replace(",", ""))
    return int(m[1]) * 100 + int((m[2] or "").ljust(2, "0")) if m else None


def find_people(realm: str, words: list[str]) -> list[dict[str, str]]:
    """For each word, the people whose shown name has it: user id -> name. Emails are not
    searched: the screens never show them, so a match must not confirm one."""
    out = []
    with keycloak_lookup() as kc:
        for w in words:
            term = w.replace("*", "").replace('"', "")
            r = kc.get(f"/{realm}/users", params={"search": f"*{term}*", "max": 200, "briefRepresentation": "true"})
            r.raise_for_status()
            out.append({u["id"]: display_name(u) for u in r.json() if w.lower() in display_name(u).lower()})
    return out


class Search:
    def __init__(self, spec: Spec):
        self.spec = spec
        self.perms = Permissions(spec)

    def _parent(self, entity: str) -> tuple[str, str] | None:
        """(field, entity) of the work a record belongs to; work with a workflow stands on its own."""
        return None if entity in self.spec.workflows else self.perms.parent(entity)

    def _own(self, entity: str, only: set[str] | None = None) -> list[str]:
        return [n for n, f in self.spec.entities[entity].items()
                if f.type in TEXT and n not in INTERNAL and (only is None or n in only)]

    def _naming(self, entity: str) -> list[str]:
        """The text a record is known by: its number, its name and any unique text."""
        fields = self.spec.entities[entity]
        return self._own(entity, {n for n, f in fields.items() if f.type == "auto" or f.unique}
                         | {name_field(self.spec, entity)})

    def _linked(self, entity: str) -> dict[str, str]:
        """Fields pointing at a record that describes this one: not at the work it belongs to."""
        return {n: f.to for n, f in self.spec.entities[entity].items()
                if f.type == "ref" and f.to in self.spec.entities and f.to not in self.spec.workflows
                and self._parent(f.to) is None}

    def _word(self, caller: Caller, entity: str, word: str, people: list[str]) -> tuple[sql.Composable, list]:
        """The condition that one word matches a record of `entity`, on alias t."""
        any_of, params = [], []

        def add(clause: str, field: str, value) -> None:
            any_of.append(sql.SQL(clause).format(sql.Identifier(field)))
            params.append(value)

        fields = self.spec.entities[entity]
        for n in self._own(entity):
            add("t.{} ILIKE %s", n, like(word))
        for n, f in fields.items():
            if f.type == "list":
                add("array_to_string(t.{}, ' ') ILIKE %s", n, like(word))
            elif f.type == "money" and (cents := minor_units(word)) is not None:
                add("t.{} = %s", n, cents)
        if self._parent(entity) is None:
            for n, f in fields.items():
                if f.type == "ref" and f.to == "user" and people:
                    add("t.{} = ANY(%s)", n, people)
            for n, to in self._linked(entity).items():
                flt = self.perms.read_filter(caller, to)
                if flt.clause is None:
                    continue
                named = [sql.SQL("t.{} ILIKE %s").format(sql.Identifier(c)) for c in self._naming(to)]
                values: list = [like(word)] * len(named)
                user = person_user_field(self.spec, to)
                if user and people:
                    named.append(sql.SQL("t.{} = ANY(%s)").format(sql.Identifier(user)))
                    values.append(people)
                if named:
                    any_of.append(sql.SQL("t.{} IN (SELECT t.id FROM {} t WHERE {} AND ({}))").format(
                        sql.Identifier(n), sql.Identifier(to), flt.clause, OR.join(named)))
                    params += [*flt.params, *values]
        return (sql.SQL("({})").format(OR.join(any_of)) if any_of else sql.SQL("FALSE")), params

    def _find(self, conn, caller: Caller, entity: str, q: str, words: list[str], people: list[dict]) -> list[dict]:
        flt = self.perms.read_filter(caller, entity)
        if flt.clause is None:
            return []
        where, params = [flt.clause], list(flt.params)
        for w, who in zip(words, people):
            clause, values = self._word(caller, entity, w, list(who))
            where.append(clause)
            params += values
        # What is known by exactly this comes first, then the newest.
        exact = [sql.SQL("lower(t.{}) = lower(%s)").format(sql.Identifier(c)) for c in self._naming(entity)]
        first = sql.SQL("coalesce({}, false) DESC, ").format(OR.join(exact)) if exact else sql.SQL("")
        return conn.execute(sql.SQL("SELECT t.* FROM {} t WHERE {} ORDER BY {}t.created_at DESC, t.id DESC LIMIT %s").format(
            sql.Identifier(entity), AND.join(where), first), (*params, *[q] * len(exact), PER_KIND + 1)).fetchall()

    def _by_id(self, conn, caller: Caller, entity: str, ids: set) -> dict:
        """The records among these that the caller may read."""
        flt = self.perms.read_filter(caller, entity)
        if flt.clause is None or not ids:
            return {}
        rows = conn.execute(sql.SQL("SELECT t.* FROM {} t WHERE t.id = ANY(%s) AND {}").format(
            sql.Identifier(entity), flt.clause), (list(ids), *flt.params)).fetchall()
        return {r["id"]: r for r in rows}

    def label(self, entity: str, row: dict, names: dict[str, str]) -> str:
        """What a record is called: its number and name, else the person it is about, else its kind."""
        name = row.get(name_field(self.spec, entity) or "")
        people = [names[row[n]] for n, f in self.spec.entities[entity].items()
                  if f.type == "ref" and f.to == "user" and row.get(n) in names]
        return " \u00b7 ".join(filter(None, [row.get("number"), name])) or next(iter(people), None) \
            or entity.replace("_", " ").capitalize()

    def _why(self, entity: str, row: dict, words: list[str], label: str, linked: dict, names: dict) -> list[dict]:
        """For words the label doesn't show, the field that has them and the text around them."""
        texts = []
        for n, f in self.spec.entities[entity].items():
            v = row.get(n)
            if v is None or n in INTERNAL:
                continue
            if f.type in TEXT:
                texts.append((n, v))
            elif f.type == "list":
                texts.append((n, ", ".join(v)))
            elif f.type == "money":
                texts.append((n, f"{v / 100:,.2f}"))
            elif f.type == "ref" and f.to == "user":
                texts.append((n, names.get(v, "")))
            elif f.type == "ref" and v in linked.get(f.to, {}):
                texts.append((n, self.label(f.to, linked[f.to][v], names)))
        out: list[dict] = []
        for w in words:
            if w.lower() in label.lower():
                continue
            for n, text in texts:
                at = text.lower().find(w.lower())
                if at < 0 and not (self.spec.entities[entity][n].type == "money" and minor_units(w) == row[n]):
                    continue
                start, end = max(0, at - 40), max(0, at) + 80
                piece = ("\u2026" if start else "") + text[start:end].strip() + ("\u2026" if end < len(text) else "")
                if not any(o["field"] == n for o in out):
                    out.append({"field": n, "text": piece})
                break
        return out

    def run(self, conn, caller: Caller, q: str, words: list[str], people: list[dict], names_of) -> list[dict]:
        groups = []
        for entity in self.spec.entities:
            rows = self._find(conn, caller, entity, q, words, people)
            if rows:
                groups.append((entity, rows[:PER_KIND], len(rows) > PER_KIND))

        # Everything needed to name the hits, their parents and what they point at, read in one go per kind.
        wanted: dict[str, set] = {}
        for entity, rows, _ in groups:
            parent = self._parent(entity)
            for field_name, to in [*self._linked(entity).items(), *([parent] if parent else [])]:
                wanted.setdefault(to, set()).update(r[field_name] for r in rows if r[field_name])
        linked = {to: self._by_id(conn, caller, to, ids) for to, ids in wanted.items()}
        users = {r[n] for entity, rows in [*((e, rs) for e, rs, _ in groups), *((e, d.values()) for e, d in linked.items())]
                 for r in rows for n, f in self.spec.entities[entity].items() if f.type == "ref" and f.to == "user" and r[n]}
        names = names_of(sorted(users))

        out = []
        for entity, rows, more in groups:
            items = []
            for r in rows:
                label = self.label(entity, r, names)
                opens, open_row, parent = entity, r, self._parent(entity)
                if parent:
                    above = linked[parent[1]].get(r[parent[0]])
                    if above:
                        opens, open_row = parent[1], above
                items.append({
                    "id": str(r["id"]), "label": label, "status": r.get("status"), "at": self._iso(r["created_at"]),
                    "why": self._why(entity, r, words, label, linked, names),
                    "parent": self.label(opens, open_row, names) if open_row is not r else None,
                    "opens": {"entity": opens, "id": str(open_row["id"]), "screen": next(
                        (s for s in (screen_for(self.spec, opens, role) for role in sorted(caller.roles)) if s), None)}})
            out.append({"entity": entity, "more": more, "items": items})
        return out

    @staticmethod
    def _iso(v: dt.datetime) -> str:
        return v.isoformat()


def build_search_router(spec: Spec, names) -> APIRouter:
    """`names(realm, user ids)` gives people's shown names."""
    router = APIRouter(prefix="/api")
    search = Search(spec)
    Me = caller_dep(spec)

    @router.get("/_search")
    def find(q: str = Query(max_length=200), caller: Caller = Me) -> dict:
        words = list(dict.fromkeys(q.replace("\x00", "").split()))
        if not any(len(w) > 1 for w in words):
            raise HTTPException(422, "type at least two characters")
        if len(words) > MAX_WORDS:
            raise HTTPException(422, f"search for at most {MAX_WORDS} words at a time")
        people_searched = True
        try:
            people = find_people(caller.tenant.realm, words)
        except httpx.HTTPError as e:
            # Records can still be found by everything but people; the answer says so.
            logging.getLogger(__name__).warning("search without people: %s", e)
            people, people_searched = [{} for _ in words], False

        def names_of(ids: list[str]) -> dict[str, str]:
            try:
                return names(caller.tenant.realm, ids)
            except httpx.HTTPError:
                return {}
        with psycopg.connect(settings.dsn(caller.tenant.db_name), row_factory=dict_row) as conn:
            conn.read_only = True
            conn.execute(f"SET LOCAL statement_timeout = '{TIME_LIMIT}'")
            try:
                groups = search.run(conn, caller, " ".join(words), words, people, names_of)
            except psycopg.errors.QueryCanceled:
                raise HTTPException(503, "the search took too long; try a longer or rarer word")
        return {"groups": groups, "people_searched": people_searched}

    return router
