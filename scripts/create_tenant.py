"""Create a tenant: its own database, Keycloak realm and storage prefix, then register it.

Run by your team, never from a screen. Safe to re-run: each step skips what already exists.

    python -m scripts.create_tenant pilot-it "IT support pilot"
"""
import argparse
import os
import re
import sys
from pathlib import Path

import httpx
import psycopg
from botocore.exceptions import ClientError
from psycopg import sql

from kernel.config import settings
from kernel import storage
from kernel.keycloak import keycloak_admin
from kernel.tenancy import Tenant, audit, platform_conn, tenant_by_slug

ROOT = Path(__file__).resolve().parent.parent
SLUG = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
# Where the screens are served; comma-separated in APP_ORIGINS for other hosts.
APP_ORIGINS = [o.strip() for o in os.getenv("APP_ORIGINS", "http://localhost:8010").split(",") if o.strip()]
APP_REDIRECTS = [f"{o}/*" for o in APP_ORIGINS]


def names_for(slug: str, name: str) -> Tenant:
    return Tenant(
        slug=slug,
        name=name,
        db_name=f"tenant_{slug.replace('-', '_')}",
        realm=f"t-{slug}",
        storage_prefix=f"tenants/{slug}/",
    )


def ensure_platform_schema() -> None:
    with platform_conn() as conn:
        conn.execute((ROOT / "db/platform.sql").read_text())


def ensure_database(t: Tenant) -> None:
    with psycopg.connect(settings.dsn(settings.platform_db), autocommit=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (t.db_name,)
        ).fetchone()
        if not exists:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(t.db_name)))
            print(f"  database {t.db_name}: created")
        else:
            print(f"  database {t.db_name}: already there")
    with psycopg.connect(settings.dsn(t.db_name)) as conn:
        conn.execute((ROOT / "db/tenant.sql").read_text())


def _create(kc: httpx.Client, path: str, body: dict, what: str) -> None:
    r = kc.post(path, json=body)
    if r.status_code == 409:
        print(f"  {what}: already there")
        return
    r.raise_for_status()
    print(f"  {what}: created")


def ensure_realm(t: Tenant) -> None:
    with keycloak_admin() as kc:
        _create(
            kc,
            "",
            {
                "realm": t.realm,
                "displayName": t.name,
                "enabled": True,
                "registrationAllowed": False,
                "loginWithEmailAllowed": True,
                "bruteForceProtected": True,
            },
            f"realm {t.realm}",
        )
        from kernel.main import ROLES   # the loaded templates' roles
        for role in ROLES:
            _create(kc, f"/{t.realm}/roles", {"name": role}, f"role {role}")
        _create(
            kc,
            f"/{t.realm}/clients",
            {
                "clientId": settings.client_id,
                "publicClient": True,
                "standardFlowEnabled": True,
                "directAccessGrantsEnabled": settings.allow_password_grant,
                "redirectUris": APP_REDIRECTS,
                "webOrigins": APP_ORIGINS,
                "attributes": {"pkce.code.challenge.method": "S256", "post.logout.redirect.uris": "+"},
            },
            f"client {settings.client_id}",
        )
        # Keep an existing client's allowed addresses in step with APP_ORIGINS.
        found = kc.get(f"/{t.realm}/clients", params={"clientId": settings.client_id}).json()
        if found:
            client = found[0]
            attrs = client.get("attributes") or {}
            if (client.get("redirectUris") != APP_REDIRECTS or client.get("webOrigins") != APP_ORIGINS
                    or attrs.get("post.logout.redirect.uris") != "+"):
                client.update(redirectUris=APP_REDIRECTS, webOrigins=APP_ORIGINS,
                              attributes={**attrs, "post.logout.redirect.uris": "+"})
                kc.put(f"/{t.realm}/clients/{client['id']}", json=client).raise_for_status()
                print(f"  client {settings.client_id}: addresses updated")


VIEW = ("view-users", "query-users", "view-realm")


def ensure_service_access(t: Tenant, client_id: str, secret: str, may: tuple[str, ...]) -> None:
    """A service account of the platform's (in the master realm) holds these user roles in this tenant's realm, nothing more."""
    with keycloak_admin() as kc:
        found = kc.get("/master/clients", params={"clientId": client_id}).json()
        if not found:
            _create(kc, "/master/clients", {
                "clientId": client_id,
                "publicClient": False,
                "serviceAccountsEnabled": True,
                "standardFlowEnabled": False,
                "directAccessGrantsEnabled": False,
                "secret": secret,
            }, f"client {client_id}")      # "already there" if another tenant's setup just made it
            found = kc.get("/master/clients", params={"clientId": client_id}).json()
        client = found[0]
        if client.get("secret") and client["secret"] != secret:
            kc.put(f"/master/clients/{client['id']}", json={**client, "secret": secret}).raise_for_status()
            print(f"  client {client_id}: secret updated")
        sa = kc.get(f"/master/clients/{client['id']}/service-account-user").json()
        # In the master realm each tenant realm is managed through a client named "<realm>-realm".
        mgmt = kc.get("/master/clients", params={"clientId": f"{t.realm}-realm"}).json()[0]
        wanted = [kc.get(f"/master/clients/{mgmt['id']}/roles/{name}").json() for name in may]
        have = {r["name"] for r in kc.get(f"/master/users/{sa['id']}/role-mappings/clients/{mgmt['id']}").json()}
        missing = [r for r in wanted if r["name"] not in have]
        if missing:
            kc.post(f"/master/users/{sa['id']}/role-mappings/clients/{mgmt['id']}", json=missing).raise_for_status()
            print(f"  {client_id}: may {', '.join(r['name'] for r in missing)} in {t.realm}")
        else:
            print(f"  {client_id}: access to {t.realm} already there")


def ensure_storage(t: Tenant) -> None:
    s3 = storage.s3()
    try:
        s3.head_bucket(Bucket=settings.s3_bucket)
    except ClientError:
        s3.create_bucket(Bucket=settings.s3_bucket)
        print(f"  bucket {settings.s3_bucket}: created")
    # S3 has no folders; a marker object makes the prefix visible and proves write access.
    s3.put_object(Bucket=settings.s3_bucket, Key=f"{t.storage_prefix}.tenant", Body=t.slug.encode())
    print(f"  storage prefix {t.storage_prefix}: ready")


def register(t: Tenant) -> bool:
    with platform_conn() as conn:
        cur = conn.execute(
            "INSERT INTO tenants (slug, name, db_name, realm, storage_prefix) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (slug) DO NOTHING",
            (t.slug, t.name, t.db_name, t.realm, t.storage_prefix),
        )
        return cur.rowcount == 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("slug", help="lowercase letters, digits and dashes, e.g. pilot-it")
    ap.add_argument("name", help="display name, e.g. 'IT support pilot'")
    args = ap.parse_args()
    if not SLUG.match(args.slug):
        ap.error("slug must start with a letter: lowercase letters, digits and dashes, 2-41 long")

    existing = tenant_by_slug(args.slug) if _registry_ready() else None
    t = existing or names_for(args.slug, args.name)
    print(f"Tenant {t.slug}")
    ensure_platform_schema()
    ensure_database(t)
    ensure_realm(t)
    ensure_service_access(t, settings.lookup_client_id, settings.lookup_secret, VIEW)
    if settings.manage_secret:
        ensure_service_access(t, settings.manage_client_id, settings.manage_secret, (*VIEW, "manage-users"))
    else:
        print("  KEYCLOAK_MANAGE_SECRET is not set: people cannot be managed in the app")
    ensure_storage(t)
    if register(t):
        audit(t, "system", "tenant.created", entity="tenant", entity_id=t.slug,
              after={"db": t.db_name, "realm": t.realm, "prefix": t.storage_prefix})
        print("  registry: added")
    else:
        print("  registry: already there")
    print("Done.")
    return 0


def _registry_ready() -> bool:
    with platform_conn() as conn:
        return conn.execute("SELECT to_regclass('tenants') IS NOT NULL AS ok").fetchone()["ok"]


if __name__ == "__main__":
    sys.exit(main())
