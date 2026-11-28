# SQLite + National-Scale Plan

**Date:** November 28, 2026 · **Status:** planning — decisions locked, not started

**Decisions (locked 2026-11-28):**
- Target scale: full national — 10M members · ~50K entities · ~30K cells
- Data source: synthetic national dataset first (proves scale, cheap)
- All data in SQLite — the initial network is a **roster** table in the DB (no CSV); thresholds are a SQLite-only `cells` table (JSON dropped)
- Entities deduped at ingestion; JSON thresholds no longer an ingestion input
**Goal:** Make the app's data canonical in SQLite and scale the pipeline to a national audience.

---

## Goal

One place holds the data: a SQLite database. The app (CLI + web UI) reads from it, and a
national-scale dataset (~10M members · ~50K entities · ~30K cells) becomes a realistic
run. The UI keeps working, and the UX (cards, plan, set-asides) stays identical.

The database is a **runtime store**, not a second copy of the data: raw CSVs remain the
ingestion source (auditable, append-only), SQLite is the build-time cache the engine
consumes.

---

## Where things stand today

| Dimension | Today | National target |
|---|---|---|
| Pool | 1,601 providers (150 entities) | ~500K–1M providers |
| Members | 1,000 | ~10M (scale-proof: 1–2M) |
| Counties | 3 | ~3,100 |
| Cells (county × specialty) | 33 | ~30K |
| Engine build | ~0.4 s, ~80 KB bitsets | must become build-once, cached |
| Bitsets | per-entity × cell, full member space (~1.25 MB/entity at 10M members) | per-entity × reachable-county, local bitsets |

**The hard fact:** the current native engine allocates `entity × cell × full-member-space`
bitsets. At national scale that's 50K × 30K × (10M/64 × 8 B) — petabytes. It cannot run.
The redesign in Phase 1 is the crux of national scale; SQLite alone does not make it work.

---

## Phase 0 — SQLite storage layer

**1.1 Schema** (`src/network_optimizer/schema.py` + `tools/build_database.py`):

```sql
entities(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL)
providers(id INTEGER PRIMARY KEY, entity_id INTEGER NOT NULL REFERENCES entities(id),
          specialty TEXT NOT NULL, state TEXT, county TEXT,
          lat REAL NOT NULL, lon REAL NOT NULL,
          effectiveness REAL, efficiency REAL)
members(id INTEGER PRIMARY KEY, state TEXT NOT NULL, county TEXT NOT NULL,
        lat REAL NOT NULL, lon REAL NOT NULL)
cells(state TEXT NOT NULL, county TEXT NOT NULL, specialty TEXT NOT NULL,
      radius_mi REAL NOT NULL, PRIMARY KEY (state, county, specialty))
weights(metric TEXT PRIMARY KEY, value REAL NOT NULL)
roster(entity_id INTEGER NOT NULL REFERENCES entities(id),
       session TEXT NOT NULL DEFAULT 'default',
       role TEXT NOT NULL DEFAULT 'member')       -- the live roster (web UI session state)
runs(id INTEGER PRIMARY KEY, config TEXT, score REAL, created_at TEXT)
```

- Indices: `providers(entity_id)`, `providers(specialty)`, `providers(state, county)`,
  `members(state, county)`.
- Thresholds are a SQLite-only `cells` table — no JSON input anywhere. Existing
  JSON files (e.g. `data/thresholds_synthetic.json`) are imported into `cells` by
  `build_database.py` once, then dropped as inputs.
- **Entities deduped at ingestion** with a stable `id` — the engine's entity index becomes
  the DB's `entities.id`, no double bookkeeping.

**1.2 Ingestion tool** (`tools/build_database.py`) — idempotent, rebuild-safe:

- Input: pool CSV + members CSV + `cells` rows (one-time import from the legacy JSON
  files; new datasets write `cells` directly) + weights.
- Reuses the existing normalization (`data.py`: renames, coords ÷1e6, lon flip, lowercase,
  nan→NA, required-column validation).
- Validates + reports: rows in/out, entities deduped, cells, dropped-invalid-coords counts.
- Hashes the inputs into a `build_info` row (fingerprint) so the engine cache can tell
  when the DB must be rebuilt.

**1.3 Loader** (`src/network_optimizer/database.py`):

- `load_all(db_path)` returns the same `(pool, members, thresholds, roster)` tuple
  as the CSV loader — `main.py`, `search.py`, and `web_app.py` don't change shape.
- CSV path stays supported as legacy (`--pool/--members/--thresholds`) for the synthetic
  data and MI data until they are migrated into `data/network.db`.

**1.4 Wiring**

- CLI: `--db path/to.db` (optional; default stays CSV until the DB exists).
- Web UI: `--web --db path/to.db` (same contract as CLI).
- Migrate existing synthetic + MI data into `data/network.db` as the first real run.
- **Rename:** the live network is the **roster**. The DB table, CLI output key, and
  explainer docs use "roster"; the search/engine API can keep the internal `network`
  concept but must stop accepting a CSV initial-network input (roster lives in the DB).

**1.5 Tests**

- Parity: `load_all(db_path)` == `load_all(CSV paths)` (same DataFrames, same thresholds).
- `tests/test_database.py`: schema round-trip, ingestion idempotence, reload stability.

---

## Phase 1 — Engine scale-up (the real blocker)

**1.1 Spatial-pruned precompute** (`engine/native/engine.cpp`)

Replace per-entity × cell full-space bitsets with **per-entity × reachable-county local
bitsets**:

- Per cell: only the members of that cell's county are checked (spatial pruning by radius —
  a county is considered reachable only if it's within R + county-extent of the entity).
- Bitset is **local to the county's member bucket**: `entity × county` bitsets over
  county-local member indices (~3.2K members/county avg → ~50 words, not 1.25 MB).
- Same scoring math, same C ABI — `engine_build`, `engine_score`, etc. signatures unchanged.

**Memory estimate at national scale:** 50K entities × ~5 reachable counties × ~50 words
~ 100–250 MB. Build: ~800M haversines single-threaded (~30–60 s); threaded (std::thread,
MacBook 6C/12T) → ~10–15 s.

**1.2 Build-once cache** — the precompute produces a flat binary cache file
(`engine/cache/<fingerprint>.bin`, keyed on the DB fingerprint). Load = read a few hundred
MB, skip the build entirely on warm runs. This is what makes interactive re-optimization
viable at national scale.

**1.3 Parity + benchmark**

- Synthetic parity test vs. the BallTree path stays (0.0005 target).
- New: `tests/test_national_scale.py` — synthetic national dataset (~200K providers,
  ~1M members, ~100 counties), build-time/scoring-latency report.

**1.4 Keep the BallTree oracle.** It remains the parity reference and the fallback path;
it is also the right tool at smaller scales.

---

## Phase 2 — National data + validation

**2.1 Synthetic national dataset (scale proof).** A generator (extending the existing
synthetic approach): ~200K–500K providers, ~1M members, ~100–150 counties, ~11 specialties.
This proves the pipeline end-to-end before any real national data is wired in. Cheap to
regenerate, fully auditable.

**2.2 Validation gate** (must all pass before real data):

- Ingestion: row counts match, no invalid coords, dedup counts sane.
- Memory: engine build + full app (web UI process) under a stated budget (e.g. < 4 GB).
- Latency: scoring < ~5 ms per candidate; full optimize run < 60 s for the synthetic
  national dataset.
- Web UI responsiveness: plan renders in < 500 ms at national scale.

**2.3 Real data decision** — deferred on purpose. Sourcing (CMS/HRSA national files,
state-by-state downloads, membership file?) and the target population size are yours to
pick. The plan above works regardless once a file exists: drop it in, run
`build_database.py`, run the app. (Synthetic national dataset first — prove the scale,
then swap in the real file.)

---

## Phase 3 — UI/CLI at scale

- **Web UI**: plan table capped at ~50 rows with "show more"/"show fewer"; pool table
  gains client-side search + pagination (top 100 shown); roster/summary unchanged.
  Status bar shows scale (providers · members · cells · score).
- **CLI**: `--db` flag; summary prints the DB row counts.
- **Explainer page** updated with a scale section + the new `--db` flag.

---

## Decision points (locked 2026-11-28)

1. **Target scale** — 10M members / ~50K entities / ~30K cells (full national).
2. **Data source** — synthetic national dataset first (proves scale, cheap); real data after the gate.
3. **Web UI at national scale** — kept, with the Phase 3 caps (plan top-50, pool search/pagination).
4. **Roster** — lives in SQLite (`roster` table), not a CSV. App-wide wording switch from
   "network" to "roster" for user-facing concepts; engine/search-layer code identifiers
   can stay `network` internally but docs/UI use "roster".
5. **Thresholds** — SQLite-only `cells` table. JSON is dropped entirely; existing JSON
   files are imported by `build_database.py` once, then retired.

**Note for Phase 1:** the spatial-pruned engine is the biggest single change, and it
touches the native C++ build + the parity test. It can be started independently of the
SQLite work — the two are independent. Suggest running 1.1 in parallel with Phase 0.

---

## Suggested order of operations

1. Phase 0.1–0.2 (schema + ingestion) — build `data/network.db` from existing synthetic + MI data.
2. Phase 1.1 (pruned engine) in parallel — this is the risky one; get its parity + benchmark green early.
3. Phase 0.3–0.4 (loader + CLI/web wiring) — database loads identical to CSV.
4. Phase 0.5 (parity test) — `load_all(db)` == `load_all(csv)`.
5. Phase 2.1 (synthetic national proof) + 2.2 (gate) — all green before real data.
6. Phase 3 (UI/CLI caps + docs, explainer scale section) — then real data whenever it's sourced.
