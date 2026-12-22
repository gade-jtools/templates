"""Workflow engine: moves, rules and timers, all driven by the specs.

Every change runs the same path: the event (a move, a field change, a timer),
matching rules, checks, actions, then the audit entry and the next timers.
Everything for one change happens in the caller's transaction, including what
it causes in another template (an approval request raised, a job put on hold).

Each record type with a workflow is handled on its own: work_order, approval_request.

Move checks beyond role and state, declared on the move in the spec:
- not_by: the person in that user field may not make it (no deciding your own request)
- guard: only when a money field is at_most / over a tenant setting (approval levels)
- unless_open: refused while a linked record of another workflow is in given states
  (a job cannot be completed while its cost approval is pending)

- check: formulas that must hold, each with the message to show when it does not

Formulas (kernel/formula.py): calculated fields are stored, and worked out again in the same
transaction whenever something they use changes, up through the totals of parent records. A rule's
`if` is a condition on the record at the moment the rule would act. A settings change is taken up
the next time each record changes.

Deadlines (the spec's `deadlines`): a record that reaches a listed state gets a reminder to one
role after some working time, and optionally an escalation to another later; leaving the state
cancels them. Approval requests use these.

Clocks (the spec's `clock`): a time the record must be finished by, held in one of its fields.
- running, paused (the working time left is kept) or stopped, by state
- timers before, at or after that time, each telling a role or the person in a field
"""
from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import groupby
from typing import NamedTuple

from psycopg import sql
from psycopg.types.json import Jsonb

from . import spec as spec_mod
from .formula import Context, Formula, FormulaFailed
from .spec import Move, Spec
from .worktime import Calendar

MAX_RULE_DEPTH = 5


class MoveRefused(Exception):
    def __init__(self, status: int, detail: str, missing: list[str] | None = None):
        super().__init__(detail)
        self.status, self.detail, self.missing = status, detail, missing or []


class Blocked(NamedTuple):
    """Why a move may not be made now. `clears`: the record can change so that it may, so say why on screen."""
    status: int
    why: str
    clears: bool = False


@dataclass
class Effects:
    """What one change did beyond its own fields, for the caller to report."""
    rules: list[str] = field(default_factory=list)
    timers: list[str] = field(default_factory=list)


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def money(minor: int) -> str:
    return f"{minor / 100:,.2f}"


class Engine:
    def __init__(self, spec: Spec):
        self.spec = spec
        # child entity -> (its ref field, the workflow entity it belongs to), e.g. part_used -> work_order
        self.children: dict[str, tuple[str, str]] = {}
        for e, fields in spec.entities.items():
            if e in spec.workflows:
                continue
            for name, f in fields.items():
                if f.type == "ref" and f.to in spec.workflows:
                    self.children[e] = (name, f.to)
                    break
        # entity -> its calculated fields, in the order they are worked out
        self.calculated: dict[str, list[tuple[str, Formula]]] = {}
        # child entity -> (parent entity, the child's ref to it) where a parent's formula uses a total of them
        self.totalled_by: dict[str, set[tuple[str, str]]] = {}
        self.names = {e: spec_mod.formula_names(spec, e) for e in spec.entities} if spec.formulas else {}
        for e, name in spec.calculated:
            f = spec_mod.field_formula(spec, e, name)
            self.calculated.setdefault(e, []).append((name, f))
            for child, _ in spec_mod.formula_inputs(spec, e, f, self.names[e]):
                ref = spec_mod.child_ref(spec, child, e)
                if any(self.names[e][n].source == "rollup" and any(t["from"] == child for t in spec.rollups[e][n])
                       for n in f.names):
                    self.totalled_by.setdefault(child, set()).add((e, ref))

    def _idle(self, entity: str) -> frozenset[str]:
        """States in which nobody is working on the record: its clock is paused or stopped."""
        clock = self.spec.clocks.get(entity)
        return clock.idle if clock else frozenset()

    def _rules(self, entity: str, kind: str):
        for rule in self.spec.rules:
            when = rule.get("when") or {}
            if when.get("entity") == entity and kind in when:
                yield rule, when, rule.get("do") or {}

    # -- tenant settings ------------------------------------------------

    @staticmethod
    def config(conn) -> dict:
        return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM tenant_config")}

    def _minutes(self, cfg: dict, setting: str) -> int:
        """A duration setting; its declared default if the spec is not yet applied to this tenant."""
        value = cfg.get(setting)
        return int(value if value is not None else spec_mod.setting_defaults(self.spec)[setting])

    def calendar(self, cfg: dict) -> Calendar:
        return Calendar.from_config(cfg.get("working_hours") or {})

    # -- helpers ----------------------------------------------------------

    def _row(self, conn, entity: str, rid) -> dict:
        return conn.execute(sql.SQL("SELECT * FROM {} WHERE id = %s").format(sql.Identifier(entity)), (rid,)).fetchone()

    def _person(self, conn, entity: str, row: dict, field_name: str) -> str | None:
        """The sign-in a field names, directly or through a person record; None if it is empty."""
        value, target = row.get(field_name), spec_mod.mine_target(self.spec, entity, field_name)
        if value is None or target in (None, "user"):
            return value if target else None
        return self._row(conn, target, value)[spec_mod.person_user_field(self.spec, target)]

    def _audit(self, conn, actor: str, action: str, entity: str, rid, before=None, after=None) -> None:
        conn.execute(
            "INSERT INTO audit_log (actor, action, entity, entity_id, before, after) VALUES (%s,%s,%s,%s,%s,%s)",
            (actor, action, entity, str(rid), Jsonb(before) if before is not None else None,
             Jsonb(after) if after is not None else None))

    def _system_set(self, conn, entity: str, rid, values: dict) -> None:
        sets = sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(k)) for k in values)
        conn.execute(sql.SQL("UPDATE {} SET {}, updated_at = now(), updated_by = 'system', version = version + 1 "
                             "WHERE id = %s").format(sql.Identifier(entity), sets), (*values.values(), rid))

    @staticmethod
    def _j(v):
        if isinstance(v, (dt.datetime, dt.date)):
            return v.isoformat()
        if isinstance(v, uuid.UUID):
            return str(v)
        if isinstance(v, Decimal):
            return int(v) if v == v.to_integral_value() else float(v)
        return v

    def _label(self, entity: str, row: dict) -> str:
        """A record in a message: its number and, in quotes, what it is."""
        name = row.get(spec_mod.name_field(self.spec, entity) or "")
        return " ".join(filter(None, [row.get("number"), f"\u201c{name}\u201d" if name else ""])) \
            or entity.replace("_", " ")

    def _words(self, entity: str, row: dict) -> dict[str, str]:
        """What a spec's wording may say about a record with a workflow (spec.RECORD_WORDS)."""
        return {"record": self._label(entity, row), "number": row.get("number") or "", "status": row["status"].replace("_", " ")}

    # -- formulas ---------------------------------------------------------

    def _context(self, conn, entity: str, row: dict, cfg: dict) -> Context:
        """What this record's formulas see. Fields are read from `row` each time, so a field worked
        out into it is seen by the next formula; totals and settings are read once, if used."""
        names, known = self.names[entity], {}

        def get(n: str):
            name = names[n]
            if name.source == "field":
                v = row.get(n)
                if v == "" or isinstance(v, Decimal) and not v.is_finite():
                    return None
                return Decimal(v) / 100 if name.kind == "money" and v is not None else v
            if n not in known:
                if name.source == "rollup":
                    total = Decimal(self._total(conn, entity, row["id"], n))
                    known[n] = Decimal(int(round(total))) / 100 if name.kind == "money" else total
                else:
                    v = cfg[n] if cfg.get(n) is not None else spec_mod.setting_defaults(self.spec)[n]
                    if name.kind == "money":
                        v = {k: Decimal(x) / 100 for k, x in v.items()} if isinstance(v, dict) else Decimal(v) / 100
                    known[n] = v
            return known[n]
        return Context(get, now(), self.calendar(cfg))

    def _calculate(self, conn, entity: str, row: dict, cfg: dict, only: set[str] | None = None) -> dict:
        """The record's calculated fields, worked out from `row`; nothing is stored."""
        row = dict(row)
        ctx, out = self._context(conn, entity, row, cfg), {}
        for name, f in self.calculated.get(entity, ()):
            if only is None or name in only:
                try:
                    row[name] = out[name] = f.stored(ctx)
                except FormulaFailed:
                    raise MoveRefused(422, f"{name.replace('_', ' ')} of {self._label(entity, row)} cannot be worked "
                                           "out: the values are out of range") from None
        return out

    def _holds(self, conn, entity: str, row: dict, cfg: dict, text) -> bool:
        try:
            return spec_mod.condition(self.spec, entity, text).holds(self._context(conn, entity, row, cfg))
        except FormulaFailed:
            raise MoveRefused(422, f"a condition on {self._label(entity, row)} cannot be worked out: "
                                   "the values are out of range") from None

    def _recalculate(self, conn, entity: str, rid, cfg: dict, only: set[str] | None = None,
                     quiet: bool = False) -> set[str]:
        """Store the record's calculated fields again; returns those that changed. They are not an
        edit of the record, so its version and who last changed it stay as they were."""
        if entity not in self.calculated:
            return set()
        # Locked before the totals are read: two parts added at once must both be counted. This lock,
        # unlike FOR UPDATE, does not wait for other records that are being linked to this one.
        row = conn.execute(sql.SQL("SELECT * FROM {} WHERE id = %s FOR NO KEY UPDATE").format(
            sql.Identifier(entity)), (rid,)).fetchone()
        new = {k: v for k, v in self._calculate(conn, entity, row, cfg, only).items() if v != row[k]}
        if new:
            conn.execute(sql.SQL("UPDATE {} SET {} WHERE id = %s").format(sql.Identifier(entity), sql.SQL(", ").join(
                sql.SQL("{} = %s").format(sql.Identifier(k)) for k in new)), (*new.values(), rid))
            told = [k for k in new if not quiet or row[k] is not None]
            if told:
                self._audit(conn, "system", "formula.applied", entity, rid, before={k: self._j(row[k]) for k in told},
                            after={k: self._j(new[k]) for k in told})
        return set(new)

    def refresh(self, conn, entity: str, rid, cfg: dict | None = None, before: dict | None = None,
                effects: Effects | None = None, depth: int = 0) -> set[str]:
        """Work out a changed record's formulas, then those of every record that totals it.
        `before` is the record as it was, so a parent it has left is worked out too. With `effects`,
        the parents' rules on what changed run as well. Returns this record's changed fields."""
        cfg = cfg if cfg is not None else self.config(conn)
        changed = self._recalculate(conn, entity, rid, cfg)
        self._refresh_parents(conn, entity, rid, cfg, before, effects, depth)
        return changed

    def _refresh_parents(self, conn, entity: str, rid, cfg: dict, before, effects, depth: int) -> None:
        if entity not in self.totalled_by:
            return
        row = self._row(conn, entity, rid)
        for parent, ref in sorted(self.totalled_by[entity]):
            for pid in sorted({row[ref], (before or row).get(ref)} - {None}):
                changed = self._recalculate(conn, parent, pid, cfg)
                if not changed:
                    continue
                self._refresh_parents(conn, parent, pid, cfg, None, effects, depth)
                if effects is not None:
                    self._field_rules(conn, parent, pid, changed, False, cfg, effects, depth)
                    if parent in self.children:
                        up, over = self.children[parent]
                        top = self._row(conn, parent, pid)[up]
                        if top is not None:
                            self._cost_rules(conn, over, top, cfg, effects, depth)

    def recalculate_all(self, conn) -> int:
        """Work out every record's formulas, as when a spec adds or changes one. Returns how many
        values changed. Runs no rules; values that were empty before are not put in the audit log."""
        cfg, n = self.config(conn), 0
        # In the order they depend on each other, so a total is only read once what it adds up is right.
        for entity, group in groupby(self.spec.calculated, key=lambda c: c[0]):
            only = {name for _, name in group}
            for r in conn.execute(sql.SQL("SELECT id FROM {} ORDER BY id").format(sql.Identifier(entity))).fetchall():
                n += len(self._recalculate(conn, entity, r["id"], cfg, only, quiet=True))
        return n

    # -- rules ------------------------------------------------------------

    def after_change(self, conn, entity: str, rid, changed: set[str], created: bool = False,
                     effects: Effects | None = None, depth: int = 0, before: dict | None = None) -> Effects:
        """Work out what depends on a change to `entity` and run the rules it triggers. Called inside
        the change's transaction; `before` is the record as it was, if it was changed by a person."""
        effects = effects or Effects()
        if depth > MAX_RULE_DEPTH:
            raise RuntimeError("rules ran too deep; the spec checks should have caught a loop")
        cfg = self.config(conn)
        changed = changed | self.refresh(conn, entity, rid, cfg, before, effects, depth)

        # A change to a child (a part, a time entry) is a cost change on its parent.
        if entity in self.children:
            ref, parent_entity = self.children[entity]
            child = self._row(conn, entity, rid)
            if child:
                # Moved to another parent: that is a cost change on the one it left too.
                for pid in sorted({child[ref], (before or child).get(ref)} - {None}):
                    self._cost_rules(conn, parent_entity, pid, cfg, effects, depth)
            return effects

        if created and entity in self.spec.workflows:
            initial = self.spec.workflows[entity].initial
            self._status_rules(conn, entity, rid, initial, effects, depth)
            self._deadlines(conn, entity, rid, initial, cfg, effects)
        self._field_rules(conn, entity, rid, changed, created, cfg, effects, depth)
        return effects

    def _field_rules(self, conn, entity: str, rid, changed: set[str], created: bool, cfg: dict,
                     effects: Effects, depth: int) -> None:
        for rule, when, do in self._rules(entity, "field"):
            trigger = when["field"]
            # On create every field counts as set; on update only the fields that changed.
            if not created and trigger not in changed:
                continue
            row = self._row(conn, entity, rid)
            if "if" in when and not self._holds(conn, entity, row, cfg, when["if"]):
                continue
            target, expr = do.get("set"), str(do.get("to", ""))
            m = spec_mod.TIME_FROM_NOW.match(expr)
            if target and m:
                minutes = (cfg.get(m.group(1)) or {}).get(row[m.group(2)])
                if minutes is None:
                    continue
                value = self.calendar(cfg).add(now(), int(minutes))
                if row[target] != value:
                    self._system_set(conn, entity, rid, {target: value})
                    self._audit(conn, "system", "rule.applied", entity, rid,
                                before={target: self._j(row[target])},
                                after={target: self._j(value), "rule": rule.get("name")})
                    effects.rules.append(rule.get("name", "rule"))
                    clock = self.spec.clocks.get(entity)
                    if clock and target == clock.field:
                        self.schedule(conn, entity, rid, cfg, effects)
                    self.after_change(conn, entity, rid, {target}, effects=effects, depth=depth + 1)

    def rollup(self, conn, entity: str, rid, name: str) -> int:
        """A total the spec declares over child records (rollups:), rounded to whole units."""
        return int(round(self._total(conn, entity, rid, name)))

    def _total(self, conn, entity: str, rid, name: str):
        total = 0
        for term in self.spec.rollups.get(entity, {}).get(name, []):
            child = term["from"]
            factors = [sql.Identifier(n) for n in term["multiply"]]
            if term.get("hours_between"):
                a, b = (sql.Identifier(n) for n in term["hours_between"])
                factors.append(sql.SQL("extract(epoch FROM ({} - {})) / 3600").format(b, a))
            q = sql.SQL("SELECT coalesce(sum({}), 0) AS c FROM {} WHERE {} = %s").format(
                sql.SQL(" * ").join(factors), sql.Identifier(child),
                sql.Identifier(spec_mod.child_ref(self.spec, child, entity)))
            total += conn.execute(q, (rid,)).fetchone()["c"]
        return total

    def cost(self, conn, entity: str, rid) -> int:
        """The entity's `cost` rollup, in minor units."""
        return self.rollup(conn, entity, rid, "cost")

    def _cost_rules(self, conn, entity: str, rid, cfg: dict, effects: Effects, depth: int) -> None:
        for rule, when, do in self._rules(entity, "cost"):
            limit = int(cfg.get(when["cost"]["over"], 0))   # the spec check makes `over` a declared setting
            total = self.cost(conn, entity, rid)
            row = self._row(conn, entity, rid)
            over = total > limit and ("if" not in when or self._holds(conn, entity, row, cfg, when["if"]))
            if do.get("flag") and row[do["flag"]] != over:
                self._system_set(conn, entity, rid, {do["flag"]: over})
                self._audit(conn, "system", "rule.applied", entity, rid,
                            before={do["flag"]: row[do["flag"]]},
                            after={do["flag"]: over, "cost": total, "limit": limit, "rule": rule.get("name")})
                effects.rules.append(rule.get("name", "rule"))
                worked_out = self.refresh(conn, entity, rid, cfg, effects=effects, depth=depth)
                if worked_out:
                    self._field_rules(conn, entity, rid, worked_out, False, cfg, effects, depth)
            if over and do.get("request_approval"):
                self._request_approval(conn, entity, row, total, limit, rule, effects, depth)

    def _request_approval(self, conn, entity: str, row: dict, total: int, limit: int, rule: dict,
                          effects: Effects, depth: int) -> None:
        """Raise an approval request for a record over its limit, unless one is live or approved."""
        ra = rule["do"]["request_approval"]
        if row["status"] in self._idle(entity):
            return
        target = ra["entity"]
        if conn.execute(sql.SQL("SELECT 1 FROM {} WHERE subject_type = %s AND subject_id = %s "
                                "AND status = ANY(%s) LIMIT 1").format(sql.Identifier(target)),
                        (entity, str(row["id"]), list(ra.get("unless") or ()))).fetchone():
            return
        # Who is asking: the person in the asked_by field, else whoever created the record.
        asked_by = self._person(conn, entity, row, ra["asked_by"]) if ra.get("asked_by") else None
        words = {"record": self._label(entity, row), "number": row.get("number") or entity,
                 "total": money(total), "limit": money(limit)}
        values = {
            "title": spec_mod.fill(ra.get("title") or "Over the limit: {record}", words),
            "amount": total,
            "requester": asked_by or row.get("created_by"),
            "subject_type": entity, "subject_id": str(row["id"]), "subject_label": row.get("number"),
            "status": ra.get("state") or self.spec.workflows[target].initial,
        }
        if ra.get("kind"):
            values["kind"] = ra["kind"]
        if ra.get("details"):
            values["details"] = spec_mod.fill(ra["details"], words)
        names = ["created_by", "updated_by", *values]
        new = conn.execute(
            sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING *").format(
                sql.Identifier(target), sql.SQL(", ").join(map(sql.Identifier, names)),
                sql.SQL(", ").join(sql.Placeholder() * len(names))),
            ("system", "system", *values.values())).fetchone()
        self._audit(conn, "system", f"{target}.created", target, new["id"],
                    after={**{k: self._j(v) for k, v in values.items()}, "number": new.get("number"),
                           "rule": rule.get("name")})
        self._audit(conn, "system", "approval.requested", entity, row["id"],
                    after={"request": new.get("number"), "amount": total, "limit": limit})
        effects.rules.append(f"{rule.get('name', 'rule')}: {new.get('number') or target}")
        self.refresh(conn, target, new["id"], effects=effects, depth=depth + 1)
        self._status_rules(conn, target, new["id"], values["status"], effects, depth + 1)
        self._deadlines(conn, target, new["id"], values["status"], self.config(conn), effects)

    def _status_rules(self, conn, entity: str, rid, status: str, effects: Effects, depth: int) -> None:
        """Rules that fire when a record reaches a state: tell a role, move the linked record."""
        if depth > MAX_RULE_DEPTH:
            raise RuntimeError("rules ran too deep")
        for rule, when, do in self._rules(entity, "status"):
            if when["status"] != status:
                continue
            row = self._row(conn, entity, rid)
            if "if" in when and not self._holds(conn, entity, row, self.config(conn), when["if"]):
                continue
            name = rule.get("name", "rule")
            if do.get("notify_role"):
                extra = f" for {row['subject_label']}" if row.get("subject_label") else ""
                self.notify(conn, entity, f"{self._label(entity, row)}{extra} is {status.replace('_', ' ')}",
                            role=do["notify_role"], rid=rid)
            if do.get("subject_move") and row.get("subject_type") and row.get("subject_id"):
                self._subject_move(conn, entity, row, do, name, effects, depth)
            effects.rules.append(name)

    def _subject_move(self, conn, entity: str, row: dict, do: dict, name: str, effects: Effects, depth: int) -> None:
        m = self.spec.moves.get(do["subject_move"])
        subject_entity = row["subject_type"]
        if m is None or m.entity != subject_entity:
            return
        try:
            sid = uuid.UUID(row["subject_id"])
        except ValueError:
            return
        subject = conn.execute(sql.SQL("SELECT * FROM {} WHERE id = %s FOR UPDATE").format(
            sql.Identifier(subject_entity)), (sid,)).fetchone()
        if subject is None or subject["status"] != m.src:
            self._audit(conn, "system", "rule.skipped", subject_entity, sid,
                        after={"rule": name, "move": m.name, "why": f"it is {subject['status'] if subject else 'gone'}"})
            return
        values = {}
        fields = self.spec.entities[subject_entity]
        note = row.get(do.get("note_from")) if do.get("note_from") else None
        text_needs = [n for n in m.needs if n in fields and fields[n].type in ("text", "long_text")]
        if text_needs:
            text = spec_mod.fill(do.get("note") or "{record} is {status}", self._words(entity, row))
            values[text_needs[0]] = text + (f": {note}" if note else "")
        why = self._failed_check(conn, m, {**subject, **values}, self.config(conn), m.checks)
        if why:
            self._audit(conn, "system", "rule.skipped", subject_entity, sid,
                        after={"rule": name, "move": m.name, "why": why})
            return
        self._apply_move(conn, "system", m, subject, values, effects, depth + 1)

    # -- moves ------------------------------------------------------------

    def check_move(self, m: Move, row: dict, actor: str, cfg: dict, conn=None) -> Blocked | None:
        """Why this move may not be made on this record now, beyond role and state; None if it may."""
        if m.not_by and row.get(m.not_by) is not None and str(row[m.not_by]) == actor:
            return Blocked(403, f"you may not {m.label.lower() if m.label else m.name} your own {m.entity.replace('_', ' ')}")
        if m.guard:
            value = row.get(m.guard["field"]) or 0
            key = m.guard.get("at_most") or m.guard.get("over")
            limit = int(cfg.get(key, 0))
            per = m.guard.get("per")
            if per:   # e.g. approval_level1_limit_by_kind: {"expense": 100000}; other types use the general limit
                limit = int((cfg.get(f"{key}_by_{per}") or {}).get(row.get(per), limit))
            if ("at_most" in m.guard and value > limit) or ("over" in m.guard and value <= limit):
                default = "over {limit}" if "at_most" in m.guard else "within {limit}"
                return Blocked(409, spec_mod.fill(m.guard.get("says") or default, {"limit": money(limit)}))
        if m.unless_open and conn is not None:
            u = m.unless_open
            pending = conn.execute(sql.SQL("SELECT * FROM {} WHERE subject_type = %s AND subject_id = %s "
                                           "AND status = ANY(%s) LIMIT 1").format(sql.Identifier(u["entity"])),
                                   (m.entity, str(row["id"]), list(u.get("states") or ()))).fetchone()
            if pending:
                return Blocked(409, spec_mod.fill(u.get("says") or "waiting for {number} ({status})",
                                                  self._words(u["entity"], pending)), True)
        if m.checks and conn is not None:
            why = self._failed_check(conn, m, row, cfg, [c for c in m.checks if not self._asks(m, c)])
            if why:
                return Blocked(409, why, True)
        return None

    def _asks(self, m: Move, check: dict) -> bool:
        """Whether a check depends on something the move itself fills in, so must wait for it."""
        behind = {name: f.names for name, f in self.calculated.get(m.entity, ())}
        todo, seen = [spec_mod.condition(self.spec, m.entity, check["formula"]).names], set()
        while todo:
            for n in todo.pop() - seen:
                seen.add(n)
                if n in m.needs:
                    return True
                todo.append(behind.get(n, frozenset()))
        return False

    def _failed_check(self, conn, m: Move, row: dict, cfg: dict, checks) -> str | None:
        """The message of the first check that does not hold for `row`, which may hold values not yet stored."""
        if not checks:
            return None
        row = {**row, **self._calculate(conn, m.entity, row, cfg)}
        for c in checks:
            if not self._holds(conn, m.entity, row, cfg, c["formula"]):
                return spec_mod.fill(c["says"], self._words(m.entity, row))
        return None

    def move(self, conn, actor: str, roles: frozenset[str], granted: set[str], entity: str,
             rid: uuid.UUID, move_name: str, values: dict, version: int) -> tuple[dict, Effects]:
        """Make one move. `values` are the move's own fields, already checked by the API."""
        m = self.spec.moves.get(move_name)
        if m is None or m.entity != entity:
            raise MoveRefused(404, f"no move '{move_name}' for {entity}")
        row = conn.execute(sql.SQL("SELECT * FROM {} WHERE id = %s FOR UPDATE").format(
            sql.Identifier(entity)), (rid,)).fetchone()
        if row is None:
            raise MoveRefused(404, "not found")
        if row["version"] != version:
            raise MoveRefused(409, "the record changed since you read it; read it again")
        if row["status"] != m.src:
            raise MoveRefused(409, f"cannot {m.name} a {entity} that is {row['status']}")
        if not ((m.who in roles or m.who == "system") and m.name in granted):
            raise MoveRefused(403, f"you may not {m.name}")
        fields = self.spec.entities[entity]
        extra = set(values) - {n for n in m.needs if n in fields}
        if extra:
            raise MoveRefused(422, f"{m.name} does not take: {', '.join(sorted(extra))}")
        blocked = self.check_move(m, row, actor, self.config(conn), conn)
        if blocked:
            raise MoveRefused(blocked.status, blocked.why)
        effects = Effects()
        return self._apply_move(conn, actor, m, row, values, effects, 0), effects

    def _apply_move(self, conn, actor: str, m: Move, row: dict, values: dict, effects: Effects, depth: int) -> dict:
        entity, rid = m.entity, row["id"]
        fields = self.spec.entities[entity]
        merged = {**row, **values}
        missing = []
        for need in m.needs:
            if need in fields:
                if merged.get(need) in (None, ""):
                    missing.append(need)
            else:
                child = next((e for e, (_, p) in self.children.items() if p == entity
                              and need in (e + "s", e[:-1] + "ies" if e.endswith("y") else "")), None)
                if child and not conn.execute(
                        sql.SQL("SELECT 1 FROM {} WHERE {} = %s LIMIT 1").format(
                            sql.Identifier(child), sql.Identifier(self.children[child][0])), (rid,)).fetchone():
                    missing.append(need)
        if missing:
            raise MoveRefused(422, f"{m.name} needs: {', '.join(missing)}", missing)
        cfg = self.config(conn)
        why = self._failed_check(conn, m, merged, cfg, [c for c in m.checks if self._asks(m, c)])
        if why:
            raise MoveRefused(422, why)

        sets = {"status": m.dst, **values}
        assign = sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(k)) for k in sets)
        conn.execute(sql.SQL("UPDATE {} SET {}, updated_at = now(), updated_by = %s, version = version + 1 "
                             "WHERE id = %s").format(sql.Identifier(entity), assign),
                     (*sets.values(), actor, rid))
        self._audit(conn, actor, f"{entity}.moved", entity, rid,
                    before={"status": m.src, **{k: self._j(row[k]) for k in values}},
                    after={"status": m.dst, "move": m.name, **{k: self._j(v) for k, v in values.items()}})

        if entity in self.spec.clocks:
            self._clock(conn, entity, rid, m.src, m.dst, cfg, effects)
        self._deadlines(conn, entity, rid, m.dst, cfg, effects)
        if values or entity in self.calculated:
            self.after_change(conn, entity, rid, set(values), effects=effects, depth=depth, before=row)
        self._status_rules(conn, entity, rid, m.dst, effects, depth)
        # Back at work (resumed after a rejected cost approval, say): over the limit asks again.
        self._cost_rules(conn, entity, rid, cfg, effects, depth)
        return self._row(conn, entity, rid)

    # -- clocks and timers ------------------------------------------------

    def _clock(self, conn, entity: str, rid, src: str, dst: str, cfg: dict, effects: Effects) -> None:
        clock, cal = self.spec.clocks[entity], self.calendar(cfg)
        if src in clock.paused and dst in clock.paused:
            return   # still paused: keep the time left from when it first paused
        if dst in clock.paused:
            row = self._row(conn, entity, rid)
            left = cal.between(now(), row[clock.field]) if row[clock.field] else 0
            conn.execute(
                "INSERT INTO sla_pauses (entity, entity_id, remaining_minutes) VALUES (%s, %s, %s) "
                "ON CONFLICT (entity, entity_id) DO UPDATE SET remaining_minutes = EXCLUDED.remaining_minutes, "
                "paused_at = now()", (entity, rid, left))
            self.cancel_timers(conn, entity, rid, effects, "paused")
        elif src in clock.paused:
            p = conn.execute("DELETE FROM sla_pauses WHERE entity = %s AND entity_id = %s RETURNING remaining_minutes",
                             (entity, rid)).fetchone()
            if p is not None:
                row = self._row(conn, entity, rid)
                due = cal.add(now(), p["remaining_minutes"])
                self._system_set(conn, entity, rid, {clock.field: due})
                self._audit(conn, "system", "clock.resumed", entity, rid,
                            before={clock.field: self._j(row[clock.field])},
                            after={clock.field: self._j(due), "working_minutes_left": p["remaining_minutes"]})
            self.schedule(conn, entity, rid, cfg, effects)
        elif dst in clock.stopped:
            self.cancel_timers(conn, entity, rid, effects, "stopped")
        elif src in clock.stopped:   # reopened
            self.schedule(conn, entity, rid, cfg, effects)

    def _deadlines(self, conn, entity: str, rid, state: str, cfg: dict, effects: Effects) -> None:
        """Replace a record's deadline timers with those for the state it is now in."""
        conn.execute("UPDATE timers SET cancelled = true WHERE entity = %s AND entity_id = %s "
                     "AND kind LIKE 'deadline:%%' AND done_at IS NULL AND NOT cancelled", (entity, rid))
        cal, start, n = self.calendar(cfg), now(), 0
        for d in self.spec.deadlines:
            if d["entity"] != entity or state not in d["in"]:
                continue
            plan = [("remind", d["remind"], d["after"])]
            if d.get("escalate"):
                plan.append(("escalate", d["escalate"], d["then"]))
            for step, role, setting in plan:
                at = cal.add(start, self._minutes(cfg, setting))
                conn.execute("INSERT INTO timers (entity, entity_id, kind, due_at) VALUES (%s, %s, %s, %s)",
                             (entity, rid, f"deadline:{state}:{step}:{role}", at))
                n += 1
        if n:
            effects.timers.append(f"scheduled {n} deadline")

    def cancel_timers(self, conn, entity: str, rid, effects: Effects, why: str) -> None:
        """Cancel a record's clock timers; its deadlines are cancelled by _deadlines."""
        n = conn.execute("UPDATE timers SET cancelled = true WHERE entity = %s AND entity_id = %s "
                         "AND kind NOT LIKE 'deadline:%%' AND done_at IS NULL AND NOT cancelled", (entity, rid)).rowcount
        if n:
            effects.timers.append(f"cancelled {n} ({why})")

    def schedule(self, conn, entity: str, rid, cfg: dict, effects: Effects) -> None:
        """Replace a record's pending clock timers with ones for its clock's current time."""
        clock = self.spec.clocks[entity]
        row = self._row(conn, entity, rid)
        self.cancel_timers(conn, entity, rid, Effects(), "rescheduled")
        due = row[clock.field]
        if due is None or row["status"] in clock.idle:
            return
        cal = self.calendar(cfg)
        for t in clock.timers:
            at = (cal.subtract(due, self._minutes(cfg, t.before)) if t.before
                  else cal.add(due, self._minutes(cfg, t.after)) if t.after else due)
            conn.execute("INSERT INTO timers (entity, entity_id, kind, due_at) VALUES (%s, %s, %s, %s)",
                         (entity, rid, t.name, at))
        effects.timers.append(f"scheduled {len(clock.timers)}")

    def run_due_timers(self, conn, at: dt.datetime | None = None) -> list[str]:
        """Fire every timer due by `at`. Safe to run from several schedulers at once."""
        at = at or now()
        fired = []
        timers = conn.execute(
            "SELECT * FROM timers WHERE due_at <= %s AND done_at IS NULL AND NOT cancelled "
            "ORDER BY due_at FOR UPDATE SKIP LOCKED", (at,)).fetchall()
        for t in timers:
            entity = t["entity"]
            row = self._row(conn, entity, t["entity_id"]) if entity in self.spec.entities else None
            if t["kind"].startswith("deadline:"):
                _, state, step, role = t["kind"].split(":", 3)
                if row is not None and row["status"] == state:
                    waiting = f"{self._label(entity, row)}" + (f" ({money(row['amount'])})" if row.get("amount") else "")
                    d = next((d for d in self.spec.deadlines if d["entity"] == entity and state in d["in"]
                              and d.get(step) == role), {})
                    says = d.get(f"{step}_says") or ("is still waiting" if step == "remind" else "has waited too long")
                    self.notify(conn, entity, f"{waiting} {says}", role=role, rid=row["id"])
                    self._audit(conn, "system", "timer.fired", entity, t["entity_id"], after={"kind": t["kind"]})
                    fired.append(f"{t['kind']} {row.get('number')}")
                conn.execute("UPDATE timers SET done_at = now() WHERE id = %s", (t["id"],))
                continue
            clock = self.spec.clocks.get(entity)
            timer = next((c for c in clock.timers if c.name == t["kind"]), None) if clock else None
            if row is not None and timer is not None and row["status"] not in clock.idle:
                due = self.calendar(self.config(conn)).say(row[clock.field]) if row[clock.field] else "?"
                message = f"{self._label(entity, row)} {timer.says.replace('{due}', due)}"
                if timer.person is None:
                    self.notify(conn, entity, message, role=timer.role, rid=row["id"])
                else:
                    user = self._person(conn, entity, row, timer.person)
                    if user:
                        self.notify(conn, entity, message, user=user, rid=row["id"], as_role=timer.role)
                self._audit(conn, "system", "timer.fired", entity, t["entity_id"], after={"kind": t["kind"]})
                fired.append(f"{t['kind']} {row.get('number')}")
            conn.execute("UPDATE timers SET done_at = now() WHERE id = %s", (t["id"],))
        return fired

    def notify(self, conn, entity: str, message: str, user: str | None = None, role: str | None = None,
               rid=None, as_role: str | None = None) -> None:
        """An in-app notification plus an email waiting in the outbox, in the same transaction.
        For one person, `as_role` names the role whose screen the email links to."""
        n = conn.execute(
            "INSERT INTO notifications (to_user, to_role, entity, entity_id, message, link_role) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (user, role, entity, rid, message, role or as_role)).fetchone()
        conn.execute("INSERT INTO email_outbox (notification_id) VALUES (%s)", (n["id"],))
