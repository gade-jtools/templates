# Phase 3: pull the shared kernel out of the two templates

Status: done, all ten steps (2026-12-21); no mentions left. Written against commit 8508208 (109 tests).

Since then the templates moved to `examples/`, and `SPEC_PATHS` replaced `templates/load.yaml`.

## Goal

Phase 3 is done when both templates run on a kernel that never names a template's
records, with no copied code (build order, "done when"). The proof is a third, small
template added as YAML alone, with no kernel change.

## Where things stand

Most of the platform already works from the specs: records, tables, the API, the
workflows, deadlines, stand-ins, CSV and screens are generated. What still ties the
kernel to Work orders or Approvals:

| # | Where | What is hard-coded | Move it to |
|---|---|---|---|
| 1 | `engine.py` cost rule | the SQL that adds up `part_used` and `time_entry` | a spec `rollup`: child entity + expression |
| 2 | `engine.py` due-by clock | a field named `due_by`, the `remind_technician` timer, the paused and stopped states | a spec `clock` section, like `deadlines` |
| 3 | `engine.py` `_request_approval` | requester taken from the `technician` table; type `work_order_cost` if the entity is `work_order` | options on `request_approval`: `kind`, `asked_by` |
| 4 | `permissions.py`, `api.py` | the `own_jobs` scope and "technicians name only themselves" go through the `technician` table | spec "person records": an entity whose `user` field links a sign-in to a record |
| 5 | `screens_api.py` | the two manager reports are SQL about work orders | a template extension point: reports registered by the template |
| 6 | `config.py` | the five role names | the union of the specs' roles |
| 7 | `tenant_settings.py`, `db/tenant.sql` | settings and their defaults (cost limit, due-by times, approval limits) | a spec `settings` section with types and defaults; one generic `--set key=value` |
| 8 | `web/app.js` | due-by highlighting, the work-order report table, the technician default | read from the spec (clock field, report columns, person records) |
| 9 | `screens_api.py`, `web/app.js` | file download and the sign-off screen go through the `attachment` record | a kernel "file" field type, so any record can hold files and signatures |

## Steps

Each step keeps every test passing and is its own commit.

1. **Boundary test (done).** `tests/test_kernel_boundary.py` fails if kernel code names a
   template's record, field or setting more often than its allow-list says, or less
   often without the list being lowered. Comments and docstrings don't count. First
   measurement: 102 mentions in 9 files, half of them in `engine.py` and the two
   settings files. Each step below shrinks the list.
2. **Settings in the spec (done).** Templates declare their settings (`settings:`: type
   money or duration, optionally one value per choice of a field, a default, what it is
   for). `apply_spec` adds missing ones at their defaults; the settings script takes
   `--set NAME=VALUE` for any of them. The spec check now refuses a guard, cost rule or
   deadline naming an undeclared setting. Removed 22 mentions (102 to 80); the settings
   files name no template.
3. **Roles from the specs (done).** Sign-in keeps the realm roles the loaded specs define;
   tenant setup creates those roles, and the dev-user script offers them. A new template's
   roles need no kernel change. Removes item 6.
4. **Person records (done).** A person record is any record with a unique link to a sign-in
   (`technician.user`). The read scope `mine.<field>` replaces `own_requests` and `own_jobs`:
   records whose field is the caller, directly or through their person record. "Name only
   yourself" and "fill in yourself" follow from it, and the screens learn person records and
   unique fields from the spec (also replacing the `serial` label rule). Removed 14 mentions.
5. **Rollups (done).** A spec's `rollups:` section declares totals over child records
   (`from`, `multiply`, optional `hours_between`); the engine builds the SQL from it, and a
   cost rule uses its entity's `cost` rollup. A test now checks an exact parts-plus-time
   cost. Removed 6 mentions; the manager's cost report (step 8) can reuse it.
6. **Clock (done).** A spec's `clock:` section declares the field, the paused and stopped
   states, and the timers: before, at or after the time, to a role or to the person in a
   field, with their wording. How long each priority gets stays in the rule that sets the
   field, which now names its setting: `now + sla_minutes(priority)`. The screens learn the
   clock field from the spec. Timer names are unchanged, so timers already pending still
   fire. Removed 25 mentions; `test_engine.py` is unchanged.
7. **Approval request options (done).** A rule's `request_approval` takes `kind`, `asked_by` (a
   field holding a sign-in or a person record; else whoever created the record asks), and the
   request's `title` and `details` wording. Removed the last 4 mentions in `engine.py`.
8. **Report extension point (done).** A template can ship Python reports. The spec's
   `reports:` names each one and its columns; the function of the same name in
   `templates/<template>/reports.py` returns the rows. The kernel (`kernel/reports.py`) runs it in
   a read-only transaction on the caller's tenant, and `{entity}` in its SQL stands for the
   records the caller may read. A table named without braces is not limited: report code is
   trusted, like the specs. This is the first tier 2 extension point from the customization tiers.
   Files: any record's file field can be filled in on a form and downloaded at
   `/api/<record>/<id>/<field>`, and the sign-off screen says in the spec where its signature
   goes (`signature:`). Removed the last 30 mentions.
9. **Packages (done).** `app/` is now `kernel/`, started as `kernel.main:app`. Each template is a
   folder with its `template.yaml` and any extensions: `templates/work_orders/`,
   `templates/approvals/`. `templates/load.yaml` lists the ones the app loads, so adding a
   template needs no kernel change. The Dockerfile, scripts and READMEs followed.
   Before the move, in its own commit: the template wording the boundary test cannot see
   went into the specs too, as `says`, `note`, `texts` and `title`, each with a neutral default.
10. **Proof (done).** `templates/visitor_log/template.yaml`: a visitor log with a two-step
    workflow, YAML alone. `tests/test_visitor_log.py` runs it as its own server on its own
    tenant. It is not in `templates/load.yaml`, so no tenant has it.
    It found one assumption the boundary test could not see: a record's name came from a field
    called `title`. That was fixed first, in its own commit; the template itself needed no
    kernel change. Two limits it showed, left for later: a status rule can tell a role but not
    one person (the host, say), and every tenant of a deployment gets the same templates.

## Risks

- **Step 6 is the largest.** The clock carries most of Work orders' behaviour. Its tests
  (`test_engine.py`) are the safety net, so they must not be changed to pass.
- **Spec changes reach every tenant database.** Steps 2 and 6 change what the specs say,
  and `apply_spec` must run for each tenant, as on every upgrade, one tenant at a time.
- **Step 9 is a move.** It touches every import, so it should land alone.

## Not in phase 3

Deploying to AWS, CI, and more templates beyond the proof.
