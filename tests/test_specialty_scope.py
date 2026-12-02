#!/usr/bin/env python3
"""Regression: a (county, specialty) cell may only be served by that specialty.

The native engine used to gate a cell on "this entity has at least one provider of
this specialty" and then test EVERY provider of the entity for coverage. A contracted
entity with providers in more than one specialty therefore got its other-specialty
providers counted as access for this cell, inflating adequacy.

Each probe uses a single-cell threshold set so engine.score() IS that cell's covered
percentage:

  FM-only cell   : ACME's family doctors are ~45 mi from the member, its cardiologist
                   is ~1 mi away. Correct score 0.0. With the leak: 100.0.
  Cardiology cell: the cardiologist is ~1 mi away -> 100.0 either way.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from roster_optimizer.scoring import access_score  # noqa: E402


def _members() -> pd.DataFrame:
    return pd.DataFrame([
        {"id": 1, "state": "mi", "county": "wayne", "lat": 42.30, "lon": -83.10},
        {"id": 2, "state": "mi", "county": "wayne", "lat": 42.32, "lon": -83.12},
    ])


def _pool() -> pd.DataFrame:
    """ACME: a cardiologist next door, a family doctor ~45 mi north-west."""
    return pd.DataFrame([
        {"id": 10, "entity": "ACME", "specialty": "cardiology", "lat": 42.31, "lon": -83.11,
         "state": "mi", "county": "wayne", "effectiveness": 1.0, "efficiency": 1.0},
        {"id": 11, "entity": "ACME", "specialty": "family_medicine", "lat": 42.90, "lon": -83.90,
         "state": "mi", "county": "wayne", "effectiveness": 1.0, "efficiency": 1.0},
        {"id": 12, "entity": "OTHER", "specialty": "family_medicine", "lat": 42.85, "lon": -83.85,
         "state": "mi", "county": "wayne", "effectiveness": 1.0, "efficiency": 1.0},
    ])


def _native_available() -> bool:
    try:
        from roster_optimizer.fast_engine import _load_lib
        _load_lib()
        return True
    except Exception:
        return False


def _adequacy(spec: str, entities: list[str]) -> float:
    from roster_optimizer.fast_engine import NativeEngine

    thresholds = {"mi": {"wayne": {spec: 15.0}}}
    eng = NativeEngine(_members(), _pool(), thresholds)
    for name in entities:
        assert eng.add(name), f"entity {name} not in the pool index"
    return float(eng.score())


@pytest.mark.skipif(not _native_available(), reason="native engine library not built")
def test_far_specialty_does_not_borrow_a_neighbouring_specialty():
    """ACME is eligible for the FM cell but has no family doctor inside 15 mi."""
    assert _adequacy("family_medicine", ["ACME"]) == 0.0


@pytest.mark.skipif(not _native_available(), reason="native engine library not built")
def test_the_specialty_that_is_close_still_scores():
    assert _adequacy("cardiology", ["ACME"]) == 100.0


@pytest.mark.skipif(not _native_available(), reason="native engine library not built")
def test_native_matches_the_numpy_oracle():
    pool, members = _pool(), _members()
    for spec in ("family_medicine", "cardiology"):
        thresholds = {"mi": {"wayne": {spec: 15.0}}}
        for entities in (["ACME"], ["ACME", "OTHER"], ["OTHER"]):
            roster = pool[pool["entity"].isin(entities)]
            oracle = access_score(members, thresholds, roster)
            native = _adequacy(spec, entities)
            assert abs(native - oracle) < 0.5, (spec, entities, native, oracle)
