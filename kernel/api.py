"""Internal API, generated from the spec: the same routes serve every entity it declares.

GET    /api/{entity}               list records the caller may read (filters, cursor paging)
GET    /api/{entity}/{id}          one record, with the moves this caller may make from its state
POST   /api/{entity}               create a record
PATCH  /api/{entity}/{id}          change fields; needs the record's current `version`
GET    /api/{entity}/{id}/history  audit entries for the record
GET    /api/{entity}/{id}/{field}  download the file held in a file field

Status changes only through moves (build step 4), never through PATCH.
Every write and its audit entry commit in one transaction. Refused permission
checks are logged too.
"""
from __future__ import annotations

import base64
import datetime as dt
import decimal
import json
import uuid
from dataclasses import dataclass
from typing import Any

import psycopg
from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import Response
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .auth import Caller, CallerDep
from .config import settings
from .engine import Engine, MoveRefused
from .permissions import Permissions, ReadFilter
from .spec import Field, Spec
from .standins import caller_dep, own_roles
from .storage import s3

SYSTEM = ("id", "created_at", "created_by", "updated_at", "updated_by", "version")
MAX_PAGE = 200



@dataclass(frozen=True)
class _Self:
    """Placeholder for "the caller's own record" of a person entity, filled in at insert."""
    person: str

def build_router(spec: Spec) -> APIRouter:
    router = APIRouter(prefix="/api")
    perms = Permissions(spec)
    engine = Engine(spec)
    Me = caller_dep(spec)          # the caller, with any role they hold today as a stand-in

    # -- helpers ----------------------------------------------------------

    def entity_fields(entity: str) -> dict[str, Field]:
        if entity not in spec.entities:
            raise HTTPException(404, f"no entity '{entity}'")
        return spec.entities[entity]

    def connect(caller: Caller) -> psycopg.Connection:
        return psycopg.connect(settings.dsn(caller.tenant.db_name), row_factory=dict_row)

    def audit(conn, caller: Caller, action: str, entity: str, entity_id: str | None,
              before: dict | None = None, after: dict | None = None) -> None:
        conn.execute(
            "INSERT INTO audit_log (actor, action, entity, entity_id, before, after) VALUES (%s,%s,%s,%s,%s,%s)",
            (caller.user_id, action, entity, entity_id,
             Jsonb(before) if before is not None else None, Jsonb(after) if after is not None else None),
        )

    def deny(caller: Caller, action: str, entity: str, entity_id: str | None, why: str) -> HTTPException:
        # Logged in its own transaction so the refusal is kept even though the request fails.
        with connect(caller) as conn:
            audit(conn, caller, "auth.denied", entity, entity_id,
                  after={"tried": action, "why": why, "roles": sorted(caller.roles)})
        return HTTPException(403, why)

    def columns(entity: str) -> list[str]:
        cols = list(SYSTEM) + (["status"] if entity in spec.workflows else []) + list(spec.entities[entity])
        return cols

    def select_sql(entity: str, flt: ReadFilter, extra: sql.Composable | None = None) -> sql.Composed:
        cols = sql.SQL(", ").join(sql.SQL("t.{}").format(sql.Identifier(c)) for c in columns(entity))
        where = [flt.clause] + ([extra] if extra is not None else [])
        return sql.SQL("SELECT {cols} FROM {tbl} t WHERE {where}").format(
            cols=cols, tbl=sql.Identifier(entity), where=sql.SQL(" AND ").join(where))

    def to_json(row: dict) -> dict:
        out = {}
        for k, v in row.items():
            if isinstance(v, uuid.UUID):
                v = str(v)
            elif isinstance(v, (dt.datetime, dt.date)):
                v = v.isoformat()
            elif isinstance(v, decimal.Decimal):
                v = int(v) if v == v.to_integral_value() else float(v)
            out[k] = v
        return out

    def coerce(entity: str, f: Field, value: Any) -> Any:
        where = f"{entity}.{f.name}"
        if value is None:
            if f.required:
                raise HTTPException(422, f"{where} is required")
            return None
        try:
            match f.type:
                case "text" | "long_text" | "file":
                    if not isinstance(value, str):
                        raise ValueError
                    return value
                case "choice":
                    if value in f.internal:
                        raise HTTPException(422, f"{where} '{value}' is set by the system only")
                    if value not in f.of:
                        raise HTTPException(422, f"{where} must be one of: {', '.join(c for c in f.of if c not in f.internal)}")
                    return value
                case "number":
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        raise ValueError
                    return decimal.Decimal(str(value))
                case "money":
                    if isinstance(value, bool) or not isinstance(value, int):
                        raise HTTPException(422, f"{where} is money in minor units: a whole number")
                    return value
                case "bool":
                    if not isinstance(value, bool):
                        raise ValueError
                    return value
                case "date":
                    return dt.date.fromisoformat(value)
                case "datetime":
                    v = dt.datetime.fromisoformat(value)
                    if v.tzinfo is None:
                        raise HTTPException(422, f"{where} needs a time zone")
                    return v
                case "list":
                    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                        raise ValueError
                    return value
                case "ref":
                    return value if f.to == "user" else uuid.UUID(str(value))
        except (ValueError, TypeError):
            raise HTTPException(422, f"{where} is not a valid {f.type}")
        raise HTTPException(422, f"{where} cannot be set")

    def check_refs_readable(conn, caller: Caller, entity: str, values: dict, action: str) -> None:
        """A record may only point at records the caller may read."""
        for name, v in values.items():
            f = spec.entities[entity][name]
            if f.type != "ref" or f.to == "user" or v is None:
                continue
            flt = perms.read_filter(caller, f.to)
            found = flt.clause is not None and conn.execute(
                sql.SQL("SELECT 1 FROM {} t WHERE t.id = %s AND {}").format(sql.Identifier(f.to), flt.clause),
                (v, *flt.params),
            ).fetchone()
            if not found:
                raise deny(caller, action, entity, None, f"{entity}.{name}: no {f.to} you can see with that id")
            if f.to in perms.self_only_entities(caller) and v != perms.person_id(conn, caller, f.to):
                raise deny(caller, action, entity, None, f"{entity}.{name}: you may only name yourself")

    def writable(entity: str, body: dict) -> dict[str, Field]:
        fields = entity_fields(entity)
        bad = [k for k in body if k not in fields or fields[k].computed or fields[k].type == "auto"]
        if "status" in body:
            raise HTTPException(422, "status changes only through moves")
        if bad:
            raise HTTPException(422, f"cannot set: {', '.join(sorted(bad))}")
        return fields

    def check_pairs(entity: str, merged: dict) -> None:
        """Field options that compare two fields: differs_from, not_before."""
        for f in spec.entities[entity].values():
            v = merged.get(f.name)
            if v is None:
                continue
            if f.differs_from and v == merged.get(f.differs_from):
                raise HTTPException(422, f"{entity}.{f.name} cannot be the same as {f.differs_from}")
            if f.not_before and merged.get(f.not_before) is not None and v < merged[f.not_before]:
                raise HTTPException(422, f"{entity}.{f.name} cannot be before {f.not_before}")

    def get_one(conn, caller: Caller, entity: str, rid: uuid.UUID) -> dict | None:
        flt = perms.read_filter(caller, entity)
        if flt.clause is None:
            return None
        return conn.execute(select_sql(entity, flt, sql.SQL("t.id = %s")), (*flt.params, rid)).fetchone()

    def move_options(conn, caller: Caller, entity: str, row: dict, cfg: dict | None = None) -> dict:
        """Moves this caller may make now, and those their role allows but the record does not yet, with why."""
        wf = spec.workflow_of(entity)
        out = {"allowed_moves": [], "blocked_moves": {}}
        if wf is None or row is None:
            return out
        mine = perms.moves(caller)
        cfg = cfg if cfg is not None else Engine.config(conn)
        for m in wf.moves:
            if m.src != row["status"] or m.name not in mine or not (m.who in caller.roles or m.who == "system"):
                continue
            why = engine.check_move(m, row, caller.user_id, cfg, conn)
            if why is None:
                out["allowed_moves"].append(m.name)
            elif why.clears:
                out["blocked_moves"][m.name] = why.why
        return out

    def allowed_moves(conn, caller: Caller, entity: str, row: dict) -> list[str]:
        return move_options(conn, caller, entity, row)["allowed_moves"]

    def parse_id(rid: str) -> uuid.UUID:
        try:
            return uuid.UUID(rid)
        except ValueError:
            raise HTTPException(404, "not found")

    # -- routes -----------------------------------------------------------

    @router.get("/{entity}")
    def list_records(entity: str, request: Request, caller: Caller = Me,
                     limit: int = Query(50, ge=1, le=MAX_PAGE), cursor: str | None = None) -> dict:
        fields = entity_fields(entity)
        flt = perms.read_filter(caller, entity)
        if flt.clause is None:
            raise deny(caller, "read", entity, None, f"you may not read {entity}")

        extra, params = [], list(flt.params)
        reserved = {"limit", "cursor"}
        for key, value in request.query_params.items():
            if key in reserved:
                continue
            if key == "status" and entity in spec.workflows:
                wanted = [s for s in value.split(",") if s]
                unknown = [s for s in wanted if s not in spec.workflows[entity].states]
                if unknown or not wanted:
                    raise HTTPException(422, f"unknown status '{', '.join(unknown) or value}'")
                extra.append(sql.SQL("t.status = ANY(%s)"))
                params.append(wanted)
                continue
            if key not in fields or fields[key].type in ("list",):
                raise HTTPException(422, f"cannot filter on '{key}'")
            f = fields[key]
            coerced = value if f.type in ("text", "long_text", "choice", "file", "auto") else coerce(
                entity, f, json.loads(value) if f.type in ("number", "money", "bool") else value)
            extra.append(sql.SQL("t.{} = %s").format(sql.Identifier(key)))
            params.append(coerced)
        if cursor:
            try:
                at, rid = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
                extra.append(sql.SQL("(t.created_at, t.id) < (%s, %s)"))
                params += [dt.datetime.fromisoformat(at), uuid.UUID(rid)]
            except Exception:
                raise HTTPException(422, "bad cursor")

        q = select_sql(entity, flt, sql.SQL(" AND ").join(extra) if extra else None)
        q = q + sql.SQL(" ORDER BY t.created_at DESC, t.id DESC LIMIT %s")
        with connect(caller) as conn:
            rows = conn.execute(q, (*params, limit + 1)).fetchall()
            more = len(rows) > limit
            rows = rows[:limit]
            items = [to_json(r) for r in rows]
            if entity in spec.workflows:
                cfg = Engine.config(conn)
                for item, r in zip(items, rows):
                    item.update(move_options(conn, caller, entity, r, cfg))
        nxt = None
        if more:
            last = rows[-1]
            nxt = base64.urlsafe_b64encode(f"{last['created_at'].isoformat()}|{last['id']}".encode()).decode()
        return {"items": items, "next_cursor": nxt}

    @router.get("/{entity}/{rid}")
    def read_record(entity: str, rid: str, caller: Caller = Me) -> dict:
        entity_fields(entity)
        with connect(caller) as conn:
            row = get_one(conn, caller, entity, parse_id(rid))
            if row is None:
                raise HTTPException(404, "not found")
            out = to_json(row)
            if entity in spec.workflows:
                out.update(move_options(conn, caller, entity, row))
        return out

    @router.post("/{entity}", status_code=201)
    def create_record(entity: str, caller: Caller = Me, body: dict = Body(...)) -> dict:
        fields = writable(entity, body)
        # A role lent to a stand-in does not let them name stand-ins of their own.
        who = own_roles(caller) if spec.stand_ins and entity == spec.stand_ins.entity else caller
        if not perms.can(who, "create", entity):
            raise deny(caller, "create", entity, None, f"you may not create {entity}")
        values: dict[str, Any] = {}
        for name, f in fields.items():
            if f.computed or f.type == "auto":
                continue
            if f.self_:
                if name in body and body[name] != caller.user_id:
                    raise HTTPException(422, f"{entity}.{name} is always you")
                values[name] = caller.user_id
            elif name in body:
                values[name] = coerce(entity, f, body[name])
            elif f.type == "ref" and f.to == "user" and f.required:
                values[name] = caller.user_id          # e.g. requester: whoever creates it
            elif f.type == "ref" and f.required and f.to in perms.self_only_entities(caller):
                values[name] = _Self(f.to)             # filled in below: the caller's own record
            elif f.required and f.default is None:
                raise HTTPException(422, f"{entity}.{name} is required")
        check_pairs(entity, values)
        with connect(caller) as conn:
            for name, v in values.items():
                if isinstance(v, _Self):
                    me = perms.person_id(conn, caller, v.person)
                    if me is None:
                        raise HTTPException(422, f"{entity}.{name}: you have no {v.person} record")
                    values[name] = me
            check_refs_readable(conn, caller, entity, values, "create")
            names = ["created_by", "updated_by", *values]
            try:
                row = conn.execute(
                    sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING id").format(
                        sql.Identifier(entity),
                        sql.SQL(", ").join(map(sql.Identifier, names)),
                        sql.SQL(", ").join(sql.Placeholder() * len(names))),
                    (caller.user_id, caller.user_id, *values.values()),
                ).fetchone()
            except psycopg.errors.UniqueViolation:
                raise HTTPException(409, f"a {entity} with that value already exists")
            created = conn.execute(select_sql(entity, ReadFilter(sql.SQL("TRUE"), ()), sql.SQL("t.id = %s")),
                                   (row["id"],)).fetchone()
            audit(conn, caller, f"{entity}.created", entity, str(row["id"]), after=to_json(created))
            try:
                engine.after_change(conn, entity, row["id"], set(values), created=True)
            except MoveRefused as e:
                raise HTTPException(e.status, e.detail)
            created = conn.execute(select_sql(entity, ReadFilter(sql.SQL("TRUE"), ()), sql.SQL("t.id = %s")),
                                   (row["id"],)).fetchone()
        return to_json(created)

    @router.patch("/{entity}/{rid}")
    def update_record(entity: str, rid: str, caller: Caller = Me, body: dict = Body(...)) -> dict:
        version = body.pop("version", None)
        fields = writable(entity, body)
        if not isinstance(version, int):
            raise HTTPException(422, "send the record's current version")
        if not body:
            raise HTTPException(422, "nothing to change")
        rid_u = parse_id(rid)
        with connect(caller) as conn:
            before = get_one(conn, caller, entity, rid_u)
            if before is None:
                raise HTTPException(404, "not found")
            if not perms.can(caller, "update", entity):
                raise deny(caller, "update", entity, rid, f"you may not change {entity}")
            values = {k: coerce(entity, fields[k], v) for k, v in body.items()}
            for k in values:
                if fields[k].self_ and str(values[k]) != str(before[k]):
                    raise HTTPException(422, f"{entity}.{k} cannot be changed")
            check_pairs(entity, {**before, **values})
            check_refs_readable(conn, caller, entity, values, "update")
            sets = sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(k)) for k in values)
            try:
                row = conn.execute(
                    sql.SQL("UPDATE {} SET {}, updated_at = now(), updated_by = %s, version = version + 1 "
                            "WHERE id = %s AND version = %s RETURNING id").format(sql.Identifier(entity), sets),
                    (*values.values(), caller.user_id, rid_u, version),
                ).fetchone()
            except psycopg.errors.UniqueViolation:
                raise HTTPException(409, f"a {entity} with that value already exists")
            if row is None:
                raise HTTPException(409, "the record changed since you read it; read it again")
            after = get_one(conn, caller, entity, rid_u)
            changed = [k for k in values if before[k] != after[k]]
            audit(conn, caller, f"{entity}.updated", entity, rid,
                  before={k: to_json(before)[k] for k in changed}, after={k: to_json(after)[k] for k in changed})
            if changed:
                try:
                    engine.after_change(conn, entity, rid_u, set(changed), before=before)
                except MoveRefused as e:
                    raise HTTPException(e.status, e.detail)
                after = get_one(conn, caller, entity, rid_u)
        return to_json(after)

    @router.post("/{entity}/{rid}/moves/{move}")
    def make_move(entity: str, rid: str, move: str, caller: Caller = Me,
                  body: dict = Body(default_factory=dict)) -> dict:
        if entity not in spec.workflows:
            raise HTTPException(404, f"{entity} has no workflow")
        version = body.pop("version", None)
        if not isinstance(version, int):
            raise HTTPException(422, "send the record's current version")
        fields = spec.entities[entity]
        if "status" in body:
            raise HTTPException(422, "the move sets the status")
        unknown = [k for k in body if k not in fields or fields[k].computed]
        if unknown:
            raise HTTPException(422, f"cannot set: {', '.join(sorted(unknown))}")
        rid_u = parse_id(rid)
        with connect(caller) as conn:
            if get_one(conn, caller, entity, rid_u) is None:
                raise HTTPException(404, "not found")
            values = {k: coerce(entity, fields[k], v) for k, v in body.items()}
            check_refs_readable(conn, caller, entity, values, move)
            try:
                with conn.transaction():
                    _, effects = engine.move(conn, caller.user_id, caller.roles, perms.moves(caller),
                                             entity, rid_u, move, values, version)
            except MoveRefused as e:
                if e.status == 403:
                    raise deny(caller, move, entity, rid, e.detail)
                raise HTTPException(e.status, {"message": e.detail, "missing": e.missing} if e.missing else e.detail)
            after = get_one(conn, caller, entity, rid_u)
            out = to_json(after) if after else {"id": rid}
            out.update(move_options(conn, caller, entity, after))
        out["effects"] = {"rules": effects.rules, "timers": effects.timers}
        return out

    @router.get("/{entity}/{rid}/history")
    def history(entity: str, rid: str, caller: Caller = Me) -> dict:
        entity_fields(entity)
        with connect(caller) as conn:
            if get_one(conn, caller, entity, parse_id(rid)) is None:
                raise HTTPException(404, "not found")
            rows = conn.execute(
                "SELECT at, actor, action, before, after FROM audit_log "
                "WHERE entity = %s AND entity_id = %s AND action <> 'auth.denied' ORDER BY id",
                (entity, rid),
            ).fetchall()
        return {"items": [to_json(r) for r in rows]}

    @router.get("/{entity}/{rid}/{field}")
    def download(entity: str, rid: str, field: str, caller: Caller = Me) -> Response:
        """The file in a file field, for anyone who may read the record."""
        f = entity_fields(entity).get(field)
        if f is None or f.type != "file":
            raise HTTPException(404, "not found")
        with connect(caller) as conn:
            row = get_one(conn, caller, entity, parse_id(rid))
        # Only this tenant's own files, whatever key the record holds.
        if row is None or not (row[field] or "").startswith(caller.tenant.storage_prefix):
            raise HTTPException(404, "not found")
        obj = s3().get_object(Bucket=settings.s3_bucket, Key=row[field])
        return Response(obj["Body"].read(), media_type=obj.get("ContentType") or "application/octet-stream")

    return router
