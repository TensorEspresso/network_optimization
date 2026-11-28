#!/usr/bin/env python3
"""Tests for the SQLite storage layer.

- build produces a complete, valid database
- the DB contents match the generated dataset (pool, members, thresholds, weights)
- rebuilds are idempotent (same fingerprint)
- reloads are stable (identical results across calls)
- the roster table round-trips through load_all
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tools"))

from network_optimizer.database import load_all as load_all_db, load_weights_from  # noqa: E402
from network_optimizer.schema import SCHEMA_VERSION, TABLES  # noqa: E402
from synthetic_data import generate  # noqa: E402


def _build(db_path: Path, extra_args: list[str] | None = None):
    cmd = [
        sys.executable,
        str(REPO / "tools" / "build_database.py"),
        "--output", str(db_path),
        *(extra_args or []),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    assert result.returncode == 0, f"build failed:\n{result.stdout}\n{result.stderr}"
    return result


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


def test_db_matches_generated_dataset(tmp_path):
    db = tmp_path / "network.db"
    _build(db)
    data = generate(seed=42, n_entities=150, n_members=1000)

    pool, members, thresholds, _ = load_all_db(db)

    # Pool: same rows, same order (id is the original row index)
    pd.testing.assert_frame_equal(
        data["pool"].reset_index(drop=True),
        pool.reset_index(drop=True),
        check_dtype=False,
    )
    # Members: same rows
    pd.testing.assert_frame_equal(
        data["members"].reset_index(drop=True),
        members.reset_index(drop=True),
        check_dtype=False,
    )
    # Thresholds: identical nested mapping
    assert data["thresholds"] == thresholds
    # Weights: identical
    assert load_weights_from(db) == data["weights"]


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
    db = tmp_path / "network.db"
    _build(db, extra_args=["--roster", "entity_000_macomb_family_practice,entity_001_oakland_family_practice"])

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


def test_unknown_roster_entity_warns(tmp_path):
    db = tmp_path / "network.db"
    result = _build(db, extra_args=["--roster", "entity_000_macomb_family_practice,nope_not_real"])
    assert "WARNING" in result.stdout
    conn = sqlite3.connect(str(db))
    try:
        roster = conn.execute("SELECT COUNT(*) FROM roster").fetchone()[0]
    finally:
        conn.close()
    assert roster == 1
