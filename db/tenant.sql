-- Base schema every tenant database starts with.
-- Template tables (work orders, sites, ...) are created later by the spec loader.
CREATE TABLE IF NOT EXISTS audit_log (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    actor       text NOT NULL,          -- Keycloak user id, or 'system'
    action      text NOT NULL,          -- e.g. 'tenant.created', 'auth.denied'
    entity      text,
    entity_id   text,
    before      jsonb,
    after       jsonb
);

-- Append-only: updates and deletes are refused.
CREATE OR REPLACE FUNCTION audit_log_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS audit_log_no_change ON audit_log;
CREATE TRIGGER audit_log_no_change
    BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_append_only();

-- Tenant settings the spec leaves to each customer (build step 4).
-- Due-by times are working minutes: the pilot's decision is urgent 4 working hours,
-- high 1 working day, normal 3 working days, with an 8-hour working day.
CREATE TABLE IF NOT EXISTS tenant_config (
    key    text PRIMARY KEY,
    value  jsonb NOT NULL
);
INSERT INTO tenant_config (key, value) VALUES
    ('working_hours', '{"days": [0, 1, 2, 3, 4], "start": "09:00", "end": "17:00", "tz": "UTC"}')
ON CONFLICT (key) DO NOTHING;
-- Every other setting is declared by a template (settings: in its spec) and added at its
-- default when the spec is applied. Decided values: due-by 4h / 1d / 3d, cost limit 1,000.00, approval level 1
-- 5,000.00, approval reminder 1 and escalation 2 working days.

-- Timers survive restarts: the scheduler picks up whatever is due.
CREATE TABLE IF NOT EXISTS timers (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    entity      text NOT NULL,
    entity_id   uuid NOT NULL,
    kind        text NOT NULL,          -- a clock timer's name in the spec, or deadline:<state>:<step>:<role>
    due_at      timestamptz NOT NULL,
    done_at     timestamptz,
    cancelled   boolean NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS timers_due ON timers (due_at) WHERE done_at IS NULL AND NOT cancelled;

-- In-app notifications, to one user or to everyone with a role.
CREATE TABLE IF NOT EXISTS notifications (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    to_user     text,
    to_role     text,
    entity      text,
    entity_id   uuid,
    message     text NOT NULL,
    read_at     timestamptz,            -- unused: see notification_reads
    CHECK (to_user IS NOT NULL OR to_role IS NOT NULL)
);
-- For a notification to one person: the role whose screen its email links to (e.g. technician).
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS link_role text;

-- Who has read which: one notification can go to everyone with a role, and each reads it for themselves.
CREATE TABLE IF NOT EXISTS notification_reads (
    notification_id bigint NOT NULL REFERENCES notifications (id) ON DELETE CASCADE,
    user_id         text NOT NULL,
    read_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (notification_id, user_id)
);

-- Emails waiting for the sender (Postmark). Written in the same transaction as the change.
CREATE TABLE IF NOT EXISTS email_outbox (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    notification_id bigint REFERENCES notifications (id),
    sent_at     timestamptz,
    attempts    integer NOT NULL DEFAULT 0,
    last_error  text
);

-- Working time left on a record's clock while it is paused.
CREATE TABLE IF NOT EXISTS sla_pauses (
    entity             text NOT NULL,
    entity_id          uuid NOT NULL,
    remaining_minutes  integer NOT NULL,
    paused_at          timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (entity, entity_id)
);

-- Lists people set up for themselves (kernel/views.py); shared_with is a role, or null when private.
CREATE TABLE IF NOT EXISTS saved_views (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner        text NOT NULL,         -- Keycloak user id
    name         text NOT NULL,
    shared_with  text,
    definition   jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (owner, name)
);
