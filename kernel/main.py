"""The API and screens for the templates named in templates/load.yaml, loaded together from their specs."""
import os
from pathlib import Path

import yaml
from fastapi import FastAPI

from . import reports as reports_mod
from . import spec as spec_mod
from .api import build_router
from .screens_api import build_screens_router
from .auth import Caller, CallerDep, use_roles

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
# Comma-separated spec files in SPEC_PATHS load others; all are combined and checked as one.
SPEC_PATHS = [Path(p) for p in os.getenv("SPEC_PATHS", "").split(",") if p] or [
    TEMPLATES / name / "template.yaml" for name in yaml.safe_load((TEMPLATES / "load.yaml").read_text())["load"]]

# Read and check the specs at start-up: a spec that fails its checks stops the app starting.
SPEC = spec_mod.load_all(SPEC_PATHS)
REPORTS = reports_mod.load(SPEC, SPEC_PATHS)     # the templates' own report code
ROLES = list(SPEC.roles)     # every role the loaded templates define
use_roles(ROLES)

app = FastAPI(title="Business app templates", version="0.6.0")


@app.get("/health")
def health() -> dict:
    return {"ok": True, "template": SPEC.template, "spec_version": SPEC.version, "spec_digest": SPEC.digest}


@app.get("/api/me")
def me(caller: Caller = CallerDep) -> dict:
    """Who the caller is and which tenant the token resolved to."""
    return {
        "tenant": caller.tenant.slug,
        "user_id": caller.user_id,
        "username": caller.username,
        "roles": sorted(caller.roles),
    }


@app.get("/api/config")
def public_config() -> dict:
    """The app's name, and where the screens send people to sign in. Public: it holds no secrets."""
    from .config import settings
    return {"name": SPEC.title, "keycloak_url": settings.keycloak_url, "client_id": settings.client_id}


@app.get("/api/notifications")
def my_notifications(caller: Caller = CallerDep, unread: bool = True) -> dict:
    """Notifications to the caller, or to any role the caller has."""
    import psycopg
    from psycopg.rows import dict_row
    from .config import settings
    with psycopg.connect(settings.dsn(caller.tenant.db_name), row_factory=dict_row) as conn:
        rows = conn.execute(
            "SELECT id, at, entity, entity_id, message, read_at FROM notifications "
            "WHERE (to_user = %s OR to_role = ANY(%s)) AND (NOT %s OR read_at IS NULL) ORDER BY id DESC LIMIT 100",
            (caller.user_id, list(caller.roles), unread)).fetchall()
    return {"items": [{**r, "at": r["at"].isoformat(), "entity_id": str(r["entity_id"]) if r["entity_id"] else None,
                       "read_at": r["read_at"].isoformat() if r["read_at"] else None} for r in rows]}


# Generated routes come last so "me", "files", "reports" and "_spec" are never read as entity names.
app.include_router(build_screens_router(SPEC, REPORTS))
app.include_router(build_router(SPEC))

# The screens: one static page that draws itself from /api/_spec.
from fastapi.staticfiles import StaticFiles  # noqa: E402

STATIC = Path(__file__).resolve().parent.parent / "web"


class Screens(StaticFiles):
    """Browsers revalidate on every load (a cheap 304 when unchanged), so a deploy reaches everyone."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/", Screens(directory=STATIC, html=True), name="web")
