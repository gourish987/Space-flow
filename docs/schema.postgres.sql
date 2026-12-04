-- SpaceFlow PostgreSQL schema (production target; the prototype runs on SQLite, see spaceflow/db.py).
-- Differences from SQLite: timestamptz, row-level security for tenant isolation, and an
-- exclusion constraint that makes overlapping exclusive bookings impossible in the database.

CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE tenants (
    tenant_id  text PRIMARY KEY,
    name       text NOT NULL,
    timezone   text NOT NULL DEFAULT 'Asia/Kolkata',
    status     text NOT NULL DEFAULT 'active'
);

CREATE TABLE users (
    user_id       text PRIMARY KEY,
    email         text NOT NULL UNIQUE,
    display_name  text NOT NULL,
    password_hash text NOT NULL
);

CREATE TABLE memberships (
    tenant_id text NOT NULL REFERENCES tenants,
    user_id   text NOT NULL REFERENCES users,
    role      text NOT NULL CHECK (role IN ('member', 'staff', 'admin')),
    status    text NOT NULL DEFAULT 'active',
    PRIMARY KEY (tenant_id, user_id)
);

CREATE TABLE resources (
    tenant_id   text NOT NULL REFERENCES tenants,
    resource_id text NOT NULL,
    location_id text NOT NULL DEFAULT 'main',
    name        text NOT NULL,
    type        text NOT NULL,
    capacity    integer NOT NULL CHECK (capacity > 0),
    features    text[] NOT NULL DEFAULT '{}',
    accessible  boolean NOT NULL DEFAULT false,
    active      boolean NOT NULL DEFAULT true,
    PRIMARY KEY (tenant_id, resource_id)
);

CREATE TABLE policies (
    tenant_id  text NOT NULL REFERENCES tenants,
    version    integer NOT NULL,
    config     jsonb NOT NULL,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    active     boolean NOT NULL DEFAULT false,
    PRIMARY KEY (tenant_id, version)
);
CREATE UNIQUE INDEX one_active_policy ON policies (tenant_id) WHERE active;

CREATE TABLE requests (
    request_id        text PRIMARY KEY,
    tenant_id         text NOT NULL REFERENCES tenants,
    user_id           text NOT NULL REFERENCES users,
    requested_at      timestamptz NOT NULL,
    period            tstzrange NOT NULL CHECK (NOT isempty(period)),
    group_size        integer NOT NULL CHECK (group_size > 0),
    resource_type     text,
    resource_id       text,
    required_features text[] NOT NULL DEFAULT '{}',
    needs_accessible  boolean NOT NULL DEFAULT false,
    outcome           text NOT NULL
);

CREATE TABLE reservations (
    reservation_id text PRIMARY KEY,
    tenant_id      text NOT NULL,
    resource_id    text NOT NULL,
    user_id        text NOT NULL REFERENCES users,
    request_id     text REFERENCES requests,
    period         tstzrange NOT NULL CHECK (NOT isempty(period)),
    group_size     integer NOT NULL,
    status         text NOT NULL CHECK (status IN ('held','confirmed','checked_in','completed','cancelled','released')),
    policy_version integer NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    checked_in_at  timestamptz,
    checkin_method text,
    cancelled_at   timestamptz,
    FOREIGN KEY (tenant_id, resource_id) REFERENCES resources (tenant_id, resource_id),
    -- no two capacity-holding bookings may overlap on the same resource
    EXCLUDE USING gist (tenant_id WITH =, resource_id WITH =, period WITH &&)
        WHERE (status IN ('held', 'confirmed', 'checked_in'))
);

CREATE TABLE waitlist (
    entry_id            text PRIMARY KEY,
    tenant_id           text NOT NULL REFERENCES tenants,
    request_id          text NOT NULL REFERENCES requests,
    user_id             text NOT NULL,
    joined_at           timestamptz NOT NULL,
    state               text NOT NULL,
    offered_resource_id text,
    hold_reservation_id text REFERENCES reservations,
    hold_expires_at     timestamptz
);

CREATE TABLE decision_log (
    decision_id    bigserial PRIMARY KEY,
    tenant_id      text NOT NULL,
    actor_id       text,
    action         text NOT NULL,
    subject_id     text,
    policy_version integer,
    outcome        text NOT NULL,
    reason_codes   text[] NOT NULL,
    detail         jsonb,
    created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE idempotency_keys (
    tenant_id text NOT NULL, user_id text NOT NULL, key text NOT NULL, response jsonb NOT NULL,
    PRIMARY KEY (tenant_id, user_id, key)
);

CREATE TABLE simulation_runs (
    run_id text PRIMARY KEY, tenant_id text NOT NULL REFERENCES tenants,
    created_by text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), report jsonb NOT NULL
);

-- Tenant isolation in the database itself (the API sets app.tenant_id per transaction).
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['memberships','resources','policies','requests','reservations','waitlist',
                           'decision_log','idempotency_keys','simulation_runs'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY tenant_isolation ON %I USING (tenant_id = current_setting(''app.tenant_id''))', t);
  END LOOP;
END $$;
