#!/usr/bin/env python3
"""Build a SQLite database from raw CSVs + legacy thresholds JSON.

Idempotent, rebuild-safe: the target database is dropped and recreated on
every run (SQLite is the build-time cache the engine consumes — raw CSVs
stay the ingestion source of truth).

Usage:
    python tools/build_database.py --pool data/synthetic_pool.csv \
        --members data/synthetic_members.csv \
        --thresholds data/thresholds_synthetic.json \
        --weights data/weights.json \
        --output data/network.db

Optionally also seed the roster table from a legacy initial-network CSV
(same columns as the pool):
    --network data/initial_network.csv
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from network_optimizer.data import (  # noqa: E402
    load_members,
    load_pool,
    load_thresholds,
    load_weights,
)
from network_optimizer.schema import (  # noqa: E402
    SCHEMA_VERSION,
    create_schema,
    drop_schema,
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_roster_csv(path: Path) -> set:
    """Return the set of entity names in the roster CSV."""
    df = pd.read_csv(path)
    df.columns = [c.strip().lower() for c in df.columns]
    if "entity" not in df.columns:
        raise ValueError(f"Roster CSV {path} missing 'entity' column. Found: {sorted(df.columns)}")
    return set(df["entity"].astype(str).str.strip().str.lower().unique())


def build(args) -> None:
    pool = load_pool(args.pool)
    members = load_members(args.members)
    thresholds = load_thresholds(args.thresholds)
    weights = load_weights(args.weights)

    roster_entities: set | None = None
    if args.network is not None:
        roster_entities = _load_roster_csv(Path(args.network))

    # --- entities: dedup by name, stable ids (sorted order) ---
    entity_names = sorted(set(pool["entity"].unique()))
    entity_id = {name: idx for idx, name in enumerate(entity_names, start=1)}

    # --- cells: one row per (state, county, specialty) ---
    cells = [
        (state, county, specialty, radius)
        for state, counties in thresholds.items()
        for county, specialties in counties.items()
        for specialty, radius in specialties.items()
    ]

    # --- roster: provider rows whose entity is in the roster ---
    if roster_entities is None:
        roster_entity_ids: list[int] = []
    else:
        roster_entity_ids = [
            entity_id[name] for name in roster_entities if name in entity_id
        ]
        unknown = roster_entities - set(entity_id)
        if unknown:
            print(f"  WARNING: roster contains {len(unknown)} unknown entities (not in pool): {sorted(unknown)[:5]}")

    out_path = Path(args.output)
    if out_path.exists():
        out_path.unlink()

    conn = sqlite3.connect(str(out_path))
    try:
        drop_schema(conn)
        create_schema(conn)

        conn.executemany("INSERT INTO entities (id, name) VALUES (?, ?)", [
            (entity_id[name], name) for name in entity_names
        ])

        conn.executemany(
            "INSERT OR REPLACE INTO providers (id, entity_id, specialty, state, county, lat, lon, effectiveness, efficiency) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    int(row["id"]),
                    entity_id[row["entity"]],
                    row["specialty"],
                    None if pd.isna(row.get("state")) else row["state"],
                    None if pd.isna(row.get("county")) else row["county"],
                    float(row["lat"]),
                    float(row["lon"]),
                    None if pd.isna(row.get("effectiveness")) else float(row["effectiveness"]),
                    None if pd.isna(row.get("efficiency")) else float(row["efficiency"]),
                )
                for _, row in pool.iterrows()
            ],
        )

        conn.executemany(
            "INSERT OR REPLACE INTO members (id, state, county, lat, lon) VALUES (?, ?, ?, ?, ?)",
            [
                (int(row["id"]), row["state"], row["county"], float(row["lat"]), float(row["lon"]))
                for _, row in members.iterrows()
            ],
        )

        conn.executemany("INSERT OR REPLACE INTO cells (state, county, specialty, radius_mi) VALUES (?, ?, ?, ?)", cells)

        conn.executemany("INSERT OR REPLACE INTO weights (metric, value) VALUES (?, ?)", [
            (metric, float(value)) for metric, value in weights.items()
        ])

        conn.executemany(
            "INSERT OR REPLACE INTO roster (entity_id, session, role) VALUES (?, 'default', 'member')",
            [(eid,) for eid in roster_entity_ids],
        )

        fingerprint_inputs = [args.pool, args.members, args.thresholds]
        if args.weights is not None:
            fingerprint_inputs.append(args.weights)
        if args.network is not None:
            fingerprint_inputs.append(args.network)
        fingerprint = hashlib.sha256(
            "|".join(_sha256_file(Path(p)) for p in fingerprint_inputs).encode()
        ).hexdigest()

        info = {
            "schema_version": str(SCHEMA_VERSION),
            "fingerprint": fingerprint,
            "built_at": datetime.now(timezone.utc).isoformat(),
            "providers": str(len(pool)),
            "members": str(len(members)),
            "entities": str(len(entity_names)),
            "cells": str(len(cells)),
            "roster_entities": str(len(roster_entity_ids)),
            "pool_csv": str(args.pool),
            "members_csv": str(args.members),
            "thresholds_json": str(args.thresholds),
        }
        if args.weights is not None:
            info["weights_json"] = str(args.weights)
        if args.network is not None:
            info["network_csv"] = str(args.network)
        conn.executemany("INSERT OR REPLACE INTO build_info (key, value) VALUES (?, ?)", list(info.items()))

        conn.commit()
    finally:
        conn.close()

    print(f"Wrote {out_path}")
    print(f"  Pool: {len(pool)} providers, {len(entity_names)} entities, "
          f"{pool['specialty'].nunique()} specialties, {pool['county'].nunique() if 'county' in pool.columns else 0} counties")
    print(f"  Members: {len(members)} across {members['county'].nunique()} counties")
    print(f"  Cells: {len(cells)} across {len(thresholds)} states")
    print(f"  Weights: {len(weights)} ({', '.join(weights)})")
    print(f"  Roster: {len(roster_entity_ids)} entities (default session)")
    print(f"  Fingerprint: {fingerprint[:16]}...")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build a SQLite database from raw CSVs + legacy thresholds JSON")
    parser.add_argument("--pool", type=Path, required=True, help="Provider pool CSV")
    parser.add_argument("--members", type=Path, required=True, help="Members CSV")
    parser.add_argument("--thresholds", type=Path, required=True, help="Thresholds JSON (legacy import; cells are SQLite-only from here on)")
    parser.add_argument("--weights", type=Path, default=None, help="Weights JSON (optional)")
    parser.add_argument("--network", type=Path, default=None, help="Optional roster CSV (entities to seed the roster table)")
    parser.add_argument("--output", type=Path, required=True, help="Output SQLite path")
    args = parser.parse_args()

    if not args.pool.exists():
        raise SystemExit(f"Pool CSV not found: {args.pool}")
    if not args.members.exists():
        raise SystemExit(f"Members CSV not found: {args.members}")
    if not args.thresholds.exists():
        raise SystemExit(f"Thresholds JSON not found: {args.thresholds}")
    if args.weights is not None and not args.weights.exists():
        raise SystemExit(f"Weights JSON not found: {args.weights}")
    if args.network is not None and not args.network.exists():
        raise SystemExit(f"Roster CSV not found: {args.network}")

    build(args)


if __name__ == "__main__":
    main()
