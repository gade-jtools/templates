"""Show or change a tenant's settings. Shows the change and asks nothing: add --apply to write.

    python -m scripts.tenant_settings pilot-it
    python -m scripts.tenant_settings pilot-it --tz Europe/London --days mon-fri --hours 08:30-17:00
    python -m scripts.tenant_settings pilot-it --sla urgent=4h --sla high=1d --sla normal=3d --apply
    python -m scripts.tenant_settings pilot-it --cost-limit 1000 --remind-before 60m --escalate-after 4h --apply

Durations are working time: 90m, 4h, or 1d for one working day (from --hours).
New settings apply to changes made from now on; existing due-by times are not recomputed.
"""
import argparse
import json
import sys

import psycopg
from psycopg.rows import dict_row

from app import tenant_settings as ts
from app.config import settings
from app.tenancy import tenant_by_slug


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("tenant")
    ap.add_argument("--tz", help="time zone, e.g. Europe/London")
    ap.add_argument("--days", help="working days, e.g. mon-fri or mon,tue,wed")
    ap.add_argument("--hours", help="working hours, e.g. 09:00-17:00")
    ap.add_argument("--sla", action="append", metavar="PRIORITY=DURATION",
                    help="due-by time for a priority, e.g. urgent=4h; repeat for each")
    ap.add_argument("--cost-limit", help="job cost that flags a work order, e.g. 1000 or 1000.50")
    ap.add_argument("--approval-limit", help="spend an approver may approve alone; above it a manager decides too")
    ap.add_argument("--approval-limit-for", action="append", metavar="TYPE=AMOUNT",
                    help="level-1 limit for one request type, e.g. expense=1000; TYPE=default goes back "
                         "to the general limit; repeat for each")
    ap.add_argument("--approval-remind", help="remind approvers after a request waits this long, e.g. 1d")
    ap.add_argument("--approval-escalate", help="tell managers after a request waits this long, e.g. 2d")
    ap.add_argument("--remind-before", help="remind the technician this long before due-by, e.g. 60m")
    ap.add_argument("--escalate-after", help="tell managers this long after due-by, e.g. 4h")
    ap.add_argument("--apply", action="store_true", help="write the changes (default: show them only)")
    args = ap.parse_args()

    t = tenant_by_slug(args.tenant)
    if t is None:
        ap.error(f"no tenant {args.tenant}")
    sla = None
    if args.sla:
        try:
            sla = dict(item.split("=", 1) for item in args.sla)
        except ValueError:
            ap.error("--sla takes PRIORITY=DURATION, e.g. urgent=4h")

    limits_for = None
    if args.approval_limit_for:
        try:
            limits_for = dict(item.split("=", 1) for item in args.approval_limit_for)
        except ValueError:
            ap.error("--approval-limit-for takes TYPE=AMOUNT, e.g. expense=1000")
    from app.main import SPEC
    kind = SPEC.entities.get("approval_request", {}).get("kind")
    kinds = tuple(c for c in kind.of if c not in kind.internal) if kind else ()

    with psycopg.connect(settings.dsn(t.db_name), row_factory=dict_row) as conn:
        current = ts.read(conn)
        try:
            changes = ts.plan(current, tz=args.tz, days=args.days, hours=args.hours, sla=sla,
                              cost_limit=args.cost_limit, approval_limit=args.approval_limit,
                              approval_limits_for=limits_for, kinds=kinds,
                              approval_remind=args.approval_remind, approval_escalate=args.approval_escalate,
                              remind_before=args.remind_before,
                              escalate_after=args.escalate_after)
        except ts.SettingsError as e:
            print(f"Refused: {e}", file=sys.stderr)
            return 1
        if not changes:
            print(f"Settings for {t.slug}:")
            for k, v in current.items():
                print(f"  {k}: {json.dumps(v)}")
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
