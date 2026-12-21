# Work orders pilot

Phase 1 of the business app templates platform: the Work orders template, run as an internal pilot by IT support.
Design: the "Work orders pilot: engineering spec" doc and the "Business app templates" whiteboard.

## Status

Build steps 1 to 6 of 7 are done:

1. Tenant setup and Keycloak sign-in.
2. The spec loader and its checks; tables created from `templates/work_orders.yaml`.
3. The internal API, generated from the spec, with permission checks and the audit log (`app/api.py`).
4. The workflow engine: moves and their checks, rules, the due-by clock and timers (`app/engine.py`).
5. The screens: seven screens declared under `forms` in the spec and drawn by `web/app.js`.
6. CSV import (dry run first, all or nothing) and export (`app/csv_io.py`).

## Run locally

```sh
docker compose up -d                       # Postgres :55432, Keycloak :18080, S3Mock :9090
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

.venv/bin/python -m scripts.create_tenant pilot-it "IT support pilot"
.venv/bin/python -m scripts.dev_user pilot-it tech1 technician   # password goes to .dev-credentials.json

.venv/bin/python -m scripts.apply_spec pilot-it templates/work_orders.yaml --dry-run   # then without --dry-run

.venv/bin/uvicorn app.main:app --port 8010 --reload   # screens at http://localhost:8010/?tenant=pilot-it
.venv/bin/python -m scripts.run_scheduler  # fires due timers every minute; emails via Postmark when
                                           # POSTMARK_SERVER_TOKEN and MAIL_FROM are set
.venv/bin/python -m pytest tests           # sign-in tests need tenants pilot-it and other-co with a user each;
                                           # API tests make their own tenant, api-test
```

Local stand-ins for AWS: Postgres for RDS, S3Mock for S3. Settings come from environment variables (see `app/config.py`).

## How a tenant is laid out

| Part | Name for tenant `pilot-it` |
| --- | --- |
| Database | `tenant_pilot_it`, its own database on the shared server |
| Keycloak realm | `t-pilot-it`, with roles requester, approver, dispatcher, technician, manager and client `work-orders-web` |
| File storage | prefix `tenants/pilot-it/` in one bucket |
| Registry | a row in `tenants` in the `platform` database |

`scripts/create_tenant.py` makes all four and can be re-run safely.
The API takes the tenant from the token's issuer (the realm), never from the URL.

## Spec changes

`scripts.apply_spec` checks the spec, plans the change and applies it in one transaction.
It refuses anything that would lose data: dropping a table or field, changing a field's type,
or adding a required field with no default to a table that has rows. Each applied version is
kept in the tenant's `spec_versions` table and noted in its audit log.

## Tenant settings

Each tenant database has a `tenant_config` table. Defaults (the pilot's decisions, plus two placeholders):

| Key | Default | Meaning |
| --- | --- | --- |
| `sla_minutes` | urgent 240, high 480, normal 1440 | due-by in working minutes (8-hour day) |
| `working_hours` | Mon-Fri 09:00-17:00, UTC | what counts as working time; set the pilot's time zone |
| `cost_limit` | 100000 | minor units (1,000.00); jobs over it are flagged |
| `remind_before_minutes` | 60 | placeholder: remind the technician this long before due-by |
| `escalate_manager_after_minutes` | 240 | placeholder: tell managers this long after due-by |

## Loading the pilot's data

```sh
.venv/bin/python -m scripts.import_csv pilot-it site examples/pilot/sites.csv            # dry run
.venv/bin/python -m scripts.import_csv pilot-it site examples/pilot/sites.csv --apply    # write
```

Load sites, then assets, then technicians. Links use natural keys: a site by name, an asset by serial,
a person by email (they need a Keycloak account first). Money is in major units, times need a zone,
lists are split by `;`. A file is written whole or not at all; rows whose key exists are updated.
The same import and export are on the API: `POST /api/import/{entity}` and `GET /api/export/{entity}`.
The files in `examples/pilot/` are made-up examples, not the pilot's real data.

## Deploying to AWS

`infra/aws/` holds Terraform for the pilot (ECS Fargate, RDS PostgreSQL, S3, Keycloak behind an HTTPS load balancer)
and two helpers: `bin/deploy.sh` builds and ships the image, `bin/run_task.sh` runs admin scripts such as
`create_tenant` in AWS. See `infra/aws/README.md` for the first deploy, step by step. New settings for AWS:
`PG_SSLMODE` (require on RDS), empty `S3_ACCESS_KEY`/`S3_SECRET_KEY` to use the task role, and
`scripts.init_platform` to prepare a fresh database server.
