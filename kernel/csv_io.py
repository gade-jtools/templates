"""CSV import and export, generated from the spec.

Columns are the entity's own fields (not computed or numbered ones). Links are
written as the other record's natural key, so files can be made by hand:
- a link to another record: that record's first unique field (site name, asset serial)
- a link to a person: their email address, looked up in the tenant's Keycloak realm

Values: money in major units (12.50), dates and times in ISO 8601 (times need a
zone, e.g. 2026-12-22T10:00:00+00:00), yes/no for true/false, lists split by ";".

Import always checks every row first. A real run writes the whole file in one
transaction, or nothing if any row has a problem, and adds one audit entry.
Rows whose natural key already exists are updated; others are created.
"""
from __future__ import annotations

import csv
import datetime as dt
import decimal
import io
import uuid
from dataclasses import dataclass, field

from psycopg import sql
from psycopg.types.json import Jsonb

from .engine import Engine, MoveRefused
from .keycloak import keycloak_lookup, user_by_email, user_by_id
from .spec import Field, Spec

MAX_ROWS = 10_000
TRUE, FALSE = {"yes", "true", "1", "y"}, {"no", "false", "0", "n", ""}


class ImportRefused(Exception):
    pass


@dataclass
class Report:
    entity: str
    rows: int = 0
    new: int = 0
    updated: int = 0
    problems: list[dict] = field(default_factory=list)
    dry_run: bool = True

    @property
    def ok(self) -> bool:
        return not self.problems

    def as_dict(self) -> dict:
        return {"entity": self.entity, "dry_run": self.dry_run, "rows": self.rows, "new": self.new,
                "updated": self.updated, "ok": self.ok, "problems": self.problems[:200],
                "more_problems": max(0, len(self.problems) - 200)}


def columns(spec: Spec, entity: str) -> list[str]:
    return [n for n, f in spec.entities[entity].items() if not f.computed and f.type != "auto"]


def natural_key(spec: Spec, entity: str) -> str | None:
    for n, f in spec.entities[entity].items():
        if f.unique:
            return n
    return None


class Lookups:
    """Natural key <-> id for linked records and people, loaded once per file."""

    def __init__(self, spec: Spec, conn, realm: str):
        self.spec, self.conn, self.realm = spec, conn, realm
        self._by_key: dict[str, dict[str, uuid.UUID]] = {}
        self._by_id: dict[str, dict[uuid.UUID, str]] = {}
        self._kc = None
        self._emails: dict[str, str | None] = {}
        self._user_emails: dict[str, str | None] = {}

    def _load(self, entity: str) -> None:
        if entity in self._by_key:
            return
        key = natural_key(self.spec, entity)
        self._by_key[entity], self._by_id[entity] = {}, {}
        if key is None:
            return
        for r in self.conn.execute(sql.SQL("SELECT id, {} AS k FROM {}").format(
                sql.Identifier(key), sql.Identifier(entity))):
            k = r["k"]
            if self.spec.entities[entity][key].type == "ref" and self.spec.entities[entity][key].to == "user":
                k = self.email_of(k)
            if k is not None:
                self._by_key[entity][str(k).lower()] = r["id"]
                self._by_id[entity][r["id"]] = str(k)

    def id_for(self, entity: str, key: str) -> uuid.UUID | None:
        self._load(entity)
        return self._by_key[entity].get(key.lower())

    def key_for(self, entity: str, rid) -> str:
        self._load(entity)
        return self._by_id[entity].get(rid, str(rid))

    def kc(self):
        if self._kc is None:
            self._kc = keycloak_lookup()
        return self._kc

    def user_id(self, email: str) -> str | None:
        e = email.strip().lower()
        if e not in self._emails:
            u = user_by_email(self.kc(), self.realm, e)
            self._emails[e] = u["id"] if u else None
        return self._emails[e]

    def email_of(self, user_id: str) -> str | None:
        if user_id not in self._user_emails:
            u = user_by_id(self.kc(), self.realm, user_id)
            self._user_emails[user_id] = (u or {}).get("email")
        return self._user_emails[user_id]

    def close(self):
        if self._kc is not None:
            self._kc.close()


def parse_value(f: Field, text: str, look: Lookups):
    """One cell to a stored value. Raises ValueError with a message for the report."""
    text = text.strip()
    if text == "":
        if f.required and f.default is None:
            raise ValueError("required")
        return None
    match f.type:
        case "text" | "long_text" | "file":
            return text
        case "choice":
            v = text.lower().replace(" ", "_")
            if v not in f.of:
                raise ValueError(f"must be one of {', '.join(f.of)}")
            return v
        case "number":
            try:
                return decimal.Decimal(text)
            except decimal.InvalidOperation:
                raise ValueError("not a number")
        case "money":
            try:
                d = decimal.Decimal(text.replace(",", ""))
            except decimal.InvalidOperation:
                raise ValueError("not an amount")
            if d != d.quantize(decimal.Decimal("0.01")):
                raise ValueError("more than 2 decimal places")
            return int(d * 100)
        case "bool":
            if text.lower() in TRUE:
                return True
            if text.lower() in FALSE:
                return False
            raise ValueError("use yes or no")
        case "date":
            return dt.date.fromisoformat(text)
        case "datetime":
            v = dt.datetime.fromisoformat(text)
            if v.tzinfo is None:
                raise ValueError("needs a time zone, e.g. +00:00")
            return v
        case "list":
            return [p.strip() for p in text.split(";") if p.strip()]
        case "ref":
            if f.to == "user":
                uid = look.user_id(text)
                if uid is None:
                    raise ValueError(f"no person with email {text}")
                return uid
            rid = look.id_for(f.to, text)
            if rid is None:
                raise ValueError(f"no {f.to} '{text}'")
            return rid
    raise ValueError(f"cannot import {f.type}")


def import_csv(spec: Spec, conn, realm: str, entity: str, data: bytes, actor: str,
               file_name: str, dry_run: bool) -> Report:
    """Check, and unless dry_run, write a CSV file. `conn` must not be in autocommit."""
    if entity not in spec.entities:
        raise ImportRefused(f"no entity '{entity}'")
    key = natural_key(spec, entity)
    if key is None:
        raise ImportRefused(f"{entity} has no unique field to match rows on, so it cannot be imported")
    fields = spec.entities[entity]
    cols = columns(spec, entity)
    report = Report(entity=entity, dry_run=dry_run)

    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ImportRefused("the file must be UTF-8 text")
    reader = csv.DictReader(io.StringIO(text))
    header = [h.strip() for h in (reader.fieldnames or [])]
    unknown = [h for h in header if h not in cols]
    missing = [c for c in cols if c not in header and fields[c].required and fields[c].default is None]
    if key not in header:
        missing = sorted(set(missing) | {key})
    if unknown or missing:
        if unknown:
            report.problems.append({"row": 1, "column": ", ".join(unknown), "problem": "unknown column"})
        if missing:
            report.problems.append({"row": 1, "column": ", ".join(missing), "problem": "required column missing"})
        return report
    reader.fieldnames = header

    look = Lookups(spec, conn, realm)
    parsed: list[tuple[dict, uuid.UUID | None]] = []
    seen: dict[str, int] = {}
    try:
        for i, raw in enumerate(reader, start=2):
            if i - 1 > MAX_ROWS:
                raise ImportRefused(f"files are limited to {MAX_ROWS} rows")
            if not any((v or "").strip() for v in raw.values()):
                continue
            report.rows += 1
            values, bad = {}, False
            for c in header:
                try:
                    values[c] = parse_value(fields[c], raw.get(c) or "", look)
                except ValueError as e:
                    report.problems.append({"row": i, "column": c, "problem": str(e)})
                    bad = True
            if bad:
                continue
            k = (raw.get(key) or "").strip().lower()
            if k in seen:
                report.problems.append({"row": i, "column": key, "problem": f"same {key} as row {seen[k]}"})
                continue
            seen[k] = i
            existing = look.id_for(entity, raw.get(key) or "")
            report.new += existing is None
            report.updated += existing is not None
            parsed.append((values, existing))
    finally:
        look.close()

    if dry_run or report.problems:
        conn.rollback()
        return report

    engine = Engine(spec)
    written: list[tuple[uuid.UUID, dict | None]] = []     # each row's id, and the record as it was
    with conn.transaction():
        for values, existing in parsed:
            if existing is None:
                names = ["created_by", "updated_by", *values]
                new = conn.execute(sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING id").format(
                    sql.Identifier(entity), sql.SQL(", ").join(map(sql.Identifier, names)),
                    sql.SQL(", ").join(sql.Placeholder() * len(names))), (actor, actor, *values.values())).fetchone()
                written.append((new["id"], None))
            else:
                before = conn.execute(sql.SQL("SELECT * FROM {} WHERE id = %s").format(sql.Identifier(entity)),
                                      (existing,)).fetchone()
                written.append((existing, before))
                sets = sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(k)) for k in values)
                conn.execute(sql.SQL("UPDATE {} SET {}, updated_at = now(), updated_by = %s, version = version + 1 "
                                     "WHERE id = %s").format(sql.Identifier(entity), sets),
                             (*values.values(), actor, existing))
        if entity in engine.calculated or entity in engine.totalled_by:
            cfg = engine.config(conn)
            try:
                for rid, before in written:
                    engine.refresh(conn, entity, rid, cfg, before)
            except MoveRefused as e:
                raise ImportRefused(e.detail)
        conn.execute(
            "INSERT INTO audit_log (actor, action, entity, entity_id, after) VALUES (%s, %s, %s, NULL, %s)",
            (actor, "import", entity, Jsonb({"file": file_name, "rows": report.rows,
                                             "new": report.new, "updated": report.updated})))
    return report


def export_csv(spec: Spec, conn, realm: str, entity: str, where: sql.Composable, params: tuple) -> str:
    """The records the caller may read, in the same columns import takes."""
    cols = columns(spec, entity)
    fields = spec.entities[entity]
    rows = conn.execute(sql.SQL("SELECT {} FROM {} t WHERE {} ORDER BY t.created_at").format(
        sql.SQL(", ").join(sql.SQL("t.{}").format(sql.Identifier(c)) for c in cols),
        sql.Identifier(entity), where), params).fetchall()
    look = Lookups(spec, conn, realm)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(cols)
    try:
        for r in rows:
            line = []
            for c in cols:
                f, v = fields[c], r[c]
                if v is None:
                    line.append("")
                elif f.type == "ref":
                    line.append(look.email_of(v) or "" if f.to == "user" else look.key_for(f.to, v))
                elif f.type == "money":
                    line.append(f"{decimal.Decimal(v) / 100:.2f}")
                elif f.type == "bool":
                    line.append("yes" if v else "no")
                elif f.type == "list":
                    line.append("; ".join(v))
                elif isinstance(v, (dt.date, dt.datetime)):
                    line.append(v.isoformat())
                else:
                    line.append(str(v))
            w.writerow(line)
    finally:
        look.close()
    return out.getvalue()
