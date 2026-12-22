"""Settings, read from the environment. Defaults match docker-compose.yml for local use."""
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    # Postgres server that holds the platform database and every tenant database.
    pg_host: str = os.getenv("PG_HOST", "localhost")
    pg_port: int = int(os.getenv("PG_PORT", "55432"))
    pg_user: str = os.getenv("PG_USER", "platform")
    pg_password: str = os.getenv("PG_PASSWORD", "platform-dev")
    platform_db: str = os.getenv("PLATFORM_DB", "platform")
    # "require" on RDS, which refuses unencrypted connections.
    pg_sslmode: str = os.getenv("PG_SSLMODE", "prefer")

    # Keycloak: public URL (token issuer) and admin credentials for the setup script.
    keycloak_url: str = os.getenv("KEYCLOAK_URL", "http://localhost:18080")
    keycloak_admin: str = os.getenv("KEYCLOAK_ADMIN", "admin")
    keycloak_admin_password: str = os.getenv("KEYCLOAK_ADMIN_PASSWORD", "admin-dev")
    client_id: str = os.getenv("KEYCLOAK_CLIENT_ID", "work-orders-web")
    # The running app and scheduler use this client: it may only view users in tenant realms.
    # The admin login above is for the setup scripts alone.
    lookup_client_id: str = os.getenv("KEYCLOAK_LOOKUP_CLIENT", "platform-lookup")
    lookup_secret: str = os.getenv("KEYCLOAK_LOOKUP_SECRET", "lookup-dev")
    # The admin pages use this client: it may also manage users in tenant realms, for every tenant, so
    # guard its secret like the database password. Outside a local stack it must be set; without it
    # people cannot be managed in the app.
    manage_client_id: str = os.getenv("KEYCLOAK_MANAGE_CLIENT", "platform-manage")
    manage_secret: str | None = os.getenv("KEYCLOAK_MANAGE_SECRET") or (
        "manage-dev" if os.getenv("KEYCLOAK_URL", "http://localhost:18080").startswith("http://localhost:") else None)
    # Dev only: lets the test script sign in with a password. Off in production.
    allow_password_grant: bool = os.getenv("ALLOW_PASSWORD_GRANT", "true") == "true"

    # S3 (S3Mock locally). One bucket; each tenant gets its own prefix.
    s3_endpoint: str | None = os.getenv("S3_ENDPOINT", "http://localhost:9090") or None
    s3_bucket: str = os.getenv("S3_BUCKET", "work-orders-files")
    # Empty in AWS: the ECS task role supplies credentials instead.
    s3_access_key: str | None = os.getenv("S3_ACCESS_KEY", "dev") or None
    s3_secret_key: str | None = os.getenv("S3_SECRET_KEY", "dev-secret") or None
    s3_region: str = os.getenv("S3_REGION", "us-east-1")

    def dsn(self, db: str) -> str:
        return (
            f"host={self.pg_host} port={self.pg_port} dbname={db} "
            f"user={self.pg_user} password={self.pg_password} sslmode={self.pg_sslmode}"
        )


settings = Settings()
