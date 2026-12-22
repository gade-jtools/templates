"""End-to-end sign-in checks against the local stack (docker compose up).

Needs tenants pilot-it and other-co, each with a test user made by scripts.dev_user.
"""
import json
import time
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from kernel.config import settings
from kernel.main import app

CREDS = Path(__file__).resolve().parent.parent / ".dev-credentials.json"
client = TestClient(app)


def _user(tenant: str) -> tuple[str, dict]:
    if not CREDS.exists():
        pytest.skip("no .dev-credentials.json; create test users with scripts.dev_user")
    users = json.loads(CREDS.read_text()).get(tenant)
    if not users:
        pytest.skip(f"no test user for {tenant}")
    return next(iter(users.items()))


def token_for(tenant: str, client_id: str | None = None) -> str:
    username, info = _user(tenant)
    r = httpx.post(
        f"{settings.keycloak_url}/realms/t-{tenant}/protocol/openid-connect/token",
        data={
            "grant_type": "password",
            "client_id": client_id or settings.client_id,
            "username": username,
            "password": info["password"],
        },
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def me(token: str | None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.get("/api/me", headers=headers)


def test_signed_in_user_resolves_to_their_tenant():
    username, info = _user("pilot-it")
    r = me(token_for("pilot-it"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["tenant"] == "pilot-it"
    assert body["username"] == username
    assert body["roles"] == [info["role"]]


def test_only_roles_the_templates_define_count(monkeypatch):
    import kernel.auth as auth
    _, info = _user("pilot-it")
    token = token_for("pilot-it")
    monkeypatch.setattr(auth, "_KNOWN_ROLES", auth._KNOWN_ROLES - {info["role"]})
    assert me(token).json()["roles"] == []        # a realm role no loaded template defines is ignored


def test_each_tenant_resolves_separately():
    assert me(token_for("other-co")).json()["tenant"] == "other-co"


def test_missing_token_is_refused():
    assert me(None).status_code == 401


def test_forged_token_is_refused():
    # Right issuer and claims, but signed with a key Keycloak never issued.
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    forged = jwt.encode(
        {"iss": f"{settings.keycloak_url}/realms/t-pilot-it", "sub": "x", "iat": now,
         "exp": now + 300, "azp": settings.client_id,
         "realm_access": {"roles": ["manager"]}},
        key, algorithm="RS256", headers={"kid": "made-up"},
    )
    assert me(forged).status_code == 401


def test_token_from_unknown_realm_is_refused():
    now = int(time.time())
    fake = jwt.encode({"iss": f"{settings.keycloak_url}/realms/nobody", "sub": "x",
                       "iat": now, "exp": now + 300}, "k" * 32, algorithm="HS256")
    assert me(fake).status_code == 401


def test_token_from_other_client_is_refused():
    # Keycloak's built-in admin-cli client exists in every realm.
    try:
        token = token_for("pilot-it", client_id="admin-cli")
    except httpx.HTTPStatusError:
        pytest.skip("admin-cli password grant not allowed in this realm")
    assert me(token).status_code == 401
