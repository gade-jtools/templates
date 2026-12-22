resource "random_password" "keycloak_admin" {
  length  = 32
  special = false
}

resource "aws_secretsmanager_secret" "keycloak_admin" {
  name_prefix = "${var.name}-keycloak-admin-"
}

resource "aws_secretsmanager_secret_version" "keycloak_admin" {
  secret_id     = aws_secretsmanager_secret.keycloak_admin.id
  secret_string = random_password.keycloak_admin.result
}

# Only created when a Postmark token is given; without it emails wait in each tenant's outbox.
resource "aws_secretsmanager_secret" "postmark" {
  count       = var.postmark_server_token == "" ? 0 : 1
  name_prefix = "${var.name}-postmark-"
}

resource "aws_secretsmanager_secret_version" "postmark" {
  count         = var.postmark_server_token == "" ? 0 : 1
  secret_id     = aws_secretsmanager_secret.postmark[0].id
  secret_string = var.postmark_server_token
}

# The running app and scheduler sign in to Keycloak with this; it may only view users.
resource "random_password" "keycloak_lookup" {
  length  = 40
  special = false
}

resource "aws_secretsmanager_secret" "keycloak_lookup" {
  name_prefix = "${var.name}-keycloak-lookup-"
}

resource "aws_secretsmanager_secret_version" "keycloak_lookup" {
  secret_id     = aws_secretsmanager_secret.keycloak_lookup.id
  secret_string = random_password.keycloak_lookup.result
}

# The admin pages sign in to Keycloak with this; it may manage users in every tenant's realm.
resource "random_password" "keycloak_manage" {
  length  = 40
  special = false
}

resource "aws_secretsmanager_secret" "keycloak_manage" {
  name_prefix = "${var.name}-keycloak-manage-"
}

resource "aws_secretsmanager_secret_version" "keycloak_manage" {
  secret_id     = aws_secretsmanager_secret.keycloak_manage.id
  secret_string = random_password.keycloak_manage.result
}
