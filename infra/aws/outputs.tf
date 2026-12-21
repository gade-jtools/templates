output "load_balancer_dns" {
  description = "Point app_host and auth_host at this name (CNAME or alias)."
  value       = aws_lb.main.dns_name
}

output "ecr_repository" {
  value = aws_ecr_repository.app.repository_url
}

output "cluster" {
  value = aws_ecs_cluster.main.name
}

output "files_bucket" {
  value = aws_s3_bucket.files.bucket
}

output "keycloak_admin_secret" {
  description = "Secrets Manager entry holding the Keycloak admin password."
  value       = aws_secretsmanager_secret.keycloak_admin.name
}

# Settings for one-off admin tasks (init_platform, create_tenant, import_csv).
output "run_task_network" {
  value = "awsvpcConfiguration={subnets=[${join(",", module.vpc.private_subnets)}],securityGroups=[${aws_security_group.tasks.id}],assignPublicIp=DISABLED}"
}

output "region" {
  value = var.region
}
