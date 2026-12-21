"""Keycloak admin access, for the setup scripts and for looking up users by email.

Uses the bootstrap admin locally. In AWS this should be a service-account client
limited to viewing users in tenant realms.
"""
import httpx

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


def user_by_email(kc: httpx.Client, realm: str, email: str) -> dict | None:
    r = kc.get(f"/{realm}/users", params={"email": email, "exact": "true"})
    r.raise_for_status()
    users = r.json()
    return users[0] if len(users) == 1 else None


def user_by_id(kc: httpx.Client, realm: str, user_id: str) -> dict | None:
    r = kc.get(f"/{realm}/users/{user_id}")
    return r.json() if r.status_code == 200 else None
