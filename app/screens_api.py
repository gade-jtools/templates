"""Routes the screens need beyond the generated API.

GET  /api/_spec                    the caller's screens, and the fields and moves they use
POST /api/files                    upload a photo, signature or document to the tenant's storage
GET  /api/attachment/{id}/file     download an attachment's file, if the caller may read the attachment
GET  /api/reports/{name}           a manager report named in the spec
POST /api/import/{entity}          CSV import; ?dry_run=false to write (dry run is the default)
GET  /api/export/{entity}          CSV export of what the caller may read, in import's columns

Registered before the generated routes, so these names are never read as entities.
"""
from __future__ import annotations

import re
import uuid

import psycopg
from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import PlainTextResponse, Response
from psycopg import sql
from psycopg.rows import dict_row

from . import csv_io
from .auth import Caller, CallerDep  # noqa: F401
from .standins import caller_dep
from .config import settings
from .permissions import Permissions
from .spec import Spec, person_user_field
from .storage import s3

MAX_FILE_BYTES = 10 * 1024 * 1024
FILE_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "application/pdf": ".pdf"}


_NAMES: dict[tuple[str, str], tuple[float, str]] = {}  # (realm, user id) -> (fetched at, name)
_NAMES_TTL = 300


def _names(realm: str, ids: list[str]) -> dict[str, str]:
    """User id -> "First Last" (or username), cached for five minutes. Unknown ids are left out."""
    import time
    from .keycloak import keycloak_lookup, user_by_id

    now, out, missing = time.monotonic(), {}, []
    for i in ids:
        hit = _NAMES.get((realm, i))
        if hit and now - hit[0] < _NAMES_TTL:
            out[i] = hit[1]
        else:
            missing.append(i)
    if missing:
        with keycloak_lookup() as kc:
            for i in missing:
                u = user_by_id(kc, realm, i)
                if u:
                    name = " ".join(p for p in (u.get("firstName"), u.get("lastName")) if p) or u.get("username", "")
                    _NAMES[(realm, i)] = (now, name)
                    out[i] = name
    return out


def build_screens_router(spec: Spec) -> APIRouter:
    router = APIRouter(prefix="/api")
    perms = Permissions(spec)
    Me = caller_dep(spec)

    def connect(caller: Caller):
        return psycopg.connect(settings.dsn(caller.tenant.db_name), row_factory=dict_row)

    @router.get("/_spec")
    def my_spec(caller: Caller = Me) -> dict:
        forms = {name: f for name, f in spec.forms.items() if f.get("role") in caller.roles}
        if spec.stand_ins and caller.delegated:
            # Someone only standing in does not get the screen to name stand-ins.
            forms = {n: f for n, f in forms.items()
                     if not (f.get("kind") == "create" and f.get("entity") == spec.stand_ins.entity
                             and f.get("role") in caller.delegated)}
        entities = {}
        for ename, fields in spec.entities.items():
            if perms.read_filter(caller, ename).clause is None and not perms.can(caller, "create", ename):
                continue
            entities[ename] = {
                "fields": {n: {"type": f.type, "required": f.required, "computed": f.computed,
                               "of": [c for c in f.of if c not in f.internal],
                               "to": f.to, "default": f.default, "unique": f.unique}
                           for n, f in fields.items()},
                # A person record (one sign-in, one record): the field holding the sign-in.
                "person": person_user_field(spec, ename),
                # The field holding the time it must be finished by, if it has a clock.
                "clock": spec.clocks[ename].field if ename in spec.clocks else None,
                "can_create": perms.can(caller, "create", ename),
                "can_update": perms.can(caller, "update", ename),
            }
        moves = [{"name": m.name, "entity": m.entity, "label": m.label, "from": m.src, "to": m.dst,
                  "who": m.who, "needs": list(m.needs)}
                 for wf in spec.workflows.values() for m in wf.moves if m.name in perms.moves(caller)]
        covering = _names(caller.tenant.realm, [s["user"] for s in caller.standing_in_for])
        return {"standing_in_for": [{"name": covering.get(s["user"], "someone"), "until": s["until"]}
                                    for s in caller.standing_in_for],
                "template": spec.template, "version": spec.version, "tenant": caller.tenant.slug,
                "username": caller.username, "roles": sorted(caller.roles),
                "forms": forms, "entities": entities, "moves": moves,
                "workflows": {e: list(wf.states) for e, wf in spec.workflows.items()}}

    @router.get("/_people")
    def people(ids: str, caller: Caller = Me) -> dict:
        """Display names for Keycloak user ids in the caller's own tenant, at most 100 at a time."""
        wanted = [i for i in dict.fromkeys(ids.split(",")) if i]
        if len(wanted) > 100:
            raise HTTPException(422, "at most 100 ids")
        for i in wanted:
            try:
                uuid.UUID(i)
            except ValueError:
                raise HTTPException(422, f"not a user id: {i}") from None
        return {"names": _names(caller.tenant.realm, wanted)}

    @router.get("/_people/choices")
    def people_choices(entity: str, field: str, caller: Caller = Me) -> dict:
        """People to pick for a user field, for someone who may fill that field in: names only, no emails."""
        f = spec.entities.get(entity, {}).get(field)
        if f is None or (f.type, f.to) != ("ref", "user") or f.self_:
            raise HTTPException(404, "no such user field")
        who = caller
        if spec.stand_ins and entity == spec.stand_ins.entity:
            from .standins import own_roles
            who = own_roles(caller)
        if not (perms.can(who, "create", entity) or perms.can(who, "update", entity)):
            raise HTTPException(403, f"you may not fill in {entity}.{field}")
        from .keycloak import keycloak_lookup
        with keycloak_lookup() as kc:
            r = kc.get(f"/{caller.tenant.realm}/users", params={"max": 500, "briefRepresentation": "true"})
            r.raise_for_status()
            users = [u for u in r.json() if u.get("enabled", True) and not u.get("username", "").startswith("service-account-")]
        people = [{"id": u["id"],
                   "name": " ".join(p for p in (u.get("firstName"), u.get("lastName")) if p) or u.get("username", "")}
                  for u in users if u["id"] != caller.user_id]
        return {"items": sorted(people, key=lambda p: p["name"].lower())}

    @router.post("/files", status_code=201)
    async def upload(caller: Caller = Me, file: UploadFile = File(...)) -> dict:
        if not any(perms.can(caller, "create", e) for e in spec.entities
                   if any(f.type == "file" for f in spec.entities[e].values())):
            raise HTTPException(403, "you may not upload files")
        ext = FILE_TYPES.get(file.content_type or "")
        if ext is None:
            raise HTTPException(415, "only PNG, JPEG and PDF files")
        data = await file.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise HTTPException(413, "files are limited to 10 MB")
        stem = re.sub(r"[^a-zA-Z0-9_-]", "-", (file.filename or "file").rsplit(".", 1)[0])[:40]
        key = f"{caller.tenant.storage_prefix}uploads/{uuid.uuid4()}-{stem}{ext}"
        s3().put_object(Bucket=settings.s3_bucket, Key=key, Body=data, ContentType=file.content_type)
        return {"file": key, "bytes": len(data), "content_type": file.content_type}

    @router.get("/attachment/{rid}/file")
    def download(rid: str, caller: Caller = Me) -> Response:
        flt = perms.read_filter(caller, "attachment")
        try:
            rid_u = uuid.UUID(rid)
        except ValueError:
            raise HTTPException(404, "not found")
        if flt.clause is None:
            raise HTTPException(404, "not found")
        with connect(caller) as conn:
            row = conn.execute(sql.SQL("SELECT t.file FROM attachment t WHERE t.id = %s AND {}").format(flt.clause),
                               (rid_u, *flt.params)).fetchone()
        if row is None or not row["file"].startswith(caller.tenant.storage_prefix):
            raise HTTPException(404, "not found")
        obj = s3().get_object(Bucket=settings.s3_bucket, Key=row["file"])
        return Response(obj["Body"].read(), media_type=obj.get("ContentType") or "application/octet-stream")

    @router.get("/reports/{name}")
    def report(name: str, caller: Caller = Me) -> dict:
        allowed = {r for f in spec.forms.values() if f.get("kind") == "report" and f.get("role") in caller.roles
                   for r in f.get("reports") or []}
        if name not in allowed:
            raise HTTPException(404, "no such report for you")
        with connect(caller) as conn:
            if name == "overdue":
                rows = conn.execute(
                    "SELECT w.id, w.number, w.title, w.status, w.priority, w.due_by, s.name AS site "
                    "FROM work_order w JOIN site s ON s.id = w.site "
                    "WHERE w.due_by < now() AND w.status NOT IN ('completed', 'closed', 'rejected') "
                    "ORDER BY w.due_by").fetchall()
            else:
                rows = conn.execute(
                    "SELECT s.name AS site, count(DISTINCT w.id) AS jobs, "
                    "coalesce((SELECT sum(p.quantity * p.unit_cost) FROM part_used p JOIN work_order w2 "
                    "  ON w2.id = p.work_order WHERE w2.site = s.id), 0)::bigint AS parts, "
                    "coalesce((SELECT sum(extract(epoch FROM (t.\"end\" - t.start)) / 3600 * t.rate) "
                    "  FROM time_entry t JOIN work_order w3 ON w3.id = t.work_order WHERE w3.site = s.id), 0)::bigint AS time "
                    "FROM site s LEFT JOIN work_order w ON w.site = s.id GROUP BY s.id, s.name ORDER BY s.name").fetchall()
                for r in rows:
                    r["total"] = r["parts"] + r["time"]
        out = []
        for r in rows:
            out.append({k: (str(v) if isinstance(v, uuid.UUID) else v.isoformat() if hasattr(v, "isoformat") else v)
                        for k, v in r.items()})
        return {"report": name, "items": out}

    @router.post("/import/{entity}")
    async def import_file(entity: str, caller: Caller = Me, file: UploadFile = File(...),
                          dry_run: bool = True) -> dict:
        if entity not in spec.entities:
            raise HTTPException(404, f"no entity '{entity}'")
        if not (perms.can(caller, "create", entity) and perms.can(caller, "update", entity)):
            raise HTTPException(403, f"you may not import {entity}")
        data = await file.read(5 * 1024 * 1024 + 1)
        if len(data) > 5 * 1024 * 1024:
            raise HTTPException(413, "CSV files are limited to 5 MB")
        with connect(caller) as conn:
            try:
                report = csv_io.import_csv(spec, conn, caller.tenant.realm, entity, data,
                                           caller.user_id, file.filename or "upload.csv", dry_run)
            except csv_io.ImportRefused as e:
                raise HTTPException(422, str(e))
        return report.as_dict()

    @router.get("/export/{entity}")
    def export_file(entity: str, caller: Caller = Me) -> PlainTextResponse:
        if entity not in spec.entities:
            raise HTTPException(404, f"no entity '{entity}'")
        flt = perms.read_filter(caller, entity)
        if flt.clause is None:
            raise HTTPException(403, f"you may not read {entity}")
        with connect(caller) as conn:
            body = csv_io.export_csv(spec, conn, caller.tenant.realm, entity, flt.clause, flt.params)
        return PlainTextResponse(body, media_type="text/csv",
                                 headers={"Content-Disposition": f'attachment; filename="{entity}.csv"'})

    return router
