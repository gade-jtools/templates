-- The platform database holds only the tenant registry.
-- Each tenant's own data lives in its own database (see db/tenant.sql).
CREATE TABLE IF NOT EXISTS tenants (
    slug            text PRIMARY KEY CHECK (slug ~ '^[a-z][a-z0-9-]{1,40}$'),
    name            text NOT NULL,
    db_name         text NOT NULL UNIQUE,
    realm           text NOT NULL UNIQUE,
    storage_prefix  text NOT NULL UNIQUE,
    created_at      timestamptz NOT NULL DEFAULT now()
);
