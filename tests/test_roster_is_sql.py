"""The roster is SQL, not a copy held on the app state.

A contract is one row in the `roster` table. Every reader must see it on the
next call. The app used to keep two copies — a payer frame on the state and a
working-roster list seeded at startup — and both fell behind: after 2 entities
were contracted at runtime the table held 5 rows while the app's roster list
still said 3, and it stayed wrong until the process restarted.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from roster_optimizer.web_app import _State  # noqa: E402

SCOPE = {"id": "mi-test", "label": "Michigan test", "description": "test scope", "enabled": True,
         "states": ["mi"], "counties": ["wayne", "oakland", "macomb"]}


def _build(db_path: Path) -> None:
    cmd = [sys.executable, str(REPO / "tools" / "build_database.py"),
           "--output", str(db_path), "--layout", "se_michigan"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, f"build failed:\n{r.stdout}\n{r.stderr}"


def _entity_ids(db_path: Path, limit: int) -> list[int]:
    """Entities that have provider rows, so the roster join returns them."""
    with sqlite3.connect(str(db_path)) as conn:
        return [int(r[0]) for r in conn.execute(
            "SELECT DISTINCT entity_id FROM providers WHERE entity_id IS NOT NULL "
            "ORDER BY entity_id LIMIT ?", (limit,))]


def _contract(db_path: Path, entity_ids: list[int]) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        for eid in entity_ids:
            conn.execute("INSERT INTO roster (entity_id, session, role) VALUES (?, 'default', 'member')",
                         (eid,))
        conn.commit()


def _release(db_path: Path, entity_id: int) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("DELETE FROM roster WHERE entity_id = ? AND session = 'default'", (entity_id,))
        conn.commit()


def test_a_contract_shows_up_on_the_next_call(tmp_path):
    """No refresh step exists, so the table is the only thing that can answer."""
    db = tmp_path / "roster.db"
    _build(db)
    state = _State(None, None, {}, scope=SCOPE, payer_roster=pd.DataFrame(), db_path=db)
    assert len(state.payer_roster) == 0, "the synthetic database starts un-contracted"

    ids = _entity_ids(db, 2)
    assert len(ids) == 2
    _contract(db, ids)

    names = {str(r["name"]) for _, r in state.payer_roster.iterrows()}
    assert len(names) == 2, f"the payer roster did not follow the table: {sorted(names)}"

    payload_names = {r["entity"] for r in state.state_json()["payer_roster"]}
    assert payload_names == names, "state_json served a different roster than the table"

    _release(db, ids[0])
    assert len(state.payer_roster) == 1, "un-contracting did not reach the payer roster"
    assert len(state.state_json()["payer_roster"]) == 1


def test_a_session_without_a_database_keeps_the_frame_it_was_given():
    frame = pd.DataFrame([{"entity_id": 1, "name": "a clinic", "lobs": ["commercial"],
                           "state": "mi", "counties": ["wayne"], "specialties": ["cardiology"],
                           "providers": 3}])
    state = _State(None, None, {}, scope=SCOPE, payer_roster=frame, db_path=None)
    assert list(state.payer_roster["name"]) == ["a clinic"]
