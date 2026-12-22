"""Shared setup for tests that need the local stack.

The API tests use their own tenant, api-test, with one user per role, so they
never touch the pilot's data. It is created on first use and reused after; each
test run starts by emptying its records, so it holds only the latest run's data.
The audit log is kept: it is append-only by design.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
# The kernel has no templates of its own; the tests run it, and the scripts they start, on two examples.
os.environ["SPEC_PATHS"] = ",".join(str(ROOT / "examples" / t / "template.yaml") for t in ("work_orders", "approvals"))

from kernel.config import settings  # noqa: E402
from kernel.main import ROLES  # noqa: E402

CREDS = ROOT / ".dev-credentials.json"
API_TENANT = "api-test"
API_USERS = {f"{role}1": role for role in ROLES} | {"requester2": "requester", "technician2": "technician"}


def _run(*args: str) -> None:
    subprocess.run([sys.executable, "-m", *args], cwd=ROOT, check=True, capture_output=True)


def _stack_up() -> bool:
    try:
        return httpx.get(f"{settings.keycloak_url}/realms/master", timeout=3).status_code == 200
    except httpx.HTTPError:
        return False


def _empty_records(slug: str) -> None:
    """Remove every record the spec owns, plus timers and notifications. Test tenant only."""
    assert slug == API_TENANT, "only the test tenant is ever emptied"
    import psycopg
    from psycopg import sql

    from kernel.main import SPEC
    from kernel.tenancy import tenant_by_slug

    t = tenant_by_slug(slug)
    tables = [*SPEC.entities, "timers", "notifications", "notification_reads", "email_outbox", "sla_pauses", "saved_views"]
    with psycopg.connect(settings.dsn(t.db_name)) as conn:
        conn.execute(sql.SQL("TRUNCATE {} CASCADE").format(sql.SQL(", ").join(map(sql.Identifier, tables))))


@pytest.fixture(scope="session")
def api_tenant() -> dict[str, dict]:
    """Ensures tenant api-test, the spec's tables and one user per role; returns their credentials."""
    if not _stack_up():
        pytest.skip("local stack not running (docker compose up -d)")
    _run("scripts.create_tenant", API_TENANT, "API test tenant")
    _run("scripts.apply_spec", API_TENANT)
    _empty_records(API_TENANT)
    have = json.loads(CREDS.read_text()).get(API_TENANT, {}) if CREDS.exists() else {}
    for username, role in API_USERS.items():
        if username not in have:
            _run("scripts.dev_user", API_TENANT, username, role)
    return json.loads(CREDS.read_text())[API_TENANT]
