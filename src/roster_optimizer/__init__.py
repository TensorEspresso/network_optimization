"""Roster optimizer — deterministic provider roster selection."""

from .config import OptimizerConfig
from .database import load_all, load_weights_from
from .scoring import access_score, compute_coverage, distance_score, weighted_score
from .fast_engine import NativeEngine
from .search import RosterOptimizer, SearchResult

__all__ = [
    "OptimizerConfig",
    "RosterOptimizer",
    "SearchResult",
    "NativeEngine",
    "access_score",
    "compute_coverage",
    "distance_score",
    "weighted_score",
    "load_all",
    "load_weights_from",
]
