"""Make someone an admin of a tenant: its first one, who then adds everyone else on the admin pages.

    python -m scripts.add_admin pilot-it ada ada@example.com Ada Lovelace

Someone new gets a temporary password, printed once on a terminal; they must change it when they first
sign in. Where the output is kept, as in a deployment's task logs, none is made: set a temporary one in
Keycloak's own admin pages. Someone who can already sign in only gains the role.
"""
import argparse
import sys

from kernel.admin import PERSON
from kernel.auth import ADMIN
from kernel.keycloak import keycloak_admin
from kernel.main import ROLES
from kernel.people import People, PeopleError
from kernel.tenancy import audit, tenant_by_slug


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for arg in ("tenant", "username", "email", "first_name", "last_name"):
        ap.add_argument(arg)
    args = ap.parse_args()
    t = tenant_by_slug(args.tenant)
    if t is None:
        ap.error(f"no tenant {args.tenant}; run scripts.create_tenant first")

    with keycloak_admin() as kc:
        people = People(kc, t.realm, ROLES)
        try:
            person, password = people.find(args.username), None
            if person is None:
                person, password = people.add(args.username, args.email, args.first_name, args.last_name, [ADMIN],
                                              with_password=sys.stdout.isatty())
                action = "person.added"
            elif ADMIN in person["roles"]:
                print(f"{person['username']} is already an admin of {t.slug}.")
                return 0
            else:
                person, action = people.change(person["id"], {}, roles={*person["roles"], ADMIN}), "person.changed"
        except PeopleError as e:
            print(f"Refused: {e.detail}", file=sys.stderr)
            return 1
    audit(t, "system", action, entity=PERSON, entity_id=person["id"], after={"roles": person["roles"]})
    print(f"{person['username']} is now an admin of {t.slug}.")
    if password:
        print(f"Temporary password, shown only now: {password}")
    elif action == "person.added":
        print("No password was made, as this output may be kept: set a temporary one in Keycloak's admin pages.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
