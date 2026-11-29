"""Python bridge to the native C++ scoring engine (ctypes).

The engine implements the same coverage semantics as the pure-numpy
reference in `scoring.py`, but precomputes per-entity,
per-(county, specialty) coverage bitsets once at build time. Scoring then
becomes OR-over-in-roster + popcount — microseconds instead of recomputing
haversine distances.

Parity is verified in tests/test_native_parity.py.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

EARTH_RADIUS_MI = 3958.8

_LIB_CACHE: dict[str, "ctypes.CDLL"] = {}


def _locate_lib() -> str:
    native_dir = Path(__file__).resolve().parent.parent.parent / "engine" / "native"
    candidates = [
        native_dir / "build" / ("libengine.dylib" if sys.platform == "darwin"
                               else "libengine.so" if sys.platform != "win32"
                               else "engine.dll"),
        native_dir / "build" / ("libengine.so" if sys.platform != "win32" else "engine.dll"),
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    # Fall back to system ldconfig lookup
    found = ctypes.util.find_library("engine")
    if found:
        return found
    raise FileNotFoundError(
        "libengine not found — build it first:\n"
        "  cd engine/native && cmake -B build -G \"Unix Makefiles\" -DCMAKE_BUILD_TYPE=Release && cmake --build build"
    )


def _load_lib():
    lib_path = _locate_lib()
    if lib_path not in _LIB_CACHE:
        lib = ctypes.CDLL(lib_path)
        lib.engine_build.restype = ctypes.c_void_p
        lib.engine_build.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ]
        lib.engine_free.argtypes = [ctypes.c_void_p]
        lib.engine_entity_count.restype = ctypes.c_int
        lib.engine_entity_count.argtypes = [ctypes.c_void_p]
        lib.engine_cell_count.restype = ctypes.c_int
        lib.engine_cell_count.argtypes = [ctypes.c_void_p]
        lib.engine_is_in_roster.restype = ctypes.c_int
        lib.engine_is_in_roster.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.engine_is_aside.restype = ctypes.c_int
        lib.engine_is_aside.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.engine_score.restype = ctypes.c_double
        lib.engine_score.argtypes = [ctypes.c_void_p]
        lib.engine_score_candidate.restype = ctypes.c_double
        lib.engine_score_candidate.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.engine_score_distance.restype = ctypes.c_double
        lib.engine_score_distance.argtypes = [ctypes.c_void_p]
        lib.engine_score_distance_candidate.restype = ctypes.c_double
        lib.engine_score_distance_candidate.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.engine_add.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.engine_remove.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.engine_clear_roster.argtypes = [ctypes.c_void_p]
        lib.engine_set_aside.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        _LIB_CACHE[lib_path] = lib
    return _LIB_CACHE[lib_path]


class NativeEngine:
    """Coverage engine wrapper mirroring access_score() semantics."""

    def __init__(self, members: pd.DataFrame, pool: pd.DataFrame, thresholds: dict):
        self.members = members.reset_index(drop=True)
        self.pool = pool.reset_index(drop=True)
        self.thresholds = thresholds

        # -- canonical county index (from thresholds, intersected with members) --
        counties = sorted({
            (state, county)
            for state, county_dict in thresholds.items()
            for county in county_dict
        })
        self._county_index = {pair: i for i, pair in enumerate(counties)}
        # county index for members: (state, county) pairs
        self._member_county = np.array(
            [self._county_index.get((s, c), -1)
             for s, c in zip(self.members["state"], self.members["county"])],
            dtype=np.int32,
        )
        if (self._member_county < 0).any():
            raise ValueError("Members outside the thresholds service area")

        # -- canonical specialty index (pool specialties) --
        specialties = sorted({s for s in self.pool["specialty"].unique()})
        self._specialty_index = {s: i for i, s in enumerate(specialties)}
        self._specialty_list = specialties

        # -- canonical entity index --
        entities = sorted({e.lower() for e in self.pool["entity"].unique()})
        self._entity_index = {e: i for i, e in enumerate(entities)}
        self._entity_list = entities

        # -- cells (county, specialty) with radius --
        self._cells: list[tuple[int, int, float]] = []
        for state, county_dict in thresholds.items():
            for county, specialties_dict in county_dict.items():
                cidx = self._county_index[(state, county)]
                for specialty, miles in specialties_dict.items():
                    rad = float(miles) / EARTH_RADIUS_MI
                    sidx = self._specialty_index.get(specialty.lower(), -1)
                    if sidx < 0:
                        # Specialty unknown to the pool → cell with no providers
                        self._cells.append((cidx, -1, rad))
                    else:
                        self._cells.append((cidx, sidx, rad))

        # Provider arrays
        self._provider_county = np.array(
            [self._county_index.get((s, c), -1)
             for s, c in zip(self.pool["state"], self.pool["county"])],
            dtype=np.int32,
        )
        # providers are matched to cells via specialty; county of provider is
        # irrelevant for coverage (any provider of the specialty covers members)
        # — keep for parity with the Python oracle.

        self._member_lat = self.members["lat"].to_numpy(dtype=np.float64)
        self._member_lon = self.members["lon"].to_numpy(dtype=np.float64)
        self._provider_lat = self.pool["lat"].to_numpy(dtype=np.float64)
        self._provider_lon = self.pool["lon"].to_numpy(dtype=np.float64)
        self._provider_entity = np.array(
            [self._entity_index[e.lower()] for e in self.pool["entity"]],
            dtype=np.int32,
        )
        self._provider_specialty = np.array(
            [self._specialty_index[s.lower()] for s in self.pool["specialty"]],
            dtype=np.int32,
        )

        # Cell arrays (specialty -1 = unknown specialty → always empty mask)
        self._cell_county = np.array([c[0] for c in self._cells], dtype=np.int32)
        self._cell_specialty = np.array([c[1] for c in self._cells], dtype=np.int32)
        self._cell_radius = np.array([c[2] for c in self._cells], dtype=np.float64)

        # Build the native engine
        lib = _load_lib()
        self._handle = lib.engine_build(
            len(self._member_lat), len(self._provider_lat), len(self._cells),
            self._member_lat.ctypes.data, self._member_lon.ctypes.data,
            self._member_county.ctypes.data,
            self._provider_lat.ctypes.data, self._provider_lon.ctypes.data,
            self._provider_entity.ctypes.data, self._provider_specialty.ctypes.data,
            self._cell_county.ctypes.data, self._cell_specialty.ctypes.data,
            self._cell_radius.ctypes.data,
        )
        if not self._handle:
            raise RuntimeError("engine_build() failed")

        self._in_roster: set[int] = set()
        self._aside: set[int] = set()

    # -- diagnostics --
    def __repr__(self) -> str:
        return (f"NativeEngine(members={len(self._member_lat)}, "
                f"providers={len(self._provider_lat)}, "
                f"entities={len(self._entity_list)}, cells={len(self._cells)})")

    def __del__(self):
        try:
            _load_lib().engine_free(self._handle)
        except Exception:
            pass

    # -- entity bookkeeping (Python-side sets for UI) --
    @property
    def entity_list(self) -> list[str]:
        return list(self._entity_list)

    @property
    def cell_count(self) -> int:
        return len(self._cells)

    def entity_index(self, entity: str) -> int:
        return self._entity_index[entity.lower()]

    # -- native scoring --
    def score(self) -> float:
        lib = _load_lib()
        return float(lib.engine_score(self._handle))

    def score_candidate(self, entity: str) -> float:
        lib = _load_lib()
        idx = self._entity_index.get(entity.lower())
        if idx is None or idx in self._aside:
            return self.score()
        return float(lib.engine_score_candidate(self._handle, idx))

    def delta_candidate(self, entity: str) -> float:
        """Score delta of adding `entity` to the current roster."""
        return self.score_candidate(entity) - self.score()

    def distance_score(self) -> float:
        lib = _load_lib()
        return float(lib.engine_score_distance(self._handle))

    def distance_score_candidate(self, entity: str) -> float:
        lib = _load_lib()
        idx = self._entity_index.get(entity.lower())
        if idx is None or idx in self._aside:
            return self.distance_score()
        return float(lib.engine_score_distance_candidate(self._handle, idx))

    def delta_distance_candidate(self, entity: str) -> float:
        """Normalized distance-score delta of adding `entity` to the current roster."""
        return self.distance_score_candidate(entity) - self.distance_score()

    # -- roster management --
    def add(self, entity: str) -> bool:
        idx = self._entity_index.get(entity.lower())
        if idx is None or idx in self._aside:
            return False
        lib = _load_lib()
        lib.engine_add(self._handle, idx)
        self._in_roster.add(idx)
        return True

    def remove(self, entity: str) -> bool:
        idx = self._entity_index.get(entity.lower())
        if idx is None:
            return False
        lib = _load_lib()
        lib.engine_remove(self._handle, idx)
        self._in_roster.discard(idx)
        return True

    def clear(self):
        _load_lib().engine_clear_roster(self._handle)
        self._in_roster.clear()

    def set_aside(self, entity: str, aside: bool = True) -> bool:
        idx = self._entity_index.get(entity.lower())
        if idx is None:
            return False
        lib = _load_lib()
        lib.engine_set_aside(self._handle, idx, 1 if aside else 0)
        if aside:
            self._aside.add(idx)
            self._in_roster.discard(idx)
        else:
            self._aside.discard(idx)
        return True

    def is_aside(self, entity: str) -> bool:
        idx = self._entity_index.get(entity.lower())
        return idx is not None and idx in self._aside

    def is_in_roster(self, entity: str) -> bool:
        idx = self._entity_index.get(entity.lower())
        return idx is not None and idx in self._in_roster

    # -- introspection --
    def roster_entities(self) -> list[str]:
        return [self._entity_list[i] for i in sorted(self._in_roster)]

    def aside_entities(self) -> list[str]:
        return [self._entity_list[i] for i in sorted(self._aside)]

    # -- per-entity provider count / specialties --
    def entity_stats(self) -> dict[str, dict]:
        stats = {}
        for ent, group in self.pool.groupby("entity"):
            stats[str(ent).lower()] = {
                "providers": int(len(group)),
                "specialties": sorted(set(group["specialty"])),
            }
        return stats
