"""Turns a checked spec into tables in a tenant's database.

Plans the change first, refuses anything that would lose data, then applies the
whole plan in one transaction and records the spec version it applied.

Refused in phase 1 (each would drop or rewrite data):
- dropping a table or column that the spec no longer names
- changing a column's type
- adding a required column without a default to a table that has rows
"""
from __future__ import annotations

from dataclasses import dataclass

import json
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from .spec import Field, Spec

PLATFORM_TABLES = {
    "audit_log", "spec_versions", "tenant_config", "timers", "notifications", "notification_reads",
    "email_outbox", "sla_pauses", "saved_views",
}

# The kernel's own tables; every statement in it can be run again safely.
TENANT_SQL = Path(__file__).resolve().parent.parent / "db/tenant.sql"

SPEC_VERSIONS_DDL = """
CREATE TABLE IF NOT EXISTS spec_versions (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    template    text NOT NULL,
    version     text NOT NULL,
    digest      text NOT NULL,
    source      text NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now()
)
"""

# Postgres type for each spec type, as information_schema reports it.
PG_TYPES = {
    "text": ("text", "text"),
    "long_text": ("text", "text"),
    "number": ("numeric", "numeric"),
    "money": ("bigint", "bigint"),          # integer minor units; currency is per tenant
    "date": ("date", "date"),
    "datetime": ("timestamptz", "timestamp with time zone"),
    "bool": ("boolean", "boolean"),
    "choice": ("text", "text"),
    "auto": ("text", "text"),
    "file": ("text", "text"),               # object key under the tenant's storage prefix
    "list": ("text[]", "ARRAY"),
    "ref:user": ("text", "text"),           # Keycloak user id
    "ref": ("uuid", "uuid"),
}

SYSTEM_COLUMNS = {
    "id": ("uuid", "uuid"),
    "created_at": ("timestamptz", "timestamp with time zone"),
    "created_by": ("text", "text"),
    "updated_at": ("timestamptz", "timestamp with time zone"),
    "updated_by": ("text", "text"),
    "version": ("integer", "integer"),
    "status": ("text", "text"),
}


class SchemaRefused(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("schema change refused:\n  - " + "\n  - ".join(problems))
        self.problems = problems


@dataclass
class Step:
    says: str
    stmt: sql.Composable


def _pg_type(f: Field) -> tuple[str, str]:
    if f.type == "ref":
        return PG_TYPES["ref:user" if f.to == "user" else "ref"]
    return PG_TYPES[f.type]


def _column_def(table: str, f: Field) -> sql.Composable:
    ddl, _ = _pg_type(f)
    parts = [sql.Identifier(f.name), sql.SQL(ddl)]
    if f.type == "auto":
        seq = f"{table}_{f.name}_seq"
        parts.append(sql.SQL("DEFAULT {} || nextval({})").format(
            sql.Literal(f.prefix), sql.Literal(seq)))
    elif f.default is not None:
        parts.append(sql.SQL("DEFAULT {}").format(sql.Literal(f.default)))
    if (f.required and not f.computed) or f.type == "auto":
        parts.append(sql.SQL("NOT NULL"))
    if f.unique or f.type == "auto":
        parts.append(sql.SQL("UNIQUE"))
    return sql.SQL(" ").join(parts)


def _existing(conn: psycopg.Connection) -> dict[str, dict[str, str]]:
    rows = conn.execute(
        "SELECT table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'public' ORDER BY table_name, ordinal_position"
    ).fetchall()
    tables: dict[str, dict[str, str]] = {}
    for r in rows:
        t, c, d = (r["table_name"], r["column_name"], r["data_type"]) if isinstance(r, dict) else r
        if t not in PLATFORM_TABLES:
            tables.setdefault(t, {})[c] = d
    return tables


def _defaults(conn: psycopg.Connection, table: str) -> dict[str, str | None]:
    rows = conn.execute("SELECT column_name, column_default FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND table_name = %s", (table,)).fetchall()
    return {(r["column_name"] if isinstance(r, dict) else r[0]): (r["column_default"] if isinstance(r, dict) else r[1])
            for r in rows}


def _default_matches(current: str | None, f: Field) -> bool:
    """Whether the column's stored default (e.g. 'purchase'::text) is the spec's default."""
    if f.default is None:
        return current is None
    if current is None:
        return False
    want = str(f.default).lower() if isinstance(f.default, bool) else str(f.default)
    return current.split("::")[0].strip("'") == want


def _has_rows(conn: psycopg.Connection, table: str) -> bool:
    row = conn.execute(sql.SQL("SELECT EXISTS (SELECT 1 FROM {}) AS e").format(sql.Identifier(table))).fetchone()
    return bool(row["e"] if isinstance(row, dict) else row[0])


def _constraint_exists(conn: psycopg.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM pg_constraint WHERE conname = %s", (name,)).fetchone() is not None


def plan(conn: psycopg.Connection, spec: Spec) -> list[Step]:
    existing = _existing(conn)
    problems: list[str] = []
    steps: list[Step] = []

    # A tenant set up before the kernel gained a table gets it here, on its next upgrade.
    have_tables = {(r["table_name"] if isinstance(r, dict) else r[0]) for r in conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'").fetchall()}
    missing = sorted(PLATFORM_TABLES - {"spec_versions"} - have_tables)
    if missing:
        steps.append(Step(f"add kernel tables: {', '.join(missing)}", sql.SQL(TENANT_SQL.read_text())))

    for table in existing:
        if table not in spec.entities:
            problems.append(f"table '{table}' is not in the spec; dropping it would lose its data")

    for table, fields in spec.entities.items():
        wf = spec.workflows.get(table)
        is_wf = wf is not None
        have = existing.get(table)

        for f in fields.values():
            if f.type == "auto":
                steps.append(Step(f"sequence for {table}.{f.name}",
                                  sql.SQL("CREATE SEQUENCE IF NOT EXISTS {}").format(
                                      sql.Identifier(f"{table}_{f.name}_seq"))))

        if have is None:
            cols = [
                sql.SQL("id uuid PRIMARY KEY DEFAULT gen_random_uuid()"),
                sql.SQL("created_at timestamptz NOT NULL DEFAULT now()"),
                sql.SQL("created_by text NOT NULL"),
                sql.SQL("updated_at timestamptz NOT NULL DEFAULT now()"),
                sql.SQL("updated_by text NOT NULL"),
                sql.SQL("version integer NOT NULL DEFAULT 1"),
            ]
            if is_wf:
                cols.append(sql.SQL("status text NOT NULL DEFAULT {}").format(sql.Literal(wf.initial)))
            cols += [_column_def(table, f) for f in fields.values()]
            steps.append(Step(f"create table {table}", sql.SQL("CREATE TABLE {} ({})").format(
                sql.Identifier(table), sql.SQL(", ").join(cols))))
        else:
            wanted = {f.name for f in fields.values()} | set(SYSTEM_COLUMNS) - ({"status"} if not is_wf else set())
            for col in have:
                if col not in wanted:
                    problems.append(f"column '{table}.{col}' is not in the spec; dropping it would lose its data")
            for name, (_, info) in SYSTEM_COLUMNS.items():
                if name == "status" and not is_wf:
                    continue
                if name not in have:
                    if name == "status":
                        steps.append(Step(f"add {table}.status", sql.SQL(
                            "ALTER TABLE {} ADD COLUMN status text NOT NULL DEFAULT {}").format(
                                sql.Identifier(table), sql.Literal(wf.initial))))
                    else:
                        problems.append(f"system column '{table}.{name}' is missing; the table was not made by the platform")
            for f in fields.values():
                _, info = _pg_type(f)
                if f.name not in have:
                    if f.required and not f.computed and f.default is None and f.type != "auto" and _has_rows(conn, table):
                        problems.append(f"new required field '{table}.{f.name}' has no default and {table} has rows")
                        continue
                    steps.append(Step(f"add {table}.{f.name}", sql.SQL("ALTER TABLE {} ADD COLUMN {}").format(
                        sql.Identifier(table), _column_def(table, f))))
                elif have[f.name] != info:
                    problems.append(f"'{table}.{f.name}' would change type from {have[f.name]} to {info}")
                elif f.type != "auto" and not _default_matches(_defaults(conn, table).get(f.name), f):
                    new = (sql.SQL("SET DEFAULT {}").format(sql.Literal(f.default)) if f.default is not None
                           else sql.SQL("DROP DEFAULT"))
                    steps.append(Step(f"default for {table}.{f.name}", sql.SQL("ALTER TABLE {} ALTER COLUMN {} {}").format(
                        sql.Identifier(table), sql.Identifier(f.name), new)))

        # Allowed values for choice fields and the workflow's status.
        checks = [(f.name, f.of) for f in fields.values() if f.type == "choice"]
        if is_wf:
            checks.append(("status", wf.states))
        for col, allowed in checks:
            if have is not None and col in have:
                # Rows still holding a value the spec no longer allows would make the change fail halfway.
                left = [r["v"] if isinstance(r, dict) else r[0] for r in conn.execute(sql.SQL(
                    "SELECT DISTINCT {c} AS v FROM {t} WHERE {c} IS NOT NULL AND NOT ({c} = ANY (%s))").format(
                        c=sql.Identifier(col), t=sql.Identifier(table)), (list(allowed),))]
                if left:
                    problems.append(f"'{table}.{col}' would no longer allow {', '.join(map(repr, left))}, "
                                    f"which rows still use; change those rows first, dropping the old rule "
                                    f"ck_{table}_{col} in the same transaction (applying the spec adds it back)")
                    continue
            name = f"ck_{table}_{col}"
            steps.append(Step(f"allowed values for {table}.{col}", sql.SQL(
                "ALTER TABLE {t} DROP CONSTRAINT IF EXISTS {n}, ADD CONSTRAINT {n} CHECK ({c} = ANY ({v}))").format(
                    t=sql.Identifier(table), n=sql.Identifier(name), c=sql.Identifier(col),
                    v=sql.Literal(list(allowed)))))

    # Foreign keys last, so tables that refer to each other can all exist first.
    for table, fields in spec.entities.items():
        for f in fields.values():
            if f.type != "ref" or f.to == "user":
                continue
            name = f"fk_{table}_{f.name}"
            if not _constraint_exists(conn, name):
                steps.append(Step(f"link {table}.{f.name} -> {f.to}", sql.SQL(
                    "ALTER TABLE {} ADD CONSTRAINT {} FOREIGN KEY ({}) REFERENCES {} (id)").format(
                        sql.Identifier(table), sql.Identifier(name), sql.Identifier(f.name),
                        sql.Identifier(f.to))))

    # Settings the templates declare and the tenant doesn't have yet, at their defaults.
    # Values a tenant already has are never touched here.
    from .spec import setting_defaults
    from .tenant_settings import working_day_minutes
    config = {(r["key"] if isinstance(r, dict) else r[0]): (r["value"] if isinstance(r, dict) else r[1])
              for r in conn.execute("SELECT key, value FROM tenant_config").fetchall()}
    wh = config.get("working_hours") or {}
    day = working_day_minutes(wh.get("start", "09:00"), wh.get("end", "17:00"))
    for name, value in setting_defaults(spec, day).items():
        if name not in config:
            steps.append(Step(f"add setting {name} = {json.dumps(value)} (default)", sql.SQL(
                "INSERT INTO tenant_config (key, value) VALUES ({}, {}) ON CONFLICT (key) DO NOTHING").format(
                    sql.Literal(name), sql.Literal(json.dumps(value)))))

    if problems:
        raise SchemaRefused(problems)
    return steps


def apply(conn: psycopg.Connection, spec: Spec, actor: str = "system") -> list[Step]:
    """Plan and apply in one transaction. Returns the steps that ran."""
    with conn.transaction():
        conn.execute(SPEC_VERSIONS_DDL)
        steps = plan(conn, spec)
        for step in steps:
            conn.execute(step.stmt)
        last = conn.execute(
            "SELECT digest FROM spec_versions WHERE template = %s ORDER BY id DESC LIMIT 1",
            (spec.template,),
        ).fetchone()
        last_digest = (last["digest"] if isinstance(last, dict) else last[0]) if last else None
        if last_digest != spec.digest:
            conn.execute(
                "INSERT INTO spec_versions (template, version, digest, source) VALUES (%s, %s, %s, %s)",
                (spec.template, spec.version, spec.digest, spec.source),
            )
            conn.execute(
                "INSERT INTO audit_log (actor, action, entity, entity_id, after) VALUES (%s, %s, %s, %s, %s)",
                (actor, "spec.applied", "template", spec.template,
                 Jsonb({"version": spec.version, "digest": spec.digest, "steps": [s.says for s in steps]})),
            )
    return steps
