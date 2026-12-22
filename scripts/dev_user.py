"""Development only: add a test user with one role to a tenant's realm.

The generated password is saved to .dev-credentials.json (git-ignored), never printed.

    python -m scripts.dev_user pilot-it tech1 technician
"""
import argparse
import json
import secrets
import sys
from pathlib import Path

from kernel.main import ROLES
from kernel.tenancy import tenant_by_slug
from kernel.keycloak import keycloak_admin

CREDS = Path(__file__).resolve().parent.parent / ".dev-credentials.json"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("tenant")
    ap.add_argument("username")
    ap.add_argument("role", choices=ROLES)
    args = ap.parse_args()

    t = tenant_by_slug(args.tenant)
    if t is None:
        ap.error(f"no tenant {args.tenant}; run scripts.create_tenant first")

    password = secrets.token_urlsafe(18)
    with keycloak_admin() as kc:
        r = kc.post(f"/{t.realm}/users", json={
            "username": args.username,
            "enabled": True,
            "email": f"{args.username}@example.test",
            "emailVerified": True,
            "firstName": args.username,
            "lastName": "Test",
            "credentials": [{"type": "password", "value": password, "temporary": False}],
        })
        if r.status_code == 409:
            ap.error(f"user {args.username} already exists in {t.realm}")
        r.raise_for_status()
        user_id = r.headers["Location"].rsplit("/", 1)[-1]
        role = kc.get(f"/{t.realm}/roles/{args.role}").raise_for_status().json()
        kc.post(f"/{t.realm}/users/{user_id}/role-mappings/realm", json=[role]).raise_for_status()

    creds = json.loads(CREDS.read_text()) if CREDS.exists() else {}
    creds.setdefault(t.slug, {})[args.username] = {"password": password, "role": args.role}
    CREDS.write_text(json.dumps(creds, indent=2))
    CREDS.chmod(0o600)
    print(f"User {args.username} ({args.role}) added to {t.realm}; password saved to {CREDS.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
