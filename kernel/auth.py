"""Checks Keycloak tokens and resolves the tenant from the token, never from the URL.

Each tenant has its own realm, so the token's issuer names the realm and the
realm names the tenant. Only issuers on our own Keycloak are accepted.
"""
from dataclasses import dataclass
from functools import lru_cache

import jwt
from fastapi import Depends, HTTPException, Request

from .config import settings
from .tenancy import Tenant, tenant_by_realm

# The kernel's one role: a tenant's own people, settings and audit log (kernel/admin.py).
ADMIN = "admin"
ISSUER_PREFIX = f"{settings.keycloak_url}/realms/"


@dataclass(frozen=True)
class Caller:
    tenant: Tenant
    user_id: str
    username: str
    roles: frozenset[str]
    delegated: frozenset[str] = frozenset()   # roles held today only as someone's stand-in
    standing_in_for: tuple = ()               # ({"user": id, "until": date}, ...) for the screens


@lru_cache(maxsize=256)
def _jwks(realm: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(f"{ISSUER_PREFIX}{realm}/protocol/openid-connect/certs")


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(401, detail, headers={"WWW-Authenticate": "Bearer"})


def verify_token(token: str) -> Caller:
    try:
        unverified = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        raise _unauthorized("malformed token")

    issuer = unverified.get("iss", "")
    if not issuer.startswith(ISSUER_PREFIX):
        raise _unauthorized("token not issued by this platform's Keycloak")
    realm = issuer.removeprefix(ISSUER_PREFIX)
    if not realm or "/" in realm:
        raise _unauthorized("bad issuer")

    tenant = tenant_by_realm(realm)
    if tenant is None:
        raise _unauthorized("unknown tenant")

    try:
        key = _jwks(realm).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            issuer=issuer,
            options={"require": ["exp", "iat", "iss", "sub"], "verify_aud": False},
        )
    except jwt.PyJWTError as e:
        raise _unauthorized(f"invalid token: {e.__class__.__name__}")

    # Keycloak access tokens name the client in azp; only our client's tokens count.
    if claims.get("azp") != settings.client_id:
        raise _unauthorized("token issued to another client")

    realm_roles = set(claims.get("realm_access", {}).get("roles", []))
    return Caller(
        tenant=tenant,
        user_id=claims["sub"],
        username=claims.get("preferred_username", ""),
        roles=frozenset(realm_roles & _KNOWN_ROLES),
    )


# The roles the loaded templates define (their specs' `roles:`); set once at start-up by
# use_roles. A token's other realm roles (Keycloak's own defaults) are ignored.
_KNOWN_ROLES: frozenset[str] = frozenset()


def use_roles(roles) -> None:
    global _KNOWN_ROLES
    _KNOWN_ROLES = frozenset(roles)


def current_caller(request: Request) -> Caller:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise _unauthorized("missing bearer token")
    return verify_token(token)


CallerDep = Depends(current_caller)
