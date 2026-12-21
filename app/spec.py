"""Loads a template spec and checks it. A spec that fails any check is refused whole.

Checks:
- every field has a known type, and choices and refs are complete
- every ref points at an entity in the spec, or at a built-in (user)
- the workflow's states, moves, roles and move requirements all exist
- every state can be reached from the initial state
- roles name only entities, scopes and moves that exist
- rules name fields that exist, and no rule can trigger itself in a loop
- screens name roles, entities, fields, moves and reports that exist
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

import yaml

FIELD_TYPES = {
    "text", "long_text", "number", "money", "date", "datetime", "bool",
    "choice", "ref", "auto", "file", "list",
}
BUILTIN_REFS = {"user"}  # Keycloak user id; not a table
SYSTEM_FIELDS = {"id", "created_at", "created_by", "updated_at", "updated_by", "version", "status"}
READ_SCOPES = {"all", "own_requests", "own_jobs"}
ROLE_KEYS = {"read", "create", "update", "move"}
NAME = r"^[a-z][a-z0-9_]{0,40}$"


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


@dataclass(frozen=True)
class Move:
    name: str
    src: str
    dst: str
    who: str
    needs: tuple[str, ...] = ()


@dataclass(frozen=True)
class Workflow:
    entity: str
    states: tuple[str, ...]
    initial: str
    moves: tuple[Move, ...]


@dataclass
class Spec:
    template: str
    version: str
    entities: dict[str, dict[str, Field]]
    workflow: Workflow | None
    rules: list[dict]
    roles: dict[str, dict[str, list[str]]]
    events: list[str]
    forms: dict[str, dict] = field(default_factory=dict)
    source: str = field(repr=False, default="")

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.source.encode()).hexdigest()[:16]


def load(path: str | Path) -> Spec:
    text = Path(path).read_text()
    return parse(text)


def parse(text: str) -> Spec:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise SpecError([f"not valid YAML: {e}"])
    if not isinstance(raw, dict):
        raise SpecError(["spec must be a mapping"])

    problems: list[str] = []
    spec = _build(raw, problems)
    if not problems:
        _check(spec, problems)
    if problems:
        raise SpecError(list(dict.fromkeys(problems)))
    spec.source = text
    return spec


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
            unknown = set(fdef) - {"type", "required", "unique", "computed", "default", "of", "to", "prefix"}
            if unknown:
                problems.append(f"field '{where}' has unknown keys: {', '.join(sorted(unknown))}")
            entities[ename][fname] = Field(
                name=fname,
                type=fdef["type"],
                required=bool(fdef.get("required", False)),
                unique=bool(fdef.get("unique", False)),
                computed=bool(fdef.get("computed", False)),
                default=fdef.get("default"),
                of=tuple(fdef.get("of") or ()),
                to=fdef.get("to"),
                prefix=fdef.get("prefix"),
            )

    workflow = None
    if wf := raw.get("workflow"):
        moves = []
        for i, m in enumerate(wf.get("moves") or []):
            missing = {"name", "from", "to", "who"} - set(m)
            if missing:
                problems.append(f"workflow move {i + 1} is missing {', '.join(sorted(missing))}")
                continue
            moves.append(Move(m["name"], m["from"], m["to"], m["who"], tuple(m.get("needs") or ())))
        workflow = Workflow(
            entity=wf.get("entity", ""),
            states=tuple(wf.get("states") or ()),
            initial=wf.get("initial", ""),
            moves=tuple(moves),
        )

    return Spec(
        template=str(raw.get("template", "")),
        version=str(raw.get("version", "")),
        entities=entities,
        workflow=workflow,
        rules=list(raw.get("rules") or []),
        roles=dict(raw.get("roles") or {}),
        events=list(raw.get("events") or []),
        forms=dict(raw.get("forms") or {}),
    )


# -- checking ---------------------------------------------------------------

def _check(spec: Spec, problems: list[str]) -> None:
    _check_fields(spec, problems)
    _check_workflow(spec, problems)
    _check_roles(spec, problems)
    _check_rules(spec, problems)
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
            if f.type == "auto" and not f.prefix:
                problems.append(f"auto field '{where}' needs a 'prefix'")
            if f.type != "ref" and f.to:
                problems.append(f"field '{where}' has 'to' but is not a ref")


def _check_workflow(spec: Spec, problems: list[str]) -> None:
    wf = spec.workflow
    if wf is None:
        return
    if wf.entity not in spec.entities:
        problems.append(f"workflow entity '{wf.entity}' is not an entity")
        return
    if len(set(wf.states)) != len(wf.states):
        problems.append("workflow has a state listed twice")
    states = set(wf.states)
    if wf.initial not in states:
        problems.append(f"workflow initial state '{wf.initial}' is not a state")

    fields = spec.entities[wf.entity]
    names = [m.name for m in wf.moves]
    if len(set(names)) != len(names):
        problems.append("workflow has a move name listed twice")
    for m in wf.moves:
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
    moves = {m.name for m in spec.workflow.moves} if spec.workflow else set()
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
                elif key == "read":
                    ok = item in spec.entities or item in READ_SCOPES
                else:
                    ok = item in spec.entities
                if not ok:
                    problems.append(f"role '{role}' {key} names unknown '{item}'")


def _check_rules(spec: Spec, problems: list[str]) -> None:
    triggers: dict[str, set[str]] = {}  # field changed -> fields the rule sets
    for i, rule in enumerate(spec.rules):
        label = rule.get("name") or f"rule {i + 1}"
        when, do = rule.get("when") or {}, rule.get("do") or {}
        entity = when.get("entity") or (spec.workflow.entity if spec.workflow else None)
        if entity not in spec.entities:
            problems.append(f"{label}: unknown entity '{entity}'")
            continue
        fields = spec.entities[entity]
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
            import re as _re
            m = _re.match(r"^now \+ sla_hours\((\w+)\)$", str(do.get("to", "")))
            if not m:
                problems.append(f"{label}: 'to' must be an expression the engine knows, e.g. now + sla_hours(priority)")
            elif m.group(1) not in fields:
                problems.append(f"{label}: sla_hours() names unknown field '{m.group(1)}'")
        if "cost" in when and set(when["cost"]) != {"over"}:
            problems.append(f"{label}: a cost condition takes only 'over'")
        if do.get("flag") and fields[target].type != "bool":
            problems.append(f"{label}: flag target '{target}' must be a bool field")
        key = f"{entity}.{trigger}" if trigger else f"{entity}.<cost>"
        triggers.setdefault(key, set()).add(f"{entity}.{target}")

    # A rule set loops if following "changes X -> sets Y" ever returns to X.
    def visit(node: str, path: list[str]) -> None:
        for nxt in triggers.get(node, ()):
            if nxt in path:
                problems.append("rules loop: " + " -> ".join(path[path.index(nxt):] + [nxt]))
                return
            visit(nxt, path + [nxt])

    for start in list(triggers):
        visit(start, [start])


FORM_KINDS = {"create", "list", "signoff", "report"}
REPORTS = {"overdue", "cost_per_site"}


def _check_forms(spec: Spec, problems: list[str]) -> None:
    moves = {m.name: m for m in spec.workflow.moves} if spec.workflow else {}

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
            elif name == "status" and spec.workflow and spec.workflow.entity == entity:
                for s in str(value).split(","):
                    if s not in spec.workflow.states:
                        problems.append(f"{label}: filter names unknown status '{s}'")
        for a in d.get("actions") or []:
            if a not in moves:
                problems.append(f"{label}: action '{a}' is not a move")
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
        if kind == "report":
            for r in form.get("reports") or []:
                if r not in REPORTS:
                    problems.append(f"{label}: unknown report '{r}'")
            if form.get("list"):
                check_list(label, form["list"])
