"""The universe filter "in scored geography" must mean exactly what the engine
scores: a provider record inside a (state, county) cell of the geography.

County names alone are not a scope. There are Wayne counties in 18 states; a
county-only filter over SE Michigan returns 5,298 entities while the pool the
engine actually scores is 4,891. The decoy below is that bug in miniature.

While the Optimization section is under construction (`OPTIMIZATION_SECTION` is
False) there is no scoring window at all, so the filter has no referent and is
deliberately inert -- `test_in_scope_is_inert_while_the_section_is_under_construction`
pins the failure that made obvious: the checkbox returned zero rows and the header
tagged every one of 261,965 entities as outside a geography nobody scored.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from roster_optimizer.database import load_members, load_pool, load_thresholds  # noqa: E402
from roster_optimizer.web_app import OPTIMIZATION_SECTION, _State  # noqa: E402

SCOPE = {"id": "mi-test", "label": "Michigan test", "description": "test scope", "enabled": True,
         "states": ["mi"], "counties": ["wayne", "oakland", "macomb"]}
DECOY = "WAYNE COUNTY DECOY CLINIC"


def _build(db_path: Path) -> None:
    cmd = [sys.executable, str(REPO / "tools" / "build_database.py"),
           "--output", str(db_path), "--layout", "se_michigan"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, f"build failed:\n{r.stdout}\n{r.stderr}"


def _add_county_namesake_decoy(db_path: Path) -> None:
    """An entity whose only provider row is in a *North Carolina* Wayne county."""
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("INSERT INTO entities (id, name, lobs, kind, npi_org) "
                     "VALUES (990001, ?, 'commercial', 'org', '990000001')", (DECOY,))
        conn.execute("INSERT INTO providers (id, entity_id, specialty, state, county, lat, lon, "
                     "effectiveness, efficiency, npi, location_confidence) "
                     "VALUES (990001, 990001, 'family_medicine', 'nc', 'wayne', 35.31, -78.12, "
                     "0.5, 0.5, '99000001', 'site')")


def _skip_if_no_native() -> None:
    try:
        from roster_optimizer.fast_engine import _load_lib
        _load_lib()
    except Exception:
        pytest.skip("native engine library not built")


@pytest.fixture(scope="module")
def state(tmp_path_factory) -> _State:
    """One synthetic national universe + decoy, loaded through the real loaders."""
    _skip_if_no_native()
    db = tmp_path_factory.mktemp("universe_scope") / "roster.db"
    _build(db)
    _add_county_namesake_decoy(db)
    with sqlite3.connect(str(db)) as conn:
        pool = load_pool(conn, SCOPE)
        members = load_members(conn, SCOPE)
        thresholds = load_thresholds(conn, SCOPE)
    assert len(pool), "the test scope should load a non-empty pool"
    return _State(pool, members, thresholds, weights={}, distance_weight=0.0,
                  scope=SCOPE, payer_roster=pd.DataFrame(), db_path=db)


def test_in_scope_agrees_with_the_geography_the_engine_scores(state):
    """What the filter calls in scope is the pool the engine scores -- no extra
    states' namesake counties, and nothing shown as in scope then labelled outside it."""
    if not OPTIMIZATION_SECTION:
        pytest.skip("no scoring window while the Optimization section is under construction")

    scoped = state.universe_query(in_scope=True)
    assert scoped["total"] == state.pool["entity"].astype(str).str.lower().nunique()

    # The same filter and the same flag agree: nothing shown as in scope is then
    # labelled outside the scored geography.
    assert all(not r["out_of_scope"] for r in scoped["rows"]), \
        [r["entity"] for r in scoped["rows"] if r["out_of_scope"]]

    # The namesake decoy is searchable in the national universe, but never in scope.
    anywhere = state.universe_query(q="wayne county decoy", in_scope=False)
    assert anywhere["total"] == 1
    assert state.universe_query(q="wayne county decoy", in_scope=True)["total"] == 0


def test_in_scope_is_inert_while_the_section_is_under_construction(state):
    """With no scoring window the filter cannot match anything, so it must do nothing
    rather than empty the page, and no row may claim to sit outside a geography."""
    if OPTIMIZATION_SECTION:
        pytest.skip("the section is in the page, so in_scope means what the engine scores")

    everything = state.universe_query()
    ticked = state.universe_query(in_scope=True)
    assert ticked["total"] == everything["total"], \
        f"the in_scope filter emptied the page: {everything['total']} -> {ticked['total']}"
    assert not any(r["out_of_scope"] for r in ticked["rows"]), \
        "rows tagged outside a geography nothing is scoring"
    assert not any(r["out_of_scope"] for r in everything["rows"])

    # The decoy stays reachable by search under either setting -- the filter is off,
    # not broken in the other direction.
    assert state.universe_query(q="wayne county decoy")["total"] == 1
    assert state.universe_query(q="wayne county decoy", in_scope=True)["total"] == 1
