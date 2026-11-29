"""Scoring — the numpy reference + the shared objective combine.

This module is the independent reference implementation of the native
engine: it computes the same per-cell coverage semantics with plain numpy,
so tests can verify the native engine against an implementation that
shares no code with it. It is NOT the production scoring path — the native
C++ engine is. Nothing here is called per-candidate during a run.

Semantics (matches engine/native/engine.cpp):
  - per cell (state, county, specialty, radius_mi):
      members in that county; providers of the matching specialty in the roster
      covered = members within radius of ANY qualifying provider
      coverage_pct = covered / total * 100 (0 if the county is empty)
  - score = mean coverage_pct across all cells (0–100)

Distances: haversine, Earth radius 3958.8 mi (radians of arc).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

EARTH_RADIUS_MI = 3958.8


def miles_to_radians(miles: float, earth_radius: float = EARTH_RADIUS_MI) -> float:
    """Convert miles to radians of arc for haversine distance."""
    return miles / earth_radius


def normalize_to_100(value: float, min_val: float, max_val: float) -> float:
    """Scale a value from [min_val, max_val] to [0, 100]."""
    if max_val == min_val:
        return 50.0
    return (value - min_val) / (max_val - min_val) * 100.0


def _haversine_rad(lat1, lon1, lat2, lon2):
    """Vectorized haversine distance in radians (same formula as engine.cpp)."""
    phi1 = lat1 * np.pi / 180.0
    phi2 = lat2 * np.pi / 180.0
    dphi = lat2 - lat1
    dphi = dphi * np.pi / 180.0
    dl = (lon2 - lon1) * np.pi / 180.0
    s2 = np.sin(dphi / 2.0) ** 2 + np.cos(phi1) * np.cos(phi2) * np.sin(dl / 2.0) ** 2
    a = np.where(s2 < 0.0, 0.0, s2)
    return 2.0 * np.arcsin(np.sqrt(a))


def compute_coverage(
    members: pd.DataFrame,
    thresholds: dict,
    roster: pd.DataFrame,
) -> list[dict]:
    """Pure-numpy reference: per-(state, county, specialty) coverage.

    Returns a list of dicts with state/county/specialty lowercased:
    members_with_access, total_members, coverage_percentage (0-100).
    Sorted by (state, county, specialty).
    """
    roster = roster.reset_index(drop=True)

    # member index groups keyed by exact (state, county) pair
    member_state = members["state"].astype(str).to_numpy()
    member_county = members["county"].astype(str).to_numpy()
    member_lat = members["lat"].to_numpy(dtype=np.float64)
    member_lon = members["lon"].to_numpy(dtype=np.float64)
    pair_index: dict[tuple[str, str], np.ndarray] = {}
    for i, (s, c) in enumerate(zip(member_state, member_county)):
        pair_index.setdefault((s, c), []).append(i)
    pair_index = {k: np.array(v, dtype=np.int64) for k, v in pair_index.items()}

    # roster specialties (lowercase, for matching)
    if not roster.empty:
        roster_spec = roster["specialty"].astype(str).str.lower().to_numpy()
        roster_lat = roster["lat"].to_numpy(dtype=np.float64)
        roster_lon = roster["lon"].to_numpy(dtype=np.float64)
    else:
        roster_spec = np.array([], dtype=str)
        roster_lat = np.array([], dtype=np.float64)
        roster_lon = np.array([], dtype=np.float64)

    results = []
    for state, county_dict in thresholds.items():
        for county, spec_dict in county_dict.items():
            m_idxs = pair_index.get((state, county), np.array([], dtype=np.int64))
            total = len(m_idxs)
            for specialty, miles in spec_dict.items():
                spec_key = str(specialty).lower()
                rad = miles_to_radians(float(miles))
                if total == 0:
                    results.append({
                        "state": str(state).lower(), "county": str(county).lower(),
                        "specialty": spec_key,
                        "members_with_access": 0, "total_members": 0,
                        "coverage_percentage": 0.0,
                    })
                    continue
                mask = roster_spec == spec_key
                if not mask.any():
                    results.append({
                        "state": str(state).lower(), "county": str(county).lower(),
                        "specialty": spec_key,
                        "members_with_access": 0, "total_members": total,
                        "coverage_percentage": 0.0,
                    })
                    continue
                p_lat = roster_lat[mask]
                p_lon = roster_lon[mask]
                m_lat = member_lat[m_idxs]
                m_lon = member_lon[m_idxs]
                # (M, P) haversine matrix
                d = _haversine_rad(
                    m_lat[:, None], m_lon[:, None], p_lat[None, :], p_lon[None, :]
                )
                min_d = np.min(d, axis=1)
                covered = int((min_d <= rad).sum())
                pct = round(covered / total * 100.0, 2)
                results.append({
                    "state": str(state).lower(), "county": str(county).lower(),
                    "specialty": spec_key,
                    "members_with_access": covered, "total_members": total,
                    "coverage_percentage": pct,
                })

    results.sort(key=lambda x: (x["state"], x["county"], x["specialty"]))
    return results


def access_score(
    members: pd.DataFrame,
    thresholds: dict,
    roster: pd.DataFrame,
) -> float:
    """Mean coverage percentage across all cells (the reference score)."""
    coverage = compute_coverage(members, thresholds, roster)
    if not coverage:
        return 0.0
    return sum(r["coverage_percentage"] for r in coverage) / len(coverage)


def weighted_score(
    access: float,
    roster: pd.DataFrame,
    weights: dict[str, float],
    pool_stats: dict[str, dict[str, float]],
) -> float:
    """Combine access (0-100) with normalized column metrics.

    Access gets `1.0 - sum(weights.values())`; each weighted column is
    normalized to 0-100 by its pool min/max and added. This is the single
    objective definition — the native path calls it with the native score.
    """
    if not weights:
        return access
    if roster.empty:
        return 0.0
    total_w = sum(weights.values())
    access_w = 1.0 - total_w
    score = access_w * access
    for col, w in weights.items():
        if col in roster.columns and col in pool_stats:
            col_mean = roster[col].mean()
            norm = normalize_to_100(col_mean, pool_stats[col]["min"], pool_stats[col]["max"])
            score += w * norm
    return score
