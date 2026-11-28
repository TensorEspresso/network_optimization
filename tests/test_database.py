#!/usr/bin/env python3
"""Tests for the SQLite storage layer (Phase 0).

- ingestion produces a valid, complete database
- loading from the DB is identical to loading from CSV (parity)
- rebuilds are idempotent (same fingerprint, same row counts)
- reloads are stable (identical results across calls)
- the roster table round-trips through load_all
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from network_optimizer.data import load_all as load_all_csv
from network_optimizer.database import load_all as load_all_db, load_weights_from
from network_optimizer.schema import SCHEMA_VERSION, TABLES

REPO = Path(__file__).resolve().parent.parent
POOL_CSV = REPO / "data" / "synthetic_pool.csv"
MEMBERS_CSV = REPO / "data" / "synthetic_members.csv"
THRESHOLDS_JSON = REPO / "data" / "thresholds_synthetic.json"
WEIGHTS_JSON = REPO / "data" / "weights.json"

pytestmark = pytest.mark.skipif(
    not (POOL_CSV.exists() and MEMBERS_CSV.exists() and THRESHOLDS_JSON.exists()),
    reason="synthetic dataset not present",
)


def _build(db_path: Path, network_csv: Path | None = None) -> None:
    cmd = [
        sys.executable,
        str(REPO / "tools" / "build_database.py"),
        "--pool", str(POOL_CSV),
        "--members", str(MEMBERS_CSV),
        "--thresholds", str(THRESHOLDS_JSON),
        "--weights", str(WEIGHTS_JSON),
        "--output", str(db_path),
    ]
    if network_csv is not None:
        cmd += ["--network", str(network_csv)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    assert result.returncode == 0, f"build failed:\n{result.stdout}\n{result.stderr}"


def test_build_creates_complete_database(tmp_path):
    db = tmp_path / "network.db"
    _build(db)
    conn = sqlite3.connect(str(db))
    try:
        for table in TABLES:
            assert conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone(), f"missing table {table}"
        assert conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0] == 150
        assert conn.execute("SELECT COUNT(*) FROM providers").fetchone()[0] == 1601
        assert conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 1000
        assert conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0] == 33
        assert conn.execute("SELECT COUNT(*) FROM weights").fetchone()[0] == 2
        assert conn.execute("SELECT value FROM build_info WHERE key='schema_version'").fetchone()[0] == str(SCHEMA_VERSION)
    finally:
        conn.close()


def test_load_all_db_matches_csv(tmp_path):
    db = tmp_path / "network.db"
    _build(db)

    csv_pool, csv_members, csv_thresholds, csv_initial = load_all_csv(POOL_CSV, MEMBERS_CSV, THRESHOLDS_JSON)
    db_pool, db_members, db_thresholds, db_initial = load_all_db(db)

    # Pool: same rows, same order (id is the original row index)
    pd.testing.assert_frame_equal(
        csv_pool.reset_index(drop=True),
        db_pool.reset_index(drop=True),
        check_dtype=False,
    )
    # Members: same rows
    pd.testing.assert_frame_equal(
        csv_members.reset_index(drop=True),
        db_members.reset_index(drop=True),
        check_dtype=False,
    )
    # Thresholds: identical nested mapping
    assert csv_thresholds == db_thresholds
    # Initial network: empty in both paths (no roster)
    assert len(csv_initial) == len(db_initial) == 0

    # Weights: identical
    import json
    legacy = json.loads(WEIGHTS_JSON.read_text())
    assert load_weights_from(db) == legacy


def test_rebuild_is_idempotent(tmp_path):
    def fingerprint(db):
        conn = sqlite3.connect(str(db))
        try:
            return conn.execute("SELECT value FROM build_info WHERE key='fingerprint'").fetchone()[0]
        finally:
            conn.close()

    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"
    _build(db_a)
    _build(db_b)
    assert fingerprint(db_a) == fingerprint(db_b)


def test_reload_is_stable(tmp_path):
    db = tmp_path / "network.db"
    _build(db)
    pool1, members1, thresh1, initial1 = load_all_db(db)
    pool2, members2, thresh2, initial2 = load_all_db(db)
    pd.testing.assert_frame_equal(pool1.reset_index(drop=True), pool2.reset_index(drop=True), check_dtype=False)
    pd.testing.assert_frame_equal(members1.reset_index(drop=True), members2.reset_index(drop=True), check_dtype=False)
    assert thresh1 == thresh2
    assert len(initial1) == len(initial2)


def test_roster_roundtrip(tmp_path):
    roster_csv = tmp_path / "roster.csv"
    roster_csv.write_text("entity\nentity_000_macomb_family_practice\nentity_001_oakland_family_practice\n")

    db = tmp_path / "network.db"
    _build(db, network_csv=roster_csv)

    conn = sqlite3.connect(str(db))
    try:
        roster = conn.execute("SELECT COUNT(*) FROM roster").fetchone()[0]
    finally:
        conn.close()
    assert roster == 2

    pool, _, _, initial_network = load_all_db(db)
    assert set(initial_network["entity"].unique()) == {
        "entity_000_macomb_family_practice",
        "entity_001_oakland_family_practice",
    }
    # Roster entities must be present in the pool
    assert set(initial_network["id"]).issubset(set(pool["id"]))


def test_missing_input_files_fail_cleanly(tmp_path):
    db = tmp_path / "network.db"
    result = subprocess.run(
        [
            sys.executable,
            str(REPO / "tools" / "build_database.py"),
            "--pool", str(tmp_path / "missing.csv"),
            "--members", str(MEMBERS_CSV),
            "--thresholds", str(THRESHOLDS_JSON),
            "--output", str(db),
        ],
        capture_output=True, text=True,
    )
    assert result.returncode != 0
