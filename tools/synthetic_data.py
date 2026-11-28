#!/usr/bin/env python3
"""Seeded synthetic SE-Michigan dataset generator (in-memory).

The data is synthetic and lives only in SQLite — this module produces it as
in-memory DataFrames/dicts; nothing is written to disk.

Layout:
  - 3 counties (wayne, oakland, macomb) — SE Michigan
  - 11 specialties (family practice, internal medicine, general practice,
    cardiology, orthopedic surgery, psychiatry, gynecology, ob/gyn, neurology,
    dermatology, pulmonology, endocrinology)
  - 150 entities (~3-6 per county, weighted toward family practice)
  - ~8 providers per entity (5-15)
  - 1000 members spread across the counties
  - Thresholds match the same radius table as data/thresholds_se_mi.json
"""

from __future__ import annotations

import random

import pandas as pd

COUNTIES = {
    "wayne": (42.322, -83.100),
    "oakland": (42.390, -83.150),
    "macomb": (42.530, -83.060),
}

SPECIALTIES = [
    "family practice", "internal medicine", "general practice",
    "cardiology", "orthopedic surgery", "psychiatry",
    "gynecology, ob/gyn", "neurology", "dermatology",
    "pulmonology", "endocrinology",
]

# Threshold radii (miles) per county, matching data/thresholds_se_mi.json
THRESHOLD_RADII_MI = {
    "family practice": 10.0,
    "internal medicine": 10.0,
    "general practice": 15.0,
    "cardiology": 20.0,
    "orthopedic surgery": 20.0,
    "psychiatry": 15.0,
    "gynecology, ob/gyn": 20.0,
    "neurology": 25.0,
    "dermatology": 20.0,
    "pulmonology": 25.0,
    "endocrinology": 25.0,
}

# Probability per county for each specialty (roughly 70% family/internal/general)
SPECIALTY_WEIGHTS = {
    "family practice": 18, "internal medicine": 18, "general practice": 12,
    "cardiology": 8, "orthopedic surgery": 5, "psychiatry": 4,
    "gynecology, ob/gyn": 6, "neurology": 4, "dermatology": 3,
    "pulmonology": 4, "endocrinology": 5,
}

# Default objective weights seeded into the DB's weights table
DEFAULT_WEIGHTS = {"efficiency": 0.15, "effectiveness": 0.15}


def pick_specialty(rng: random.Random) -> str:
    keys = list(SPECIALTY_WEIGHTS)
    weights = [SPECIALTY_WEIGHTS[k] for k in keys]
    return rng.choices(keys, weights=weights, k=1)[0]


def generate(seed: int = 42, n_entities: int = 150, n_members: int = 1000) -> dict:
    """Generate the synthetic dataset in memory.

    Returns a dict with:
      pool      — DataFrame (id, entity, specialty, lat, lon, state, county, effectiveness, efficiency)
      members   — DataFrame (id, state, county, lat, lon)
      thresholds— {state: {county: {specialty: radius_mi}}}
      weights   — {metric: weight}
    """
    rng = random.Random(seed)

    county_names = list(COUNTIES)
    thresholds: dict[str, dict[str, dict[str, float]]] = {}

    # -- thresholds (same radius table per county) -------------------
    for county in county_names:
        thresholds["mi"] = thresholds.get("mi", {})
        thresholds["mi"][county] = dict(THRESHOLD_RADII_MI)

    # -- entities + providers ----------------------------------------
    providers = []
    for i in range(n_entities):
        county = rng.choice(county_names)
        specialty = pick_specialty(rng)
        n_providers = rng.randint(5, 15)
        entity_name = f"entity_{i:03d}_{county}_{specialty.replace(' ', '_').split(',')[0]}"
        base_lat, base_lon = COUNTIES[county]
        # Shift the entity center slightly within the county so it doesn't
        # sit exactly on the county centroid
        center_lat = base_lat + rng.gauss(0.0, 0.08)
        center_lon = base_lon + rng.gauss(0.0, 0.08)
        for j in range(n_providers):
            plat = center_lat + rng.gauss(0.0, 0.05)
            plon = center_lon + rng.gauss(0.0, 0.05)
            providers.append({
                "id": len(providers),
                "entity": entity_name,
                "specialty": specialty,
                "lat": plat,
                "lon": plon,
                "state": "mi",
                "county": county,
                "effectiveness": rng.randint(1, 5),
                "efficiency": rng.randint(1, 5),
            })

    pool = pd.DataFrame(providers)

    # -- members -------------------------------------------------------
    members = []
    for i in range(n_members):
        county = rng.choice(county_names)
        base_lat, base_lon = COUNTIES[county]
        plat = base_lat + rng.gauss(0.0, 0.10)
        plon = base_lon + rng.gauss(0.0, 0.10)
        members.append({
            "id": i,
            "state": "mi",
            "county": county,
            "lat": plat,
            "lon": plon,
        })

    mdf = pd.DataFrame(members)

    return {
        "pool": pool,
        "members": mdf,
        "thresholds": thresholds,
        "weights": dict(DEFAULT_WEIGHTS),
    }
