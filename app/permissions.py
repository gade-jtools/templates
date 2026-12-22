"""What a caller may read, create, update and move, from the spec's roles.

Read scopes on a workflow entity:
- all, or the entity's own name: every record
- mine.<field>: records whose <field> is the caller. The field holds a sign-in
  (e.g. mine.requester), or points at a person record, a record with a unique link
  to a sign-in (e.g. mine.technician: the caller's own technician record).

A child entity (one with a ref to a workflow entity) has no scope of its own when
not named: the caller may read a child if they may read its parent record. Creating
any record that refers to another record needs read access to that record. A caller
who sees records only through a person record (mine.technician without wider reads)
may also only name themselves where a record points at that kind of person.
"""
from __future__ import annotations

from dataclasses import dataclass

from psycopg import sql

from .auth import Caller
from .spec import MINE, Spec, mine_target, person_user_field


@dataclass(frozen=True)
class ReadFilter:
    """A WHERE clause (on alias t) limiting rows to what the caller may read; None = nothing."""
    clause: sql.Composable | None
    params: tuple


ALL = ReadFilter(sql.SQL("TRUE"), ())
NONE = ReadFilter(None, ())


class Permissions:
    def __init__(self, spec: Spec):
        self.spec = spec
        self.wf_entities = set(spec.workflows)

    def _grants(self, caller: Caller, key: str) -> set[str]:
        out: set[str] = set()
        for role in caller.roles:
            out |= set((self.spec.roles.get(role) or {}).get(key) or [])
        return out

    def can(self, caller: Caller, key: str, item: str) -> bool:
        return item in self._grants(caller, key)

    def moves(self, caller: Caller) -> set[str]:
        return self._grants(caller, "move")

    def _mine(self, caller: Caller) -> list[str]:
        return sorted(r[len(MINE):] for r in self._grants(caller, "read") if r.startswith(MINE))

    def self_only_entities(self, caller: Caller) -> set[str]:
        """Person entities this caller may only name themselves as: those they see records
        through (mine.<field> pointing at one), unless they can read those records anyway."""
        reads = self._grants(caller, "read")
        if "all" in reads:
            return set()
        out = set()
        for field_name in self._mine(caller):
            for e in self.wf_entities:
                target = mine_target(self.spec, e, field_name)
                if target not in (None, "user") and e not in reads:
                    out.add(target)
        return out

    def person_id(self, conn, caller: Caller, person: str):
        """The caller's own record of a person entity, or None."""
        user_field = person_user_field(self.spec, person)
        row = conn.execute(sql.SQL("SELECT id FROM {} WHERE {} = %s").format(
            sql.Identifier(person), sql.Identifier(user_field)), (caller.user_id,)).fetchone()
        return row["id"] if row else None

    def _parent_ref(self, entity: str) -> tuple[str, str] | None:
        """(field, workflow entity) a child entity points at, if any."""
        for f in self.spec.entities[entity].values():
            if f.type == "ref" and f.to in self.wf_entities:
                return f.name, f.to
        return None

    def _scope_on_workflow(self, caller: Caller, alias: sql.Composable, entity: str) -> ReadFilter:
        reads = self._grants(caller, "read")
        if "all" in reads or entity in reads:
            return ALL
        parts, params = [], []
        for field_name in self._mine(caller):
            target = mine_target(self.spec, entity, field_name)
            if target == "user":
                parts.append(sql.SQL("{}.{} = %s").format(alias, sql.Identifier(field_name)))
            elif target is not None:
                parts.append(sql.SQL("{}.{} IN (SELECT id FROM {} WHERE {} = %s)").format(
                    alias, sql.Identifier(field_name), sql.Identifier(target),
                    sql.Identifier(person_user_field(self.spec, target))))
            else:
                continue
            params.append(caller.user_id)
        if not parts:
            return NONE
        return ReadFilter(sql.SQL("(") + sql.SQL(" OR ").join(parts) + sql.SQL(")"), tuple(params))

    def read_filter(self, caller: Caller, entity: str) -> ReadFilter:
        reads = self._grants(caller, "read")
        t = sql.Identifier("t")
        if entity in self.wf_entities:
            return self._scope_on_workflow(caller, t, entity)
        if "all" in reads or entity in reads:
            return ALL
        parent = self._parent_ref(entity)
        if parent:
            ref, wf_entity = parent
            inner = self._scope_on_workflow(caller, sql.Identifier("p"), wf_entity)
            if inner.clause is None:
                return NONE
            clause = sql.SQL("EXISTS (SELECT 1 FROM {wf} p WHERE p.id = t.{ref} AND {inner})").format(
                wf=sql.Identifier(wf_entity), ref=sql.Identifier(ref), inner=inner.clause)
            return ReadFilter(clause, inner.params)
        return NONE
