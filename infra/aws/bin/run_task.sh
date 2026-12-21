#!/usr/bin/env bash
# Run a one-off admin command in AWS with the app image, wait for it, and print its log.
#   infra/aws/bin/run_task.sh python -m scripts.init_platform
#   infra/aws/bin/run_task.sh python -m scripts.create_tenant pilot-it "IT support pilot"
#   infra/aws/bin/run_task.sh python -m scripts.import_csv pilot-it site s3:imports/pilot-it/sites.csv
set -euo pipefail
cd "$(dirname "$0")/../../.."
[ $# -gt 0 ] || { echo "usage: $0 command [args...]" >&2; exit 2; }
TF="${TF:-terraform}"
REGION="$($TF -chdir=infra/aws output -raw region)"
CLUSTER="$($TF -chdir=infra/aws output -raw cluster)"
NETWORK="$($TF -chdir=infra/aws output -raw run_task_network)"
OVERRIDES="$(python3 -c 'import json,sys; print(json.dumps({"containerOverrides":[{"name":"admin","command":sys.argv[1:]}]}))' "$@")"

ARN="$(aws ecs run-task --region "$REGION" --cluster "$CLUSTER" --launch-type FARGATE \
  --task-definition "$CLUSTER-admin" --network-configuration "$NETWORK" \
  --overrides "$OVERRIDES" --query 'tasks[0].taskArn' --output text)"
echo "task ${ARN##*/} started; waiting..."
aws ecs wait tasks-stopped --region "$REGION" --cluster "$CLUSTER" --tasks "$ARN"
CODE="$(aws ecs describe-tasks --region "$REGION" --cluster "$CLUSTER" --tasks "$ARN" \
  --query 'tasks[0].containers[0].exitCode' --output text)"
aws logs get-log-events --region "$REGION" --log-group-name "/ecs/$CLUSTER" \
  --log-stream-name "admin/admin/${ARN##*/}" --query 'events[].message' --output text | tr '\t' '\n'
echo "exit code: $CODE"
[ "$CODE" = "0" ]
