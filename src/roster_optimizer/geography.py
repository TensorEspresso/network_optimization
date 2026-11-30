"""Geography scopes for the engine.

The database is nationwide (real build: 51 states x 3,142 counties), but the
engine is scoped to the selected geography — a full national engine build is
not runnable with the current full-space bitset engine (that is the plan's
Phase 2 prune + cache work), so the scope selector is how the app stays
interactive today:

  - se-michigan  — 3 real MI counties (the original demo, ~1 min build on real data)
  - michigan     — every MI county in the DB (~4 min build on real data)
  - national     — all states — NOT runnable yet (pending Phase 2)
"""

from __future__ import annotations

# id -> (label, states, counties, enabled)
SCOPES: list[dict] = [
    {
        "id": "se-michigan",
        "label": "SE Michigan · 3 counties",
        "description": "The original demo: Wayne, Oakland, Macomb",
        "states": {"mi"},
        "counties": {"wayne", "oakland", "macomb"},
        "enabled": True,
    },
    {
        "id": "michigan",
        "label": "Michigan · all counties",
        "description": "Every Michigan county in the loaded database (22 on synthetic, 83 on real)",
        "states": {"mi"},
        "counties": None,
        "enabled": True,
    },
    {
        "id": "national",
        "label": "Nationwide · all states",
        "description": "Not runnable yet — needs the engine prune + cache work (PLAN.md Phase 2); full-space bitsets at this scale are infeasible",
        "states": None,
        "counties": None,
        "enabled": False,
    },
]

SCOPE_BY_ID = {s["id"]: s for s in SCOPES}


def get_scope(scope_id: str | None) -> dict:
    """Resolve a scope id (or None -> the default). Unknown ids raise."""
    if scope_id is None:
        return SCOPE_BY_ID["michigan"]
    if scope_id not in SCOPE_BY_ID:
        raise ValueError(
            f"Unknown geography scope '{scope_id}'. "
            f"Valid scopes: {', '.join(SCOPE_BY_ID)}"
        )
    return SCOPE_BY_ID[scope_id]


def scope_states(scope: dict) -> set[str] | None:
    return scope["states"]


def scope_counties(scope: dict) -> set[str] | None:
    return scope["counties"]
