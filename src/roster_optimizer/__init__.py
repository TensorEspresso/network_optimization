"""Roster optimizer — deterministic provider roster selection."""

from .config import OptimizerConfig
from .database import load_all, load_weights_from
from .ranking import CandidateRanker
from .scoring import access_score, compute_coverage, weighted_objective
from .fast_engine import NativeEngine
from .search import RosterOptimizer, SearchResult

__all__ = [
    "CandidateRanker",
    "OptimizerConfig",
    "RosterOptimizer",
    "SearchResult",
    "NativeEngine",
    "access_score",
    "compute_coverage",
    "weighted_objective",
    "load_all",
    "load_weights_from",
]
