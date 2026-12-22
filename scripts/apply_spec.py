"""Check the template specs and create or update their tables in one tenant's database.

    python -m scripts.apply_spec pilot-it --dry-run     # the app's specs (work orders and approvals)
    python -m scripts.apply_spec pilot-it
    python -m scripts.apply_spec pilot-it templates/work_orders/template.yaml templates/approvals/template.yaml

Every template the app loads must be applied together: a table not in the specs
is refused, since dropping it would lose its data.
"""
import argparse
import sys

import psycopg
from psycopg.rows import dict_row

from kernel import schema, spec
from kernel.config import settings
from kernel.tenancy import tenant_by_slug


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("tenant")
    ap.add_argument("spec_paths", nargs="*", help="default: the specs the app loads")
    ap.add_argument("--dry-run", action="store_true", help="show the plan, change nothing")
    args = ap.parse_args()

    t = tenant_by_slug(args.tenant)
    if t is None:
        ap.error(f"no tenant {args.tenant}")
    try:
        from kernel.main import SPEC_PATHS
        s = spec.load_all(args.spec_paths or SPEC_PATHS)
    except spec.SpecError as e:
        print(e, file=sys.stderr)
        return 1
    print(f"Spec {s.template} {s.version} ({s.digest}) checked; tenant {t.slug}")

    with psycopg.connect(settings.dsn(t.db_name), row_factory=dict_row) as conn:
        try:
            if args.dry_run:
                steps = schema.plan(conn, s)
                conn.rollback()
            else:
                steps = schema.apply(conn, s)
        except schema.SchemaRefused as e:
            print(e, file=sys.stderr)
            return 1
    for step in steps:
        print(f"  {'would ' if args.dry_run else ''}{step.says}")
    print("Dry run: nothing changed." if args.dry_run else f"Applied {len(steps)} steps.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
