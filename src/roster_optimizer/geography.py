"""Geography scopes for the nationwide demo.

The dataset is nationwide (12 states x ~20 counties), but the engine is scoped
to the selected geography — a full national engine build is not runnable with
the current full-space bitset engine (that is the plan's Phase 1 redesign), so
the scope selector is how the demo stays interactive today:

  - se-michigan  — 3 real MI counties (the original demo, ~0.2s build)
  - michigan     — 22 MI counties (the default demo scope, ~12s build)
  - national     — all states — NOT runnable yet (pending engine Phase 1)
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
        "label": "Michigan · 22 counties",
        "description": "All synthetic MI counties (includes the 3 real ones)",
        "states": {"mi"},
        "counties": None,
        "enabled": True,
    },
    {
        "id": "national",
        "label": "Nationwide · all 12 states",
        "description": "Not runnable yet — needs the Phase 1 engine redesign (pruned bitsets); full-space bitsets at this scale are infeasible",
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
