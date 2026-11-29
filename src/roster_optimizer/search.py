"""Two-phase local search optimizer.

Phase 1: Greedy additions — add entities one at a time, picking the best scorer.
Phase 2: Swap refinement — swap one roster entity for one outside entity.

Single scoring path: the native C++ engine (precomputed per-entity coverage
bitsets; scoring is a few microseconds per candidate). The numpy reference
in scoring.py exists only for tests — it is not a scoring path.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import pandas as pd

from .config import OptimizerConfig
from .scoring import weighted_score
from .fast_engine import NativeEngine


class NativeScorer:
    """Thin adapter over a NativeEngine with the same per-entity semantics
    the Python-side loop expects."""

    def __init__(self, engine: NativeEngine):
        self.engine = engine

    def score(self) -> float:
        return self.engine.score()

    def candidate_score(self, entity: str) -> float:
        return self.engine.score_candidate(entity)

    def swap_score(self, outsider: str, insider: str) -> float:
        self.engine.remove(insider)
        try:
            self.engine.add(outsider)
            return self.engine.score()
        finally:
            self.engine.remove(outsider)
            self.engine.add(insider)

    def swap_distance_score(self, outsider: str, insider: str) -> float:
        self.engine.remove(insider)
        try:
            self.engine.add(outsider)
            return self.engine.distance_score()
        finally:
            self.engine.remove(outsider)
            self.engine.add(insider)

    def is_in_roster(self, entity: str) -> bool:
        return self.engine.is_in_roster(entity)

    def is_aside(self, entity: str) -> bool:
        return self.engine.is_aside(entity)

    def add(self, entity: str) -> bool:
        return self.engine.add(entity)

    def remove(self, entity: str) -> bool:
        return self.engine.remove(entity)

    def clear(self) -> None:
        self.engine.clear()

    def set_aside(self, entity: str, aside: bool) -> bool:
        return self.engine.set_aside(entity, aside)

    def distance_score(self) -> float:
        return self.engine.distance_score()

    def distance_score_candidate(self, entity: str) -> float:
        return self.engine.distance_score_candidate(entity)


@dataclass
class SearchResult:
    """Result from the optimization run."""
    roster: pd.DataFrame
    score: float
    access_score: float = 0.0
    distance_score: float = 0.0
    phases: list[dict] = field(default_factory=list)
    elapsed: float = 0.0
    entities_added: list[str] = field(default_factory=list)
    entities_swapped: list[tuple[str, str]] = field(default_factory=list)
    roster_entities: set[str] = field(default_factory=set)
    additions: list[tuple[str, float]] = field(default_factory=list)   # (entity, delta) in order
    swaps: list[tuple[str, str, float]] = field(default_factory=list)  # (in_e, out_e, delta) in order


class RosterOptimizer:
    """Two-phase local search for provider roster optimization.

    Requires a NativeEngine — the optimizer runs entirely on it.
    """

    def __init__(
        self,
        pool: pd.DataFrame,
        members: pd.DataFrame,
        thresholds: dict,
        initial_roster: pd.DataFrame,
        config: OptimizerConfig | None = None,
        native: NativeEngine | None = None,
    ):
        if native is None:
            raise TypeError("RosterOptimizer requires a NativeEngine — no fallback path exists")
        self.pool = pool
        self.members = members
        self.thresholds = thresholds
        self.config = config or OptimizerConfig()
        self.native = NativeScorer(native)

        # Current roster state (entity names)
        self.roster = initial_roster.copy()
        self.roster_entities = set(self.roster["entity"].dropna().str.lower().unique())
        all_entities = set(pool["entity"].dropna().str.lower().unique())
        self.outside_entities = all_entities - self.roster_entities

        # Pre-compute pool stats for weighted metrics
        self.pool_stats = self._build_pool_stats(self.config.metric_weights, pool)

        # Pre-sync the native engine with the Python-side roster
        for entity in sorted(self.roster_entities):
            if not self.native.is_aside(entity):
                self.native.add(entity)

        self.phases: list[dict] = []
        self._last_additions: list[tuple[str, float]] = []
        self._last_swaps: list[tuple[str, str, float]] = []

    def score(self) -> float:
        """Weighted score of the current roster."""
        return self._score()

    # ------------------------------------------------------------------
    # Bookkeeping
    # ------------------------------------------------------------------

    def _build_pool_stats(
        self,
        weights: dict[str, float],
        pool: pd.DataFrame,
    ) -> dict[str, dict[str, float]]:
        """Pre-compute min/max for weighted metric columns."""
        stats: dict[str, dict[str, float]] = {}
        for col in weights:
            if col in pool.columns:
                stats[col] = {"min": pool[col].min(), "max": pool[col].max()}
        return stats

    # ------------------------------------------------------------------
    # Scoring
    # ------------------------------------------------------------------

    def _score(self) -> float:
        """Weighted score of the current roster (single objective definition)."""
        return weighted_score(
            self.native.score(), self.roster,
            self.config.metric_weights, self.pool_stats,
            distance=self.native.distance_score(),
            distance_weight=self.config.distance_weight,
        )

    def _access(self) -> float:
        """Native coverage score (0-100) for the current roster."""
        return self.native.score()

    def _distance(self) -> float:
        """Native distance score (0-100) for the current roster."""
        return self.native.distance_score()

    def _add_entity(self, entity: str) -> None:
        self.roster_entities.add(entity.lower())
        self.outside_entities.discard(entity.lower())
        entity_df = self.pool[self.pool["entity"] == entity]
        parts = [self.roster] if len(self.roster) else []
        parts.append(entity_df)
        self.roster = pd.concat(parts, ignore_index=True)
        self.native.add(entity)

    def _remove_entity(self, entity: str) -> None:
        self.roster_entities.discard(entity.lower())
        self.outside_entities.add(entity.lower())
        self.roster = self.roster[self.roster["entity"] != entity]
        self.native.remove(entity)

    def _set_aside(self, entity: str, aside: bool) -> None:
        self.native.set_aside(entity, aside)

    def _log(self, message: str) -> None:
        if self.config.verbosity >= 1:
            print(message)

    # ------------------------------------------------------------------
    # Candidate evaluation
    # ------------------------------------------------------------------

    def _candidates(self) -> list[tuple[str, float]]:
        """(entity, weighted delta) for outside entities whose addition improves the
        weighted score, sorted by delta desc."""
        current_weighted = self._score()
        scored: list[tuple[str, float]] = []
        for entity in self.outside_entities:
            if self.native.is_aside(entity):
                continue
            entity_df = self.pool[self.pool["entity"] == entity]
            parts = [self.roster] if len(self.roster) else []
            parts.append(entity_df)
            roster_df = pd.concat(parts, ignore_index=True)
            cand_score = weighted_score(
                self.native.candidate_score(entity), roster_df,
                self.config.metric_weights, self.pool_stats,
                distance=self.native.distance_score_candidate(entity),
                distance_weight=self.config.distance_weight,
            )
            delta = cand_score - current_weighted
            if delta > 0:
                scored.append((entity, delta))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored

    def _eval_swap(self, outsider: str, insider: str) -> float:
        """Weighted score after swapping outsider in for insider (no commit)."""
        roster_df = self.roster[self.roster["entity"] != insider]
        outsider_df = self.pool[self.pool["entity"] == outsider]
        roster_df = pd.concat([roster_df, outsider_df], ignore_index=True)
        return weighted_score(
            self.native.swap_score(outsider, insider), roster_df,
            self.config.metric_weights, self.pool_stats,
            distance=self.native.swap_distance_score(outsider, insider),
            distance_weight=self.config.distance_weight,
        )

    # ------------------------------------------------------------------
    # Phases
    # ------------------------------------------------------------------

    def phase1_additions(self) -> list[str]:
        """Phase 1: Greedy additions.

        Iteratively add one outside entity that improves the score the most.
        Stops when no candidate improves or patience is exhausted.
        """
        self._log("\n--- Phase 1: Greedy Additions ---")
        added = []
        additions: list[tuple[str, float]] = []
        no_improve_count = 0
        start_time = time.time()
        initial_score = self._score()
        initial_access = self._access()
        initial_distance = self._distance()
        dist_note = f", distance: {initial_distance:.2f}%" if self.config.distance_weight > 0 else ""
        self._log(f"  Initial score: {initial_score:.2f}% (access: {initial_access:.2f}%{dist_note})")

        for round_num in range(self.config.max_rounds):
            if self.config.time_budget and (time.time() - start_time) > self.config.time_budget:
                self._log(f"  Time budget reached ({self.config.time_budget}s)")
                break

            best_entity = None
            best_score = initial_score
            best_improvement = 0.0

            candidates = self._candidates()

            if self.config.verbosity >= 2:
                self._log(f"  Round {round_num + 1}: {len(candidates)} candidates (filtered from {len(self.outside_entities)})")

            for entity, delta in candidates:
                if self.config.search_mode == "first_improvement" and delta > 0:
                    best_improvement = delta
                    best_score = initial_score + delta
                    best_entity = entity
                    break

                if delta > best_improvement:
                    best_improvement = delta
                    best_score = initial_score + delta
                    best_entity = entity

            # Check convergence
            if self.config.convergence_threshold > 0:
                relative = best_improvement / max(initial_score, 0.001)
                if relative < self.config.convergence_threshold:
                    self._log(f"  Converged at round {round_num + 1} (relative improvement {relative:.4f} < {self.config.convergence_threshold})")
                    break

            if best_entity is None or best_improvement <= 0:
                no_improve_count += 1
                self._log(f"  Round {round_num + 1}: No improvement, {no_improve_count}/{self.config.patience} no-improve")
                if no_improve_count >= self.config.patience:
                    self._log(f"  Stopping after {no_improve_count} rounds without improvement")
                    break
                continue

            # Commit best entity
            self._add_entity(best_entity)
            added.append(best_entity)
            additions.append((best_entity, best_improvement))
            initial_score = best_score
            no_improve_count = 0

            if self.config.verbosity >= 2:
                cur_access = self._access()
                cur_distance = self._distance()
                dist_note = f", distance {cur_distance:.2f}%" if self.config.distance_weight > 0 else ""
                self._log(f"  Round {round_num + 1}: Added '{best_entity}' → score {best_score:.2f}% (+{best_improvement:.2f}%), access {cur_access:.2f}%{dist_note}")

        final_access = self._access()
        final_distance = self._distance()
        self._log(f"  Phase 1 complete: {len(added)} entities added, score {initial_score:.2f}% (access: {final_access:.2f}%)")

        self.phases.append({
            "phase": 1,
            "entities_added": len(added),
            "final_score": initial_score,
            "final_access": round(final_access, 2),
            "final_distance": round(final_distance, 2) if self.config.distance_weight > 0 else None,
            "elapsed": time.time() - start_time,
        })
        self._last_additions = additions

        return added

    def phase2_swaps(self) -> list[tuple[str, str]]:
        """Phase 2: Swap refinement.

        Iteratively swap one roster entity for one outside entity.
        Stops when no swap improves the score or max_rounds is reached.
        """
        if not self.config.enable_swaps:
            self._log("\n--- Phase 2: Swaps disabled ---")
            return []

        if not self.roster_entities or not self.outside_entities:
            self._log("\n--- Phase 2: Skipped (no entities to swap) ---")
            return []

        self._log("\n--- Phase 2: Swap Refinement ---")
        swapped = []
        swap_deltas: list[tuple[str, str, float]] = []
        no_improve_count = 0
        start_time = time.time()
        initial_score = self._score()
        initial_access = self._access()
        initial_distance = self._distance()
        dist_note = f", distance: {initial_distance:.2f}%" if self.config.distance_weight > 0 else ""
        self._log(f"  Starting score: {initial_score:.2f}% (access: {initial_access:.2f}%{dist_note})")

        for round_num in range(self.config.max_rounds):
            if self.config.time_budget and (time.time() - start_time) > self.config.time_budget:
                self._log(f"  Time budget reached ({self.config.time_budget}s)")
                break

            best_swap = None
            best_score = initial_score
            best_improvement = 0.0

            in_entities = sorted(self.roster_entities)
            out_entities = [e for e, _ in self._candidates()]

            for in_entity in in_entities:
                for out_entity in out_entities:
                    score = self._eval_swap(out_entity, in_entity)
                    improvement = score - initial_score

                    if self.config.search_mode == "first_improvement" and improvement > 0:
                        best_improvement = improvement
                        best_score = score
                        best_swap = (in_entity, out_entity)
                        break

                    if improvement > best_improvement:
                        best_improvement = improvement
                        best_score = score
                        best_swap = (in_entity, out_entity)
                if self.config.search_mode == "first_improvement" and best_swap is not None:
                    break

            # Check convergence
            if self.config.convergence_threshold > 0:
                relative = best_improvement / max(initial_score, 0.001)
                if relative < self.config.convergence_threshold:
                    self._log(f"  Converged at round {round_num + 1}")
                    break

            if best_swap is None or best_improvement <= 0:
                no_improve_count += 1
                self._log(f"  Round {round_num + 1}: No improvement, {no_improve_count}/{self.config.patience} no-improve")
                if no_improve_count >= self.config.patience:
                    self._log(f"  Stopping after {no_improve_count} rounds without improvement")
                    break
                continue

            # Commit best swap
            in_e, out_e = best_swap
            self._remove_entity(in_e)
            self._add_entity(out_e)
            swapped.append((in_e, out_e))
            swap_deltas.append((in_e, out_e, best_improvement))
            initial_score = best_score
            no_improve_count = 0

            if self.config.verbosity >= 2:
                cur_access = self._access()
                cur_distance = self._distance()
                dist_note = f", distance {cur_distance:.2f}%" if self.config.distance_weight > 0 else ""
                self._log(f"  Round {round_num + 1}: Swapped '{in_e}' → '{out_e}' → score {best_score:.2f}% (+{best_improvement:.2f}%), access {cur_access:.2f}%{dist_note}")

        final_access = self._access()
        final_distance = self._distance()
        self._log(f"  Phase 2 complete: {len(swapped)} swaps, score {initial_score:.2f}% (access: {final_access:.2f}%)")

        self.phases.append({
            "phase": 2,
            "swaps": len(swapped),
            "final_score": initial_score,
            "final_access": round(final_access, 2),
            "final_distance": round(final_distance, 2) if self.config.distance_weight > 0 else None,
            "elapsed": time.time() - start_time,
        })
        self._last_swaps = swap_deltas

        return swapped

    def optimize(self) -> SearchResult:
        """Run the full optimization."""
        overall_start = time.time()
        entities_added = []
        entities_swapped = []

        if not self.config.swap_only:
            entities_added = self.phase1_additions()

        entities_swapped = self.phase2_swaps()

        final_roster = self.roster
        final_score = self._score()
        elapsed = time.time() - overall_start

        final_access = self._access()
        final_distance = self._distance()
        dist_note = f", distance: {final_distance:.2f}%" if self.config.distance_weight > 0 else ""
        self._log(f"\n=== Final Score: {final_score:.2f}% (access: {final_access:.2f}%{dist_note}) ===")
        self._log(f"  Entities in roster: {len(self.roster_entities)}")
        self._log(f"  Providers in roster: {len(final_roster)}")
        self._log(f"  Time: {elapsed:.1f}s")

        return SearchResult(
            roster=final_roster,
            score=final_score,
            access_score=final_access,
            distance_score=final_distance,
            elapsed=elapsed,
            entities_added=entities_added,
            entities_swapped=entities_swapped,
            roster_entities=set(self.roster_entities),
            additions=list(self._last_additions),
            swaps=list(self._last_swaps),
        )
