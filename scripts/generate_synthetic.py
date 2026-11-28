#!/usr/bin/env python3
"""Generate synthetic SE-Michigan provider pool + members + thresholds.

Deterministic (seeded). Writes:
  data/synthetic_pool.csv
  data/synthetic_members.csv
  data/thresholds_synthetic.json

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

import argparse
import json
import math
import random
from pathlib import Path

import numpy as np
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


def pick_specialty(rng: random.Random) -> str:
    keys = list(SPECIALTY_WEIGHTS)
    weights = [SPECIALTY_WEIGHTS[k] for k in keys]
    return rng.choices(keys, weights=weights, k=1)[0]


def generate(seed: int, n_entities: int, n_members: int, out_dir: Path) -> None:
    rng = random.Random(seed)
    np_rng = np.random.default_rng(seed)

    county_names = list(COUNTIES)
    thresholds: dict[str, dict[str, dict[str, float]]] = {}

    # -- thresholds (same radius table per county) -------------------
    for county in county_names:
        thresholds["mi"] = thresholds.get("mi", {})
        thresholds["mi"][county] = dict(THRESHOLD_RADII_MI)

    # -- entities -----------------------------------------------------
    providers = []
    entity_names: list[str] = []
    for i in range(n_entities):
        county = rng.choice(county_names)
        specialty = pick_specialty(rng)
        n_providers = rng.randint(5, 15)
        entity_name = f"entity_{i:03d}_{county}_{specialty.replace(' ', '_').split(',')[0]}"
        entity_names.append(entity_name)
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

    # -- members ------------------------------------------------------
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

    # -- write ---------------------------------------------------------
    out_dir.mkdir(parents=True, exist_ok=True)
    pool_path = out_dir / "synthetic_pool.csv"
    members_path = out_dir / "synthetic_members.csv"
    thresholds_path = out_dir / "thresholds_synthetic.json"

    pool.to_csv(pool_path, index=False)
    mdf.to_csv(members_path, index=False)
    with open(thresholds_path, "w") as f:
        json.dump(thresholds, f, indent=2)

    # -- summary ---------------------------------------------------
    print(f"Wrote:")
    print(f"  {pool_path}")
    print(f"  {members_path}")
    print(f"  {thresholds_path}")
    print()
    print(f"Providers: {len(pool)} across {pool['entity'].nunique()} entities "
          f"({pool['specialty'].nunique()} specialties, {pool['county'].nunique()} counties)")
    print(f"Members:   {len(mdf)} across {mdf['county'].nunique()} counties")
    print(f"Thresholds: {sum(len(c) for c in thresholds['mi'].values())} (state 'mi', {len(thresholds['mi'])} counties)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate synthetic SE-Michigan data")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--entities", type=int, default=150)
    parser.add_argument("--members", type=int, default=1000)
    parser.add_argument("--out-dir", type=Path, default=Path("data"))
    args = parser.parse_args()
    generate(args.seed, args.entities, args.members, args.out_dir)


if __name__ == "__main__":
    main()
