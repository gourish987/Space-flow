"""Relational storage (report Tables 13 and 15).

The prototype uses SQLite from the Python standard library so it runs with no server.
`docs/schema.postgres.sql` holds the equivalent PostgreSQL schema, including an
exclusion constraint that prevents overlapping exclusive bookings in the database itself.
Every table carries tenant_id and every query in the service layer filters on it.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS tenants (
    tenant_id   TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    timezone    TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    status      TEXT NOT NULL DEFAULT 'active'
);

CREATE TABLE IF NOT EXISTS users (
    user_id       TEXT PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL,
    password_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memberships (
    tenant_id   TEXT NOT NULL REFERENCES tenants(tenant_id),
    user_id     TEXT NOT NULL REFERENCES users(user_id),
    role        TEXT NOT NULL CHECK (role IN ('member', 'staff', 'admin')),
    status      TEXT NOT NULL DEFAULT 'active',
    PRIMARY KEY (tenant_id, user_id)
);

CREATE TABLE IF NOT EXISTS resources (
    resource_id  TEXT NOT NULL,
    tenant_id    TEXT NOT NULL REFERENCES tenants(tenant_id),
    location_id  TEXT NOT NULL DEFAULT 'main',
    name         TEXT NOT NULL,
    type         TEXT NOT NULL,
    capacity     INTEGER NOT NULL CHECK (capacity > 0),
    features     TEXT NOT NULL DEFAULT '',
    accessible   INTEGER NOT NULL DEFAULT 0,
    active       INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (tenant_id, resource_id)
);

CREATE TABLE IF NOT EXISTS policies (
    tenant_id    TEXT NOT NULL REFERENCES tenants(tenant_id),
    version      INTEGER NOT NULL,
    config_json  TEXT NOT NULL,
    created_by   TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    active       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, version)
);

-- every request, including rejected ones: the demand history used for forecasting
CREATE TABLE IF NOT EXISTS requests (
    request_id        TEXT PRIMARY KEY,
    tenant_id         TEXT NOT NULL REFERENCES tenants(tenant_id),
    user_id           TEXT NOT NULL REFERENCES users(user_id),
    requested_at      TEXT NOT NULL,
    start_at          TEXT NOT NULL,
    end_at            TEXT NOT NULL CHECK (end_at > start_at),
    group_size        INTEGER NOT NULL,
    resource_type     TEXT,
    resource_id       TEXT,
    required_features TEXT NOT NULL DEFAULT '',
    needs_accessible  INTEGER NOT NULL DEFAULT 0,
    outcome           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reservations (
    reservation_id  TEXT PRIMARY KEY,
    tenant_id       TEXT NOT NULL,
    user_id         TEXT NOT NULL REFERENCES users(user_id),
    resource_id     TEXT NOT NULL,
    request_id      TEXT REFERENCES requests(request_id),
    start_at        TEXT NOT NULL,
    end_at          TEXT NOT NULL CHECK (end_at > start_at),
    group_size      INTEGER NOT NULL,
    status          TEXT NOT NULL,
    policy_version  INTEGER NOT NULL,
    created_at      TEXT NOT NULL,
    checked_in_at   TEXT,
    checkin_method  TEXT,
    cancelled_at    TEXT,
    FOREIGN KEY (tenant_id, resource_id) REFERENCES resources(tenant_id, resource_id)
);
CREATE INDEX IF NOT EXISTS ix_res_tenant_resource_time ON reservations(tenant_id, resource_id, start_at, end_at);
CREATE INDEX IF NOT EXISTS ix_res_user ON reservations(tenant_id, user_id, status);

CREATE TABLE IF NOT EXISTS waitlist (
    entry_id           TEXT PRIMARY KEY,
    tenant_id          TEXT NOT NULL REFERENCES tenants(tenant_id),
    request_id         TEXT NOT NULL REFERENCES requests(request_id),
    user_id            TEXT NOT NULL,
    joined_at          TEXT NOT NULL,
    state              TEXT NOT NULL,
    offered_resource_id TEXT,
    hold_reservation_id TEXT,
    hold_expires_at    TEXT
);

CREATE TABLE IF NOT EXISTS decision_log (
    decision_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id      TEXT NOT NULL,
    actor_id       TEXT,
    action         TEXT NOT NULL,
    subject_id     TEXT,
    policy_version INTEGER,
    outcome        TEXT NOT NULL,
    reason_codes   TEXT NOT NULL,
    detail_json    TEXT,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_decision_tenant ON decision_log(tenant_id, created_at);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    tenant_id     TEXT NOT NULL,
    user_id       TEXT NOT NULL,
    key           TEXT NOT NULL,
    response_json TEXT NOT NULL,
    PRIMARY KEY (tenant_id, user_id, key)
);

CREATE TABLE IF NOT EXISTS simulation_runs (
    run_id        TEXT PRIMARY KEY,
    tenant_id     TEXT NOT NULL REFERENCES tenants(tenant_id),
    created_by    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    report_json   TEXT NOT NULL
);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(path: str | Path) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()
