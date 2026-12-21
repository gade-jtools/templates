"""Shared setup for tests that need the local stack.

The API tests use their own tenant, api-test, with one user per role, so they
never touch the pilot's data. It is created on first use and reused after.
"""
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from app.config import ROLES, settings

ROOT = Path(__file__).resolve().parent.parent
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


@pytest.fixture(scope="session")
def api_tenant() -> dict[str, dict]:
    """Ensures tenant api-test, the spec's tables and one user per role; returns their credentials."""
    if not _stack_up():
        pytest.skip("local stack not running (docker compose up -d)")
    _run("scripts.create_tenant", API_TENANT, "API test tenant")
    _run("scripts.apply_spec", API_TENANT, "templates/work_orders.yaml")
    have = json.loads(CREDS.read_text()).get(API_TENANT, {}) if CREDS.exists() else {}
    for username, role in API_USERS.items():
        if username not in have:
            _run("scripts.dev_user", API_TENANT, username, role)
    return json.loads(CREDS.read_text())[API_TENANT]
