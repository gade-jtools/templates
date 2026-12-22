# Application platform kernel

One kernel, built once: sign-in, roles, a database per customer, audit log, notifications, files, search,
reporting and a workflow engine. What an application does is declared in templates, which are YAML specs;
customers get configuration and extensions, never a fork. Only the kernel is built up front. Templates and
everything else are built when a customer needs them.
Design: the "Application platform kernel" whiteboard.

The kernel ships no templates. A deployment names its own in `SPEC_PATHS`, comma-separated paths of
`template.yaml` files; the first one names the app. Without any, it runs with no records or screens.
`examples/` holds three, which the tests run on: Work orders and Approvals (loaded together), and a visitor log.

## Status

Done so far:

1. Tenant setup and Keycloak sign-in.
2. The spec loader and its checks; tables created from `examples/work_orders/template.yaml`.
3. The internal API, generated from the spec, with permission checks and the audit log (`kernel/api.py`).
4. The workflow engine: moves and their checks, rules, the due-by clock and timers (`kernel/engine.py`).
5. The screens: seven screens declared under `forms` in the spec and drawn by `web/app.js`.
6. CSV import (dry run first, all or nothing) and export (`kernel/csv_io.py`).
7. Reports: declared under `reports` in the spec, computed by the template's own Python
   (`examples/work_orders/reports.py`), read-only and limited to what the caller may read (`kernel/reports.py`).
8. Notifications in the screens (`kernel/notifications.py`): a list, an unread count and mark as read.
   Each person's read marks are their own, also for a notification sent to a whole role. Tenants set up
   earlier get the table for it from `scripts.apply_spec`; run that before starting the new version.
9. Search (`kernel/search.py`): one box over every kind of record the caller may read, by number, text, amount,
   linked site or asset, and people's names. Plain Postgres: under 0.3 s with 100,000 jobs on a laptop.
   A record opens on the person's list screen for it, or else on a page of its own.
10. Admin pages (`kernel/admin.py`): people and their roles, settings, and the audit log.
11. Views (`kernel/views.py`): anyone can set up a list of records they may read, with filters, columns, sorting and a
   bar or line chart, and save it. A saved view is private unless shared with a role, by an admin or by a role whose
   template says `share: [roles]`. It holds the question, not the answer: each person sees only the records they may
   read. A template's own report is drawn as a chart if its spec has `chart: { kind, by, value }`.
12. Formulas (`kernel/formula.py`): calculated fields, conditions on rules and checks on moves. See "Formulas" below.

The two larger examples: `examples/approvals/template.yaml`, loaded together with Work orders (both must be applied together).

- Spend requests go through at most two levels: an approver decides alone up to the tenant's
  `approval_level1_limit`, above it sends the request on to a manager. Nobody decides their own request.
- A work order whose parts and time go over `cost_limit` raises an approval request by itself.
  The job cannot be completed while that request is pending; the technician sees why.
  If it is rejected, the job goes on hold with the reason and dispatchers are told; resuming asks again.
- `approval_level1_limit` is 5,000.00 (decided). Change it per tenant with
  `scripts.tenant_settings <tenant> --set approval_level1_limit=<amount> --apply`.
- Request types: purchase, expense or other (work-order cost requests are raised by Work orders only).
  A type can have its own level-1 limit, e.g. `--set approval_level1_limit_by_kind.expense=1000`
  (`...expense=default` goes back to the general limit); types without one use the general limit.
- Deadlines: a request waiting for a decision reminds the people who decide it after
  `approval_remind_after_minutes` of working time, and tells managers after
  `approval_escalate_after_minutes` (decided: 1 and 2 working days). Change them with
  `scripts.tenant_settings <tenant> --set approval_remind_after_minutes=1d
  --set approval_escalate_after_minutes=2d --apply` (escalation must come after the reminder).
- Emails end with a link to the record on the recipient's screen (a role's, or for one person,
  such as a technician's due-by reminder, their role's). Opening it needs the usual sign-in;
  following the link decides nothing.
- Changing a choice field's allowed values while rows still use a removed one is refused by
  `apply_spec`: relabel those rows first, dropping the old `ck_<table>_<field>` rule in the same
  transaction. Changed defaults are applied.
- Stand-ins: an approver names someone to stand in for a date range ("Name a stand-in").
  On those days (tenant time zone) the stand-in has the approver role: screens, emails and moves,
  work orders included. A stand-in cannot name stand-ins, and still cannot decide their own request.

## Adding a template

Write a `template.yaml` (and a `reports.py` beside it for reports in Python), add it to `SPEC_PATHS` for the
server, the scheduler and the scripts, and run `scripts.apply_spec` for every tenant. The kernel names no template
(`docs/phase3-kernel-plan.md`); a test keeps it so. `examples/visitor_log/` is a small one in YAML alone.
The Docker image holds the kernel only: build a deployment's image on top of it, copying its templates in.

## Formulas

A template can work values out in three places:

```yaml
discount: { type: money, formula: "total * 0.1 if total > discount_over else 0" }            # a calculated field
when: { status: won, if: "payable > 5000" }                                                  # a rule's condition
check: { formula: "is_empty(wanted_by) or wanted_by >= today()", says: "the date has passed" }  # on a move
```

- **What a formula may use:** the record's own fields, `status` and `created_at`, its rollups, and settings
  (`setting[field]` for one with a value per choice). Not the fields of linked records.
- **What it may do:** `+ - * /`, comparisons, `in ("a", "b")`, `and or not`, `x if condition else y`, `true false empty`, and
  `is_empty if_empty min max abs round today now date_of days_between hours_between add_days add_working_time`.
- **Amounts** are in major units (5000 is 5,000.00) and rounded to the penny, half up. Mixing kinds is refused.
- **Empty values:** arithmetic and comparisons on one give an empty result, as does dividing by zero. A condition
  that comes out empty does not hold, so a check on an empty field blocks the move unless it allows for `is_empty`.
- **Calculated fields** are stored, so lists, views, charts and search can use them, and nobody can type them in. They are
  worked out again when the record or something it totals changes, up through its parents. They cannot use `today()` or `now()`.
- **Settings:** a changed setting is taken up the next time each record changes, not at once.
- **Rule conditions** are looked at when the rule's own trigger happens; a condition does not set a rule off by itself.
- **Checks:** a move takes one check or a list. The screen says why the move is blocked, except for a check on something the
  move itself asks for, which is made when it is sent. A rule that would move a record past a failed check skips it, and the
  audit log says so.
- **Before going live** a spec with an unknown name, mixed kinds or a loop between formulas, or formulas and rules, is refused.
- **Changing the spec:** `apply_spec` works every calculated field out again on every record, closed ones included.

`tests/quotes.yaml` uses all of it.

## Run locally

```sh
docker compose up -d                       # Postgres :55432, Keycloak :18080, S3Mock :9090
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# Needed in every shell below: which templates this deployment runs.
export SPEC_PATHS=examples/work_orders/template.yaml,examples/approvals/template.yaml
.venv/bin/python -m scripts.create_tenant pilot-it "IT support pilot"
.venv/bin/python -m scripts.dev_user pilot-it tech1 technician   # password goes to .dev-credentials.json

.venv/bin/python -m scripts.apply_spec pilot-it --dry-run   # both specs; then without --dry-run

.venv/bin/uvicorn kernel.main:app --port 8010 --reload   # screens at http://localhost:8010/?tenant=pilot-it
.venv/bin/python -m scripts.run_scheduler  # fires due timers every minute; emails via Postmark when
                                           # POSTMARK_SERVER_TOKEN and MAIL_FROM are set
.venv/bin/python -m pytest tests           # sign-in tests need tenants pilot-it and other-co with a user each;
                                           # API tests make their own tenants, api-test and visitor-test
```

Local stand-ins for AWS: Postgres for RDS, S3Mock for S3. Settings come from environment variables (see `kernel/config.py`).

## How a tenant is laid out

| Part | Name for tenant `pilot-it` |
| --- | --- |
| Database | `tenant_pilot_it`, its own database on the shared server |
| Keycloak realm | `t-pilot-it`, with roles requester, approver, dispatcher, technician, manager (from its templates), admin (the kernel's) and client `work-orders-web` |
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

Each tenant database has a `tenant_config` table. The working calendar (`working_hours`:
Mon-Fri 09:00-17:00, UTC until the pilot's time zone is set) belongs to the platform. Every
other setting is declared by a template, in the `settings:` section of its spec, with its type
(an amount, or working time), what it is for, and its default. `apply_spec` adds any declared
setting a tenant does not have yet at its default, and never changes a value the tenant has.

| Setting | Template | Default |
| --- | --- | --- |
| `sla_minutes` (per priority) | Work orders | urgent 4h, high 1d, normal 3d (decided) |
| `cost_limit` | Work orders | 1,000.00 (decided) |
| `remind_before_minutes` | Work orders | 60m (placeholder) |
| `escalate_manager_after_minutes` | Work orders | 4h (placeholder) |
| `approval_level1_limit` | Approvals | 5,000.00 (decided) |
| `approval_level1_limit_by_kind` (some types) | Approvals | none |
| `approval_remind_after_minutes` | Approvals | 1d (decided) |
| `approval_escalate_after_minutes` | Approvals | 2d (decided) |

An admin changes them on the Settings page. Or use `scripts.tenant_settings`, which checks every value, shows the change, and writes
only with `--apply` (one audit entry per change). Amounts like `1000` or `1,000.50`; durations are
working time: `90m`, `4h`, or `1d` (one working day, from the working hours).

```sh
.venv/bin/python -m scripts.tenant_settings pilot-it                                     # show all, with what each is for
.venv/bin/python -m scripts.tenant_settings pilot-it --tz Europe/London --hours 08:30-17:00
.venv/bin/python -m scripts.tenant_settings pilot-it --set remind_before_minutes=60m --set sla_minutes.urgent=4h --apply
```

New settings apply from then on; due-by times already set are kept.

## Keycloak accounts

The setup scripts use Keycloak's admin login. The running app and scheduler never do: they sign in
as the `platform-lookup` service account (`KEYCLOAK_LOOKUP_SECRET`), which `create_tenant` allows to
view users and role members in each tenant realm and nothing else. It cannot read client secrets,
change users or realms, or see the master realm.

The app's People page uses a second account, `platform-manage` (`KEYCLOAK_MANAGE_SECRET`), which may also
manage users in each tenant realm. It can change who signs in for every tenant, so guard its secret like the
database password; only the app and the setup tasks get it, never the scheduler. Without the secret the app
runs, but its People page and any change to settings say that they are not set up.

## Admins

`admin` is the kernel's one role: a tenant's people, settings and audit log (`kernel/admin.py`). It gives no
access to business records, and the audit log hides what was in those from an admin whose other roles may not
read them. Workflows are in the templates and cannot be changed here. Make a tenant's first admin with

```sh
.venv/bin/python -m scripts.add_admin pilot-it ada ada@example.com Ada Lovelace
```

and they add everyone else. New people get a temporary password, shown once, to change at first sign-in. A tenant
set up earlier needs `scripts.create_tenant` run again first (safe to repeat), for the role and the account.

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
