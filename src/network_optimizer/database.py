"""Load optimizer inputs from a SQLite database.

``load_all`` returns the same ``(pool, members, thresholds, initial_network)``
tuple as ``data.load_all`` — ``main.py`` and ``web_app.py`` are unchanged.

The database is rebuilt from raw CSVs by ``tools/build_database.py``; the
CSVs remain the ingestion source of truth.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pandas as pd


def _connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(
            f"Database not found: {path} — build it first: python tools/build_database.py ..."
        )
    conn = sqlite3.connect(str(path))
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    missing = {"entities", "providers", "members", "cells", "weights", "roster"} - tables
    if missing:
        conn.close()
        raise ValueError(
            f"Database {path} is missing required tables: {sorted(missing)} — "
            f"rebuild it with tools/build_database.py"
        )
    return conn


def load_pool(conn: sqlite3.Connection) -> pd.DataFrame:
    """Load provider rows (canonical columns), ordered by provider id."""
    return pd.read_sql_query(
        """
        SELECT p.id AS id, e.name AS entity, p.specialty AS specialty, p.lat AS lat, p.lon AS lon,
               p.state AS state, p.county AS county, p.effectiveness AS effectiveness,
               p.efficiency AS efficiency
        FROM providers p
        JOIN entities e ON e.id = p.entity_id
        ORDER BY p.id
        """,
        conn,
    )


def load_members(conn: sqlite3.Connection) -> pd.DataFrame:
    """Load member rows, ordered by member id."""
    return pd.read_sql_query(
        "SELECT id AS id, state AS state, county AS county, lat AS lat, lon AS lon FROM members ORDER BY id",
        conn,
    )


def load_thresholds(conn: sqlite3.Connection) -> dict:
    """Rebuild the nested {state: {county: {specialty: radius_mi}}} mapping."""
    rows = conn.execute(
        "SELECT state, county, specialty, radius_mi FROM cells ORDER BY state, county, specialty"
    ).fetchall()
    thresholds: dict = {}
    for state, county, specialty, radius in rows:
        thresholds.setdefault(state, {}).setdefault(county, {})[specialty] = float(radius)
    return thresholds


def load_weights(conn: sqlite3.Connection) -> dict:
    """Load metric weights from the weights table."""
    rows = conn.execute("SELECT metric, value FROM weights").fetchall()
    return {metric: float(value) for metric, value in rows}


def load_roster(conn: sqlite3.Connection, session: str = "default") -> pd.DataFrame:
    """Load the live roster rows (default session) as provider rows."""
    return pd.read_sql_query(
        """
        SELECT p.id AS id, e.name AS entity, p.specialty AS specialty, p.lat AS lat, p.lon AS lon,
               p.state AS state, p.county AS county, p.effectiveness AS effectiveness,
               p.efficiency AS efficiency
        FROM providers p
        JOIN entities e ON e.id = p.entity_id
        WHERE p.entity_id IN (SELECT entity_id FROM roster WHERE session = ?)
        ORDER BY p.id
        """,
        conn,
        params=(session,),
    )


def load_all(db_path: str | Path):
    """Load everything the CLI/UI consume, mirroring data.load_all.

    Returns (pool, members, thresholds, initial_network).
    """
    conn = _connect(db_path)
    try:
        pool = load_pool(conn)
        members = load_members(conn)
        thresholds = load_thresholds(conn)
        initial_network = load_roster(conn)
    finally:
        conn.close()

    # Filter members to the service area defined by thresholds (same rule as data.load_all)
    service_area = {
        (state.lower(), county.lower())
        for state, counties in thresholds.items()
        for county in counties
    }
    if len(members) > 0:
        mask = pd.Series(False, index=members.index)
        for state, county in service_area:
            mask |= (members["state"] == state) & (members["county"] == county)
        before = len(members)
        members = members[mask].reset_index(drop=True)
        if before - len(members) > 0:
            print(f"  Filtered members: {before} -> {len(members)} (dropped {before - len(members)} outside service area)")

    pool_counties = pool["county"].nunique() if "county" in pool.columns else 0
    print(f"  Pool: {len(pool)} providers, {pool['entity'].nunique()} entities, "
          f"{pool['specialty'].nunique()} specialties, {pool_counties} counties")
    print(f"  Members: {len(members)} across {members['county'].nunique()} counties")
    print(f"  Initial roster: {len(initial_network)} providers, {initial_network['entity'].nunique()} entities")
    total_cells = sum(len(specs) for counties in thresholds.values() for specs in counties.values())
    print(f"  Cells: {total_cells} across {len(thresholds)} states")

    return pool, members, thresholds, initial_network


def load_weights_from(db_path: str | Path) -> dict:
    """Load metric weights from the database."""
    conn = _connect(db_path)
    try:
        return load_weights(conn)
    finally:
        conn.close()
