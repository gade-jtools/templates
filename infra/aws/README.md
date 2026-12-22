# Deploying the Work orders pilot to AWS

Nothing here has been applied yet. `terraform apply` creates billable resources.

## What it creates

| Part | AWS service | Notes |
| --- | --- | --- |
| Network | VPC, 2 zones, 1 NAT gateway | Tasks and database in private subnets |
| Load balancer | ALB with HTTPS (your ACM certificate) | `app_host` → app, `auth_host` → Keycloak |
| App and scheduler | ECS Fargate, ARM64, one image | Scheduler runs as a single copy |
| Sign-in | Keycloak 26.4 on Fargate | Admin console only from `admin_cidrs` |
| Databases | RDS PostgreSQL 17, one server | Platform, Keycloak and one database per tenant; SSL required; deletion protection on |
| Files | S3 bucket, private, encrypted, versioned | One prefix per tenant; app uses its task role, no keys |
| Secrets | Secrets Manager | Database password, Keycloak admin password (setup tasks only), Keycloak lookup secret (app and scheduler), Keycloak manage secret (app and setup tasks), Postmark token (if given) |
| Logs | CloudWatch `/ecs/work-orders`, 30 days | |

## You need

- An AWS account and the AWS CLI signed in to it, plus Terraform 1.6+ and Docker.
- Two host names you control, e.g. `workorders.example.com` and `auth.example.com`.
- An ACM certificate in the chosen region covering both names (request it in ACM and validate by DNS).
- For email: a Postmark server token and a verified sender address. Optional; without them emails wait in each tenant's outbox.

## First deploy

```sh
cd infra/aws
cp terraform.tfvars.example terraform.tfvars        # fill in hosts, certificate, admin_cidrs, mail_from
export TF_VAR_postmark_server_token=...             # optional
terraform init
terraform apply                                     # review the plan first

# 1. DNS: point both host names at the load balancer (CNAME or Route 53 alias).
terraform output load_balancer_dns

# 2. Image: build for ARM64, push, start the app and scheduler.
cd ../.. && infra/aws/bin/deploy.sh

# 3. Prepare the database server.
infra/aws/bin/run_task.sh python -m scripts.init_platform
```

The Keycloak service restarts until step 3 has created its database; that is expected.

```sh
# 4. The pilot tenant: database, realm, storage, registry, and view-only user access for the app.
#    Then its tables from the specs (Work orders and Approvals, together).
infra/aws/bin/run_task.sh python -m scripts.create_tenant pilot-it "IT support pilot"
infra/aws/bin/run_task.sh python -m scripts.apply_spec pilot-it

# 5. The first admin, who adds everyone else on the app's People page. Task output is kept in the logs, so
#    no password is printed: set a temporary one for them in Keycloak (realm t-pilot-it) from an admin_cidrs
#    address, at https://<auth_host>/admin. Keycloak's own admin password is in Secrets Manager:
infra/aws/bin/run_task.sh python -m scripts.add_admin pilot-it USERNAME EMAIL FIRST LAST
aws secretsmanager get-secret-value --secret-id "$(terraform -chdir=infra/aws output -raw keycloak_admin_secret)" \
  --query SecretString --output text

# 6. Data: upload the real CSVs to the bucket, dry run, then apply. Sites, then assets, then technicians.
aws s3 cp sites.csv "s3://$(terraform -chdir=infra/aws output -raw files_bucket)/imports/pilot-it/sites.csv"
infra/aws/bin/run_task.sh python -m scripts.import_csv pilot-it site s3:imports/pilot-it/sites.csv
infra/aws/bin/run_task.sh python -m scripts.import_csv pilot-it site s3:imports/pilot-it/sites.csv --apply

# 7. Tenant settings: the time zone and working hours are UTC placeholders until set.
infra/aws/bin/run_task.sh python -m scripts.tenant_settings pilot-it --tz Europe/London --hours 09:00-17:00
infra/aws/bin/run_task.sh python -m scripts.tenant_settings pilot-it --tz Europe/London --hours 09:00-17:00 --apply
```

People then sign in at `https://<app_host>/?tenant=pilot-it`.

The image has the kernel only. For the pilot, build one on top that copies its templates in, and set `spec_paths`.

## Later deploys

`infra/aws/bin/deploy.sh` rebuilds, pushes and restarts the app and scheduler. After a spec change,
run `apply_spec` with `--dry-run` first, as locally.

## Known limits for the pilot

- One NAT gateway, one database server without standby, one copy of each service: fine for a pilot, not for production.
- Terraform state is local; move it to an S3 backend before more than one person runs it.
