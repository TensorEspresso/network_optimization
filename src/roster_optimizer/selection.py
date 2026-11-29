"""User-facing selection: counties, specialties, threshold radius.

The demo-facing version of "bound the problem": it narrows the dataset
before the engine builds —

- counties: members/providers/cells only in the selected counties
- specialties: provider rows + cells only for the selected specialties
- radius:  None = keep the dataset's per-cell radii; a number = replace every
  selected cell's radius with it

The stored dataset and the geography scope are never modified — the selection
is a pure filter over (pool, members, thresholds). Members are kept only for
counties that survive — the engine rejects members outside its thresholds.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd


@dataclass
class Selection:
    """A selection over a geography scope.

    counties:    county names to keep (None = all in scope)
    specialties: specialty names to keep (None = all in scope)
    radius_miles: None = keep the dataset's per-cell radii;
                  a number = replace every selected cell's radius with it
    """

    counties: list[str] | None = None
    specialties: list[str] | None = None
    radius_miles: float | None = None

    def is_default(self) -> bool:
        return (self.counties is None or len(self.counties) == 0) \
            and (self.specialties is None or len(self.specialties) == 0) \
            and self.radius_miles is None

    def describe(self) -> str:
        parts = []
        if self.counties is None or len(self.counties) == 0:
            parts.append("all counties")
        else:
            parts.append(f"{len(self.counties)} {'county' if len(self.counties) == 1 else 'counties'}")
        if self.specialties is None or len(self.specialties) == 0:
            parts.append("all specialties")
        else:
            parts.append(f"{len(self.specialties)} {'specialty' if len(self.specialties) == 1 else 'specialties'}")
        if self.radius_miles is not None:
            parts.append(f"{self.radius_miles:g} mi global radius")
        return " · ".join(parts)


def validate(selection: Selection) -> None:
    """Raise ValueError with a clear message if the selection is unusable."""
    if selection.counties is not None and len(selection.counties) == 0:
        raise ValueError("Select at least one county")
    if selection.specialties is not None and len(selection.specialties) == 0:
        raise ValueError("Select at least one specialty")
    if selection.radius_miles is not None:
        if not isinstance(selection.radius_miles, (int, float)) \
                or not (0 < float(selection.radius_miles) <= 100):
            raise ValueError("Radius must be a positive number of miles (≤ 100)")


def apply_selection(pool: pd.DataFrame, members: pd.DataFrame, thresholds: dict,
                    selection: Selection) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Filter (pool, members, thresholds) to the selection.

    Returns (pool, members, thresholds) with only the selected counties and
    specialties kept; counties that end up with no cells are dropped entirely,
    and members in dropped counties are dropped with them. Members are kept
    only for counties present in the final thresholds — the engine rejects
    members outside its thresholds.
    """
    validate(selection)

    selected_counties = set(selection.counties or ())
    selected_specialties = (
        {str(s).lower() for s in selection.specialties}
        if selection.specialties is not None else set()
    )
    use_global_radius = selection.radius_miles is not None

    # ---- thresholds: filter county/specialty keys, apply radius override ----
    new_thresholds: dict = {}
    for state, county_dict in thresholds.items():
        new_county_dict = {}
        for county, spec_dict in county_dict.items():
            if selected_counties and county not in selected_counties:
                continue
            new_spec = {}
            for spec, radius in spec_dict.items():
                sp_lower = str(spec).lower()
                if selected_specialties and sp_lower not in selected_specialties:
                    continue
                new_spec[spec] = selection.radius_miles if use_global_radius else radius
            if new_spec:
                new_county_dict[county] = new_spec
        if new_county_dict:
            new_thresholds[state] = new_county_dict

    if not new_thresholds:
        raise ValueError("Selection leaves no cells — check counties × specialties")

    kept_counties = {
        county
        for county_dict in new_thresholds.values()
        for county in county_dict
    }

    # ---- filter pool/members to kept counties (and selected specialties) ----
    pool = pool[pool["county"].astype(str).isin(kept_counties)].reset_index(drop=True)
    members = members[members["county"].astype(str).isin(kept_counties)].reset_index(drop=True)

    if selected_specialties:
        pool = pool[pool["specialty"].astype(str).str.lower().isin(selected_specialties)].reset_index(drop=True)

    if len(members) == 0:
        raise ValueError("Selection leaves no members — check counties")
    if len(pool) == 0:
        raise ValueError("Selection leaves no providers — check specialties")

    return pool, members, new_thresholds


def selection_options(thresholds: dict, pool: pd.DataFrame, members: pd.DataFrame):
    """Return (counties, specialties) options for the UI from scope-filtered data.

    counties: sorted [{"county": str, "members": int, "providers": int}]
    specialties: sorted [str]
    """
    member_counts: dict[str, int] = {}
    for c, m in members.groupby("county"):
        member_counts[str(c)] = len(m)
    provider_counts: dict[str, int] = {}
    for c, p in pool.groupby("county"):
        provider_counts[str(c)] = len(p)

    kept = {c for cd in thresholds.values() for c in cd}
    counties = sorted(kept | set(member_counts) | set(provider_counts))
    county_list = [{"county": c,
                    "members": member_counts.get(c, 0),
                    "providers": provider_counts.get(c, 0)}
                   for c in counties]

    specialties = sorted({str(s).lower() for s in pool["specialty"].unique()})
    return county_list, specialties
