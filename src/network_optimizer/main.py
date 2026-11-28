"""CLI entry point for the network optimizer."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .config import OptimizerConfig
from .data import load_all, load_weights
from .search import NetworkOptimizer
from .fast_engine import NativeEngine


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Provider network optimizer — two-phase local search"
    )
    parser.add_argument("--db", type=Path, default=None,
                        help="SQLite database (built by tools/build_database.py). Replaces --pool/--members/--thresholds/--weights/--network.")
    parser.add_argument("--pool", type=Path, required=False, default=None, help="Provider pool CSV")
    parser.add_argument("--members", type=Path, required=False, default=None, help="Members CSV")
    parser.add_argument("--thresholds", type=Path, required=False, default=None, help="Thresholds JSON")
    parser.add_argument("--network", type=Path, default=None, help="Initial network CSV (optional; roster lives in the DB when --db is used)")
    parser.add_argument("--output", type=Path, default=None, help="Output JSON path (default: stdout)")
    parser.add_argument("--max-rounds", type=int, default=100, help="Max rounds per phase")
    parser.add_argument("--patience", type=int, default=5, help="Patience for early stopping")
    parser.add_argument("--enable-swaps", action="store_true", help="Enable Phase 2 swap refinement")
    parser.add_argument("--swap-only", action="store_true", help="Skip Phase 1, only do swaps")
    parser.add_argument("--time-budget", type=float, default=None, help="Time budget in seconds")
    parser.add_argument("--convergence", type=float, default=0.0, help="Convergence threshold (0-1)")
    parser.add_argument("--verbosity", type=int, choices=[0, 1, 2], default=1, help="Verbosity level")
    parser.add_argument("--min-entity-size", type=int, default=None, help="Min providers per entity (filters pool)")
    parser.add_argument("--max-entity-size", type=int, default=None, help="Max providers per entity (filters pool)")
    parser.add_argument("--n-jobs", type=int, default=1, help="Parallel workers for candidate scoring (1 = sequential)")
    parser.add_argument("--search-mode", choices=["steepest", "first-improvement"], default="first-improvement",
                        help="Search strategy (default: first-improvement)")
    parser.add_argument("--weights", type=Path, default=None, help="Weights JSON path, e.g. data/weights.json")
    parser.add_argument("--quick", action="store_true", help="Quick test mode (10 rounds, no swaps)")
    parser.add_argument("--engine", choices=["native", "balltree"], default="native",
                        help="Native C++ scoring engine (default) or BallTree fallback")
    parser.add_argument("--web", action="store_true", help="Launch the local web UI instead of a CLI run")
    parser.add_argument("--web-host", type=str, default="127.0.0.1",
                        help="Web UI bind host (default 127.0.0.1; use 0.0.0.0 to serve over LAN/Tailscale)")
    parser.add_argument("--web-port", type=int, default=8765, help="Web UI port (default 8765)")

    args = parser.parse_args()

    if args.db is None:
        # CSV legacy path: --pool/--members/--thresholds are required
        missing = [name for name, val in (("--pool", args.pool), ("--members", args.members), ("--thresholds", args.thresholds)) if val is None]
        if missing:
            parser.error(f"--pool/--members/--thresholds are required unless --db is given (missing: {', '.join(missing)})")
    else:
        # --db is authoritative: --pool/--members/--thresholds/--weights/--network are ignored
        if args.pool is not None or args.members is not None or args.thresholds is not None or args.weights is not None or args.network is not None:
            parser.error("--db cannot be combined with --pool/--members/--thresholds/--weights/--network")

    # Quick mode overrides
    if args.quick:
        args.max_rounds = 10
        args.patience = 3
        args.enable_swaps = False

    print("Loading data...")
    if args.db is not None:
        from .database import load_all as db_load_all, load_weights_from
        pool, members, thresholds, initial_network = db_load_all(args.db)
        weights = load_weights_from(args.db)
        if len(weights) > 0:
            print(f"  Weights: {weights}")
    else:
        weights = load_weights(args.weights)
        pool, members, thresholds, initial_network = load_all(
            args.pool, args.members, args.thresholds, args.network
        )

   # Filter pool to entities with min N providers
    if args.min_entity_size is not None and len(pool) > 0:
        entity_sizes = pool.groupby("entity").size()
        qualifying = set(entity_sizes[entity_sizes >= args.min_entity_size].index)
        # Preserve initial_network entities
        if len(initial_network) > 0:
            initial_entities = set(initial_network["entity"].unique())
            qualifying |= initial_entities
        before = len(pool)
        pool = pool[pool["entity"].isin(qualifying)].reset_index(drop=True)
        initial_network = initial_network[initial_network["entity"].isin(qualifying)].reset_index(drop=True)
        print(f"  Filtered pool: {before} -> {len(pool)} providers ({pool['entity'].nunique()} entities with >= {args.min_entity_size} providers)")

    # Filter pool to entities with max N providers
    if args.max_entity_size is not None:
        entity_sizes = pool.groupby("entity").size()
        qualifying = set(entity_sizes[entity_sizes <= args.max_entity_size].index)
        # Preserve initial_network entities
        if len(initial_network) > 0:
            initial_entities = set(initial_network["entity"].unique())
            qualifying |= initial_entities
        before = len(pool)
        pool = pool[pool["entity"].isin(qualifying)].reset_index(drop=True)
        initial_network = initial_network[initial_network["entity"].isin(qualifying)].reset_index(drop=True)
        print(f"  Filtered pool: {before} -> {len(pool)} providers ({pool['entity'].nunique()} entities with <= {args.max_entity_size} providers)")

    config = OptimizerConfig(
        max_rounds=args.max_rounds,
        patience=args.patience,
        enable_swaps=args.enable_swaps,
        swap_only=args.swap_only,
        time_budget=args.time_budget,
        convergence_threshold=args.convergence,
        verbosity=args.verbosity,
        n_jobs=args.n_jobs,
        search_mode=args.search_mode.replace("-", "_"),
        metric_weights=weights,
    )

    if args.web:
        # Web UI requires the native engine (live set-aside/add/remove)
        from .web_app import run_web_app
        run_web_app(pool, members, thresholds, weights, args.web_host, args.web_port)
        return

    # Build a native engine (default) — fall back to BallTree if unavailable
    native = None
    if args.engine == "native":
        try:
            native = NativeEngine(members, pool, thresholds)
            print(f"  Native engine: {native}")
        except Exception as e:
            print(f"  Native engine unavailable ({e}); falling back to BallTree")
            native = None

    optimizer = NetworkOptimizer(pool, members, thresholds, initial_network, config, native=native)
    result = optimizer.optimize()

    # Build output
    output = {
        "score": round(result.score, 2),
        "access_score": round(result.access_score, 2),
        "network_entities": sorted(result.network_entities),
        "num_entities": len(result.network_entities),
        "num_providers": len(result.network),
        "entities_added": result.entities_added,
        "entities_swapped": [list(s) for s in result.entities_swapped],
        "phases": optimizer.phases,
        "elapsed": round(result.elapsed, 1),
    }

    if args.output:
        with open(args.output, "w") as f:
            json.dump(output, f, indent=2)
        print(f"\nResults written to {args.output}")
    else:
        print(f"\n{json.dumps(output, indent=2)}")


if __name__ == "__main__":
    main()
