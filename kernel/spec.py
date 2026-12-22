"""Loads template specs and checks them. A spec that fails any check is refused whole.

Several template files load together (load_all): their records, workflows, rules,
roles and screens are combined, and checked as one, so one template's rules may
name another's records. Names may not clash across templates, move names included.

Checks:
- every field has a known type, and choices and refs are complete
- every ref points at an entity in the spec, or at a built-in (user)
- the workflow's states, moves, roles and move requirements all exist
- every state can be reached from the initial state
- roles name only entities, scopes and moves that exist
- rules name fields that exist, and no rule can trigger itself in a loop
- formulas (kernel/formula.py) use names that exist, mix no kinds and never depend on themselves
- screens name roles, entities, fields, moves and reports that exist
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import formula

FIELD_TYPES = {
    "text", "long_text", "number", "money", "date", "datetime", "bool",
    "choice", "ref", "auto", "file", "list",
}
BUILTIN_REFS = {"user"}  # Keycloak user id; not a table
SYSTEM_FIELDS = {"id", "created_at", "created_by", "updated_at", "updated_by", "version", "status"}
READ_SCOPES = {"all"}
MINE = "mine."   # read scope mine.<field>: records whose <field> is the caller (see person_user_field)
ROLE_KEYS = {"read", "create", "update", "move", "share"}   # share: roles to share saved views with
NAME = r"^[a-z][a-z0-9_]{0,40}$"
# What a rule may set a field to: now plus a duration setting's value for that field's choice.
TIME_FROM_NOW = re.compile(r"^now \+ (\w+)\((\w+)\)$")


# A rule's request_approval, and what its title and details may mention as {word}.
REQUEST_KEYS = {"entity", "state", "unless", "kind", "asked_by", "title", "details"}
REQUEST_WORDS = {"record", "number", "total", "limit"}
RECORD_WORDS = {"record", "number", "status"}


def fill(text: str, words: dict[str, str]) -> str:
    """Put words in place of their {name}, in one pass, so braces in a word stay as they are."""
    return re.sub(r"\{(\w+)\}", lambda m: words.get(m.group(1), m.group(0)), text)


def _check_words(label: str, text, allowed: set[str], problems: list[str]) -> None:
    """Wording in a spec is text, and may use only these {words}."""
    if text is None:
        return
    if not isinstance(text, str):
        problems.append(f"{label}: must be text")
        return
    for word in sorted(set(re.findall(r"\{(\w+)\}", text)) - allowed):
        problems.append(f"{label} uses unknown word '{{{word}}}'")


class SpecError(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("spec refused:\n  - " + "\n  - ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Field:
    name: str
    type: str
    required: bool = False
    unique: bool = False
    computed: bool = False
    default: object = None
    of: tuple[str, ...] = ()
    to: str | None = None
    prefix: str | None = None
    self_: bool = False                # a user field always set to whoever writes the record
    differs_from: str | None = None    # must not equal that field (no standing in for yourself)
    not_before: str | None = None      # a date that may not be before that one
    internal: tuple[str, ...] = ()     # choices only the system sets, e.g. work_order_cost
    formula: str | None = None         # worked out from other values; such a field is always computed


@dataclass(frozen=True)
class StandIns:
    """Records of `entity` lend `role` from the person in `for_` to the person in `by`, from..until."""
    entity: str
    role: str
    for_: str
    by: str
    start: str
    until: str


MOVE_KEYS = {"name", "from", "to", "who", "needs", "label", "not_by", "guard", "unless_open", "check"}


@dataclass(frozen=True)
class Move:
    name: str
    src: str
    dst: str
    who: str
    needs: tuple[str, ...] = ()
    label: str | None = None
    not_by: str | None = None          # a user field: that person may not make this move
    guard: dict | None = None          # {field, at_most|over: tenant setting, per?: choice field}: only when it holds
    unless_open: dict | None = None    # {entity, states}: refused while a linked record is in those states
    checks: tuple[dict, ...] = ()      # [{formula, says}]: refused, saying so, unless every formula holds
    entity: str = ""                   # the workflow's entity, filled in when built


@dataclass(frozen=True)
class Workflow:
    entity: str
    states: tuple[str, ...]
    initial: str
    moves: tuple[Move, ...]


SETTING_TYPES = {"money", "duration"}
SETTING_KEYS = {"type", "about", "default", "per", "after", "partial"}
KERNEL_SETTINGS = {"working_hours"}   # the kernel's own; templates may not declare these


@dataclass(frozen=True)
class Setting:
    """A per-tenant setting a template declares. Money is stored in minor units, durations in
    working minutes. With `per: entity.field` the value is one amount per choice of that field;
    `partial` allows only some choices (the rest fall back to whatever the template says)."""
    name: str
    type: str
    about: str
    default: object = None
    per: str | None = None
    after: str | None = None      # must be longer than this other duration setting
    partial: bool = False


@dataclass(frozen=True)
class ClockTimer:
    """One message about a clock: `before` or `after` (duration settings) its time, or at it."""
    name: str                     # stored as the timer's kind
    role: str                     # who is told, and whose screen the email links to
    says: str                     # follows the record's label; {due} is the clock's time
    before: str | None = None
    after: str | None = None
    person: str | None = None     # tell only the person in this field, not the whole role


@dataclass(frozen=True)
class Clock:
    """A time a record must be finished by, held in `field` and set by a rule. In the paused
    states the working time left is kept; in the stopped states the clock no longer matters."""
    entity: str
    field: str
    paused: frozenset[str]
    stopped: frozenset[str]
    timers: tuple[ClockTimer, ...]

    @property
    def idle(self) -> frozenset[str]:
        return self.paused | self.stopped


@dataclass
class Spec:
    template: str                      # every loaded template's name, joined with +
    version: str
    entities: dict[str, dict[str, Field]]
    workflows: dict[str, Workflow]     # entity -> its workflow
    rules: list[dict]
    roles: dict[str, dict[str, list[str]]]
    events: list[str]
    forms: dict[str, dict] = field(default_factory=dict)
    stand_ins: StandIns | None = None
    # Waiting too long in a state: [{entity, in: [states], remind: role, after: setting,
    #                                escalate: role, then: setting}], times in working minutes
    deadlines: list[dict] = field(default_factory=list)
    settings: dict[str, Setting] = field(default_factory=dict)
    clocks: dict[str, Clock] = field(default_factory=dict)     # entity -> its clock
    # Totals over child records: {entity: {name: [{from, multiply: [fields], hours_between?: [a, b]}]}}.
    # A cost rule on an entity uses its `cost` rollup.
    rollups: dict[str, dict[str, list[dict]]] = field(default_factory=dict)
    # Reports the templates ship as code (kernel/reports.py): {name: {column: a type in REPORT_TYPES,
    # or entity.field to show it like that field}}
    reports: dict[str, dict[str, str]] = field(default_factory=dict)
    # How a report is drawn above its table: {name: {kind: bar or line, by: column, value: column}}
    charts: dict[str, dict[str, str]] = field(default_factory=dict)
    # Every formula, ready to use, by entity, the kind it gives and its text; see field_formula and condition
    formulas: dict[tuple[str, str, str], formula.Formula] = field(default_factory=dict)
    # Calculated fields as (entity, field), each after everything it is worked out from
    calculated: list[tuple[str, str]] = field(default_factory=list)
    title: str = ""                    # what the screens call the app: the first loaded template's title
    source: str = field(repr=False, default="")

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.source.encode()).hexdigest()[:16]

    @property
    def moves(self) -> dict[str, Move]:
        """Every move by name; names are unique across templates."""
        return {m.name: m for wf in self.workflows.values() for m in wf.moves}

    def workflow_of(self, entity: str) -> Workflow | None:
        return self.workflows.get(entity)


def load(path: str | Path) -> Spec:
    return parse(Path(path).read_text())


def load_all(paths) -> Spec:
    return parse_many([Path(p).read_text() for p in paths])


def parse(text: str) -> Spec:
    return parse_many([text])


def parse_many(texts: list[str]) -> Spec:
    raws = []
    for text in texts:
        try:
            raw = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise SpecError([f"not valid YAML: {e}"])
        if not isinstance(raw, dict):
            raise SpecError(["spec must be a mapping"])
        raws.append(raw)

    problems: list[str] = []
    spec = _build(_combine(raws, problems), problems)
    if not problems:
        _check(spec, problems)
    if problems:
        raise SpecError(list(dict.fromkeys(problems)))
    spec.source = "\n---\n".join(texts)
    return spec


def _combine(raws: list[dict], problems: list[str]) -> dict:
    """Merge template files into one raw spec; a name defined twice is a problem."""
    if len(raws) == 1:
        raw = dict(raws[0])
        raw["workflows"] = [raw["workflow"]] if raw.get("workflow") else []
        raw["clocks"] = [raw["clock"]] if raw.get("clock") else []
        _default_rule_entity(raw)
        return raw
    out: dict = {"template": "+".join(str(r.get("template", "")) for r in raws),
                 "version": "+".join(str(r.get("version", "")) for r in raws),
                 "entities": {}, "workflows": [], "clocks": [], "rules": [], "roles": {}, "events": [], "forms": {}}
    out["title"] = next((r["title"] for r in raws if r.get("title")), None)
    for raw in raws:
        for key in ("template", "version", "entities"):
            if key not in raw:
                problems.append(f"missing top-level '{key}'")
        _default_rule_entity(raw)
        for name, sums in (raw.get("rollups") or {}).items():
            out.setdefault("rollups", {})
            for total, terms in (sums or {}).items() if isinstance(sums, dict) else ():
                if total in out["rollups"].setdefault(name, {}):
                    problems.append(f"rollup '{name}.{total}' is defined in two templates")
                out["rollups"][name][total] = terms
        for key in ("entities", "forms", "settings", "reports"):
            out.setdefault(key, {})
            for name, value in (raw.get(key) or {}).items():
                if name in out[key]:
                    what = {"forms": "form", "settings": "setting", "reports": "report"}.get(key, "entity")
                    problems.append(f"{what} '{name}' is defined in two templates")
                out[key][name] = value
        if raw.get("workflow"):
            out["workflows"].append(raw["workflow"])
        if raw.get("clock"):
            out["clocks"].append(raw["clock"])
        if raw.get("stand_ins"):
            if out.get("stand_ins"):
                problems.append("stand_ins is defined in two templates")
            out["stand_ins"] = raw["stand_ins"]
        out.setdefault("deadlines", [])
        out["deadlines"] += list(raw.get("deadlines") or [])
        out["rules"] += list(raw.get("rules") or [])
        out["events"] += list(raw.get("events") or [])
        for role, grants in (raw.get("roles") or {}).items():
            merged = out["roles"].setdefault(role, {})
            for k, items in (grants or {}).items() if isinstance(grants, dict) else ():
                merged[k] = list(dict.fromkeys([*merged.get(k, []), *(items or [])]))
    return out


def _default_rule_entity(raw: dict) -> None:
    """A rule without 'entity' watches its own template's workflow entity."""
    default = (raw.get("workflow") or {}).get("entity")
    for rule in raw.get("rules") or []:
        if isinstance(rule, dict) and isinstance(rule.get("when"), dict) and default:
            rule["when"].setdefault("entity", default)


# -- building ---------------------------------------------------------------

def _build(raw: dict, problems: list[str]) -> Spec:
    import re

    for key in ("template", "version", "entities"):
        if key not in raw:
            problems.append(f"missing top-level '{key}'")

    entities: dict[str, dict[str, Field]] = {}
    for ename, fields in (raw.get("entities") or {}).items():
        if not re.match(NAME, str(ename)):
            problems.append(f"entity name '{ename}' must be lowercase letters, digits and _")
            continue
        if not isinstance(fields, dict) or not fields:
            problems.append(f"entity '{ename}' has no fields")
            continue
        entities[ename] = {}
        for fname, fdef in fields.items():
            where = f"{ename}.{fname}"
            if not re.match(NAME, str(fname)):
                problems.append(f"field name '{where}' must be lowercase letters, digits and _")
                continue
            if fname in SYSTEM_FIELDS:
                problems.append(f"field '{where}' uses a name the platform reserves")
                continue
            if not isinstance(fdef, dict) or "type" not in fdef:
                problems.append(f"field '{where}' needs a type")
                continue
            unknown = set(fdef) - {"type", "required", "unique", "computed", "default", "of", "to", "prefix",
                                   "self", "differs_from", "not_before", "internal", "formula"}
            if unknown:
                problems.append(f"field '{where}' has unknown keys: {', '.join(sorted(unknown))}")
            entities[ename][fname] = Field(
                name=fname,
                type=fdef["type"],
                required=bool(fdef.get("required", False)),
                unique=bool(fdef.get("unique", False)),
                computed=bool(fdef.get("computed", False)) or fdef.get("formula") is not None,
                default=fdef.get("default"),
                of=tuple(fdef.get("of") or ()),
                to=fdef.get("to"),
                prefix=fdef.get("prefix"),
                self_=bool(fdef.get("self", False)),
                differs_from=fdef.get("differs_from"),
                not_before=fdef.get("not_before"),
                internal=tuple(fdef.get("internal") or ()),
                formula=None if fdef.get("formula") is None else str(fdef["formula"]),
            )

    workflows: dict[str, Workflow] = {}
    for wf in raw.get("workflows") or []:
        entity = wf.get("entity", "")
        moves = []
        for i, m in enumerate(wf.get("moves") or []):
            missing = {"name", "from", "to", "who"} - set(m)
            if missing:
                problems.append(f"{entity} move {i + 1} is missing {', '.join(sorted(missing))}")
                continue
            unknown = set(m) - MOVE_KEYS
            if unknown:
                problems.append(f"move '{m['name']}' has unknown keys: {', '.join(sorted(unknown))}")
            moves.append(Move(m["name"], m["from"], m["to"], m["who"], tuple(m.get("needs") or ()),
                              label=m.get("label"), not_by=m.get("not_by"), guard=m.get("guard"),
                              unless_open=m.get("unless_open"), entity=entity,
                              checks=_build_checks(m, problems)))
        if entity in workflows:
            problems.append(f"entity '{entity}' has two workflows")
        workflows[entity] = Workflow(
            entity=entity,
            states=tuple(wf.get("states") or ()),
            initial=wf.get("initial", ""),
            moves=tuple(moves),
        )

    return Spec(
        template=str(raw.get("template", "")),
        version=str(raw.get("version", "")),
        entities=entities,
        workflows=workflows,
        rules=list(raw.get("rules") or []),
        roles=dict(raw.get("roles") or {}),
        events=list(raw.get("events") or []),
        forms=dict(raw.get("forms") or {}),
        stand_ins=_build_stand_ins(raw.get("stand_ins"), problems),
        deadlines=list(raw.get("deadlines") or []),
        settings=_build_settings(raw.get("settings"), problems),
        rollups=dict(raw.get("rollups") or {}),
        clocks=_build_clocks(raw.get("clocks") or [], problems),
        reports=_build_reports(raw.get("reports"), problems),
        charts={n: r["chart"] for n, r in (raw.get("reports") or {}).items() if isinstance(r, dict) and r.get("chart")},
        title=str(raw.get("title") or raw.get("template", "")),
    )


def _build_reports(d, problems: list[str]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for name, r in (d or {}).items():
        if not re.match(NAME, str(name)) or not isinstance(r, dict) or set(r) - {"chart"} != {"columns"} \
                or not isinstance(r["columns"], dict) or not r["columns"]:
            problems.append(f"report '{name}': takes columns, a mapping of name to type, and optionally chart")
            continue
        out[name] = {str(c): str(t) for c, t in r["columns"].items()}
    return out


CLOCK_KEYS = {"entity", "field", "paused", "stopped", "timers"}
CLOCK_TIMER_KEYS = {"name", "role", "says", "before", "after", "person"}


def _build_clocks(raws: list, problems: list[str]) -> dict[str, Clock]:
    out: dict[str, Clock] = {}
    for c in raws:
        if not isinstance(c, dict) or set(c) - CLOCK_KEYS or not {"entity", "field"} <= set(c) \
                or any(not isinstance(c.get(k) or [], list) for k in ("paused", "stopped", "timers")):
            problems.append("clock: takes entity and field, and optionally lists of paused, stopped and timers")
            continue
        timers = []
        for i, t in enumerate(c.get("timers") or []):
            if not isinstance(t, dict) or set(t) - CLOCK_TIMER_KEYS or not {"name", "role", "says"} <= set(t):
                problems.append(f"clock timer {i + 1}: takes name, role and says, and optionally "
                                "before or after, and person")
                continue
            timers.append(ClockTimer(**t))
        if c["entity"] in out:
            problems.append(f"entity '{c['entity']}' has two clocks")
        out[c["entity"]] = Clock(c["entity"], c["field"], frozenset(c.get("paused") or ()),
                                 frozenset(c.get("stopped") or ()), tuple(timers))
    return out


def _build_settings(d, problems: list[str]) -> dict[str, Setting]:
    out: dict[str, Setting] = {}
    if d is None:
        return out
    if not isinstance(d, dict):
        problems.append("settings must be a mapping of name to definition")
        return out
    for name, s in d.items():
        if not isinstance(s, dict) or not {"type", "about"} <= set(s) or set(s) - SETTING_KEYS:
            problems.append(f"setting '{name}': takes type and about, and optionally "
                            "default, per, after, partial")
            continue
        out[name] = Setting(name, s["type"], str(s["about"]), s.get("default"), s.get("per"),
                            s.get("after"), bool(s.get("partial", False)))
    return out


def _build_checks(m: dict, problems: list[str]) -> tuple[dict, ...]:
    """A move's `check`: one {formula, says}, or a list of them."""
    d = m.get("check")
    items = d if isinstance(d, list) else [] if d is None else [d]
    for c in items:
        if not isinstance(c, dict) or set(c) != {"formula", "says"}:
            problems.append(f"move '{m['name']}': check takes formula and says")
            return ()
    return tuple(items)


def _build_stand_ins(d, problems: list[str]) -> StandIns | None:
    if not d:
        return None
    keys = {"entity", "role", "for", "by", "from", "until"}
    if not isinstance(d, dict) or set(d) != keys:
        problems.append(f"stand_ins takes exactly: {', '.join(sorted(keys))}")
        return None
    return StandIns(d["entity"], d["role"], d["for"], d["by"], d["from"], d["until"])


# -- checking ---------------------------------------------------------------

def _check(spec: Spec, problems: list[str]) -> None:
    _check_fields(spec, problems)
    _check_stand_ins(spec, problems)
    _check_settings(spec, problems)
    _check_rollups(spec, problems)
    _check_deadlines(spec, problems)
    _check_clocks(spec, problems)
    _check_workflow(spec, problems)
    _check_roles(spec, problems)
    _check_formulas(spec, problems)
    _check_rules(spec, problems)
    _check_reports(spec, problems)
    _check_forms(spec, problems)


def _check_fields(spec: Spec, problems: list[str]) -> None:
    for ename, fields in spec.entities.items():
        for f in fields.values():
            where = f"{ename}.{f.name}"
            if f.type not in FIELD_TYPES:
                problems.append(f"field '{where}' has unknown type '{f.type}'")
            if f.type == "choice":
                if not f.of:
                    problems.append(f"choice field '{where}' needs 'of'")
                elif f.default is not None and f.default not in f.of:
                    problems.append(f"choice field '{where}' default '{f.default}' is not one of its choices")
            if f.type == "ref":
                if not f.to:
                    problems.append(f"ref field '{where}' needs 'to'")
                elif f.to not in spec.entities and f.to not in BUILTIN_REFS:
                    problems.append(f"ref field '{where}' points at unknown entity '{f.to}'")
            if f.type == "file" and f.name == "history":
                problems.append(f"file field '{where}': the name is taken by the record's history")
            if f.type == "auto" and not f.prefix:
                problems.append(f"auto field '{where}' needs a 'prefix'")
            if f.type != "ref" and f.to:
                problems.append(f"field '{where}' has 'to' but is not a ref")
            if f.internal and not set(f.internal) <= set(f.of):
                problems.append(f"field '{where}': internal values must be among its choices")
            if f.self_ and not (f.type == "ref" and f.to == "user"):
                problems.append(f"field '{where}': only a user field can be 'self'")
            if f.differs_from is not None:
                other = fields.get(f.differs_from)
                if other is None or (other.type, other.to) != (f.type, f.to):
                    problems.append(f"field '{where}': differs_from must name a field of the same kind")
            if f.not_before is not None:
                other = fields.get(f.not_before)
                if f.type not in ("date", "datetime") or other is None or other.type != f.type:
                    problems.append(f"field '{where}': not_before must name another {f.type} field")


def _check_stand_ins(spec: Spec, problems: list[str]) -> None:
    s = spec.stand_ins
    if s is None:
        return
    fields = spec.entities.get(s.entity)
    if fields is None:
        problems.append(f"stand_ins: unknown entity '{s.entity}'")
        return
    if s.role not in spec.roles:
        problems.append(f"stand_ins: unknown role '{s.role}'")
    for key in (s.for_, s.by):
        if key not in fields or (fields[key].type, fields[key].to) != ("ref", "user"):
            problems.append(f"stand_ins: '{key}' must be a user field of {s.entity}")
    for key in (s.start, s.until):
        if key not in fields or fields[key].type != "date":
            problems.append(f"stand_ins: '{key}' must be a date field of {s.entity}")
    if s.for_ in fields and not fields[s.for_].self_:
        problems.append(f"stand_ins: '{s.for_}' must be 'self', so nobody names a stand-in for someone else")


def per_choices(spec: Spec, s: Setting) -> list[str] | None:
    """The choices a per-setting has one value for, or None if `per` names no choice field."""
    entity, _, fname = (s.per or "").partition(".")
    f = spec.entities.get(entity, {}).get(fname)
    if f is None or f.type != "choice":
        return None
    return [c for c in f.of if c not in f.internal]


def _check_settings(spec: Spec, problems: list[str]) -> None:
    for name, s in spec.settings.items():
        label = f"setting '{name}'"
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or name in KERNEL_SETTINGS:
            problems.append(f"{label}: not a usable name (lower case, digits, _; not {', '.join(KERNEL_SETTINGS)})")
        if s.type not in SETTING_TYPES:
            problems.append(f"{label}: type must be one of {', '.join(sorted(SETTING_TYPES))}")
            continue
        if s.after is not None:
            other = spec.settings.get(s.after)
            if other is None or other.type != "duration" or s.type != "duration" or other.per or s.per:
                problems.append(f"{label}: 'after' needs two plain duration settings")
        if s.per is not None:
            choices = per_choices(spec, s)
            if choices is None:
                problems.append(f"{label}: per must be entity.field naming a choice field")
                continue
            default = s.default if s.default is not None else {}
            if not isinstance(default, dict) or set(default) - set(choices):
                problems.append(f"{label}: default must map some of {', '.join(choices)} to values")
            elif not s.partial and set(default) != set(choices):
                problems.append(f"{label}: default needs a value for each of {', '.join(choices)} "
                                "(or partial: true)")
        elif s.partial:
            problems.append(f"{label}: partial only goes with per")
        elif s.default is None:
            problems.append(f"{label}: needs a default")
        else:
            try:
                parse_setting_value(s, s.default)
            except ValueError as e:
                problems.append(f"{label}: default: {e}")
        for v in (s.default.values() if isinstance(s.default, dict) else []):
            try:
                parse_setting_value(s, v)
            except ValueError as e:
                problems.append(f"{label}: default: {e}")


def parse_setting_value(s: Setting, value, day_minutes: int = 480) -> int:
    """One value of a setting, as stored: money in minor units, durations in working minutes."""
    from .tenant_settings import parse_duration, parse_money
    text = str(value)
    return parse_money(text, s.name) if s.type == "money" else parse_duration(text, day_minutes)


def setting_defaults(spec: Spec, day_minutes: int = 480) -> dict[str, object]:
    """Stored defaults of every declared setting; a 1d default is one working day."""
    out: dict[str, object] = {}
    for name, s in spec.settings.items():
        if s.per is not None:
            out[name] = {k: parse_setting_value(s, v, day_minutes) for k, v in (s.default or {}).items()}
        else:
            out[name] = parse_setting_value(s, s.default, day_minutes)
    return out


def _uses_setting(spec: Spec, label: str, name, kind: str, problems: list[str]) -> None:
    s = spec.settings.get(name) if isinstance(name, str) else None
    if s is None or s.type != kind or s.per is not None:
        problems.append(f"{label}: '{name}' is not a declared {kind} setting")


ROLLUP_KEYS = {"from", "multiply", "hours_between"}


def child_ref(spec: Spec, child: str, parent: str) -> str | None:
    """The field by which `child` records point at `parent` records, if exactly one."""
    refs = [f.name for f in spec.entities.get(child, {}).values() if f.type == "ref" and f.to == parent]
    return refs[0] if len(refs) == 1 else None


def _check_rollups(spec: Spec, problems: list[str]) -> None:
    if not isinstance(spec.rollups, dict):
        problems.append("rollups must map an entity to its totals")
        return
    for entity, totals in spec.rollups.items():
        if entity not in spec.entities or not isinstance(totals, dict):
            problems.append(f"rollups: '{entity}' is not an entity with a mapping of totals")
            continue
        for name, terms in totals.items():
            label = f"rollup '{entity}.{name}'"
            if not isinstance(terms, list) or not terms:
                problems.append(f"{label}: needs a list of sums")
                continue
            for t in terms:
                if not isinstance(t, dict) or set(t) - ROLLUP_KEYS or "from" not in t or not t.get("multiply"):
                    problems.append(f"{label}: each sum takes from and multiply, and optionally hours_between")
                    continue
                child = t["from"]
                if child_ref(spec, child, entity) is None:
                    problems.append(f"{label}: '{child}' has no single field pointing at {entity}")
                    continue
                fields = spec.entities[child]
                for n in t["multiply"]:
                    if n not in fields or fields[n].type not in ("number", "money"):
                        problems.append(f"{label}: '{child}.{n}' is not a number or money field")
                hb = t.get("hours_between")
                if hb is not None and (not isinstance(hb, list) or len(hb) != 2
                                       or any(n not in fields or fields[n].type != "datetime" for n in hb)):
                    problems.append(f"{label}: hours_between takes two datetime fields of {child}")
    for i, rule in enumerate(spec.rules):
        when = rule.get("when") if isinstance(rule, dict) else None
        if isinstance(when, dict) and "cost" in when and "cost" not in spec.rollups.get(when.get("entity"), {}):
            problems.append(f"rule {rule.get('name', i + 1)}: a cost condition needs a 'cost' rollup "
                            f"on {when.get('entity')}")


DEADLINE_KEYS = {"entity", "in", "remind", "after", "escalate", "then", "remind_says", "escalate_says"}


def _check_deadlines(spec: Spec, problems: list[str]) -> None:
    for i, d in enumerate(spec.deadlines):
        label = f"deadline {i + 1}"
        if not isinstance(d, dict) or set(d) - DEADLINE_KEYS or not {"entity", "in", "remind", "after"} <= set(d):
            problems.append(f"{label}: takes entity, in, remind, after, and optionally escalate and then, "
                            "remind_says and escalate_says")
            continue
        wf = spec.workflows.get(d["entity"])
        if wf is None:
            problems.append(f"{label}: '{d['entity']}' has no workflow")
            continue
        for s in d["in"] or []:
            if s not in wf.states:
                problems.append(f"{label}: unknown state '{s}'")
        for key in ("remind", "escalate"):
            if key in d and d[key] not in spec.roles:
                problems.append(f"{label}: {key} names unknown role '{d[key]}'")
        for key in ("remind_says", "escalate_says"):
            _check_words(f"{label}: {key}", d.get(key), set(), problems)
        if ("escalate" in d) != ("then" in d):
            problems.append(f"{label}: escalate and then go together")
        for key in ("after", "then"):
            if key in d:
                _uses_setting(spec, label, d[key], "duration", problems)


def _check_clocks(spec: Spec, problems: list[str]) -> None:
    for c in spec.clocks.values():
        wf, fields = spec.workflows.get(c.entity), spec.entities.get(c.entity)
        if wf is None or fields is None:
            problems.append(f"clock: '{c.entity}' has no workflow")
            continue
        label = f"clock on {c.entity}"
        if c.field not in fields or fields[c.field].type != "datetime":
            problems.append(f"{label}: '{c.field}' is not a datetime field")
        for s in sorted(c.idle - set(wf.states)):
            problems.append(f"{label}: unknown state '{s}'")
        for s in sorted(c.paused & c.stopped):
            problems.append(f"{label}: state '{s}' is both paused and stopped")
        names = [t.name for t in c.timers]
        for t in c.timers:
            where = f"{label}, timer '{t.name}'"
            if not re.match(NAME, str(t.name)):
                problems.append(f"{where}: the name must be lowercase letters, digits and _")
            if names.count(t.name) > 1:
                problems.append(f"{where}: the name is used twice")
            _check_words(f"{where}: says", t.says, {"due"}, problems)
            if t.role not in spec.roles:
                problems.append(f"{where}: unknown role '{t.role}'")
            if t.before is not None and t.after is not None:
                problems.append(f"{where}: takes before or after, not both")
            for key in (t.before, t.after):
                if key is not None:
                    _uses_setting(spec, where, key, "duration", problems)
            if t.person is not None and mine_target(spec, c.entity, t.person) is None:
                problems.append(f"{where}: '{t.person}' holds neither a sign-in nor a person record")


def _check_workflow(spec: Spec, problems: list[str]) -> None:
    names = [m.name for wf in spec.workflows.values() for m in wf.moves]
    for n in dict.fromkeys(n for n in names if names.count(n) > 1):
        problems.append(f"move name '{n}' is used twice; move names are unique across templates")
    for wf in spec.workflows.values():
        _check_one_workflow(spec, wf, problems)


def _check_one_workflow(spec: Spec, wf: Workflow, problems: list[str]) -> None:
    if wf.entity not in spec.entities:
        problems.append(f"workflow entity '{wf.entity}' is not an entity")
        return
    if len(set(wf.states)) != len(wf.states):
        problems.append("workflow has a state listed twice")
    states = set(wf.states)
    if wf.initial not in states:
        problems.append(f"workflow initial state '{wf.initial}' is not a state")

    fields = spec.entities[wf.entity]
    for m in wf.moves:
        if m.not_by is not None and not (m.not_by in fields and fields[m.not_by].type == "ref"
                                         and fields[m.not_by].to == "user"):
            problems.append(f"move '{m.name}': not_by '{m.not_by}' must be a user field of {wf.entity}")
        if m.guard is not None:
            g = m.guard
            if not isinstance(g, dict) or g.get("field") not in fields or len(set(g) & {"at_most", "over"}) != 1 \
                    or set(g) - {"field", "at_most", "over", "per", "says"}:
                problems.append(f"move '{m.name}': guard takes a field of {wf.entity} and one of at_most or over")
            elif fields[g["field"]].type not in ("money", "number"):
                problems.append(f"move '{m.name}': guard field '{g['field']}' must be money or a number")
            elif "per" in g and (g["per"] not in fields or fields[g["per"]].type != "choice"):
                problems.append(f"move '{m.name}': guard 'per' must name a choice field of {wf.entity}")
            else:
                key = g.get("at_most") or g.get("over")
                _check_words(f"move '{m.name}': guard says", g.get("says"), {"limit"}, problems)
                _uses_setting(spec, f"move '{m.name}'", key, "money", problems)
                if "per" in g:
                    by = spec.settings.get(f"{key}_by_{g['per']}")
                    if by is None or by.type != "money" or by.per != f"{wf.entity}.{g['per']}":
                        problems.append(f"move '{m.name}': guard per {g['per']} needs a money setting "
                                        f"'{key}_by_{g['per']}' with per: {wf.entity}.{g['per']}")
        if m.unless_open is not None:
            u = m.unless_open
            other = spec.workflows.get(u.get("entity")) if isinstance(u, dict) else None
            if other is None:
                problems.append(f"move '{m.name}': unless_open names no workflow entity")
            else:
                _check_words(f"move '{m.name}': unless_open says", u.get("says"), RECORD_WORDS, problems)
                for s in u.get("states") or ():
                    if s not in other.states:
                        problems.append(f"move '{m.name}': unless_open names unknown state '{s}'")
                if not {"subject_type", "subject_id"} <= set(spec.entities[other.entity]):
                    problems.append(f"move '{m.name}': {other.entity} needs subject_type and subject_id fields")
        for s in (m.src, m.dst):
            if s not in states:
                problems.append(f"move '{m.name}' uses unknown state '{s}'")
        if m.who != "system" and m.who not in spec.roles:
            problems.append(f"move '{m.name}' is made by unknown role '{m.who}'")
        for need in m.needs:
            if need in fields:
                continue
            if _related_entity(spec, wf.entity, need):
                continue
            problems.append(
                f"move '{m.name}' needs '{need}', which is neither a field of "
                f"{wf.entity} nor a related record list"
            )

    # Every state must be reachable from the initial one.
    reached, frontier = {wf.initial}, [wf.initial]
    while frontier:
        s = frontier.pop()
        for m in wf.moves:
            if m.src == s and m.dst not in reached:
                reached.add(m.dst)
                frontier.append(m.dst)
    for s in wf.states:
        if s not in reached:
            problems.append(f"state '{s}' cannot be reached from '{wf.initial}'")


def _related_entity(spec: Spec, entity: str, need: str) -> str | None:
    """'time_entries' -> 'time_entry' when time_entry has a ref to entity."""
    for candidate in (need[:-3] + "y" if need.endswith("ies") else None, need[:-1] if need.endswith("s") else None):
        if candidate and candidate in spec.entities:
            if any(f.type == "ref" and f.to == entity for f in spec.entities[candidate].values()):
                return candidate
    return None


def _check_roles(spec: Spec, problems: list[str]) -> None:
    moves = set(spec.moves)
    if "admin" in spec.roles:
        problems.append("role 'admin' is the kernel's own (kernel/admin.py); give the template's role another name")
    for role, grants in spec.roles.items():
        if not isinstance(grants, dict):
            problems.append(f"role '{role}' must be a mapping")
            continue
        for key, items in grants.items():
            if key not in ROLE_KEYS:
                problems.append(f"role '{role}' has unknown permission '{key}'")
                continue
            for item in items or []:
                if key == "move":
                    ok = item in moves
                elif key == "read" and isinstance(item, str) and item.startswith(MINE):
                    ok = any(mine_target(spec, e, item[len(MINE):]) for e in spec.workflows)
                    if not ok:
                        problems.append(f"role '{role}' read {item}: no workflow record has a field "
                                        f"'{item[len(MINE):]}' holding a sign-in or a person record")
                        continue
                elif key == "read":
                    ok = item in spec.entities or item in READ_SCOPES
                elif key == "share":
                    ok = item in spec.roles
                else:
                    ok = item in spec.entities
                if not ok:
                    problems.append(f"role '{role}' {key} names unknown '{item}'")


def name_field(spec: Spec, entity: str) -> str | None:
    """The field that says what a record is, in words: title or name, else its first required text."""
    fields = spec.entities.get(entity, {})
    return next((n for n in ("title", "name") if n in fields),
                next((f.name for f in fields.values() if f.type == "text" and f.required), None))


def person_user_field(spec: Spec, entity: str) -> str | None:
    """A person record links one sign-in to one record (e.g. technician.user): the name of
    that unique ref-to-user field, or None if the entity is not a person record."""
    for f in spec.entities.get(entity, {}).values():
        if f.type == "ref" and f.to == "user" and f.unique:
            return f.name
    return None


def mine_target(spec: Spec, entity: str, field_name: str) -> str | None:
    """For scope mine.<field> on entity: 'user' if the field holds a sign-in, the person
    entity if it points at a person record, else None."""
    f = spec.entities.get(entity, {}).get(field_name)
    if f is None or f.type != "ref":
        return None
    if f.to == "user":
        return "user"
    return f.to if person_user_field(spec, f.to) else None


# -- formulas ---------------------------------------------------------------

def formula_names(spec: Spec, entity: str) -> dict[str, formula.Name]:
    """What a formula on this entity may name: its fields and rollups, and the settings."""
    fields = spec.entities[entity]
    out = {n: formula.Name("field", formula.KIND_OF_FIELD[f.type], frozenset(f.of) if f.type == "choice" else None)
           for n, f in fields.items() if f.type in formula.KIND_OF_FIELD}
    out["created_at"] = formula.Name("field", "datetime")
    if entity in spec.workflows:
        out["status"] = formula.Name("field", "text", frozenset(spec.workflows[entity].states))
    others = {n: _rollup_name(spec, terms) for n, terms in spec.rollups.get(entity, {}).items()}
    for n, s in spec.settings.items():
        if s.per is None or s.per.partition(".")[0] == entity:
            name = formula.Name("setting", s.type, per=s.per)
            others[n] = formula.Name("clash", s.type) if n in others else name
    for n, name in others.items():
        out[n] = formula.Name("clash", name.kind) if n in out else name
    return out


def _rollup_name(spec: Spec, terms: list[dict]) -> formula.Name:
    """A total is an amount if each of its sums multiplies exactly one amount, a number if none does."""
    amounts = {sum(spec.entities[t["from"]][n].type == "money" for n in t["multiply"]) for t in terms}
    if amounts not in ({0}, {1}):
        return formula.Name("unclear", "number")
    return formula.Name("rollup", "money" if amounts == {1} else "number")


def field_formula(spec: Spec, entity: str, name: str) -> formula.Formula:
    f = spec.entities[entity][name]
    return spec.formulas[(entity, formula.KIND_OF_FIELD[f.type], f.formula)]


def condition(spec: Spec, entity: str, text) -> formula.Formula:
    """A rule's `if` or a move's check."""
    return spec.formulas[(entity, "bool", str(text))]


def _check_formulas(spec: Spec, problems: list[str]) -> None:
    """Read every formula, and put the calculated fields in the order they are worked out."""
    if problems:
        return      # names and kinds are only sure once everything before this holds
    names = {e: formula_names(spec, e) for e in spec.entities}

    def read(label: str, entity: str, text, expect: str, choices=()) -> formula.Formula | None:
        try:
            f = formula.read(text, names[entity], expect, choices)
        except formula.FormulaError as e:
            problems.append(f"{label}: formula {e}")
            return None
        spec.formulas[(entity, expect, str(text))] = f
        return f

    needs: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for entity, fields in spec.entities.items():
        for f in fields.values():
            where = f"field '{entity}.{f.name}'"
            for other in (f.not_before, f.differs_from):
                if other and fields[other].formula is not None:
                    problems.append(f"{where}: cannot be compared with the calculated field '{other}'")
            if f.formula is None:
                continue
            kind = formula.KIND_OF_FIELD.get(f.type)
            if kind == "link" or f.type == "auto":
                problems.append(f"{where}: a {f.type} field cannot have a formula")
                continue
            if f.required or f.unique or f.default is not None or f.internal or f.not_before or f.differs_from:
                problems.append(f"{where}: a field with a formula takes only type, of and formula")
            got = read(where, entity, f.formula, kind, f.of if f.type == "choice" else ())
            if got is None:
                continue
            if got.timed:
                problems.append(f"{where}: today() and now() would go out of date in a stored field; "
                                "use them in a rule's 'if' or a move's 'check'")
            needs[(entity, f.name)] = list(formula_inputs(spec, entity, got, names[entity]))
    _order_calculated(spec, needs, problems)

    for m in spec.moves.values():
        for need in m.needs:
            f = spec.entities[m.entity].get(need)
            if f is not None and f.formula is not None:
                problems.append(f"move '{m.name}': '{need}' has a formula, so nobody can fill it in")
        for c in m.checks:
            read(f"move '{m.name}': check", m.entity, c["formula"], "bool")
            _check_words(f"move '{m.name}': check says", c["says"], RECORD_WORDS, problems)
            if not str(c["says"] or "").strip():
                problems.append(f"move '{m.name}': check says needs the message to show")
    for i, rule in enumerate(spec.rules):
        when, do = rule.get("when") or {}, rule.get("do") or {}
        fields = spec.entities.get(when.get("entity"))
        if fields is None:
            continue    # _check_rules says so
        label = rule.get("name") or f"rule {i + 1}"
        if "if" in when:
            read(f"{label}: if", when["entity"], when["if"], "bool")
        for target in (do.get("set"), do.get("flag")):
            if target in fields and fields[target].formula is not None:
                problems.append(f"{label}: sets '{target}', which has a formula")
        ra = do.get("request_approval")
        made = spec.entities.get(ra.get("entity"), {}) if isinstance(ra, dict) else {}
        for n in ("title", "amount", "requester", "subject_type", "subject_id", "subject_label", "kind", "details"):
            if n in made and made[n].formula is not None:
                problems.append(f"{label}: request_approval fills in '{n}', which has a formula")
    for c in spec.clocks.values():
        if spec.entities[c.entity][c.field].formula is not None:
            problems.append(f"clock on {c.entity}: '{c.field}' has a formula; a rule must set it")
    for name, form in spec.forms.items():
        if isinstance(form, dict) and form.get("kind") == "create":
            for n in form.get("fields") or []:
                f = spec.entities.get(form.get("entity"), {}).get(n)
                if f is not None and f.formula is not None:
                    problems.append(f"screen '{name}': '{n}' has a formula, so it cannot be on the form")


def formula_inputs(spec: Spec, entity: str, f: formula.Formula, names: dict | None = None):
    """The (entity, field) pairs a formula is worked out from, its rollups' child fields included."""
    names = names or formula_names(spec, entity)
    for n in sorted(f.names):
        if names[n].source == "field":
            yield entity, n
        elif names[n].source == "rollup":
            for t in spec.rollups[entity][n]:
                for child_field in [*t["multiply"], *(t.get("hours_between") or [])]:
                    yield t["from"], child_field


def _order_calculated(spec: Spec, needs: dict, problems: list[str]) -> None:
    done: list[tuple[str, str]] = []

    def visit(node, path) -> bool:
        if node in path:
            loop = [*path[path.index(node):], node]
            problems.append("formulas loop: " + " -> ".join(".".join(n) for n in reversed(loop)))
            return False
        if node in needs and node not in done:
            if not all([visit(n, [*path, node]) for n in needs[node]]):
                return False
            done.append(node)
        return True

    if all([visit(node, []) for node in needs]):
        spec.calculated = done


def _check_rules(spec: Spec, problems: list[str]) -> None:
    triggers: dict[str, set[str]] = {}  # field changed -> fields the rule sets, or a formula works out
    for entity, name in spec.calculated:
        for e, n in formula_inputs(spec, entity, field_formula(spec, entity, name)):
            triggers.setdefault(f"{e}.{n}", set()).add(f"{entity}.{name}")
    for i, rule in enumerate(spec.rules):
        label = rule.get("name") or f"rule {i + 1}"
        when, do = rule.get("when") or {}, rule.get("do") or {}
        entity = when.get("entity")
        if entity not in spec.entities:
            problems.append(f"{label}: unknown entity '{entity}'")
            continue
        fields = spec.entities[entity]
        if "status" in when:
            _check_status_rule(spec, label, entity, when, do, problems)
            continue
        trigger = when.get("field")
        if trigger is not None and trigger not in fields:
            problems.append(f"{label}: watches unknown field '{trigger}'")
        if trigger is None and "cost" not in when:
            problems.append(f"{label}: 'when' needs a field or a cost condition")
        target = do.get("set") or do.get("flag")
        if target is None:
            problems.append(f"{label}: 'do' needs 'set' or 'flag'")
            continue
        if target not in fields:
            problems.append(f"{label}: sets unknown field '{target}'")
            continue
        if do.get("set") is not None:
            m = TIME_FROM_NOW.match(str(do.get("to", "")))
            if not m:
                problems.append(f"{label}: 'to' must be an expression the engine knows: now + setting(field)")
            else:
                s = spec.settings.get(m.group(1))
                if s is None or s.type != "duration" or s.per != f"{entity}.{m.group(2)}":
                    problems.append(f"{label}: '{m.group(1)}' is not a duration setting per {entity}.{m.group(2)}")
                if fields[target].type != "datetime":
                    problems.append(f"{label}: '{target}' is set to a time but is not a datetime field")
        if "cost" in when and set(when["cost"]) != {"over"}:
            problems.append(f"{label}: a cost condition takes only 'over'")
        elif "cost" in when:
            _uses_setting(spec, label, when["cost"]["over"], "money", problems)
        if do.get("flag") and fields[target].type != "bool":
            problems.append(f"{label}: flag target '{target}' must be a bool field")
        if do.get("request_approval") is not None:
            ra = do["request_approval"]
            other = spec.workflows.get(ra.get("entity")) if isinstance(ra, dict) else None
            if "cost" not in when or other is None:
                problems.append(f"{label}: request_approval needs a cost condition and a workflow entity")
            elif ra.get("state") not in other.states or not set(ra.get("unless") or ()) <= set(other.states):
                problems.append(f"{label}: request_approval names a state {other.entity} does not have")
            elif not {"subject_type", "subject_id", "subject_label", "amount", "title", "requester"} \
                    <= set(spec.entities[other.entity]):
                problems.append(f"{label}: {other.entity} lacks the fields an approval request needs")
            else:
                _check_request_options(spec, label, entity, ra, problems)
        key = f"{entity}.{trigger}" if trigger else f"{entity}.<cost>"
        triggers.setdefault(key, set()).add(f"{entity}.{target}")

    # A rule set loops if following "changes X -> sets Y" ever returns to X.
    seen: set[str] = set()

    def visit(node: str, path: list[str]) -> None:
        for nxt in sorted(triggers.get(node, ())):
            if nxt in path:
                problems.append("rules loop: " + " -> ".join(path[path.index(nxt):] + [nxt]))
                return
            if nxt not in seen:
                visit(nxt, path + [nxt])
        seen.add(node)

    for start in list(triggers):
        if start not in seen:
            visit(start, [start])


def _check_request_options(spec: Spec, label: str, entity: str, ra: dict, problems: list[str]) -> None:
    fields = spec.entities[ra["entity"]]
    unknown = set(ra) - REQUEST_KEYS
    if unknown:
        problems.append(f"{label}: request_approval has unknown keys: {', '.join(sorted(unknown))}")
    if "kind" in ra and ("kind" not in fields or ra["kind"] not in fields["kind"].of):
        problems.append(f"{label}: request_approval kind '{ra['kind']}' is not a kind of {ra['entity']}")
    if "asked_by" in ra and mine_target(spec, entity, ra["asked_by"]) is None:
        problems.append(f"{label}: asked_by '{ra['asked_by']}' holds neither a sign-in nor a person record")
    if "details" in ra and "details" not in fields:
        problems.append(f"{label}: {ra['entity']} has no details field")
    for key in ("title", "details"):
        _check_words(f"{label}: request_approval {key}", ra.get(key), REQUEST_WORDS, problems)


def _check_status_rule(spec: Spec, label: str, entity: str, when: dict, do: dict, problems: list[str]) -> None:
    """when: {entity, status}  do: notify_role and/or subject_move (+ note, note_from)."""
    wf = spec.workflows.get(entity)
    if wf is None or when["status"] not in wf.states:
        problems.append(f"{label}: status '{when['status']}' is not a state of {entity}")
    if not do or set(do) - {"notify_role", "subject_move", "note", "note_from"}:
        problems.append(f"{label}: a status rule does notify_role and/or subject_move")
    if "notify_role" in do and do["notify_role"] not in spec.roles:
        problems.append(f"{label}: notify_role names unknown role '{do['notify_role']}'")
    if "subject_move" in do:
        if do["subject_move"] not in spec.moves:
            problems.append(f"{label}: subject_move '{do['subject_move']}' is not a move")
        if not {"subject_type", "subject_id"} <= set(spec.entities[entity]):
            problems.append(f"{label}: {entity} needs subject_type and subject_id fields")
    _check_words(f"{label}: note", do.get("note"), RECORD_WORDS, problems)
    if "note_from" in do and do["note_from"] not in spec.entities[entity]:
        problems.append(f"{label}: note_from names unknown field '{do['note_from']}'")


FORM_KINDS = {"create", "list", "signoff", "report"}
REPORT_TYPES = {"text", "number", "money", "date", "datetime", "bool"}
SIGNATURE_KEYS = {"field", "set", "at"}
SIGNOFF_TEXTS = {"record", "none", "ask"}     # the record's label, nothing to sign, what signing means


def _check_reports(spec: Spec, problems: list[str]) -> None:
    for name, columns in spec.reports.items():
        for c, like in columns.items():
            entity, _, fname = like.partition(".")
            known = set(spec.entities.get(entity, {})) | ({"status"} if entity in spec.workflows else set())
            if like not in REPORT_TYPES and fname not in known:
                problems.append(f"report '{name}', column '{c}': '{like}' is neither a type "
                                f"({', '.join(sorted(REPORT_TYPES))}) nor a field")
    for name, c in spec.charts.items():
        columns = spec.reports.get(name, {})
        if not isinstance(c, dict) or set(c) != {"kind", "by", "value"} or c["kind"] not in ("bar", "line"):
            problems.append(f"report '{name}': chart takes kind (bar or line), by and value")
            continue
        types = {k: _shown_type(spec, columns.get(str(c[k]))) for k in ("by", "value")}
        if types["by"] is None or types["value"] not in ("number", "money"):
            problems.append(f"report '{name}': chart goes by one of its columns, and its value is a number or money column")
        elif c["kind"] == "line" and types["by"] not in ("date", "datetime"):
            problems.append(f"report '{name}': a line chart goes by a date or time")


def _shown_type(spec: Spec, like: str | None) -> str | None:
    """The type of a report column, which may be given as entity.field."""
    entity, _, fname = (like or "").partition(".")
    if not fname:
        return like
    f = spec.entities.get(entity, {}).get(fname)
    return f.type if f else "choice" if fname == "status" else None


def _check_signature(spec: Spec, label: str, form: dict, problems: list[str]) -> None:
    """signature: {field, set?, at?}. The field is one the move needs: a file on the record itself,
    or a ref to a record that holds the file and points back; `set` and `at` fill that record in."""
    s, m = form.get("signature"), spec.moves.get(form.get("move"))
    fields = spec.entities.get(form.get("entity"))
    if m is None or fields is None:
        return   # reported already
    if m.entity != form["entity"]:
        problems.append(f"{label}: move '{m.name}' is a move of {m.entity}, not {form['entity']}")
        return
    if not isinstance(s, dict) or set(s) - SIGNATURE_KEYS or "field" not in s \
            or not isinstance(s.get("set") or {}, dict):
        problems.append(f"{label}: signature takes field, and optionally set and at")
        return
    f = fields.get(s["field"])
    if f is None or f.name not in m.needs:
        problems.append(f"{label}: signature field '{s['field']}' is not a field move '{m.name}' needs")
        return
    if f.type == "file":
        if set(s) != {"field"}:
            problems.append(f"{label}: set and at go only with a signature held in another record")
        return
    holder = spec.entities.get(f.to) if f.type == "ref" else None
    back = child_ref(spec, f.to, form["entity"]) if holder else None
    files = [x.name for x in (holder or {}).values() if x.type == "file"]
    if back is None or len(files) != 1:
        problems.append(f"{label}: signature field '{f.name}' must be a file, or point at a record with one "
                        f"file field and one field pointing back at {form['entity']}")
        return
    for name, value in (s.get("set") or {}).items():
        x = holder.get(name)
        if x is None or not (x.type in ("text", "long_text") or (x.type == "choice" and value in x.of)):
            problems.append(f"{label}: signature cannot set {f.to}.{name} to '{value}'")
    if "at" in s and (s["at"] not in holder or holder[s["at"]].type != "datetime"):
        problems.append(f"{label}: signature at '{s['at']}' is not a datetime field of {f.to}")
    given = {back, files[0], s.get("at"), *(s.get("set") or {})}
    for x in holder.values():
        if x.required and not x.computed and x.default is None and x.type != "auto" and x.name not in given \
                and not (x.type == "ref" and x.to == "user"):
            problems.append(f"{label}: signature leaves required {f.to}.{x.name} empty")


def _check_forms(spec: Spec, problems: list[str]) -> None:
    moves = spec.moves

    def check_list(label: str, d: dict) -> None:
        entity = d.get("entity")
        if entity not in spec.entities:
            problems.append(f"{label}: unknown entity '{entity}'")
            return
        known = set(spec.entities[entity]) | {"id", "status", "created_at", "updated_at"}
        for key in ("fields", "columns"):
            for name in d.get(key) or []:
                if name not in known:
                    problems.append(f"{label}: {key} names unknown field '{entity}.{name}'")
        for name, value in (d.get("filter") or {}).items():
            if name not in known:
                problems.append(f"{label}: filter names unknown field '{entity}.{name}'")
            elif name == "status" and entity in spec.workflows:
                for s in str(value).split(","):
                    if s not in spec.workflows[entity].states:
                        problems.append(f"{label}: filter names unknown status '{s}'")
        for a in d.get("actions") or []:
            if a not in moves:
                problems.append(f"{label}: action '{a}' is not a move")
            elif moves[a].entity != entity:
                problems.append(f"{label}: action '{a}' is a move of {moves[a].entity}, not {entity}")
        for c in d.get("children") or []:
            if c not in spec.entities or not any(
                    f.type == "ref" and f.to == entity for f in spec.entities[c].values()):
                problems.append(f"{label}: child '{c}' does not refer to {entity}")

    for name, form in spec.forms.items():
        label = f"screen '{name}'"
        if not isinstance(form, dict):
            problems.append(f"{label} must be a mapping")
            continue
        kind = form.get("kind")
        if kind not in FORM_KINDS:
            problems.append(f"{label}: unknown kind '{kind}'")
            continue
        if form.get("role") not in spec.roles:
            problems.append(f"{label}: unknown role '{form.get('role')}'")
        if kind in ("create", "list"):
            check_list(label, form)
        if kind == "create" and form.get("entity") in spec.entities:
            fields = spec.entities[form["entity"]]
            for fname, f in fields.items():
                if f.required and not f.computed and f.type != "auto" and fname not in (form.get("fields") or []) \
                        and not (f.type == "ref" and f.to == "user"):
                    problems.append(f"{label}: required field '{fname}' is not on the form")
        if kind == "signoff":
            if form.get("entity") not in spec.entities:
                problems.append(f"{label}: unknown entity '{form.get('entity')}'")
            if form.get("move") not in moves:
                problems.append(f"{label}: move '{form.get('move')}' is not a move")
            _check_signature(spec, label, form, problems)
            texts = form.get("texts") or {}
            if not isinstance(texts, dict) or set(texts) - SIGNOFF_TEXTS \
                    or not all(isinstance(t, str) for t in texts.values()):
                problems.append(f"{label}: texts takes {', '.join(sorted(SIGNOFF_TEXTS))}, each a text")
        if kind == "report":
            for r in form.get("reports") or []:
                if r not in spec.reports:
                    problems.append(f"{label}: unknown report '{r}'")
            if form.get("list"):
                check_list(label, form["list"])
