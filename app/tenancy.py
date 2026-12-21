"""Tenant registry: maps each tenant to its own database, Keycloak realm and storage prefix."""
from dataclasses import dataclass

import psycopg
from psycopg.rows import dict_row

from .config import settings


@dataclass(frozen=True)
class Tenant:
    slug: str
    name: str
    db_name: str
    realm: str
    storage_prefix: str


def platform_conn() -> psycopg.Connection:
    return psycopg.connect(settings.dsn(settings.platform_db), row_factory=dict_row)


def tenant_conn(tenant: Tenant) -> psycopg.Connection:
    return psycopg.connect(settings.dsn(tenant.db_name), row_factory=dict_row)


def _fetch(where: str, value: str) -> Tenant | None:
    with platform_conn() as conn:
        row = conn.execute(
            f"SELECT slug, name, db_name, realm, storage_prefix FROM tenants WHERE {where} = %s",
            (value,),
        ).fetchone()
    return Tenant(**row) if row else None


_by_realm: dict[str, Tenant] = {}


def tenant_by_realm(realm: str) -> Tenant | None:
    # Cache only hits, so a tenant created after a miss is found on the next request.
    if realm not in _by_realm:
        tenant = _fetch("realm", realm)
        if tenant is None:
            return None
        _by_realm[realm] = tenant
    return _by_realm[realm]


def tenant_by_slug(slug: str) -> Tenant | None:
    return _fetch("slug", slug)


def audit(tenant: Tenant, actor: str, action: str, **fields) -> None:
    """Append one entry to the tenant's audit log."""
    from psycopg.types.json import Jsonb

    with tenant_conn(tenant) as conn:
        conn.execute(
            "INSERT INTO audit_log (actor, action, entity, entity_id, before, after) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (
                actor,
                action,
                fields.get("entity"),
                fields.get("entity_id"),
                Jsonb(fields["before"]) if fields.get("before") is not None else None,
                Jsonb(fields["after"]) if fields.get("after") is not None else None,
            ),
        )
