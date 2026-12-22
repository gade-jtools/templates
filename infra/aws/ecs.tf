resource "aws_ecs_cluster" "main" {
  name = var.name
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_cloudwatch_log_group" "main" {
  name              = "/ecs/${var.name}"
  retention_in_days = 30
}

# ---------- roles ----------
data "aws_iam_policy_document" "ecs_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

# Used by ECS itself: pull the image, write logs, read secrets into the containers.
resource "aws_iam_role" "execution" {
  name               = "${var.name}-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "execution_secrets" {
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue"]
      Resource = concat([aws_secretsmanager_secret.db.arn, aws_secretsmanager_secret.keycloak_admin.arn, aws_secretsmanager_secret.keycloak_lookup.arn, aws_secretsmanager_secret.keycloak_manage.arn], aws_secretsmanager_secret.postmark[*].arn)
    }]
  })
}

# Used by the app's code: files in the one bucket, nothing else.
resource "aws_iam_role" "app" {
  name               = "${var.name}-app"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy" "app_s3" {
  role = aws_iam_role.app.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["s3:ListBucket"], Resource = aws_s3_bucket.files.arn },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject"], Resource = "${aws_s3_bucket.files.arn}/*" },
    ]
  })
}

# ---------- shared container settings ----------
locals {
  image = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"

  app_environment = [for k, v in {
    PG_HOST              = aws_db_instance.main.address
    PG_PORT              = "5432"
    PG_SSLMODE           = "require"
    PLATFORM_DB          = "platform"
    KEYCLOAK_URL         = "https://${var.auth_host}"
    ALLOW_PASSWORD_GRANT = "false"
    S3_ENDPOINT          = ""
    S3_ACCESS_KEY        = ""
    S3_SECRET_KEY        = ""
    S3_BUCKET            = aws_s3_bucket.files.bucket
    S3_REGION            = var.region
    APP_ORIGINS          = "https://${var.app_host}"
    MAIL_FROM            = var.mail_from
    SPEC_PATHS           = var.spec_paths
  } : { name = k, value = v }]

  app_secrets = concat([
    { name = "PG_USER", valueFrom = "${aws_secretsmanager_secret.db.arn}:username::" },
    { name = "PG_PASSWORD", valueFrom = "${aws_secretsmanager_secret.db.arn}:password::" },
    { name = "KEYCLOAK_LOOKUP_SECRET", valueFrom = aws_secretsmanager_secret.keycloak_lookup.arn },
  ], [for s in aws_secretsmanager_secret.postmark : { name = "POSTMARK_SERVER_TOKEN", valueFrom = s.arn }])

  # Managing people: for the app's admin pages and the setup tasks, not the scheduler.
  manage_secret = [{ name = "KEYCLOAK_MANAGE_SECRET", valueFrom = aws_secretsmanager_secret.keycloak_manage.arn }]

  logs = {
    logDriver = "awslogs"
    options = {
      "awslogs-group"  = aws_cloudwatch_log_group.main.name
      "awslogs-region" = var.region
    }
  }
}

# ---------- task definitions ----------
resource "aws_ecs_task_definition" "app" {
  family                   = "${var.name}-app"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.app.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }
  container_definitions = jsonencode([{
    name             = "app"
    image            = local.image
    essential        = true
    portMappings     = [{ containerPort = 8010 }]
    environment      = local.app_environment
    secrets          = concat(local.app_secrets, local.manage_secret)
    logConfiguration = merge(local.logs, { options = merge(local.logs.options, { "awslogs-stream-prefix" = "app" }) })
  }])
}

# One-off setup tasks (init_platform, create_tenant, apply_spec, import_csv). The only task
# with the Keycloak admin password; the app and scheduler never get it.
resource "aws_ecs_task_definition" "admin" {
  family                   = "${var.name}-admin"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.app.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }
  container_definitions = jsonencode([{
    name        = "admin"
    image       = local.image
    essential   = true
    command     = ["python", "-m", "scripts.init_platform"]
    environment = concat(local.app_environment, [{ name = "KEYCLOAK_ADMIN", value = "admin" }])
    secrets = concat(local.app_secrets, local.manage_secret, [
      { name = "KEYCLOAK_ADMIN_PASSWORD", valueFrom = aws_secretsmanager_secret.keycloak_admin.arn },
    ])
    logConfiguration = merge(local.logs, { options = merge(local.logs.options, { "awslogs-stream-prefix" = "admin" }) })
  }])
}

resource "aws_ecs_task_definition" "scheduler" {
  family                   = "${var.name}-scheduler"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 256
  memory                   = 512
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.app.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }
  container_definitions = jsonencode([{
    name             = "scheduler"
    image            = local.image
    essential        = true
    command          = ["python", "-m", "scripts.run_scheduler"]
    environment      = local.app_environment
    secrets          = local.app_secrets
    logConfiguration = merge(local.logs, { options = merge(local.logs.options, { "awslogs-stream-prefix" = "scheduler" }) })
  }])
}

resource "aws_ecs_task_definition" "keycloak" {
  family                   = "${var.name}-keycloak"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 1024
  memory                   = 2048
  execution_role_arn       = aws_iam_role.execution.arn
  runtime_platform {
    operating_system_family = "LINUX"
    cpu_architecture        = "ARM64"
  }
  container_definitions = jsonencode([{
    name         = "keycloak"
    image        = "quay.io/keycloak/keycloak:26.4"
    essential    = true
    command      = ["start"]
    portMappings = [{ containerPort = 8080 }, { containerPort = 9000 }]
    environment = [for k, v in {
      KC_DB                       = "postgres"
      KC_DB_URL                   = "jdbc:postgresql://${aws_db_instance.main.address}:5432/keycloak?sslmode=require"
      KC_HOSTNAME                 = "https://${var.auth_host}"
      KC_PROXY_HEADERS            = "xforwarded"
      KC_HTTP_ENABLED             = "true"
      KC_HEALTH_ENABLED           = "true"
      KC_BOOTSTRAP_ADMIN_USERNAME = "admin"
    } : { name = k, value = v }]
    secrets = [
      { name = "KC_DB_USERNAME", valueFrom = "${aws_secretsmanager_secret.db.arn}:username::" },
      { name = "KC_DB_PASSWORD", valueFrom = "${aws_secretsmanager_secret.db.arn}:password::" },
      { name = "KC_BOOTSTRAP_ADMIN_PASSWORD", valueFrom = aws_secretsmanager_secret.keycloak_admin.arn },
    ]
    logConfiguration = merge(local.logs, { options = merge(local.logs.options, { "awslogs-stream-prefix" = "keycloak" }) })
  }])
}

# ---------- services ----------
locals {
  network = {
    subnets         = module.vpc.private_subnets
    security_groups = [aws_security_group.tasks.id]
  }
}

resource "aws_ecs_service" "app" {
  name            = "app"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.app.arn
  desired_count   = 1
  launch_type     = "FARGATE"
  network_configuration {
    subnets         = local.network.subnets
    security_groups = local.network.security_groups
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.app.arn
    container_name   = "app"
    container_port   = 8010
  }
  depends_on = [aws_lb_listener.https]
}

resource "aws_ecs_service" "keycloak" {
  name                              = "keycloak"
  cluster                           = aws_ecs_cluster.main.id
  task_definition                   = aws_ecs_task_definition.keycloak.arn
  desired_count                     = 1
  launch_type                       = "FARGATE"
  health_check_grace_period_seconds = 300
  network_configuration {
    subnets         = local.network.subnets
    security_groups = local.network.security_groups
  }
  load_balancer {
    target_group_arn = aws_lb_target_group.keycloak.arn
    container_name   = "keycloak"
    container_port   = 8080
  }
  depends_on = [aws_lb_listener.https]
}

# The scheduler must run exactly once: timers and emails are claimed with row locks,
# but a single copy keeps the logs simple.
resource "aws_ecs_service" "scheduler" {
  name            = "scheduler"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.scheduler.arn
  desired_count   = 1
  launch_type     = "FARGATE"
  network_configuration {
    subnets         = local.network.subnets
    security_groups = local.network.security_groups
  }
}
