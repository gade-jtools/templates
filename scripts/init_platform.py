"""Prepare a fresh database server: Keycloak's database and the platform tables.

Run once after the server is created, before the first tenant. Safe to re-run.
Locally docker-compose does this itself; in AWS it runs as a one-off ECS task.

    python -m scripts.init_platform
"""
import sys
from pathlib import Path

import psycopg
from psycopg import sql

from kernel.config import settings
from kernel.tenancy import platform_conn

ROOT = Path(__file__).resolve().parent.parent
KEYCLOAK_DB = "keycloak"


def main() -> int:
    with psycopg.connect(settings.dsn(settings.platform_db), autocommit=True) as conn:
        if conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (KEYCLOAK_DB,)).fetchone():
            print(f"database {KEYCLOAK_DB}: already there")
        else:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(KEYCLOAK_DB)))
            print(f"database {KEYCLOAK_DB}: created")
    with platform_conn() as conn:
        conn.execute((ROOT / "db/platform.sql").read_text())
    print("platform tables: ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
