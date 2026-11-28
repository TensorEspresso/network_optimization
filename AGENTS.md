# Agent Instructions: Network Optimizer

## Setup
- **Python**: 3.9+ | **Venv**: `.venv/` (pre-created)
- **Activate**: `source .venv/bin/activate`
- **Install deps**: `pip install -e ".[dev]"`

## Commands
- **Run**: `run-optimizer` or `python -m network_optimizer` (entry point: `src/network_optimizer/main.py`)
- **CLI**: single `--db` flag (default `data/network.db`) — everything reads SQLite. See README for full option list.
- **Native (default)**: `--engine native` — requires `engine/native/build/libengine.dylib` (build: `cd engine/native && cmake -B build -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=Release && cmake --build build`). BallTree fallback: `--engine balltree`.
- **Interactive web UI**: `--web` (default port 8765, `--web-port` to change). Requires the native engine — shows the live coverage score, a per-entity table with Add/Remove/Set-aside buttons, a one-click Optimize, and the running log.
- **Build the dev database (precursor — footnote)**: `python tools/build_database.py` — generates the synthetic dataset in memory and writes `data/network.db` (`--seed`/`--entities`/`--members` to vary, `--roster` to seed the live network, `--weights '{"efficiency": 0.3}'` to override the stored objective). This is a dev convenience, not part of the project — the data layer is the schema, not the generator.
- **Parallel scoring (BallTree path only)**: `run-optimizer --engine balltree --n-jobs 4`
- **Entity size filters**: `--min-entity-size 20 --max-entity-size 500` to bound search space
- **Parity test**: `python tests/test_native_parity.py` — native engine vs sklearn BallTree oracle (expect diff < 0.5 pt)
- **Lint**: `ruff check .` (selects: E F W I N UP B SIM; use `--fix --unsafe-fixes`)
- **Type check**: `mypy src/network_optimizer` (note: `disallow_untyped_defs = false`)

## Repo Layout
Two pillars in one repo — see `README.md` for the full tree:
- **App**: `src/network_optimizer/` + `engine/native/` (bitset scoring engine, C ABI → libengine)
- **GPU R&D track**: `gpu/` (three-node plan, phase0 bring-up, reference baselines, diagrams) + `engine/phase1/` (Phase 1 CPU ground-truth reference)

## Architecture
`src/network_optimizer/` — deterministic two-phase local search with configurable strategy. No LLM, pure algorithmic.

| File | Purpose |
|---|---|
| `__init__.py` | Exports: `OptimizerConfig`, `NetworkOptimizer`, `SearchResult`, `NativeEngine`, `access_score`, `compute_coverage`, `weighted_objective`, `CandidateRanker`, `load_*` |
| `__main__.py` | Enables `python -m network_optimizer` |
| `main.py` | CLI entry point (argparse; `--engine native|balltree`, `--web`, `--quick`) |
| `config.py` | `OptimizerConfig` dataclass with `__post_init__` validation |
| `database.py` | SQLite loader — `load_all(db)` → `(pool, members, thresholds, initial_network)`; `load_weights_from(db)` |
| `scoring.py` | BallTree coverage queries + access scoring (`access_score`, `compute_coverage`, `weighted_objective`, `normalize_to_100`, `miles_to_radians`) |
| `ranking.py` | `CandidateRanker` — BallTree-based prefiltering + weighted ranking of candidates (BallTree path only) |
| `fast_engine.py` | ctypes bridge to the native C++ engine (`NativeEngine`): `score()`, `score_candidate()`, `swap_score()`, `set_aside()`, `network_entities()`, `aside_entities()` |
| `web_app.py` | Stdlib single-page web UI (`run_web_app`): state, entities table, set-aside toggle, optimize, clear |
| `search.py` | `NetworkOptimizer` — phase 1 (greedy adds), phase 2 (swaps), first-improvement or steepest ascent, native or BallTree scoring |

## The data layer
The data layer is the database schema — that is all the app knows about data. Eight tables:
`entities`, `providers`, `members`, `cells`, `weights`, `roster`, `runs`, `build_info`. Nothing else is the app's source of truth. The synthetic generator (`tools/synthetic_data.py`) is a dev-time precursor, not part of the app.

## Data Schema
- **Pool / Network** (provider-level, grouped by `entity`): `id`, `entity`, `specialty`, `lat`, `lon`, `state`, `effectiveness`, `efficiency` (+ optional `county`, city, location_confidence, claims)
- **Members**: `id`, `state`, `county`, `lat`, `lon`
- **Thresholds** (SQLite `cells` table): one row per `(state, county, specialty)` → `radius_mi` — binary coverage (member covered if any matching provider within distance)
- **Weights** (SQLite `weights` table): one row per metric — e.g. efficiency 0.15, effectiveness 0.15. Values in [0, 1], sum < 1.0. access gets remaining weight.

## Key Patterns
- **Two-phase search**: Phase 1 adds entities greedily until convergence. Phase 2 swaps entities at fixed network size. No standalone removals (never improve pure access).
- **Search modes**: `first_improvement` (default) accepts first improving candidate. `steepest` evaluates all, picks best. First-improvement is faster due to ranked candidate order.
- **Candidate prefiltering**: `CandidateRanker` uses BallTree on uncovered members to filter out entities that cannot improve coverage. Two checks: specialty gap (entity has a specialty in a sub-100% coverage pair) and geographic reach (entity has a provider within threshold of an uncovered member). Typically reduces candidates by 80-90%. Lossless — never eliminates a candidate that could improve the score.
- **Parallel scoring**: `CandidateRanker` and `NetworkOptimizer` use `ThreadPoolExecutor` with `--n-jobs` for parallel candidate evaluation.
- **Network tracking**: Network maintained as a live DataFrame (append on add, filter on remove) instead of reconstructing from entity set. Eliminates `entity_map` pre-computation.
- **Member filtering**: Members outside the service area defined by thresholds are filtered out before optimization, reducing query scope.
- **BallTree coverage**: Per-specialty BallTree on provider coords. Per-county threshold via `query_radius`. Avoids O(M × P) cross join. 14x speedup on large networks vs per-county rebuild.
- **Weighted objectives**: `weighted_objective()` combines access with column metrics. Columns normalized to 0-100 via pool min/max. Configured via `OptimizerConfig.metric_weights` or `--weights` CLI flag.
- **Python 3.9**: Use `from __future__ import annotations` for `X | None`, `list[X]` syntax.
- **Ruff isort**: `scripts` is `known-first-party` alongside `network_optimizer`.

## Performance Notes
- **Native engine** (default): synthetic market 3 counties × 150 entities — Phase 1 **0.17s** (BallTree path: 5.4s); full Phase 1 + 4 swaps **3.8s** (BallTree: ~36s). Per-candidate scoring: ~microseconds (OR + popcount) vs ~0.79s per BallTree pass. Build: `cd native && cmake -B build && cmake --build build`.
- **BallTree oracle** (`--engine balltree`): `access_score` on full pool (124K providers, 10K members, 100 thresholds): ~0.79s. One Phase 1 round with 479 entities (20+ providers): ~58s. Prefilter reduces 13,842 entities → ~1,658 candidates (88% reduction). Use `--min-entity-size` to reduce search space further.
- Parity check: `python tests/test_native_parity.py` — native vs oracle on identical 5-entity networks (expect < 0.5 pt diff).

## GPU R&D Track (sm_89 — read before touching gpu/ or engine/phase1/)
The GPU engine lives in `gpu/` (plan, rules, benches) with its code in `engine/phase1/`. The standing rules are in `gpu/AGENTS.md` — do NOT read them casually and do NOT soften them:
- Compile every `.cu` file with `-arch=sm_89` (RTX 4080 Super, Ada Lovelace); never the Office RTX 5090.
- Native Windows on the Basement PC, no WSL; CMake + Ninja; VS 2022 Build Tools.
- `ncu` elevated (Administrator); `nsys` is not.
- CPU/PyTorch/CUDA parity on shared datasets; log H2D/D2H separately.
Read `gpu/PROJECT_PLAN.md` for the three-node design and Phase 0–5 milestones before writing GPU code.

## Native Engine Notes
- `engine/native/engine.cpp` precomputes per-entity, per-(county, specialty) unit64 bitsets once at `engine_build` (O(members × providers) haversine checks, once).
- Scoring = OR over in-network bitsets + popcount — microseconds per candidate.
- `engine_score_candidate` / `swap_score` (via Python `score_candidate`/`swap_score`) give delta evaluation without any rebuild.
- `set_aside(entity, true)` excludes an entity from all scoring — the set-aside state is just a flag, no rebuild.
- The web UI and CLI `--engine native` share the same `NativeEngine` code path; `--engine balltree` keeps the original sklearn code untouched.
- C ABI in `engine/native/engine.h`: `engine_build` / `engine_free` / `engine_score` / `engine_score_candidate` / `engine_add` / `engine_remove` / `engine_clear_network` / `engine_set_aside` / `engine_is_in_network` / `engine_is_aside` / `engine_entity_count` / `engine_cell_count`.
- Windows: same CMake build, no WSL. The Python bridge (`fast_engine.py`) auto-discovers `libengine.dylib` / `libengine.so` / `engine.dll` under `native/build/`.
