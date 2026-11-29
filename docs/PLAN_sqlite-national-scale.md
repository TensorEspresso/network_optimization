# SQLite + National-Scale Plan — SUPERSEDED

> This document is **superseded by `docs/PLAN.md`** (consolidated 2026-11-29).
> Its content — Phase 0 (done), Phase 1–3 (engine scale-up, national data + validation,
> UI/CLI at scale) and Phase 4 (NPD ingest, deferred 2026-11-29) — is folded into the
> consolidated plan. Kept here as a record only; do not trust it for current status.

---
# SQLite + National-Scale Plan

**Date:** November 28, 2026 · **Status:** Phase 0 built 2026-11-28 (schema + loader + CLI/web `--db` + parity tests); data layer reframed 2026-11-28 (CSVs eliminated — the SQLite schema is the only data layer; the synthetic generator is a dev-time precursor, not part of the project); Phase 2 gate decisions locked

**Decisions (locked 2026-11-28, flipped):**
- Target scale: full national — **1M members · 6–10M providers**, both stratified across ~3,100 counties
- Providers roll up to **entities** (~50–150K entities) — entities are a group-by, not a separate source
- Data source: synthetic national dataset first (proves scale, cheap)
- All data in SQLite — the initial roster is a **roster** table in the DB (no CSV); thresholds are a SQLite-only `cells` table (JSON dropped)
- The synthetic dataset is a dev-time precursor (`tools/synthetic_data.py`, seeded, in memory) — the database schema is the data layer, nothing else; no CSV or JSON fixtures exist anywhere
**Goal:** Make the app's data canonical in SQLite and scale the pipeline to a national audience.

---

## Goal

One place holds the data: a SQLite database. The app (CLI + web UI) reads from it, and a
national-scale dataset (~1M members · 6–10M providers · ~100K entities · ~34K cells)
becomes a realistic run. The UI keeps working, and the UX (cards, plan, set-asides) stays identical.

The database is a **runtime store**, and the **database schema is the data layer** — eight tables, the one thing
the app reads. The synthetic dataset (generated in memory at build time) is a dev-time precursor: it exists so
development and demos have a store to exercise, it is never read at runtime, and swapping in real data means
replacing the generator — no app changes.

---

## Where things stand today

| Dimension | Today | National target |
|---|---|---|
| Providers | 1,601 (150 entities) | 6–10M (~100K entities, rolled up) |
| Members | 1,000 | 1M, stratified nationally (~322/county) |
| Counties | 3 | ~3,100 |
| Cells (county × specialty) | 33 | ~30K |
| Engine build | ~0.07 s, ~0.6 MB bitsets | must become build-once, cached |
| Bitsets | per-entity × cell, full member space (~122 KB/entity-cell at 1M members) | per-entity × reachable county × specialty, local bitsets (~35 MB total) |

**The hard fact:** the current native engine allocates `entity × cell × full-member-space`
bitsets. At national scale that's 100K entities × 34K cells × 15,625 words × 8 B —
~426 TB. It cannot run. The pruning redesign in Phase 1 is the crux of national scale;
SQLite alone does not make it work. Both axes — **county reach** and **specialty** — must
be pruned at build time.

---

## Phase 0 — SQLite storage layer

**1.1 Schema** (`src/roster_optimizer/schema.py` + `tools/build_database.py`):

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
- Thresholds are a SQLite-only `cells` table — the generator writes them straight in;
  no JSON is read anywhere.
- **Entities deduped at ingestion** with a stable `id` — the engine's entity index becomes
  the DB's `entities.id`, no double bookkeeping.

**1.2 Build tool** (`tools/build_database.py`) — the dev-time precursor, idempotent and rebuild-safe:

- Input: nothing on disk — the seeded generator (`tools/synthetic_data.py`: pool, members,
  thresholds, weights) produces the dataset in memory; the tool writes it straight to SQLite. The generator is a
  dev-time convenience, not part of the project.
- `--seed` / `--entities` / `--members` vary the dataset; `--roster` seeds the live roster;
  `--weights` overrides the default objective weights (default: 0.15 efficiency + 0.15 effectiveness).
- Validates + reports: rows in/out, entities deduped, cells, fingerprint.
- Fingerprints the generated data (SHA-256 over the canonical content) into a `build_info`
  row so the engine cache can tell when the DB must be rebuilt.

**1.3 Loader** (`src/roster_optimizer/database.py`):

- `load_all(db_path)` returns the same `(pool, members, thresholds, initial_roster)` tuple
  the app always consumed — `main.py`, `search.py`, and `web_app.py` consume the DB, and the
  CLI, web UI, and demo all read `data/roster.db` through the same flag.
- No CSV path exists anywhere — the loader is the only data source, and
  `tests/test_native_parity.py` builds the DB and loads it through the same path.

**1.4 Wiring** — done 2026-11-28:

- CLI: single `--db` flag (default `data/roster.db`); no `--pool`/`--members`/`--thresholds`
  /`--weights`/`--roster` flags remain.
- Web UI: same contract — `--db` is the only data source; the web UI seeds the native engine
  with the roster from the DB at startup.
- `scripts/demo.py` consumes the DB the same way.
- **Rename (done 2026-11-28):** the live roster is the **roster** — full rename across
  the package (`src/roster_optimizer/`), the engine C ABI (`engine_is_in_roster` /
  `engine_clear_roster`), the CLI output keys (`roster_entities`, `roster`), the web UI
  (panel title, buttons, badges, stats), and every doc. Roster is the one concept; the
  future direction below builds on it.

**1.5 Tests**

- Parity: the DB contents == the generated dataset (pool, members, thresholds, weights).
- `tests/test_database.py`: schema round-trip, dataset match, idempotence, reload stability, roster round-trip.

(Done 2026-11-28 — the schema above is also documented in the explainer page as
"The data layer", and tests/test_database.py is green on main.)

(2026-11-28 — CSVs eliminated: the generator emits the dataset in memory, the build tool
writes it straight to SQLite, and `data.py` is gone. Nothing reads or writes CSVs.)

---

## Phase 1 — Engine scale-up (the real blocker)

**1.1 Spatial + specialty-pruned precompute** (`engine/native/engine.cpp`)

The design that makes 6–10M providers fit: only **(county × specialty) pairs** reachable
from an entity are considered — county within R + county extent, and the cell's specialty
present in the entity. The bitset is local to the county's member bucket, not the full
member space. Two prunes stack:

- **Specialty prune (cell-level):** a cell whose specialty is not in the entity's
  specialty set is never iterated.
- **County-reach prune (cell-level):** a county whose extent is beyond R + county-extent
  of the entity is never iterated.
- **Per-provider prune (inside the loop):** only providers whose specialty matches the
  cell's specialty contribute. (Today's engine skips cells at the entity level but still
  iterates all providers of the entity inside a matching cell — parity passes because
  the synthetic pool has one specialty per entity; at national scale this would
  overcount coverage for mixed-specialty entities. The pruned build must filter per
  provider, not just per cell.)

Bitset is **local to the county's member bucket**: `entity × (county × specialty)` bitsets
over county-local member indices (~322 members/county → 6 words, not 122 KB).
Same scoring math, same C ABI — `engine_build`, `engine_score`, etc. signatures unchanged.

**Memory estimate at national scale:** ~100K entities × ~7 reachable (county × specialty)
pairs × 6 words ≈ **~35 MB** of bitsets (plus ~1–1.5 GB of DataFrames/DB for 6–10M providers).
Build: ~100K entities × ~4–5 pairs × ~40 providers × ~322 members ≈ **~5–13 B haversines**
~ 20–60 s single-threaded, ~5–15 s threaded (std::thread, MacBook 6C/12T). Both
build-once-and-cached, so this cost is paid once per dataset.

**1.2 Build-once cache** — the precompute produces a flat binary cache file
(`engine/cache/<fingerprint>.bin`, keyed on the DB fingerprint). Load = read a few hundred
MB, skip the build entirely on warm runs. This is what makes interactive re-optimization
viable at national scale.

**1.3 Parity + benchmark**

- Synthetic parity test vs. the pure-numpy reference stays (0.0005 target).
- New: `tests/test_national_scale.py` — synthetic national dataset (1M members,
  6–10M providers, ~3,100 counties), build-time/scoring-latency report.

**1.4 Keep the numpy reference.** It remains the parity reference (`scoring.py`); the native engine
is the only production scoring path.

---

## Phase 2 — National data + validation

**2.1 Synthetic national dataset (scale proof).** A generator (extending the existing
synthetic approach):
- **Members**: 1M stratified across ~3,100 counties — ~322/county on average —
  proportional to a strata (population-like weights; design decision: uniform vs.
  population-proportional).
- **Providers**: 6–10M stratified the same way — each county gets providers proportional
  to its stratum, with state/specialty skew to mimic real supply.
- **Entities**: rolled up from providers — ~70–100 providers per entity → ~60K–140K
  entities (target ~100K). Entity identity is a group-by, never a separate source.
- **Cells**: ~3,100 counties × ~11 specialties ≈ 30–35K cells; radii sampled per county.
- **Cells with zero members** are skippable at ingestion (they cannot be scored).

This proves the pipeline end-to-end before any real national data is wired in. Cheap to
regenerate, fully auditable. 6–10M provider rows are generated and loaded **directly
into SQLite** — the CSV would be ~1–2 GB. For real data, an in-memory/direct-SQLite
ingestion mode is needed (its format is an explicit decision — no CSV shortcut).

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
- **Explainer page** updated with a scale section + the merged data-layer section.

---

## Decision points (locked 2026-11-28)

1. **Target scale** — 1M members × 6–10M providers, both stratified nationally;
   ~100K entities from the provider roll-up; ~34K cells (full national).
2. **Data source** — synthetic national dataset first (proves scale, cheap); real data after the gate.
6. **Score** — unweighted mean of per-cell coverage percentages (Phase 2 gate, locked 2026-11-28).
7. **Stratification** — population-proportional across counties (Phase 2 gate, locked 2026-11-28).
3. **Web UI at national scale** — kept, with the Phase 3 caps (plan top-50, pool search/pagination).
4. **Roster** — lives in SQLite (`roster` table), not a CSV; and the app is built around
   the roster, not a network. **Full rename (done 2026-11-28):** the live selection is the
   roster — package, engine ABI, CLI output keys, web UI, and every doc use "roster"
   throughout. Health insurance providers keep a roster, then create networks from it;
   the app optimizes the roster. Future direction: optimize the shared roster collectively
   across N derived networks (per-network thresholds + objective functions, weighted sum) —
   extending into a new line of business is cheaper than contracting a totally new entity.
5. **Thresholds** — SQLite-only `cells` table. JSON is dropped entirely; existing JSON
   files are imported by `build_database.py` once, then retired.

**Roster direction (locked 2026-11-28):** the app optimizes the roster, not a single network.
Health insurance providers keep a roster and create networks from it; the future feature is a
collective optimizer that takes the shared roster and the N derived networks (each with its own
thresholds and objective function) and returns the roster that optimizes all of them — weighted
sum across networks. Motivation: extending into a new line of business is cheaper than contracting
a totally new entity. The current build is the groundwork — today's single-objective roster is
the base case of that future.

**Honesty checks — the unweighted mean.** The engine scores as a **mean of per-cell
coverage percentages** (equal weight per county × specialty cell). At 1M members, a
heavy county (e.g. 10K members) and a thin county (e.g. 20) count the same — this does
NOT equal national member access. Two options, decide at the Phase 2 gate:
(a) keep the unweighted mean (simplest, matches today's math — but the headline score
"99.88%" means something different at national scale), or
(b) population-weight the mean by members-in-county (a real national access metric; costs
one multiply per cell — trivial). Also decide the stratification weight: uniform across
counties (simplest; makes the unweighted mean meaningful) vs. population-proportional
(realistic; requires option (b) or it's misleading).

**Phase 2 gate decisions — LOCKED 2026-11-28 (user):**
- **Score: unweighted mean** — mean of per-cell coverage percentages, equal weight per
  cell (matches today's math). The headline score is a *per-cell* access metric, not a
  national member-weighted one; this is understood and accepted as the Phase 2 gate
  baseline.
- **Stratification: population-proportional** — members and providers allocated across
  counties proportional to a population-like stratum, not uniformly. Combined with
  unweighted scoring this is the accepted trade-off: the score weights cells equally
  even though counties differ in size. Flagged honestly here so the Phase 2 gate does
  not silently present it as a national access metric.

---

## Suggested order of operations

1. Phase 0.1–0.2 (schema + build tool) — build `data/roster.db` from the seeded synthetic generator.
2. Phase 1.1 (pruned engine) in parallel — this is the risky one; get its parity + benchmark green early.
3. Phase 0.3–0.4 (loader + CLI/web wiring) — the DB is the only data source.
4. Phase 0.5 (parity test) — the DB contents == the generated dataset; the engine parity test loads via the DB path.
5. Phase 2.1 (synthetic national proof) + 2.2 (gate) — all green before real data.
6. Phase 3 (UI/CLI caps + docs, explainer scale section) — then real data whenever it's sourced.

---

## Phase 4 — Real provider data (NPD ingest) — deferred 2026-11-29

**Status:** deferred — synthetic demo ships first; NPD ingest is the follow-up phase.

**Source:** CMS National Provider Directory (NPD) public-use files — `06-Practitioner.ndjson.zst`
(845MB compressed / 17.2GB uncompressed, ~10M records, zstd-compressed NDJSON). NPD is the
current, structured source used by AINPI (verified 2026-11-29 by peeking at the live files):

- Practitioner resource: NPI identifier, active status, name, physical + postal address
  (city/state/zip/country — NO coordinates, NO county, NO location reference), specialty
  (qualification taxonomy code + display), and verification flags:
  `cms-identity-verified`, `cms-medicare-enrollment`, `hhs-in-exclusion-list`,
  `cms-aligned-with-data-network`.
- Location resource: has `position.longitude/latitude` but no link to a Practitioner —
  cannot serve as the provider's coordinate source directly.
- PractitionerRole: only `active` + practitioner reference + messaging endpoint references —
  useless for geography/specialty. Endpoint: messaging endpoints — useless.

**Honest gaps to close:**
- No coordinates in Practitioner — the optimizer needs lat/lon → zip→centroid join
  (second, small dataset) is required for distance scoring.
- No county dimension — scope by state/city (or derive county from zip via a crosswalk).
- No member data — members stay synthetic in every real-data path.
- Streaming ingest required (zstd + line-by-line parse, filtered to target states), never
  a full-file pandas load; full ingest is 17GB and out of scope for this workstation.

**Verified 2026-11-29:** Location resource has `position.longitude/latitude` + address + managingOrganization.
Practitioner resource has NPI/active/name/address/qualification/flags. PractitionerRole has no specialty.

**Recommended scope (next phase):** filter to target states (Michigan first, then national via the
geography picker), drop `hhs-in-exclusion-list == true` providers (free exclusion filter),
zip→centroid geocode for coordinates, members stay synthetic. NPPES flat CSV is the alternative
(simpler but older, no verification flags); NPD is the current, structured source.

**Revisit when:** the synthetic geography-picker demo ships and the user wants real providers.
