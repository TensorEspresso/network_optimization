# SQLite + National-Scale Plan

**Date:** November 28, 2026 · **Status:** planning — decisions locked, not started

**Decisions (locked 2026-11-28, flipped):**
- Target scale: full national — **100K members · 6–10M providers**, both stratified across ~3,100 counties
- Providers roll up to **entities** (~50–150K entities) — entities are a group-by, not a separate source
- Data source: synthetic national dataset first (proves scale, cheap)
- All data in SQLite — the initial network is a **roster** table in the DB (no CSV); thresholds are a SQLite-only `cells` table (JSON dropped)
- Entities deduped at ingestion; JSON thresholds no longer an ingestion input
**Goal:** Make the app's data canonical in SQLite and scale the pipeline to a national audience.

---

## Goal

One place holds the data: a SQLite database. The app (CLI + web UI) reads from it, and a
national-scale dataset (~100K members · 6–10M providers · ~100K entities · ~30K cells)
becomes a realistic run. The UI keeps working, and the UX (cards, plan, set-asides) stays identical.

The database is a **runtime store**, not a second copy of the data: raw CSVs remain the
ingestion source (auditable, append-only), SQLite is the build-time cache the engine
consumes.

---

## Where things stand today

| Dimension | Today | National target |
|---|---|---|
| Providers | 1,601 (150 entities) | 6–10M (~100K entities, rolled up) |
| Members | 1,000 | 100K, stratified nationally (~32/county) |
| Counties | 3 | ~3,100 |
| Cells (county × specialty) | 33 | ~30K |
| Engine build | ~0.4 s, ~80 KB bitsets | must become build-once, cached |
| Bitsets | per-entity × cell, full member space (~12.5 KB/entity at 100K members) | per-entity × reachable-county, local bitsets (~5 MB total) |

**The hard fact:** the current native engine allocates `entity × cell × full-member-space`
bitsets. At national scale that's 100K entities × 30K cells × 1,563 words × 8 B —
~45 TB. It cannot run. The pruning redesign in Phase 1 is the crux of national scale;
SQLite alone does not make it work. (The flipped numbers — 100K members instead of 10M —
shrink the bitset to 1,563 words, but the entity × cell product is what kills us.)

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

The design that makes 6–10M providers fit: only counties reachable from an entity are
considered (radius R + county extent), and the bitset is local to the county's member
bucket, not the full member space.

Replace per-entity × cell full-space bitsets with **per-entity × reachable-county local
bitsets**:

- Per cell: only the members of that cell's county are checked (spatial pruning by radius —
  a county is considered reachable only if it's within R + county-extent of the entity).
- Bitset is **local to the county's member bucket**: `entity × county` bitsets over
  county-local member indices (~32 members/county → 1 word, not 12.5 KB).
- Same scoring math, same C ABI — `engine_build`, `engine_score`, etc. signatures unchanged.

**Memory estimate at national scale:** ~100K entities × ~5 reachable counties × 1 word
~ 5 MB (plus 6–10M provider rows). Build: ~120K entities × ~85 providers × ~5 counties ×
~32 members ≈ 1.6 B haversines single-threaded (~15–30 s); threaded (std::thread, MacBook
6C/12T) → ~5–10 s. Both build-once-and-cached, so this cost is paid once per dataset.

**1.2 Build-once cache** — the precompute produces a flat binary cache file
(`engine/cache/<fingerprint>.bin`, keyed on the DB fingerprint). Load = read a few hundred
MB, skip the build entirely on warm runs. This is what makes interactive re-optimization
viable at national scale.

**1.3 Parity + benchmark**

- Synthetic parity test vs. the BallTree path stays (0.0005 target).
- New: `tests/test_national_scale.py` — synthetic national dataset (100K members,
  6–10M providers, ~100 counties), build-time/scoring-latency report.

**1.4 Keep the BallTree oracle.** It remains the parity reference and the fallback path;
it is also the right tool at smaller scales.

---

## Phase 2 — National data + validation

**2.1 Synthetic national dataset (scale proof).** A generator (extending the existing
synthetic approach):
- **Members**: 100K stratified across ~3,100 counties — proportional to a strata
  (population-like weights; design decision: uniform vs. population-proportional).
- **Providers**: 6–10M stratified the same way — each county gets providers proportional
  to its stratum, with state/specialty skew to mimic real supply.
- **Entities**: rolled up from providers — ~70–100 providers per entity → ~60K–140K
  entities (target ~100K). Entity identity is a group-by, never a separate source.
- **Cells**: ~3,100 counties × ~11 specialties ≈ 30–35K cells; radii sampled per county.
- **Cells with zero members** are skippable at ingestion (they cannot be scored).

This proves the pipeline end-to-end before any real national data is wired in. Cheap to
regenerate, fully auditable.

**2.2 Validation gate** (must all pass before real data):

- Ingestion: row counts match, no invalid coords, entity roll-up dedup sane.
- Memory: engine build + full app (web UI process) under a stated budget (e.g. < 4 GB
  for the engine + Python process; SQLite file ~1–2 GB).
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

1. **Target scale** — 100K members × 6–10M providers, both stratified nationally;
   ~100K entities from the provider roll-up; ~30K cells (full national).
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

**Honesty check — 100K members across ~3,100 counties** is ~32 members/county on average.
Per-county coverage granularity is coarse (1 member ≈ 3% of a cell), so per-cell
percentages are noisy. The national mean over ~30K cells still estimates well —
that's a real question to validate at the gate: does the synthetic national dataset
score at a level that makes the plan (and the UI) meaningful? If not, the scale-proof
path is 1M members in parallel with the real-data ingestion, not 10M.

---

## Suggested order of operations

1. Phase 0.1–0.2 (schema + ingestion) — build `data/network.db` from existing synthetic + MI data.
2. Phase 1.1 (pruned engine) in parallel — this is the risky one; get its parity + benchmark green early.
3. Phase 0.3–0.4 (loader + CLI/web wiring) — database loads identical to CSV.
4. Phase 0.5 (parity test) — `load_all(db)` == `load_all(csv)`.
5. Phase 2.1 (synthetic national proof) + 2.2 (gate) — all green before real data.
6. Phase 3 (UI/CLI caps + docs, explainer scale section) — then real data whenever it's sourced.
