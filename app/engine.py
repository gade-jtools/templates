"""Workflow engine: moves, rules and timers, all driven by the spec.

Every change runs the same path: the event (a move, a field change, a timer),
matching rules, checks, actions, then the audit entry and the next timers.
Everything for one change happens in the caller's transaction.

Due-by clock (pilot behaviour, named here rather than in the spec for now):
- running in the active states; paused in on_hold (the working time left is kept);
  stopped in completed, closed and rejected
- timers: remind the technician before due-by, tell dispatchers at due-by,
  tell managers some working time after due-by; all set per tenant in tenant_config
"""
from __future__ import annotations

import datetime as dt
import re
import uuid
from dataclasses import dataclass, field

from psycopg import sql
from psycopg.types.json import Jsonb

from .spec import Spec
from .worktime import Calendar

PAUSED_STATES = {"on_hold"}
STOPPED_STATES = {"completed", "closed", "rejected"}
SLA_EXPR = re.compile(r"^now \+ sla_hours\((\w+)\)$")
MAX_RULE_DEPTH = 5


class MoveRefused(Exception):
    def __init__(self, status: int, detail: str, missing: list[str] | None = None):
        super().__init__(detail)
        self.status, self.detail, self.missing = status, detail, missing or []


@dataclass
class Effects:
    """What one change did beyond its own fields, for the caller to report."""
    rules: list[str] = field(default_factory=list)
    timers: list[str] = field(default_factory=list)


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class Engine:
    def __init__(self, spec: Spec):
        self.spec = spec
        self.wf = spec.workflow
        self.wf_entity = self.wf.entity if self.wf else None
        self.children = {
            e: name for e, fields in spec.entities.items()
            for name, f in fields.items() if f.type == "ref" and f.to == self.wf_entity
        }

    # -- tenant settings ------------------------------------------------

    @staticmethod
    def config(conn) -> dict:
        return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM tenant_config")}

    def calendar(self, cfg: dict) -> Calendar:
        return Calendar.from_config(cfg.get("working_hours") or {})

    # -- helpers ----------------------------------------------------------

    def _row(self, conn, entity: str, rid) -> dict:
        return conn.execute(sql.SQL("SELECT * FROM {} WHERE id = %s").format(sql.Identifier(entity)), (rid,)).fetchone()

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
        return v

    # -- rules ------------------------------------------------------------

    def after_change(self, conn, entity: str, rid, changed: set[str], created: bool = False,
                     effects: Effects | None = None, depth: int = 0) -> Effects:
        """Run the rules a change to `entity` triggers. Called inside the change's transaction."""
        effects = effects or Effects()
        if depth > MAX_RULE_DEPTH:
            raise RuntimeError("rules ran too deep; the spec checks should have caught a loop")
        cfg = self.config(conn)

        # A change to a child (a part, a time entry) is a cost change on its parent.
        if entity in self.children:
            child = self._row(conn, entity, rid)
            parent = child[self.children[entity]] if child else None
            if parent is not None:
                self._cost_rules(conn, parent, cfg, effects, depth)
            return effects

        for rule in self.spec.rules:
            when, do = rule.get("when") or {}, rule.get("do") or {}
            if (when.get("entity") or self.wf_entity) != entity:
                continue
            trigger = when.get("field")
            # On create every field counts as set; on update only the fields that changed.
            if trigger is None or (not created and trigger not in changed):
                continue
            row = self._row(conn, entity, rid)
            target, expr = do.get("set"), str(do.get("to", ""))
            m = SLA_EXPR.match(expr)
            if target and m:
                minutes = (cfg.get("sla_minutes") or {}).get(row[m.group(1)])
                if minutes is None:
                    continue
                value = self.calendar(cfg).add(now(), int(minutes))
                if row[target] != value:
                    self._system_set(conn, entity, rid, {target: value})
                    self._audit(conn, "system", "rule.applied", entity, rid,
                                before={target: self._j(row[target])},
                                after={target: self._j(value), "rule": rule.get("name")})
                    effects.rules.append(rule.get("name", "rule"))
                    if entity == self.wf_entity and target == "due_by":
                        self.schedule(conn, rid, cfg, effects)
                    self.after_change(conn, entity, rid, {target}, effects=effects, depth=depth + 1)
        return effects

    def cost(self, conn, wo_id) -> int:
        """Parts (quantity x unit cost) plus time (hours x hourly rate), in minor units."""
        parts = conn.execute(
            "SELECT coalesce(sum(quantity * unit_cost), 0) AS c FROM part_used WHERE work_order = %s",
            (wo_id,)).fetchone()["c"] if "part_used" in self.children else 0
        time = conn.execute(
            "SELECT coalesce(sum(extract(epoch FROM (\"end\" - start)) / 3600 * rate), 0) AS c "
            "FROM time_entry WHERE work_order = %s", (wo_id,)).fetchone()["c"] if "time_entry" in self.children else 0
        return int(round(parts + time))

    def _cost_rules(self, conn, wo_id, cfg: dict, effects: Effects, depth: int) -> None:
        for rule in self.spec.rules:
            when, do = rule.get("when") or {}, rule.get("do") or {}
            if "cost" not in when or not do.get("flag"):
                continue
            limit = int(cfg.get(when["cost"].get("over", "cost_limit"), 0))
            total = self.cost(conn, wo_id)
            flag = total > limit
            row = self._row(conn, self.wf_entity, wo_id)
            if row[do["flag"]] != flag:
                self._system_set(conn, self.wf_entity, wo_id, {do["flag"]: flag})
                self._audit(conn, "system", "rule.applied", self.wf_entity, wo_id,
                            before={do["flag"]: row[do["flag"]]},
                            after={do["flag"]: flag, "cost": total, "limit": limit, "rule": rule.get("name")})
                effects.rules.append(rule.get("name", "rule"))

    # -- moves ------------------------------------------------------------

    def move(self, conn, actor: str, roles: frozenset[str], granted: set[str],
             rid: uuid.UUID, move_name: str, values: dict, version: int) -> tuple[dict, Effects]:
        """Make one move. `values` are the move's own fields, already checked by the API."""
        wf = self.wf
        m = next((m for m in wf.moves if m.name == move_name), None)
        if m is None:
            raise MoveRefused(404, f"no move '{move_name}'")
        row = conn.execute(sql.SQL("SELECT * FROM {} WHERE id = %s FOR UPDATE").format(
            sql.Identifier(wf.entity)), (rid,)).fetchone()
        if row is None:
            raise MoveRefused(404, "not found")
        if row["version"] != version:
            raise MoveRefused(409, "the record changed since you read it; read it again")
        if row["status"] != m.src:
            raise MoveRefused(409, f"cannot {m.name} a {wf.entity} that is {row['status']}")
        if not ((m.who in roles or m.who == "system") and m.name in granted):
            raise MoveRefused(403, f"you may not {m.name}")
        fields = self.spec.entities[wf.entity]
        extra = set(values) - {n for n in m.needs if n in fields}
        if extra:
            raise MoveRefused(422, f"{m.name} does not take: {', '.join(sorted(extra))}")

        merged = {**row, **values}
        missing = []
        for need in m.needs:
            if need in fields:
                if merged.get(need) in (None, ""):
                    missing.append(need)
            else:
                child = next((e for e in self.children if need in (e + "s", e[:-1] + "ies" if e.endswith("y") else "")), None)
                if child and not conn.execute(
                        sql.SQL("SELECT 1 FROM {} WHERE {} = %s LIMIT 1").format(
                            sql.Identifier(child), sql.Identifier(self.children[child])), (rid,)).fetchone():
                    missing.append(need)
        if missing:
            raise MoveRefused(422, f"{m.name} needs: {', '.join(missing)}", missing)

        sets = {"status": m.dst, **values}
        assign = sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(k)) for k in sets)
        conn.execute(sql.SQL("UPDATE {} SET {}, updated_at = now(), updated_by = %s, version = version + 1 "
                             "WHERE id = %s").format(sql.Identifier(wf.entity), assign),
                     (*sets.values(), actor, rid))
        self._audit(conn, actor, f"{wf.entity}.moved", wf.entity, rid,
                    before={"status": m.src, **{k: self._j(row[k]) for k in values}},
                    after={"status": m.dst, "move": m.name, **{k: self._j(v) for k, v in values.items()}})

        effects = Effects()
        cfg = self.config(conn)
        self._clock(conn, rid, m.src, m.dst, cfg, effects)
        if values:
            self.after_change(conn, wf.entity, rid, set(values), effects=effects)
        return self._row(conn, wf.entity, rid), effects

    # -- due-by clock and timers -----------------------------------------

    def _clock(self, conn, rid, src: str, dst: str, cfg: dict, effects: Effects) -> None:
        cal = self.calendar(cfg)
        if dst in PAUSED_STATES:
            row = self._row(conn, self.wf_entity, rid)
            left = cal.between(now(), row["due_by"]) if row["due_by"] else 0
            conn.execute(
                "INSERT INTO sla_pauses (entity, entity_id, remaining_minutes) VALUES (%s, %s, %s) "
                "ON CONFLICT (entity, entity_id) DO UPDATE SET remaining_minutes = EXCLUDED.remaining_minutes, "
                "paused_at = now()", (self.wf_entity, rid, left))
            self.cancel_timers(conn, rid, effects, "paused")
        elif src in PAUSED_STATES:
            p = conn.execute("DELETE FROM sla_pauses WHERE entity = %s AND entity_id = %s RETURNING remaining_minutes",
                             (self.wf_entity, rid)).fetchone()
            if p is not None:
                row = self._row(conn, self.wf_entity, rid)
                due = cal.add(now(), p["remaining_minutes"])
                self._system_set(conn, self.wf_entity, rid, {"due_by": due})
                self._audit(conn, "system", "clock.resumed", self.wf_entity, rid,
                            before={"due_by": self._j(row["due_by"])},
                            after={"due_by": self._j(due), "working_minutes_left": p["remaining_minutes"]})
            self.schedule(conn, rid, cfg, effects)
        elif dst in STOPPED_STATES:
            self.cancel_timers(conn, rid, effects, "stopped")

    def cancel_timers(self, conn, rid, effects: Effects, why: str) -> None:
        n = conn.execute("UPDATE timers SET cancelled = true WHERE entity = %s AND entity_id = %s "
                         "AND done_at IS NULL AND NOT cancelled", (self.wf_entity, rid)).rowcount
        if n:
            effects.timers.append(f"cancelled {n} ({why})")

    def schedule(self, conn, rid, cfg: dict, effects: Effects) -> None:
        """Replace a job's pending timers with ones for its current due-by."""
        row = self._row(conn, self.wf_entity, rid)
        self.cancel_timers(conn, rid, Effects(), "rescheduled")
        if row["due_by"] is None or row["status"] in PAUSED_STATES | STOPPED_STATES:
            return
        cal = self.calendar(cfg)
        due = row["due_by"]
        plan = [
            ("remind_technician", cal.subtract(due, int(cfg.get("remind_before_minutes", 60)))),
            ("overdue_dispatcher", due),
            ("escalate_manager", cal.add(due, int(cfg.get("escalate_manager_after_minutes", 240)))),
        ]
        for kind, at in plan:
            conn.execute("INSERT INTO timers (entity, entity_id, kind, due_at) VALUES (%s, %s, %s, %s)",
                         (self.wf_entity, rid, kind, at))
        effects.timers.append(f"scheduled {len(plan)}")

    def run_due_timers(self, conn, at: dt.datetime | None = None) -> list[str]:
        """Fire every timer due by `at`. Safe to run from several schedulers at once."""
        at = at or now()
        fired = []
        timers = conn.execute(
            "SELECT * FROM timers WHERE due_at <= %s AND done_at IS NULL AND NOT cancelled "
            "ORDER BY due_at FOR UPDATE SKIP LOCKED", (at,)).fetchall()
        for t in timers:
            row = self._row(conn, t["entity"], t["entity_id"])
            done = True
            if row is not None and row["status"] not in PAUSED_STATES | STOPPED_STATES:
                label = f"{row['number']} \u201c{row['title']}\u201d"
                due = row["due_by"].isoformat(timespec="minutes") if row["due_by"] else "?"
                if t["kind"] == "remind_technician":
                    tech = conn.execute("SELECT \"user\" FROM technician WHERE id = %s",
                                        (row["technician"],)).fetchone() if row["technician"] else None
                    if tech:
                        self.notify(conn, f"{label} is due by {due}", user=tech["user"], rid=row["id"])
                elif t["kind"] == "overdue_dispatcher":
                    self.notify(conn, f"{label} is past its due-by ({due})", role="dispatcher", rid=row["id"])
                elif t["kind"] == "escalate_manager":
                    self.notify(conn, f"{label} is still open past its due-by ({due})", role="manager", rid=row["id"])
                self._audit(conn, "system", "timer.fired", t["entity"], t["entity_id"], after={"kind": t["kind"]})
                fired.append(f"{t['kind']} {row['number']}")
            if done:
                conn.execute("UPDATE timers SET done_at = now() WHERE id = %s", (t["id"],))
        return fired

    def notify(self, conn, message: str, user: str | None = None, role: str | None = None, rid=None) -> None:
        """An in-app notification plus an email waiting in the outbox, in the same transaction."""
        n = conn.execute(
            "INSERT INTO notifications (to_user, to_role, entity, entity_id, message) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id", (user, role, self.wf_entity, rid, message)).fetchone()
        conn.execute("INSERT INTO email_outbox (notification_id) VALUES (%s)", (n["id"],))
