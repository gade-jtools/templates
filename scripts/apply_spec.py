"""Check a template spec and create or update its tables in one tenant's database.

    python -m scripts.apply_spec pilot-it templates/work_orders.yaml --dry-run
    python -m scripts.apply_spec pilot-it templates/work_orders.yaml
"""
import argparse
import sys

import psycopg
from psycopg.rows import dict_row

from app import schema, spec
from app.config import settings
from app.tenancy import tenant_by_slug


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("tenant")
    ap.add_argument("spec_path")
    ap.add_argument("--dry-run", action="store_true", help="show the plan, change nothing")
    args = ap.parse_args()

    t = tenant_by_slug(args.tenant)
    if t is None:
        ap.error(f"no tenant {args.tenant}")
    try:
        s = spec.load(args.spec_path)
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
