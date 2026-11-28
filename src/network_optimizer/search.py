"""Two-phase local search optimizer.

Phase 1: Greedy additions — add entities one at a time, picking the best scorer.
Phase 2: Swap refinement — swap one network entity for one outside entity.

Two scoring paths, same semantics:
  - BallTree (default): rebuild per-specialty BallTrees and query per candidate.
  - Native C++ engine (`native=NativeEngine`): precomputed per-entity coverage
    bitsets; scoring is a few microseconds per candidate.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import pandas as pd

from .config import OptimizerConfig
from .ranking import CandidateRanker
from .scoring import access_score, compute_coverage, weighted_objective, normalize_to_100
from .fast_engine import NativeEngine


def _score_candidate(
    pool: pd.DataFrame,
    base_network: pd.DataFrame,
    candidate_entity: str,
    remove_entity: str | None,
    members: pd.DataFrame,
    thresholds: dict,
    weights: dict[str, float],
    pool_stats: dict[str, dict[str, float]],
) -> tuple[str, float]:
    """Score a candidate entity addition (or swap) in isolation (BallTree path)."""
    network_df = base_network.copy()
    if remove_entity is not None:
        network_df = network_df[network_df["entity"] != remove_entity]
    network_df = pd.concat([network_df, pool[pool["entity"] == candidate_entity]], ignore_index=True)
    score = weighted_objective(members, thresholds, network_df, weights, pool_stats)
    return (candidate_entity, score)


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

    def is_in_network(self, entity: str) -> bool:
        return self.engine.is_in_network(entity)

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


@dataclass
class SearchResult:
    """Result from the optimization run."""
    network: pd.DataFrame
    score: float
    access_score: float = 0.0
    phases: list[dict] = field(default_factory=list)
    elapsed: float = 0.0
    entities_added: list[str] = field(default_factory=list)
    entities_swapped: list[tuple[str, str]] = field(default_factory=list)
    network_entities: set[str] = field(default_factory=set)
    additions: list[tuple[str, float]] = field(default_factory=list)   # (entity, delta) in order
    swaps: list[tuple[str, str, float]] = field(default_factory=list)  # (in_e, out_e, delta) in order


class NetworkOptimizer:
    """Two-phase local search for provider network optimization."""

    def __init__(
        self,
        pool: pd.DataFrame,
        members: pd.DataFrame,
        thresholds: dict,
        initial_network: pd.DataFrame,
        config: OptimizerConfig | None = None,
        native: NativeEngine | None = None,
    ):
        self.pool = pool
        self.members = members
        self.thresholds = thresholds
        self.config = config or OptimizerConfig()
        self.native = NativeScorer(native) if native is not None else None

        # Current network state (entity names)
        self.network = initial_network.copy()
        self.network_entities = set(self.network["entity"].dropna().str.lower().unique())
        all_entities = set(pool["entity"].dropna().str.lower().unique())
        self.outside_entities = all_entities - self.network_entities

        # Pre-compute pool stats for weighted metrics
        self.pool_stats = self._build_pool_stats(self.config.metric_weights, pool)

        # Candidate ranker (BallTree path — only used when native is absent)
        self.ranker = CandidateRanker(members, thresholds, self.pool, self.config, self.pool_stats)

        # Pre-sync the native engine with the Python-side network
        if self.native is not None:
            for entity in sorted(self.network_entities):
                if not self.native.is_aside(entity):
                    self.native.add(entity)

        self.phases: list[dict] = []
        self._last_additions: list[tuple[str, float]] = []
        self._last_swaps: list[tuple[str, str, float]] = []

    def score(self) -> float:
        """Weighted score of the current network."""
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

    def _weighted_from_access(self, access: float, network: pd.DataFrame) -> float:
        weights = self.config.metric_weights
        if not weights:
            return access
        if network.empty:
            return 0.0
        total_w = sum(weights.values())
        access_w = 1.0 - total_w
        score = access_w * access
        for col, w in weights.items():
            if col in network.columns:
                col_mean = network[col].mean()
                norm = normalize_to_100(col_mean, self.pool_stats[col]["min"], self.pool_stats[col]["max"])
                score += w * norm
        return score

    # ------------------------------------------------------------------
    # Scoring
    # ------------------------------------------------------------------

    def _score(self) -> float:
        """Score current network."""
        if self.native is not None:
            return self._weighted_from_access(self.native.score(), self.network)
        return weighted_objective(
            self.members, self.thresholds, self.network,
            self.config.metric_weights, self.pool_stats,
        )

    def _coverage(self) -> list[dict]:
        """Compute coverage results for current network (BallTree path)."""
        return compute_coverage(self.members, self.thresholds, self.network)

    def _access(self) -> float:
        """Compute access score for current network."""
        if self.native is not None:
            return self.native.score()
        return access_score(self.members, self.thresholds, self.network)

    def _add_entity(self, entity: str) -> None:
        self.network_entities.add(entity.lower())
        self.outside_entities.discard(entity.lower())
        self.network = pd.concat([self.network, self.pool[self.pool["entity"] == entity]], ignore_index=True)
        if self.native is not None:
            self.native.add(entity)

    def _remove_entity(self, entity: str) -> None:
        self.network_entities.discard(entity.lower())
        self.outside_entities.add(entity.lower())
        self.network = self.network[self.network["entity"] != entity]
        if self.native is not None:
            self.native.remove(entity)

    def _set_aside(self, entity: str, aside: bool) -> None:
        if self.native is not None:
            self.native.set_aside(entity, aside)

    def _log(self, message: str) -> None:
        if self.config.verbosity >= 1:
            print(message)

    # ------------------------------------------------------------------
    # Candidate evaluation
    # ------------------------------------------------------------------

    def _candidates(self) -> list[str]:
        """Ranked list of (possibly) improving candidates."""
        if self.native is not None:
            return self._native_candidates()
        coverage = self._coverage()
        return self.ranker.get_relevant_candidates(self.outside_entities, coverage)

    def _native_candidates(self) -> list[str]:
        """Entities whose addition improves the score, sorted by delta desc."""
        assert self.native is not None
        current = self._access()
        scored: list[tuple[str, float]] = []
        for entity in self.outside_entities:
            if self.native.is_aside(entity):
                continue
            delta = self.native.candidate_score(entity) - current
            if delta > 0:
                scored.append((entity, delta))
        scored.sort(key=lambda x: x[1], reverse=True)
        return [entity for entity, _ in scored]

    def _eval_addition(self, entity: str) -> float:
        """Weighted score after adding entity (no commit)."""
        entity_df = self.pool[self.pool["entity"] == entity]
        network_df = pd.concat([self.network, entity_df], ignore_index=True)
        if self.native is not None:
            score = self.native.candidate_score(entity)
            if not self.config.metric_weights:
                return score
            return self._weighted_from_access(score, network_df)
        return weighted_objective(self.members, self.thresholds, network_df,
                                  self.config.metric_weights, self.pool_stats)

    def _eval_swap(self, outsider: str, insider: str) -> float:
        """Weighted score after swapping outsider in for insider (no commit)."""
        if self.native is not None:
            score = self.native.swap_score(outsider, insider)
            if not self.config.metric_weights:
                return score
            network_df = self.network[self.network["entity"] != insider]
            outsider_df = self.pool[self.pool["entity"] == outsider]
            network_df = pd.concat([network_df, outsider_df], ignore_index=True)
            return self._weighted_from_access(score, network_df)
        network_df = self.network[self.network["entity"] != insider]
        outsider_df = self.pool[self.pool["entity"] == outsider]
        network_df = pd.concat([network_df, outsider_df], ignore_index=True)
        return weighted_objective(self.members, self.thresholds, network_df,
                                  self.config.metric_weights, self.pool_stats)

    # ------------------------------------------------------------------
    # Phases
    # ------------------------------------------------------------------

    def phase1_additions(self) -> list[str]:
        """Phase 1: Greedy additions.

        Iteratively add the entity that gives the biggest score improvement.
        Stops when no entity improves the score or max_rounds is reached.
        """
        self._log("\n--- Phase 1: Greedy Additions ---")
        added = []
        additions: list[tuple[str, float]] = []
        no_improve_count = 0
        start_time = time.time()
        initial_score = self._score()
        initial_access = self._access()
        self._log(f"  Initial score: {initial_score:.2f}% (access: {initial_access:.2f}%)")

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

            use_parallel = (
                self.native is None
                and self.config.n_jobs > 1
                and len(candidates) > self.config.n_jobs
            )

            if use_parallel:
                with ThreadPoolExecutor(max_workers=self.config.n_jobs) as executor:
                    futures = [
                        executor.submit(
                            _score_candidate,
                            self.pool, self.network, entity, None,
                            self.members, self.thresholds,
                            self.config.metric_weights, self.pool_stats,
                        )
                        for entity in candidates
                    ]
                    for future in futures:
                        entity, score = future.result()
                        improvement = score - initial_score

                        if self.config.search_mode == "first_improvement" and improvement > 0:
                            best_improvement = improvement
                            best_score = score
                            best_entity = entity
                            break

                        if improvement > best_improvement:
                            best_improvement = improvement
                            best_score = score
                            best_entity = entity
            else:
                for entity in candidates:
                    score = self._eval_addition(entity)
                    improvement = score - initial_score

                    if self.config.search_mode == "first_improvement" and improvement > 0:
                        best_improvement = improvement
                        best_score = score
                        best_entity = entity
                        break

                    if improvement > best_improvement:
                        best_improvement = improvement
                        best_score = score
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
                self._log(f"  Round {round_num + 1}: Added '{best_entity}' → score {best_score:.2f}% (+{best_improvement:.2f}%), access {cur_access:.2f}%")

        final_access = self._access()
        self._log(f"  Phase 1 complete: {len(added)} entities added, score {initial_score:.2f}% (access: {final_access:.2f}%)")

        self.phases.append({
            "phase": 1,
            "entities_added": len(added),
            "final_score": initial_score,
            "final_access": round(final_access, 2),
            "elapsed": time.time() - start_time,
        })
        self._last_additions = additions

        return added

    def phase2_swaps(self) -> list[tuple[str, str]]:
        """Phase 2: Swap refinement.

        Iteratively swap one network entity for one outside entity.
        Stops when no swap improves the score or max_rounds is reached.
        """
        if not self.config.enable_swaps:
            self._log("\n--- Phase 2: Swaps disabled ---")
            return []

        if not self.network_entities or not self.outside_entities:
            self._log("\n--- Phase 2: Skipped (no entities to swap) ---")
            return []

        self._log("\n--- Phase 2: Swap Refinement ---")
        swapped = []
        swap_deltas: list[tuple[str, str, float]] = []
        no_improve_count = 0
        start_time = time.time()
        initial_score = self._score()
        initial_access = self._access()
        self._log(f"  Starting score: {initial_score:.2f}% (access: {initial_access:.2f}%)")

        for round_num in range(self.config.max_rounds):
            if self.config.time_budget and (time.time() - start_time) > self.config.time_budget:
                self._log(f"  Time budget reached ({self.config.time_budget}s)")
                break

            best_swap = None
            best_score = initial_score
            best_improvement = 0.0

            in_entities = sorted(self.network_entities)
            out_entities = self._candidates()

            use_parallel = (
                self.native is None
                and self.config.n_jobs > 1
                and len(in_entities) * len(out_entities) > self.config.n_jobs
            )

            if use_parallel:
                tasks = [(in_e, out_e) for in_e in in_entities for out_e in out_entities]
                with ThreadPoolExecutor(max_workers=self.config.n_jobs) as executor:
                    futures = [
                        executor.submit(
                            _score_candidate,
                            self.pool, self.network, out_e, in_e,
                            self.members, self.thresholds,
                            self.config.metric_weights, self.pool_stats,
                        )
                        for in_e, out_e in tasks
                    ]
                    for idx, future in enumerate(futures):
                        _, score = future.result()
                        improvement = score - initial_score

                        if self.config.search_mode == "first_improvement" and improvement > 0:
                            best_improvement = improvement
                            best_score = score
                            best_swap = tasks[idx]
                            break

                        if improvement > best_improvement:
                            best_improvement = improvement
                            best_score = score
                            best_swap = tasks[idx]
            else:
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
                self._log(f"  Round {round_num + 1}: Swapped '{in_e}' → '{out_e}' → score {best_score:.2f}% (+{best_improvement:.2f}%), access {cur_access:.2f}%")

        final_access = self._access()
        self._log(f"  Phase 2 complete: {len(swapped)} swaps, score {initial_score:.2f}% (access: {final_access:.2f}%)")

        self.phases.append({
            "phase": 2,
            "swaps": len(swapped),
            "final_score": initial_score,
            "final_access": round(final_access, 2),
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

        final_network = self.network
        final_score = self._score()
        elapsed = time.time() - overall_start

        final_access = self._access()
        self._log(f"\n=== Final Score: {final_score:.2f}% (access: {final_access:.2f}%) ===")
        self._log(f"  Entities in network: {len(self.network_entities)}")
        self._log(f"  Providers in network: {len(final_network)}")
        self._log(f"  Time: {elapsed:.1f}s")

        return SearchResult(
            network=final_network,
            score=final_score,
            access_score=final_access,
            elapsed=elapsed,
            entities_added=entities_added,
            entities_swapped=entities_swapped,
            network_entities=set(self.network_entities),
            additions=list(self._last_additions),
            swaps=list(self._last_swaps),
        )
