# Roster Optimizer

Deterministic provider roster optimization via two-phase local search.

Given a pool of candidate contracting entities, a member population, and distance-based access thresholds per county/specialty, find the roster that maximizes member access to adequate care.

This repository is the merged product of two projects:

- **The application** — Python CLI + local web UI that interactively builds a provider roster (`src/roster_optimizer/` + `engine/native/`).
- **The GPU provider access engine R&D track** — a three-node design (MacBook host + RTX 5090 model inference + RTX 4080 Super worker) that benchmarks naive CPU vs. PyTorch vs. custom CUDA access scoring (`gpu/` + `engine/phase1/`).

**Read `docs/PLAN.md`** — the consolidated plan: the roster model (payer-level roster → derived networks → roster-level collective optimizer with add-vs-extend economics), the Phase 1 engine prune, national-scale validation, and the NPD deferral.

The app's native engine is the C++ half of that track: bitset-based delta scoring, the same one-time-precompute + delta-evaluation strategy the GPU kernel will use, proven on macOS before the Basement PC CUDA port.

**New here? Read the interactive explainer** — a full flowchart-style walkthrough of the data layer (the database schema), the distance engine, the bitset itself (data structure, OR semantics, pruning, scale math), the search loop, and the web UI, served alongside the app: `http://<host>:8765/docs` (after `--web`) or `src/roster_optimizer/explainer.html`. Regenerate it with `python tools/build_explainer.py`.

## Approach

Two-phase local search on the native C++ engine:

- **Native C++ engine** (only path): precomputed per-entity coverage bitsets — scoring is a few microseconds per candidate. `engine/native/` builds `libengine.dylib` via CMake; Python talks to it through `fast_engine.py` (ctypes).

The native engine owns the **full weighted objective** — coverage, distance, and weighted metric columns — as a single formula in C++ (`engine_set_objective` / `engine_score_weighted` / `engine_score_weighted_candidate`). A pure-numpy reference implementation lives in `scoring.py` (`access_score` / `compute_coverage` / `weighted_score`) — it shares no code with the native engine and is used by the parity test and the demo for ground truth. Same semantics, so it is a correct oracle, not a second path.

### Interactive set-aside

The web UI (`--web`) is organized around a left sidebar with five sections: **Roster** (default — the payer-level master roster), **Networks** (network definition — geography picker + county/specialty/radius selection), **Optimization** (objective cards + objectives + roster & recommendations + plan), **Healthcare Universe** (the full available entity set — every entity the payer could contract, read-only table + roll-up, with an Add button per row that contracts the entity to the payer roster), and **Documentation** (/docs). The Roster view is the payer-level master: every contracted entity with their line-of-business (LOB) tags, provider counts, specialties and counties, plus a roll-up (entities · providers · counties · specialties · LOBs · in-scope count). The Networks view holds the demo scope — geography picker + counties × specialties × radius selection that scopes the engine rebuild. The Optimization view holds the headline cards, the objectives (access/distance/columns), the roster & recommendations panel (live roster / set-asides / all pool with add/remove/set-aside) and the optimizer's recommended plan. The Healthcare Universe view shows the full available universe (all entities in the current demo scope) — roll-up cards (entities · providers · members · counties · specialties) and a no-action-required table (entity · providers · specialties · counties), each row with an **Add** button that contracts the entity to the payer roster (tags it `commercial`, the one LOB this demo serves).

The roster view lets you set objective weights (access remainder, distance, column metrics) in a live **Objectives** panel, mark a recommended entity as **set aside** (down-vote / exclude) and re-run the search — the engine's per-cell bitset state makes this a microsecond operation instead of recomputing haversine distances. This is the interactive re-optimization loop the app is built for. Changing an objective re-scores the current roster instantly; re-optimizing stays an explicit click.

The UI also provides a **Selection** panel that bounds the problem before the engine builds: pick counties (checkbox grid with member counts), pick specialties (pills), and either keep the dataset's per-cell radii or set a **global radius override** (miles). Applying the selection rebuilds the engine over the narrowed dataset — the roster and set-asides carry over for entities that survive. A narrow selection (e.g. two counties × one specialty) rebuilds in well under a second versus ~12s for the full Michigan scope. The stored dataset and geography scope are never modified — the selection is a pure filter over (pool, members, thresholds).

Two-phase local search with configurable strategy:

1. **Phase 1 (Construct):** Greedy additions — add entities one at a time.
2. **Phase 2 (Refine):** Fixed-roster-size swap refinement — trade poorly-placed entities for better ones.

### Search Modes

- **First-improvement** (default): Accept the first candidate that improves the score. Candidates are pre-ranked by estimated contribution, so the best is evaluated first. Fast, typically evaluates far fewer candidates per round.
- **Steepest ascent** (`--search-mode steepest`): Evaluate all candidates, pick the best. Guaranteed locally optimal per round but slower.

### Member Filtering

Members outside the service area defined by thresholds are automatically filtered out before optimization, reducing the query scope and improving performance.

## Install

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

Requires Python 3.9+. Venv (`.venv/`) is pre-configured in the repo.

Build the native C++ engine (required — CLI and web UI both run on it):

```bash
cd engine/native
cmake -B build -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=Release
cmake --build build
```

On Windows the same steps work with `cmake -B build -G "Visual Studio 17 2022" -A x64` (no WSL needed). A `Dockerfile`-free, CMake-only build keeps the toolchain boring.

## Usage

**The data layer is the database schema.** The CLI, the web UI and the engine consume `data/roster.db` —
one store, eight tables — through `database.load_all()`. No data files, no CSVs, no JSON, no ingestion step in the
runtime path.

### Build the dev database (precursor)

```bash
python tools/build_database.py                 # → data/roster.db
```

A dev-time precondition — not part of the project. See [Precursor](#precursor--the-dataset-footnote) in Data
for the full footnote; the build is idempotent and fingerprints what it wrote into `build_info`.

### Run

```bash
run-optimizer --quick                    # smoke test (defaults to data/roster.db)
run-optimizer --web                      # interactive web UI → http://127.0.0.1:8765/
run-optimizer --enable-swaps --max-rounds 50   # full run
```

The data flags are `--db` (default `data/roster.db`) and `--geography` (default `michigan` —
`se-michigan` for the original 3-county demo, `michigan` for the 22-county default, `national`
is disabled pending the Phase 1 engine redesign). Run with no flags at all
and the app loads that database at the Michigan scope.

Interactive web UI:

```bash
run-optimizer --web
# → http://127.0.0.1:8765/
```

The UI shows the live coverage score, a **Geography** picker (SE Michigan 3 counties → Michigan 22 counties → Nationwide — disabled pending engine Phase 1), a full table of all entities (providers, specialties, delta-vs-current), and per-entity **Add / Remove / Set aside** buttons plus a one-click **Optimize**. Set-asides are honored by every subsequent optimization run. Changing geography re-scopes the dataset and carries the roster + set-asides over for the entities that exist in the new scope. `tests/test_database.py` verifies that the built DB matches the generated dataset, and that rebuilds are idempotent.

### CLI Options

| Option | Description |
|---|---|
| `--db` | SQLite database (default: `data/roster.db`) |
| `--geography` | Scope to load: `se-michigan` (3 counties), `michigan` (22 counties, default), `national` (disabled — pending Phase 1) |
| `--search-mode` | `first-improvement` (default) or `steepest` |
| `--min-entity-size` | Minimum providers per entity to include in pool |
| `--max-entity-size` | Maximum providers per entity to include in pool |
| `--max-rounds` | Max rounds per phase (default: 100) |
| `--patience` | No-improvement rounds before stopping (default: 5) |
| `--enable-swaps` | Enable Phase 2 swap refinement |
| `--swap-only` | Skip Phase 1, only do swaps |
| `--time-budget` | Time budget in seconds |
| `--convergence` | Convergence threshold 0-1 (default: 0) |
| `--verbosity` | 0=silent, 1=summary, 2=per-round (default: 1) |
| `--output` | Write results to JSON file (default: stdout) |
| `--quick` | Quick test mode (10 rounds, no swaps) |
| `--distance-weight` | Weight for the mean-distance objective (default: 0; access gets the remainder) |
| `--web` | Launch local web UI instead of a CLI run |
| `--web-port` | Web UI port (default: 8765) |

## The data layer

### The schema

Everything the app knows about data is these tables — `entities`, `providers`, `members`, `cells`, `weights`,
`roster`, `runs`, `build_info`. Nothing else is the app's source of truth. Entities carry a `lobs` column — a JSON array of their contracted lines of business (e.g. `["commercial"]`). The roster table (session `default`) holds the payer's contracted entities; the payer-level roster view renders that with LOB badges, and the engine seeds the live roster from it.

**Pool / Roster** — provider-level data with entity grouping:
- Required: `id`, `entity`, `specialty`, `lat`, `lon`, `state`, `effectiveness`, `efficiency`
- Optional: `county`, `city`, `location_confidence`, claims volume/amount columns

**Members** — member locations:
- Required: `id`, `state`, `county`, `lat`, `lon`

**Thresholds** — the `cells` table, one row per (state, county, specialty):
`radius_mi`. The app re-derives the nested `{state: {county: {specialty: radius}}}` mapping
from the table at load time.

Binary coverage: member has access if **any** provider of matching specialty is within the distance threshold.

**Objectives** — the weighted objective is owned by the native engine: `access` (coverage), `distance` (county-scoped mean
distance) and any column metric (`efficiency`, `effectiveness`, …). Access gets the remainder
weight: `1.0 - distance - sum(column weights)`. The `distance` objective — per (county, specialty)
cell: mean distance of county members to the nearest roster provider of that specialty, mean
across scored cells, normalized across all singleton rosters (computed once at engine build),
inverted — is enabled via `--distance-weight` on the CLI or the Objectives panel in the web UI
(toggle + slider per objective; access always gets the remainder). Column metrics are normalized
to 0-100 using pool min/max — per-entity sums and pool min/max are build-time data; the session
weights are set via `engine_set_objective` (O(1), no recompute). The engine maintains running
roster metric sums incrementally on add/remove, so a candidate evaluation is a single native
call (~0.1 ms). The `weights` table stores the build-time default (sum < 1.0); the UI keeps the
active session weights in memory. The numpy reference (`weighted_score()` in `scoring.py`) is
kept for parity testing only.

### Precursor — the dataset (footnote)

A dataset must exist for the DB to be built — the one thing that is not part of the project. In this repo it is
the synthetic generator (`tools/synthetic_data.py` → `tools/build_database.py`) — seeded, deterministic, in
memory — producing the synthetic nationwide market (12 states × ~20 counties, 11 specialties): 14,000 entities,
140,583 providers, 80,000 members, 2,442 cells. The SE-Michigan demo (3 counties × 11 specialties, 150 entities /
1,488 providers / 1,000 members / 33 cells) remains available via `--layout se_michigan`. It is a dev-time convenience: never read at runtime, never the app's source of truth —
the schema is. Swapping in real data means replacing the generator and rebuilding; nothing in the app changes.

The build is idempotent (drop + recreate) and fingerprints what it wrote into `build_info`. Vary the dataset
with `--seed` (default 42) / `--entities` / `--members`; override the default objective weights with `--weights`
(e.g. `--weights '{"efficiency": 0.3, "effectiveness": 0.2}'`) or set the distance weight with `--distance-weight 0.3`;
seed the live roster with `--roster` (e.g.
`--roster entity_000_macomb_family_practice,entity_001_oakland_family_practice`) and tag LOBs with `--lobs` (e.g.
`--lobs entity_000_macomb_family_practice:commercial,entity_001_oakland_family_practice:commercial|medicare`).

The original Michigan reference data (`mi_market_data.csv`, `MedicareSampleCensus2023Q4.csv`,
`mi_members_sample.csv`, `thresholds.json`) is gitignored and not wired into the
build — the synthetic dataset is the dev/test data. Re-add an ingestion path when
real data is sourced (it needs a format decision, not a CSV shortcut).

## Performance

### Synthetic market (1,488 providers, 150 entities, 1000 members, 33 thresholds — SE-Michigan layout)

| Scoring path | Phase 1 | Phase 1+2 (swaps) |
|---|---|---|
| Native C++ engine | **0.17s** | **3.8s** |

A pure-numpy reference (`scoring.py`) produces the same score — see below. On the synthetic dataset the numpy reference costs ~0.06s per full-pool access evaluation vs ~0.1ms for native.

Native scoring parity vs the numpy reference: **0.0005 percentage points** (see `tests/test_native_parity.py`). Native score for the same 5-entity roster matches the numpy reference to 4 decimal places.

Score = mean coverage % across all (county, specialty) thresholds.

### Real data benchmarks (MI market, 10K members, 100 thresholds) — historical

These rows were measured in the BallTree era (real MI data, not in this repo). The native engine supersedes the path that produced them.

| Pool filter | Entities | Score | Time |
|---|---|---|---|
| 20+ providers | 479 | 95.33% | 116s (2 rounds) |
| 5+ providers | 2,122 | — | ~28 min/round |

## Weighted Objectives

Combine access with provider metrics via the `weights` table (the schema's one table for this — see The data layer).
The stored values are the objective; `access` is implicit — `1.0 - sum(weights)`. Column metrics are normalized to
0-100 using pool min/max, then combined as a weighted sum. Override the default stored weights via the precursor's
build flag (e.g. `python tools/build_database.py --weights '{"efficiency": 0.3, "effectiveness": 0.2}'`) —
that flag is a dev convenience, not a runtime input.

The objective becomes: `0.4 * access + 0.3 * distance + 0.15 * efficiency + 0.15 * effectiveness` (access gets the remaining weight).

Available columns depend on your pool data — typically `effectiveness` and `efficiency` (1-5 scale).

For programmatic use (native engine + web UI):

```python
from roster_optimizer import RosterOptimizer, OptimizerConfig, NativeEngine

config = OptimizerConfig(metric_weights={"efficiency": 0.3})
engine = NativeEngine(members, pool, thresholds)
optimizer = RosterOptimizer(pool, members, thresholds, initial_roster, config, native=engine)
result = optimizer.optimize()
```

## Project Structure

```
roster_optimizer/
├── src/roster_optimizer/     # Package
│   ├── config.py              # OptimizerConfig dataclass + validation
│   ├── schema.py              # SQLite schema + DDL (entities/providers/members/cells/weights/roster/runs)
│   ├── database.py            # SQLite loader — the canonical tuple
│   ├── scoring.py             # numpy reference — parity oracle (not a scoring path)
│   ├── search.py              # Two-phase local search (native engine only)
│   ├── fast_engine.py         # ctypes bridge to the native C++ engine
│   ├── web_app.py             # Stdlib single-page web UI (state, set-aside, optimize)
│   └── main.py                # CLI entry point
├── engine/                    # All native C++ code
│   ├── native/                # App scoring engine (C ABI) — libengine
│   │   ├── engine.h           # C ABI: engine_build / engine_score / engine_add / ...
│   │   ├── engine.cpp         # Haversine per-cell bitset precompute + OR/popcount scoring
│   │   └── CMakeLists.txt     # SHARED lib, C++17, -O3
│   └── phase1/                # Phase 1 ground-truth CPU reference (GPU track)
│       ├── cpu_reference.cpp  # Pairwise-distance harness: synthetic gen + heuristic rules
│       └── CMakeLists.txt     # provider_access executable
├── gpu/                       # GPU three-node R&D track (see gpu/PROJECT_PLAN.md)
│   ├── PROJECT_PLAN.md        # Three-node design: MacBook host + 5090 inference + 4080S worker
│   ├── AGENTS.md              # sm_89 build rules (native Windows, no WSL)
│   ├── bench/                 # Phase 0 bring-up checklist + reference baselines
│   └── docs/                  # Architecture diagrams (mental-model, single-vs-distributed, what-it-looks-like)
├── data/                      # the dataset — lives in SQLite only
│   ├── thresholds_se_mi.json  # legacy real-market radius reference (unwired)
│   └── roster.db             # gitignored build artifact — the SQLite store, rebuilt from the precursor
├── docs/                      # PLAN.md — consolidated plan (roster model + national scale); AUDIT.md / network_report.md — historical records
├── notebooks/                 # Dev notebooks (dev.ipynb, test_optimizer.ipynb)
├── scripts/
│   └── demo.py                # Demo script
├── tools/
│   ├── synthetic_data.py     # Precursor: seeded in-memory synthetic dataset generator (dev only)
│   ├── build_database.py     # Precursor: builds data/roster.db from the generator (drop + recreate)
│   └── build_explainer.py    # Regenerates explainer.html (/docs)
└── tests/
    ├── test_native_parity.py  # Native vs numpy reference parity (0.0005 pt diff)
    └── test_database.py       # SQLite storage layer: build, dataset match, idempotence, roster round-trip
```

## Development

```bash
ruff check .                   # Lint (use --fix --unsafe-fixes)
mypy src/roster_optimizer     # Type check (disallow_untyped_defs = false)
```

## License

MIT
