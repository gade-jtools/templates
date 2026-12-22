"""What a caller may read, create, update and move, from the spec's roles.

Read scopes on a workflow entity (work_order, approval_request):
- all, or the entity's own name: every record
- own_requests: records whose `requester` is the caller (entities with a requester)
- own_jobs: records whose `technician` is the caller's technician record (entities with one)

A child entity (one with a ref to a workflow entity, such as part_used) has no
scope of its own when not named: the caller may read a child if they may read its
parent work order. Creating any record that refers to another record needs read
access to that record, so a technician can add parts only to their own jobs.
A caller who sees only their own jobs may also only name themselves where a
record points at a technician (their own time, never a colleague's).
"""
from __future__ import annotations

from dataclasses import dataclass

from psycopg import sql

from .auth import Caller
from .spec import Spec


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

    def technician_self_only(self, caller: Caller) -> bool:
        """True for a caller who sees only their own jobs (a technician, not a manager)."""
        reads = self._grants(caller, "read")
        with_tech = {e for e in self.wf_entities if "technician" in self.spec.entities[e]}
        return "own_jobs" in reads and not ("all" in reads or with_tech & reads)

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
        fields = self.spec.entities[entity]
        parts, params = [], []
        if "own_requests" in reads and "requester" in fields:
            parts.append(sql.SQL("{}.requester = %s").format(alias))
            params.append(caller.user_id)
        if "own_jobs" in reads and "technician" in fields:
            parts.append(sql.SQL("{}.technician IN (SELECT id FROM technician WHERE \"user\" = %s)").format(alias))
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
