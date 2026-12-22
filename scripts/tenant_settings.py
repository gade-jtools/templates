"""Show or change a tenant's settings. Shows the change and asks nothing: add --apply to write.

    python -m scripts.tenant_settings pilot-it                        # every setting, with what it is for
    python -m scripts.tenant_settings pilot-it --tz Europe/London --days mon-fri --hours 08:30-17:00
    python -m scripts.tenant_settings pilot-it --set cost_limit=1000 --set sla_minutes.urgent=4h --apply
    python -m scripts.tenant_settings pilot-it --set approval_level1_limit_by_kind.expense=default --apply

The working calendar (--tz, --days, --hours) belongs to the platform; every other setting is
declared by a template and set with --set NAME=VALUE, or NAME.CHOICE=VALUE for one with a value
per choice. Amounts like 1000 or 1,000.50; durations are working time: 90m, 4h, or 1d for one
working day. New settings apply to changes made from now on; existing due-by times are kept.
"""
import argparse
import json
import sys

import psycopg
from psycopg.rows import dict_row

from kernel import tenant_settings as ts
from kernel.config import settings
from kernel.tenancy import tenant_by_slug


def main() -> int:
    from kernel.main import SPEC

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                 epilog="settings: " + ", ".join(SPEC.settings))
    ap.add_argument("tenant")
    ap.add_argument("--tz", help="time zone, e.g. Europe/London")
    ap.add_argument("--days", help="working days, e.g. mon-fri or mon,tue,wed")
    ap.add_argument("--hours", help="working hours, e.g. 09:00-17:00")
    ap.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                    help="a template setting, or NAME.CHOICE=VALUE; repeat for each")
    ap.add_argument("--apply", action="store_true", help="write the changes (default: show them only)")
    args = ap.parse_args()

    t = tenant_by_slug(args.tenant)
    if t is None:
        ap.error(f"no tenant {args.tenant}")

    with psycopg.connect(settings.dsn(t.db_name), row_factory=dict_row) as conn:
        current = ts.read(conn)
        try:
            changes = ts.plan(current, SPEC, tz=args.tz, days=args.days, hours=args.hours, sets=args.set)
        except ts.SettingsError as e:
            print(f"Refused: {e}", file=sys.stderr)
            return 1
        if not changes:
            print(f"Settings for {t.slug}:")
            print("\n".join(ts.describe(SPEC, current)))
            return 0
        for k, v in changes.items():
            print(f"  {k}: {json.dumps(current.get(k))} -> {json.dumps(v)}")
        if not args.apply:
            print("Nothing written. Add --apply to write.")
            return 0
        ts.write(conn, changes)
    print("Written. Applies to changes from now on; existing due-by times are kept.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
