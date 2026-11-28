# Network Optimizer

Deterministic provider network optimization via two-phase local search.

Given a pool of candidate contracting entities, a member population, and distance-based access thresholds per county/specialty, find the network that maximizes member access to adequate care.

This repository is the merged product of two projects:

- **The application** — Python CLI + local web UI that interactively builds a provider network (`src/network_optimizer/` + `engine/native/`).
- **The GPU provider access engine R&D track** — a three-node design (MacBook host + RTX 5090 model inference + RTX 4080 Super worker) that benchmarks naive CPU vs. PyTorch vs. custom CUDA access scoring (`gpu/` + `engine/phase1/`).

The app's native engine is the C++ half of that track: bitset-based delta scoring, the same one-time-precompute + delta-evaluation strategy the GPU kernel will use, proven on macOS before the Basement PC CUDA port.

**New here? Read the interactive explainer** — a full flowchart-style walkthrough of the data pipeline, the distance engine, the bitset itself (data structure, OR semantics, pruning, scale math), the SQLite store, the search loop, and the web UI, served alongside the app: `http://<host>:8765/docs` (after `--web`) or `src/network_optimizer/explainer.html`. Regenerate it with `python tools/build_explainer.py`.

## Approach

Two-phase local search with two scoring engines behind the same API:

- **Native C++ engine** (default): precomputed per-entity coverage bitsets — scoring is a few microseconds per candidate. `engine/native/` builds `libengine.dylib` via CMake; Python talks to it through `fast_engine.py` (ctypes).
- **BallTree oracle** (`--engine balltree`): the original sklearn path — used for parity verification and debugging.

Both paths run the same search loop and produce the same objective; native is ~30x faster on the synthetic dataset (see Performance).

### Interactive set-aside

The web UI (`--web`) lets you mark a recommended entity as **set aside** (down-vote / exclude) and re-run the search — the engine's per-cell bitset state makes this a microsecond operation instead of a BallTree rebuild. This is the interactive re-optimization loop the app is built for.

Two-phase local search with configurable strategy:

1. **Phase 1 (Construct):** Greedy additions — add entities one at a time.
2. **Phase 2 (Refine):** Fixed-network-size swap refinement — trade poorly-placed entities for better ones.

### Search Modes

- **First-improvement** (default): Accept the first candidate that improves the score. Candidates are pre-ranked by estimated contribution, so the best is evaluated first. Fast, typically evaluates far fewer candidates per round.
- **Steepest ascent** (`--search-mode steepest`): Evaluate all candidates, pick the best. Guaranteed locally optimal per round but slower.

### Candidate Prefiltering

A BallTree-based prefilter eliminates entities that cannot improve coverage before scoring. It checks two conditions:
1. **Specialty gap:** Entity has at least one specialty in a sub-100% coverage (county, specialty) pair.
2. **Geographic reach:** Entity has at least one provider within threshold distance of an uncovered member.

Typically reduces candidates by 80-90% (e.g. 13,842 → 1,658). Filter is lossless — never eliminates a candidate that could improve the score.

### Member Filtering

Members outside the service area defined by thresholds are automatically filtered out before optimization, reducing the query scope and improving performance.

### Parallel Scoring

Use `--n-jobs` to parallelize candidate evaluation across multiple threads. Both the candidate ranker and optimizer phases support parallel scoring for faster rounds.

### Weighted Objectives

Combine access with provider metrics via a weights JSON file:

```json
{"efficiency": 0.3, "effectiveness": 0.2}
```

access weight is implicit: `1.0 - sum(weights)`. Column metrics are normalized to 0-100 using pool min/max, then combined. Pass via `--weights path/to/weights.json`.

Uses `sklearn.neighbors.BallTree` for efficient haversine distance queries — O(M log P) instead of O(M × P) cross joins. Per-specialty BallTree + per-county query approach avoids N×C tree rebuilds.

## Install

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

Requires Python 3.9+. Venv (`.venv/`) is pre-configured in the repo.

Build the native C++ engine (required for `--engine native` and the web UI):

```bash
cd engine/native
cmake -B build -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=Release
cmake --build build
```

On Windows the same steps work with `cmake -B build -G "Visual Studio 17 2022" -A x64` (no WSL needed). A `Dockerfile`-free, CMake-only build keeps the toolchain boring.

## Usage

### Real data (Michigan market)

```bash
run-optimizer \
  --pool data/mi_market_data.csv \
  --members data/mi_members_sample.csv \
  --thresholds data/thresholds.json \
  --min-entity-size 20 \
  --max-rounds 50 \
  --enable-swaps
```

With weighted objectives (70% access, 30% efficiency):

```bash
echo '{"efficiency": 0.3}' > weights.json
run-optimizer \
  --pool data/mi_market_data.csv \
  --members data/mi_members_sample.csv \
  --thresholds data/thresholds.json \
  --weights weights.json
```

### Synthetic data (for development)

```bash
python scripts/generate_synthetic.py   # ~3 counties × 11 specialties × ~150 entities × 1000 members
run-optimizer \
  --pool data/synthetic_pool.csv \
  --members data/synthetic_members.csv \
  --thresholds data/thresholds_synthetic.json \
  --quick
```

### SQLite database (Phase 0)

Build the canonical database from raw CSVs (idempotent; drops and recreates the
targets tables on every run):

```bash
python tools/build_database.py \
  --pool data/synthetic_pool.csv \
  --members data/synthetic_members.csv \
  --thresholds data/thresholds_synthetic.json \
  --weights data/weights.json \
  --output data/network.db
```

Then run the CLI or the web UI against the database instead of the CSVs
(identical output — the DB is a build-time cache of the same data):

```bash
run-optimizer --db data/network.db --quick
run-optimizer --db data/network.db --web   # → http://127.0.0.1:8765/
```

The `--db` mode replaces `--pool`/`--members`/`--thresholds`/`--weights`/`--network`:
members, providers, cells (thresholds), weights and the roster all live in the DB.
`tests/test_database.py` verifies that the DB path is identical to the CSV path.

### Interactive web UI

```bash
run-optimizer --pool data/synthetic_pool.csv --members data/synthetic_members.csv \
  --thresholds data/thresholds_synthetic.json --web
# → http://127.0.0.1:8765/
```

The UI shows the live coverage score, a full table of all entities (providers, specialties, delta-vs-current), and per-entity **Add / Remove / Set aside** buttons plus a one-click **Optimize**. Set-asides are honored by every subsequent optimization run.

### Quick test mode (10 rounds, no swaps):

```bash
run-optimizer \
  --pool data/mi_market_data.csv \
  --members data/mi_members_sample.csv \
  --thresholds data/thresholds.json \
  --quick
```

### CLI Options

| Option | Description |
|---|---|
| `--db` | SQLite database (optional; replaces the CSV flags) |
| `--pool` | Provider pool CSV (required unless `--db`) |
| `--members` | Member locations CSV (required unless `--db`) |
| `--thresholds` | Distance thresholds JSON (required unless `--db`) |
| `--network` | Initial network CSV (optional; roster lives in the DB when `--db` is used) |
| `--weights` | Metric weights JSON, e.g. `{"efficiency": 0.3}` (optional) |
| `--search-mode` | `first-improvement` (default) or `steepest` |
| `--min-entity-size` | Minimum providers per entity to include in pool |
| `--max-entity-size` | Maximum providers per entity to include in pool |
| `--n-jobs` | Parallel workers for candidate scoring (default: 1, sequential) |
| `--max-rounds` | Max rounds per phase (default: 100) |
| `--patience` | No-improvement rounds before stopping (default: 5) |
| `--enable-swaps` | Enable Phase 2 swap refinement |
| `--swap-only` | Skip Phase 1, only do swaps |
| `--time-budget` | Time budget in seconds |
| `--convergence` | Convergence threshold 0-1 (default: 0) |
| `--verbosity` | 0=silent, 1=summary, 2=per-round (default: 1) |
| `--output` | Write results to JSON file (default: stdout) |
| `--quick` | Quick test mode (10 rounds, no swaps) |
| `--engine` | `native` (default) or `balltree` |
| `--web` | Launch local web UI instead of a CLI run |
| `--web-port` | Web UI port (default: 8765) |

## Data

### Schema

**Pool / Network** — provider-level data with entity grouping:
- Required: `id`, `entity`, `specialty`, `lat`, `lon`, `state`, `effectiveness`, `efficiency`
- Optional: `county`, `city`, `location_confidence`, claims volume/amount columns

**Members** — member locations:
- Required: `id`, `state`, `county`, `lat`, `lon`

**Thresholds** — nested JSON format:
```json
{
  "mi": {
    "wayne": {
      "general practice": 20.0,
      "cardiology": 15.0
    },
    "oakland": { ... }
  }
}
```

Binary coverage: member has access if **any** provider of matching specialty is within the distance threshold.

**Weights** — metric weights JSON (optional):
```json
{"efficiency": 0.3, "effectiveness": 0.2}
```
Values must be in [0, 1], sum must be < 1.0. access gets the remaining weight (`1.0 - sum`). Column metrics are normalized to 0-100 using pool min/max, then combined as a weighted sum.

### Included datasets

| File | Description |
|---|---|
| `data/mi_market_data.csv` | 124K providers, 13.8K entities, 46 specialties (MI market) |
| `data/MedicareSampleCensus2023Q4.csv` | 2.2M members, 83 counties (national sample) |
| `data/mi_members_sample.csv` | 10K MI members (testing subset) |
| `data/thresholds.json` | 10 MI counties × 10 specialties (100 thresholds) |

Raw pool data is normalized automatically: column renames (`Primary Contract Entity` → `entity`), scaled coordinates (÷1M, Western hemisphere longitude negation), string lowercasing, NaN entity/specialty filtering.

## Performance

### Synthetic market (1,601 providers, 150 entities, 1000 members, 33 thresholds)

| Scoring path | Phase 1 | Phase 1+2 (swaps) |
|---|---|---|
| Native (default) | **0.17s** | **3.8s** |
| BallTree (`--engine balltree`) | **5.4s** | ~36s |

Same search loop, same objective — native is ~32x faster on Phase 1. (Phase 2 is dominated by Python loop overhead on both paths; the native swap scoring is the same microsecond operation and is not the bottleneck.)

Native scoring parity vs the BallTree oracle: **0.0005 percentage points** (see `tests/test_native_parity.py`). Native score for the same 5-entity network matches the sklearn BallTree oracle exactly.

Score = mean coverage % across all (county, specialty) thresholds.

### Real data benchmarks (MI market, 10K members, 100 thresholds)

| Pool filter | Entities | Score | Time |
|---|---|---|---|
| 20+ providers | 479 | 95.33% | 116s (2 rounds) |
| 5+ providers | 2,122 | — | ~28 min/round |

Scoring: `access_score` call = 0.79s for full 124K provider pool (BallTree path).

## Weighted Objectives

Combine access with provider metrics via a weights JSON file. Create a weights file:

```json
{"efficiency": 0.3, "effectiveness": 0.2}
```

Then pass it on the CLI:
```bash
run-optimizer --pool pool.csv --members members.csv --thresholds thresholds.json --weights weights.json
```

The objective becomes: `0.5 * access + 0.3 * efficiency + 0.2 * effectiveness` (access gets the remaining weight).

Column metrics are normalized to 0-100 using pool min/max. Available columns depend on your pool data — typically `effectiveness` and `efficiency` (1-5 scale).

For programmatic use (native engine + web UI):

```python
from network_optimizer import NetworkOptimizer, OptimizerConfig, NativeEngine

config = OptimizerConfig(metric_weights={"efficiency": 0.3})
engine = NativeEngine(members, pool, thresholds)
optimizer = NetworkOptimizer(pool, members, thresholds, initial_network, config, native=engine)
result = optimizer.optimize()
```

## Project Structure

```
network_optimization/
├── src/network_optimizer/     # Package
│   ├── config.py              # OptimizerConfig dataclass + validation
│   ├── data.py                # CSV loading, validation, raw-format normalization
│   ├── schema.py              # SQLite schema + DDL (entities/providers/members/cells/weights/roster/runs)
│   ├── database.py            # SQLite loader — same tuple shape as data.load_all
│   ├── scoring.py             # BallTree coverage queries + access scoring
│   ├── ranking.py             # Candidate prefiltering and ranking
│   ├── search.py              # Two-phase local search (native + BallTree paths)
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
├── data/                      # Real + synthetic datasets
│   ├── mi_market_data.csv     # 124K providers (real, Michigan market)
│   ├── mi_members_sample.csv  # 10K MI subset
│   ├── thresholds.json        # 100 thresholds
│   ├── synthetic_pool.csv     # 1,601 synthetic providers (3 counties × 11 specialties)
│   ├── synthetic_members.csv  # 1,000 synthetic members
│   └── thresholds_synthetic.json
├── docs/                      # Historical app docs (AUDIT.md, PLAN.md, network_report.md)
├── notebooks/                 # Dev notebooks (dev.ipynb, test_optimizer.ipynb)
├── scripts/
│   ├── demo.py                # Demo script
│   └── generate_synthetic.py  # Seeded synthetic dataset generator
├── tools/
│   ├── build_explainer.py   # Regenerates explainer.html (/docs) from the generator
│   └── build_database.py    # SQLite ingestion — CSVs + legacy thresholds JSON → data/network.db
└── tests/
    ├── test_native_parity.py  # Native vs BallTree parity (0.0005 pt diff)
    └── test_database.py       # SQLite storage layer: build, parity, idempotence, roster round-trip
```

## Development

```bash
ruff check .                   # Lint (use --fix --unsafe-fixes)
mypy src/network_optimizer     # Type check (disallow_untyped_defs = false)
```

## License

MIT
