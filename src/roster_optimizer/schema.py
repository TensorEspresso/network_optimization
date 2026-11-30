"""SQLite schema for the roster optimizer.

One canonical store for the optimizer inputs: providers, members, cells
(thresholds), weights, roster (live roster), runs and a build fingerprint.
The app reads from it via :mod:`roster_optimizer.database`;
``tools/build_database.py`` builds it from the seeded synthetic dataset
(rebuild-safe, idempotent — tables are dropped and recreated on every build).
"""

from __future__ import annotations

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS entities (
    id      INTEGER PRIMARY KEY,
    name    TEXT UNIQUE NOT NULL,
    lobs    TEXT NOT NULL DEFAULT '[]',
    kind    TEXT NOT NULL DEFAULT 'synthetic',   -- 'org' | 'solo' | 'synthetic' (schema v3)
    npi_org INTEGER                              -- org NPI for kind='org' (schema v3)
);

CREATE TABLE IF NOT EXISTS providers (
    id             INTEGER PRIMARY KEY,
    entity_id      INTEGER NOT NULL REFERENCES entities(id),
    specialty      TEXT NOT NULL,
    state          TEXT,
    county         TEXT,
    lat            REAL NOT NULL,
    lon            REAL NOT NULL,
    effectiveness  REAL,
    efficiency     REAL,
    npi            INTEGER,                        -- practitioner NPI (schema v3)
    location_confidence TEXT                        -- 'site' | 'zip_centroid' (schema v3)
);

CREATE TABLE IF NOT EXISTS members (
    id      INTEGER PRIMARY KEY,
    state   TEXT NOT NULL,
    county  TEXT NOT NULL,
    lat     REAL NOT NULL,
    lon     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cells (
    state     TEXT NOT NULL,
    county    TEXT NOT NULL,
    specialty TEXT NOT NULL,
    radius_mi REAL NOT NULL,
    PRIMARY KEY (state, county, specialty)
);

CREATE TABLE IF NOT EXISTS weights (
    metric TEXT PRIMARY KEY,
    value  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS roster (
    entity_id INTEGER NOT NULL REFERENCES entities(id),
    session   TEXT NOT NULL DEFAULT 'default',
    role      TEXT NOT NULL DEFAULT 'member',
    PRIMARY KEY (entity_id, session)
);

CREATE TABLE IF NOT EXISTS runs (
    id         INTEGER PRIMARY KEY,
    config     TEXT,
    score      REAL,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS build_info (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS idx_providers_entity_id  ON providers(entity_id);
CREATE INDEX IF NOT EXISTS idx_providers_specialty  ON providers(specialty);
CREATE INDEX IF NOT EXISTS idx_providers_state_county ON providers(state, county);
CREATE INDEX IF NOT EXISTS idx_members_state_county  ON members(state, county);
"""

TABLES = (
    "entities",
    "providers",
    "members",
    "cells",
    "weights",
    "roster",
    "runs",
    "build_info",
)


def create_schema(conn) -> None:
    """Create every table and index (idempotent)."""
    conn.executescript(SCHEMA)


def drop_schema(conn) -> None:
    """Drop every table. Used by the ingestion tool for rebuild-safety."""
    for table in TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
