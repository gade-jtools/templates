"""Keycloak access.

keycloak_admin(): full admin, for the setup scripts only (realms, clients, roles).
keycloak_lookup(): the platform-lookup service account, for the running app and
scheduler. create_tenant grants it view-users in each tenant realm and nothing else.
keycloak_manage(): the platform-manage service account, for the admin pages only. It may also
manage users in each tenant realm.
"""
import httpx
from fastapi import HTTPException

from .config import settings


def keycloak_admin() -> httpx.Client:
    r = httpx.post(
        f"{settings.keycloak_url}/realms/master/protocol/openid-connect/token",
        data={
            "grant_type": "password",
            "client_id": "admin-cli",
            "username": settings.keycloak_admin,
            "password": settings.keycloak_admin_password,
        },
        timeout=10,
    )
    r.raise_for_status()
    return httpx.Client(
        base_url=f"{settings.keycloak_url}/admin/realms",
        headers={"Authorization": f"Bearer {r.json()['access_token']}"},
        timeout=10,
    )


def _service(client_id: str, secret: str) -> httpx.Client:
    r = httpx.post(
        f"{settings.keycloak_url}/realms/master/protocol/openid-connect/token",
        data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret},
        timeout=10,
    )
    r.raise_for_status()
    return httpx.Client(
        base_url=f"{settings.keycloak_url}/admin/realms",
        headers={"Authorization": f"Bearer {r.json()['access_token']}"},
        timeout=10,
    )


def keycloak_lookup() -> httpx.Client:
    return _service(settings.lookup_client_id, settings.lookup_secret)


def keycloak_manage() -> httpx.Client:
    if not settings.manage_secret:
        raise HTTPException(503, "managing people is not set up here: KEYCLOAK_MANAGE_SECRET is missing")
    return _service(settings.manage_client_id, settings.manage_secret)


def display_name(user: dict) -> str:
    """How a person is shown on the screens: "First Last", or their username."""
    return " ".join(p for p in (user.get("firstName"), user.get("lastName")) if p) or user.get("username", "")


def user_by_email(kc: httpx.Client, realm: str, email: str) -> dict | None:
    r = kc.get(f"/{realm}/users", params={"email": email, "exact": "true"})
    r.raise_for_status()
    users = r.json()
    return users[0] if len(users) == 1 else None


def user_by_id(kc: httpx.Client, realm: str, user_id: str) -> dict | None:
    r = kc.get(f"/{realm}/users/{user_id}")
    return r.json() if r.status_code == 200 else None
