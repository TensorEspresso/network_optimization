#!/usr/bin/env python3
"""Parity test: native C++ engine vs BallTree oracle (access_score).

Builds the synthetic dataset, adds the same entity set to both paths, and
compares scores. Expected difference: < 0.5 percentage points absolute
(same haversine math, fp noise only).
"""

import subprocess
import sys
import tempfile
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from network_optimizer.database import load_all
from network_optimizer.scoring import access_score, compute_coverage
from network_optimizer.fast_engine import NativeEngine


def main() -> int:
    repo = Path(__file__).resolve().parent.parent
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "network.db"
        result = subprocess.run(
            [sys.executable, str(repo / "tools" / "build_database.py"), "--output", str(db)],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            print(f"database build failed:\n{result.stdout}\n{result.stderr}")
            return 1
        return _run(repo, db)


def _run(repo: Path, db: Path) -> int:
    pool, members, thresholds, _ = load_all(db)

    eng = NativeEngine(members, pool, thresholds)

    # Deterministic entity pick: every 30th entity, 5 of them
    entity_names = eng.entity_list
    picks = [entity_names[i] for i in range(0, len(entity_names), 30)][:5]
    print(f"Testing {len(picks)} entities: {picks}")

    # Add to native engine
    for ent in picks:
        assert eng.add(ent), f"failed to add {ent}"

    native_score = eng.score()

    # Build the same network in the oracle path
    net = pool[pool["entity"].isin(picks)].reset_index(drop=True)
    oracle_score = access_score(members, thresholds, net)

    # Also compare per-cell coverage %
    oracle_cov = compute_coverage(members, thresholds, net)
    # Native per-cell score is not exposed — compare via aggregate only

    print(f"Native score:  {native_score:.4f}%")
    print(f"Oracle score:  {oracle_score:.4f}%")
    diff = abs(native_score - oracle_score)
    print(f"Absolute diff: {diff:.4f} percentage points")

    # Candidate delta sanity: native delta for a non-picked entity should be > 0
    remaining = [e for e in entity_names if e not in set(picks)]
    cand = remaining[0]
    native_delta = eng.delta_candidate(cand)
    print(f"Native delta for {cand!r}: {native_delta:+.4f} points")

    passed = diff < 0.5 and native_delta > 0
    print("PASS" if passed else "FAIL")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
