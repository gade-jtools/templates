"""The API and screens for the templates this deployment names, loaded together from their specs."""
import os
from pathlib import Path

from fastapi import FastAPI

from . import reports as reports_mod
from . import spec as spec_mod
from .admin import build_admin_router
from .api import build_router
from .notifications import build_notifications_router
from .screens_api import build_screens_router, forget_name, names
from .search import build_search_router
from .views import build_views_router
from .auth import ADMIN, Caller, CallerDep, use_roles

# The deployment's templates: comma-separated spec files, combined and checked as one; the first
# names the app. The kernel ships none: without any it runs with no records or screens of its own.
SPEC_PATHS = [Path(p.strip()) for p in os.getenv("SPEC_PATHS", "").split(",") if p.strip()]

# Read and check the specs at start-up: a spec that fails its checks stops the app starting.
SPEC = spec_mod.load_all(SPEC_PATHS)
REPORTS = reports_mod.load(SPEC, SPEC_PATHS)     # the templates' own report code
ROLES = [*SPEC.roles, ADMIN]     # every role the loaded templates define, and the kernel's own
use_roles(ROLES)

app = FastAPI(title="Application platform kernel", version="0.6.0")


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
    return {"name": SPEC.title or "Platform", "keycloak_url": settings.keycloak_url, "client_id": settings.client_id}


# Generated routes come last so "me", "notifications", "files", "reports" and "_spec" are never read as entity names.
app.include_router(build_admin_router(SPEC, ROLES, names, forget_name))
app.include_router(build_notifications_router(SPEC))
app.include_router(build_search_router(SPEC, names))
app.include_router(build_views_router(SPEC, names))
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
