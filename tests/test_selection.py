"""Tests for the user-facing selection layer (src/roster_optimizer/selection.py).

The selection is the demo-facing "bound the problem" control: counties ×
specialties × radius, narrowed before the engine builds. These tests lock
the filter semantics — counties/specialties/radius filtering, validation,
and the options the UI renders.
"""

from __future__ import annotations

import pandas as pd
import pytest

from roster_optimizer.selection import (
    Selection,
    apply_selection,
    selection_options,
    validate,
)


def _fixture():
    pool = pd.DataFrame({
        "id": [1, 2, 3, 4, 5, 6],
        "entity": ["ent_a", "ent_a", "ent_b", "ent_c", "ent_c", "ent_d"],
        "specialty": ["cardiology", "gynecology", "cardiology", "cardiology", "cardiology", "neurology"],
        "state": ["mi"] * 6,
        "county": ["wayne", "wayne", "oakland", "wayne", "macomb", "macomb"],
        "lat": [42.0, 42.1, 42.2, 42.3, 42.4, 42.5],
        "lon": [-83.0, -83.1, -83.2, -83.3, -83.4, -83.5],
    })
    members = pd.DataFrame({
        "id": [1, 2, 3, 4, 5],
        "state": ["mi"] * 5,
        "county": ["wayne", "wayne", "oakland", "macomb", "macomb"],
        "lat": [42.0, 42.1, 42.2, 42.3, 42.4],
        "lon": [-83.0, -83.1, -83.2, -83.3, -83.4],
    })
    thresholds = {
        "mi": {
            "wayne": {"cardiology": 10.0, "gynecology": 8.0},
            "oakland": {"cardiology": 10.0},
            "macomb": {"cardiology": 12.0, "neurology": 9.0},
        }
    }
    return pool, members, thresholds


class TestValidate:
    def test_empty_counties_rejected(self):
        with pytest.raises(ValueError, match="at least one county"):
            validate(Selection(counties=[]))

    def test_empty_specialties_rejected(self):
        with pytest.raises(ValueError, match="at least one specialty"):
            validate(Selection(specialties=[]))

    def test_zero_radius_rejected(self):
        with pytest.raises(ValueError, match="positive"):
            validate(Selection(radius_miles=0))

    def test_oversized_radius_rejected(self):
        with pytest.raises(ValueError, match="positive"):
            validate(Selection(radius_miles=101))

    def test_default_is_valid(self):
        validate(Selection())


class TestApplySelection:
    def test_default_selection_keeps_everything(self):
        pool, members, thresholds = _fixture()
        p, m, t = apply_selection(pool, members, thresholds, Selection())
        assert len(p) == 6 and len(m) == 5
        assert sum(len(v) for cd in t.values() for v in cd.values()) == 5

    def test_county_filter(self):
        pool, members, thresholds = _fixture()
        p, m, t = apply_selection(pool, members, thresholds, Selection(counties=["wayne"]))
        assert set(p["county"]) == {"wayne"}
        assert set(m["county"]) == {"wayne"}
        assert set(t["mi"]) == {"wayne"}
        assert p["specialty"].nunique() == 2  # cardiology + gynecology

    def test_specialty_filter(self):
        pool, members, thresholds = _fixture()
        p, m, t = apply_selection(pool, members, thresholds, Selection(specialties=["cardiology"]))
        assert set(p["specialty"]) == {"cardiology"}
        assert len(m) == 5
        assert set(t["mi"]["wayne"]) == {"cardiology"}
        assert set(t["mi"]["oakland"]) == {"cardiology"}
        assert set(t["mi"]["macomb"]) == {"cardiology"}

    def test_county_and_specialty_filter(self):
        pool, members, thresholds = _fixture()
        p, m, t = apply_selection(pool, members, thresholds,
                                  Selection(counties=["wayne", "macomb"],
                                             specialties=["cardiology"]))
        assert set(p["county"]) == {"wayne", "macomb"}
        assert set(p["specialty"]) == {"cardiology"}
        assert len(m) == 4  # wayne x2 + macomb x2 — wait: wayne has 2 members, macomb has 2
        # wayne = members 1,2 (2); macomb = members 4,5 (2) → 4
        assert sum(len(v) for cd in t.values() for v in cd.values()) == 2

    def test_radius_override_replaces_radii(self):
        pool, members, thresholds = _fixture()
        p, m, t = apply_selection(pool, members, thresholds, Selection(radius_miles=25.0))
        radii = {r for cd in t.values() for sd in cd.values() for r in sd.values()}
        assert radii == {25.0}

    def test_empty_selection_raises(self):
        pool, members, thresholds = _fixture()
        with pytest.raises(ValueError, match="no cells"):
            apply_selection(pool, members, thresholds,
                            Selection(counties=["wayne"], specialties=["pulmonology"]))

    def test_county_dropped_when_no_cells_remain(self):
        pool, members, thresholds = _fixture()
        # wayne has no pulmonary specialty cells; with specialty=neurology,
        # wayne drops out (but macomb keeps neurology)
        p, m, t = apply_selection(pool, members, thresholds,
                                  Selection(counties=["wayne", "macomb"],
                                             specialties=["neurology"]))
        assert set(t["mi"]) == {"macomb"}
        assert set(m["county"]) == {"macomb"}


class TestSelectionOptions:
    def test_options_include_counts(self):
        pool, members, thresholds = _fixture()
        counties, specialties = selection_options(thresholds, pool, members)
        by_county = {c["county"]: c for c in counties}
        assert by_county["wayne"]["members"] == 2
        assert by_county["wayne"]["providers"] == 3
        assert by_county["macomb"]["members"] == 2
        assert specialties == ["cardiology", "gynecology", "neurology"]
