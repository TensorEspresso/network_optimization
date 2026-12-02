"""The Healthcare Universe listing is the whole country, read from SQLite.

It is deliberately not narrowed by what a geography happens to cover. That
distinction belongs to a network's own membership view (/api/network_membership).
An earlier surface tried to carry it here — a "in scored geography" filter plus an
`out_of_scope` tag on every row — and while nothing was scored in-process it
returned zero rows and labelled all 261,965 entities as outside a geography nobody
scored. That surface is gone; these tests keep it gone.

County names alone were never a scope either: there are Wayne counties in 18
states, so the decoy below (its only provider row is in *North Carolina* Wayne
county) stays reachable by search and is filtered only by an explicit state.
"""

from __future__ import annotations

import inspect
import sqlite3
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from roster_optimizer.web_app import HTML, _State  # noqa: E402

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


@pytest.fixture(scope="module")
def state(tmp_path_factory) -> _State:
    """One synthetic national universe + decoy, and no frames loaded at all —
    the way the real app boots (everything the listing answers is a SQL read)."""
    db = tmp_path_factory.mktemp("universe_scope") / "roster.db"
    _build(db)
    _add_county_namesake_decoy(db)
    return _State(None, None, {}, weights={}, distance_weight=0.0,
                  scope=SCOPE, payer_roster=pd.DataFrame(), db_path=db)


def test_the_universe_lists_the_whole_country(state):
    """Nothing in scope, no scope filter: the count is every entity in the database."""
    with sqlite3.connect(str(state.db_path)) as conn:
        entities = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
    page = state.universe_query()
    assert page["total"] == entities, f"{page['total']} listed of {entities} entities"
    assert page["rollup"]["entities"] == entities


def test_no_row_claims_to_sit_outside_a_geography(state):
    """The `out_of_scope` tag labelled every row while nothing was being scored."""
    for row in state.universe_query()["rows"]:
        assert "out_of_scope" not in row, row


def test_the_listing_takes_no_scoring_scope_argument(state):
    """`?in_scope=1` from an old cached page must be ignored, not honoured."""
    assert "in_scope" not in inspect.signature(state.universe_query).parameters
    assert "in_scope" not in inspect.signature(_State.universe_query).parameters
    everything = state.universe_query()
    assert state.universe_query(q="")["total"] == everything["total"]


def test_the_namesake_decoy_is_filtered_by_state_not_by_county_name(state):
    """Search finds it; `state=nc` keeps it and `state=mi` drops it.

    A county-name match would have kept it under the Michigan scope, which is the
    bug the old filter had in miniature.
    """
    found = state.universe_query(q="wayne county decoy")
    assert found["total"] == 1 and found["rows"][0]["entity"] == DECOY
    assert state.universe_query(q="wayne county decoy", state="nc")["total"] == 1
    assert state.universe_query(q="wayne county decoy", state="mi")["total"] == 0


def test_the_page_has_no_scored_geography_control():
    """The checkbox that asked for the filter is out of the markup."""
    assert "uni-inscope" not in HTML
    assert "scored geography" not in HTML
