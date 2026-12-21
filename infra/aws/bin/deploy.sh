#!/usr/bin/env bash
# Build the image for ARM64 Fargate, push it to ECR and restart the app and scheduler.
#   infra/aws/bin/deploy.sh            # uses tag "pilot"
set -euo pipefail
cd "$(dirname "$0")/../../.."
TF="${TF:-terraform}"
TAG="${IMAGE_TAG:-pilot}"
REGION="$($TF -chdir=infra/aws output -raw region 2>/dev/null || echo "${AWS_REGION:-us-east-1}")"
REPO="$($TF -chdir=infra/aws output -raw ecr_repository)"
CLUSTER="$($TF -chdir=infra/aws output -raw cluster)"

aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${REPO%%/*}"
docker build --platform linux/arm64 -t "$REPO:$TAG" .
docker push "$REPO:$TAG"
for svc in app scheduler; do
  aws ecs update-service --region "$REGION" --cluster "$CLUSTER" --service "$svc" --force-new-deployment >/dev/null
  echo "restarting $svc"
done
echo "Deployed $REPO:$TAG. Watch: aws ecs wait services-stable --cluster $CLUSTER --services app scheduler"
