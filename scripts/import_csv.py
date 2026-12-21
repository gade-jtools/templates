"""Import a CSV file into one tenant. Dry run unless --apply is given.

    python -m scripts.import_csv pilot-it site examples/pilot/sites.csv
    python -m scripts.import_csv pilot-it site examples/pilot/sites.csv --apply

In AWS the script runs in a container, so read the file from the files bucket:

    python -m scripts.import_csv pilot-it site s3:imports/pilot-it/sites.csv

Load in this order, so each file can refer to rows loaded before it:
sites, then assets, then technicians (each technician must already have a
Keycloak account in the tenant's realm, matched by email).
"""
import argparse
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from app import csv_io, spec as spec_mod, storage
from app.config import settings
from app.main import SPEC_PATH
from app.tenancy import tenant_by_slug


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("tenant")
    ap.add_argument("entity")
    ap.add_argument("file")
    ap.add_argument("--apply", action="store_true", help="write the rows (default: dry run)")
    args = ap.parse_args()

    t = tenant_by_slug(args.tenant)
    if t is None:
        ap.error(f"no tenant {args.tenant}")
    spec = spec_mod.load(SPEC_PATH)
    if args.file.startswith("s3:"):
        key = args.file[3:]
        data = storage.s3().get_object(Bucket=settings.s3_bucket, Key=key)["Body"].read()
        name = Path(key).name
    else:
        data, name = Path(args.file).read_bytes(), Path(args.file).name
    with psycopg.connect(settings.dsn(t.db_name), row_factory=dict_row) as conn:
        try:
            r = csv_io.import_csv(spec, conn, t.realm, args.entity, data,
                                  "system:import", name, dry_run=not args.apply)
        except csv_io.ImportRefused as e:
            print(f"Refused: {e}", file=sys.stderr)
            return 1
    print(f"{name} -> {args.entity}: {r.rows} rows, {r.new} new, {r.updated} to update")
    for p in r.problems:
        print(f"  row {p['row']}, {p['column']}: {p['problem']}")
    if r.problems:
        print("Nothing written: fix the rows above and run again.")
        return 1
    print("Written." if args.apply else "Dry run: nothing written. Add --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
