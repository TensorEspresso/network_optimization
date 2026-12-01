# Roster Optimizer — The Consolidated Plan (single source)

**Date:** 2026-12-01 · **Status:** Phase 1 DONE and accepted. Data layer, Roster page and
Healthcare Universe page are solid on real national data. Next: Phase 2 (engine rearchitecture —
network-scoped adequacy + access), then Phase 3 (networks + collective optimizer).

This document is the ONLY plan. It merges and supersedes:
- `docs/PLAN.md` (2026-11-29 edition)
- `docs/PLAN_national_real_data.md` (2026-11-30 — merged here, file removed)
- `docs/PLAN_sqlite-national-scale.md` (superseded 2026-11-30, file removed from the tree; its
  Phase 0 was done and every later phase lives here — history in git at 6293d26)

Evidence docs (kept, not plans): `docs/ASSESSMENT_npd_qhp_data_layer.md` (measured NPD/QHP
facts, 2026-11-30), `docs/AUDIT.md`, `docs/network_report.md`. GPU R&D track (separate pillar):
`gpu/PROJECT_PLAN.md`.

---

## 1. The product model — LOCKED 2026-11-29

- **Roster:** payer-level master set of **contracted entities**; each entity carries a *set* of
  lines of business (`entities.lobs`, JSON). Shared across all networks of a payer.
- **Networks:** derived from the roster — geography × specialties × thresholds × objective ×
  target LOB(s). A network defines what "good" looks like for a (service class × region × LOB).
- **Optimizer:** roster-level collective optimization, suite-weighted. Actions: **add** (new
  contract), **extend** (amend an entity to a new LOB/network — cheaper, preferred at comparable
  marginal benefit), **remove**. Success = Σ over networks (weight × score) − costs.
  Per-network breakdowns are evidence, not the optimized quantity.
- **Healthcare Universe:** every entity the payer could contract under the current scope;
  Add-to-roster contracts it (tags `commercial` in this demo). LOBs are contract-level, not
  universe-level.
- **UI (sidebar):** Roster · Networks · Optimization · Healthcare Universe · Documentation —
  all built; they become network-scoped as the roster model lands (Phase 3).

---

## 2. Locked decisions

### 2.1 The roster model (locked 2026-11-29)
- Roster = payer-level master; entities carry a set of LOBs; extension economics are the
  optimizer's distinguishing feature; per-network breakdowns are evidence only.
- Built 2026-11-29: `entities.lobs` tags (schema v2), payer roster table, Roster/Networks/
  Optimization split, Healthcare Universe + Add-to-roster. Remaining: networks as derived
  objects + the collective optimizer (Phase 3).

### 2.2 Scale / national (locked 2026-11-28; sources updated 2026-11-30)
- **Target scale:** national — ~3,100 counties, ~1–2M members, millions of providers.
  The **data layer is national; the engine is geography-scoped** (dataset nationwide, the
  engine builds only the selected scope). "Running it all at once" is NOT required.
- **Score:** unweighted mean of per-cell coverage percentages (accepted trade-off —
  NOT a national access metric).
- **Thresholds:** SQLite-only `cells` table; no JSON.
- **Roster naming:** the live selection is the **roster**, everywhere.

### 2.3 Real data (2026-11-30, measured — see ASSESSMENT doc for evidence)
- **Universe:** CMS NPD bulk NDJSON, `https://directory.cms.gov/downloads/NN-Resource.ndjson.zst`:
  06-Practitioner **7,538,602** (all active), 07-PractitionerRole **11,192,937** (THE join
  table: 79.5% of roles carry `location[]` → exact site coords, 86.8% carry `organization` →
  entity grouping; only 46.4% of practitioners appear in any role), 02-Location **2,569,108**
  (has `position.lat/lon`), 01-Organization **2,074,486** (legal names). 04/05/08/09 are EMPTY
  stubs — the payer-network half is unpublished; LOBs remain our construct.
- **Membership:** CMS QHP Population Sample PY2025 — **2,166,060** points, 3,141 counties,
  51 states (source page: qhpcertification.cms.gov Network Adequacy). Doubles as the
  ZIP→centroid + ZIP→majority-county crosswalk for providers.
- **Thresholds:** healthcare-desert `requirements` (CMS/state-benchmarked radius by
  county-tier × NUCC specialty) × QHP `countyclass` per county → `cells` for every county.
- **Data-layer decisions (owner, 2026-11-30):** entity tail **org+solo**; specialty set
  **8 benchmarked** (family med, internal med, peds, OB/GYN, cardiology, orthopedics,
  neurology, psychiatry); ZIP-centroid fallback **yes** with `location_confidence` flag;
  the real-data roster starts **empty** (contract via the Universe Add button).

### 2.4 Engine nomenclature (LOCKED 2026-12-01) — normative in code, UI and docs
Resolves an existing collision: the UI and `networks.weights` already called coverage *adequacy*
(22 sites) while engine/Python called the same thing *access* (7+8+5+20 sites).

**One native library, four responsibilities, one optimizer above it.** The sub-names are sections,
not separate engines — "engine" is already overloaded three ways in this repo (`libengine`, the
`NativeEngine` wrapper class, and the GPU track's prose), and the GPU track stays its own pillar.

```
libengine
├── geometry      metric + member buckets + provider reach enumeration. No roster state, no
│                 materialized member×provider matrix.
└── scoring       turns a roster projection into numbers
    ├── adequacy    pass/fail radius test          → adequacy_score
    ├── access      graded nearest-provider dist   → access_score
    └── objective   weights + normalization + metric/cost terms → weighted_score

optimizer (search.py) — searches, does not evaluate. Not part of scoring.
```

| Canonical name | Means | Symbol / key | Bound it uses |
|---|---|---|---|
| **geometry** | the metric and the spatial index | `dist(p,m)`, chord² test | — |
| **adequacy** | binary coverage of a cell's members | `adequacy_score` | **adequacy_reach** (derived) |
| **access** | graded proximity of nearest provider | `access_score`, `access_score_norm` | **access_clamp** (chosen) |
| **objective** | the combination function | `weighted_score`, `networks.weights` | suite_weight |
| **optimizer** | add/drop/swap search | `RosterOptimizer` | time_budget, patience |

UI labels: **Adequacy**, **Access**, **Weighted**. Stored weights key for coverage stays
`adequacy`; the proximity key becomes `access` (migration reads the legacy `distance` key).

**Deprecated — do not reintroduce:** *distance score* (was access), *access* for coverage (was the
old misuse), *distance engine* as a peer of adequacy/access (geometry is a layer below scoring, and
materialized distances are access's cache), *max_distance* (splits into `access_clamp` and a
distinct `no_access` sentinel), *reach bound / cap D* in prose.

- **geometry** — the metric and the index. Haversine R = 3958.8 mi today; a squared-chord
  comparison replaces the pass/fail test (decision-equivalent, and with per-member sin/cos
  precomputed the per-pair test is a dot product — no trig per pair).
  Owns member buckets and provider→bucket reach enumeration. Distances are materialized only
  inside **access**, as its own cache, bounded by adequacy_reach / access_clamp.
- **adequacy** — binary. A member of cell (county, specialty) is adequately covered if some
  in-roster provider of that specialty is within `cells.radius_mi`.
  `adequacy = 100 × (1/|cells|) · Σ_c covered_c / members_c` — unweighted mean over the network's
  member-bearing cells. Verified invariant: `cells` and `members` cover the same **3,142**
  `(state,county)` pairs, so `cell_count == scored_cell_count`; assert it, don't rely on it.
- **access** — graded. `raw = (1/|cells|) · Σ_c (1/members_c) · Σ_m m1n(m, specialty(c))`, then
  normalized per network against its best/worst singleton roster (closer = higher). Neither score
  is member-count weighted (accepted trade-off, §2.2).
- **adequacy_reach** = `radius_mi(c) + ρ` (ρ = member extent of the bucket). A *derived* discard
  radius; exact by the triangle inequality — nothing outside it can flip a covered bit.
  Measured 2026-12-01: MI county ρ median **20.3 mi** (13.9–48.3); a provider's reachable counties
  average **10.0 of 83** → **8.3× fewer entity×cell pairs** than today's entity×all-cells scan.
- **access_clamp** = D. *Chosen* per network, default `k × max(radius_mi)`, k ≥ 1 — never clamp a
  distance that still counts as adequate. Replaces the scanned `max_distance` (a P×M haversine
  scan for one scalar: 415M pairs SE-MI, 1.4B MI) and bounds the access cache. Dataset radii run
  **10–60 mi** (cardiology 15–45, neurology/psychiatry 25–60).
- **Scoping rule:** *cells and members are scoped by geography; providers are scoped by reach.*
  `selection.py` filters the provider pool by county today, dropping providers that can cover:
  cell (Wayne, cardiology) sees 371 in-county cardiologists but **1,135** within adequacy_reach
  (r=45, ρ=21.6); Alger cardiology: 0 in-county, 14 in reach; SE-Michigan has 11,344 in-county
  providers and **4,371 more within ~21 mi**. The engine already ignores provider county
  (`fast_engine.py:169`) — the stripping happens upstream.

### 2.5 App shape (LOCKED 2026-12-01) — the public vocabulary
This is the level we speak at in the UI, prose and planning. §2.4's geometry/adequacy/access/
objective split is the engine-internal register and stays internal.

```
App: Roster Optimizer
├── Sections   Roster · Networks · Optimization · Healthcare Universe · Documentation
├── Data layer SQLite: CMS NPD (entities, providers) · QHP (members) ·
│              derived threshold cells · app state (roster, runs, networks)
├── Scoring Engine     Adequacy Score · Access Score → Weighted Score
└── Optimization Engine  greedy local search; evaluates through the Scoring Engine
```

- **Adequacy Score** — mean of per-cell coverage percentages.
- **Access Score** — mean over cells of (mean over that county's members of the minimum distance
  to a roster provider of that specialty), normalized 0–100 within the network (closer = higher).
- **Weighted Score** — `w₁·adequacy + w₂·access` (both stored networks: 0.7 / 0.3). This is the
  number the Optimization Engine ascends; the two component scores alone are not an objective.
- **Optimization Engine** — one search space, not two. **The Universe in scope is the search space;
  the Roster is the incumbent point inside it** (`roster.entity_id REFERENCES entities(id)` — the
  roster is a subset of the Universe by schema, not a separate pool). Moves: **add** from
  `outside_entities = universe − roster` (`search.py:112`), **drop** from the incumbent, **swap** =
  one of each (currently disabled — `engine_remove` triggers a full recompute; see 2.2/2.3).
  `aside` entities are in the Universe but excluded from the move set. Ascent only — there is no
  descent until cost terms exist (3.2). Shipped default is `first_improvement`, not `steepest`.
- **LOB status (measured 2026-12-01):** the Scoring Engine and Optimization Engine are **LOB-blind**
  — zero `lob` references in `search.py`, `fast_engine.py`, `selection.py` or `engine.cpp`.
  `entities.lobs` (JSON) is consulted only by the Networks page overlap calc (`web_app.py:102–118`).
  So "expand an existing roster member into another LOB" is not yet expressible as a move: it needs
  LOB visible to the engine, per-network scoring views (2.6), and cost terms (3.2). Both current
  roster entities carry `lobs = ["commercial"]` only.

---

## 3. Current state (2026-11-30, end of day)

**Built & verified:** real data layer (`data/roster_real.db`, schema v3, national); CLI + web UI
serving it on the real DB; native C++ bitset engine (only scoring path); geography picker +
selection panel; payer roster (LOB pill editor, **add + remove round-trips verified** against the
payer table, live engine and roll-ups) ; Healthcare Universe (un-scoped national search, state →
county cascade, Add/Remove in place). Synthetic layouts stay as parity fixtures (20 tests +
native parity PASS).

**Post-Phase-1 UI iteration (2026-11-30, owner-driven, verified):**

| Change | Semantics |
|---|---|
| Universe un-scoped (owner decision) | Search/filter ALL 261,965 entities from any scope; engine/scoring stays geography-scoped. Rows outside the scope carry `out_of_scope` + no Δ (they score once a geography covers them). |
| State filter + county cascade | State select narrows the county typeahead via server-provided `counties_by_state`. With filters active, counts / sort order / county lists are computed **over the matching providers**, not the entity's national footprint. |
| Roster provider counts | "X of Y" = providers here (current scope) · total everywhere — resolves the 713-vs-3 confusion. |
| Remove from roster | `POST /api/remove_roster`; Remove buttons on both the Roster table and Universe rows (badge flips via re-fetch). DB row + live engine + roll-ups stay consistent. |
| Action latency | Add/Remove return in ~0.8–0.9 s — the POST response IS the full state (no re-fetch). The optimizer preview is debounced (700 ms) and client-serialized: bursts coalesce into one run. |

**Measured timings (real DB, native engine, se-michigan unless noted):** app ready ~100 s after
launch; full-michigan engine build **4m07s** (one-off per scope — Phase 2's target); optimizer
preview **4.2 s**; `/api/state` **0.6 s** (2,000 candidate delta evals per call). Universe search
stays sub-second national (SQLite-direct). Serving: single instance, LAN-bound (`0.0.0.0:8797`).

**Not built:** engine prune + cache (Phase 2), networks as derived objects + the collective
roster optimizer (Phase 3).

**Open decision (owner):** Add contracts a single org-NPI record; NPD carries ~700 same-named
"ABILITY NETWORK" org records (site-level org NPIs). Should Add merge the whole same-name family?
Pending — it defines entity identity for Phase 3.

---

## 4. Phases

### Phase 1 — REAL DATA LAYER + conform Roster/Universe — **DONE 2026-11-30**

Result: `data/roster_real.db` (242 MB, built in 15 min) — providers 837,621 (the 8 benchmark
specialties; 80% exact site coords, 20% ZIP-centroid fallback), entities 264,731
(107,295 orgs + 157,436 solos), members 2,166,060 (QHP exact), cells 25,136, roster starts empty.
Specialty mapping corrected to real NUCC semantics (see ASSESSMENT §4 — the desert project's
NUCC column was wrong). UI conformance live: `/api/universe` server-side search/filter/pagination,
capped `state_json`, SQL-light roll-ups. Acceptance verified at michigan scope (4m build,
cardiology×washtenaw search, real entity adds move the score).

**1.1 `tools/build_real_database.py`** — streaming NPD+QHP ingest → `data/roster_real.db`
(schema v3, additive columns: `entities.npi_org`, `entities.kind` ('org'|'solo'),
`providers.npi`, `providers.location_confidence` ('site'|'zip_centroid');
weights effectiveness/efficiency → 0; distance keeps a real value; access = remainder):

```
fetch 01/02/06/07 + QHP csv → data/sources/ (sha256 pin; fingerprint → build_info)
QHP csv     → members (2,166,060) + staging_zip5 (centroid, majority county, countyclass)
07 roles    → staging_role (practitioner, org, loc_ids)              [streamed zstd/JSON]
02 location → staging_location (lat, lon, state, zip5)               [streamed]
06 pract.   → staging_practitioner (NUCC-filtered quals; drop hhs-in-exclusion)  [streamed]
assembly (SQL joins) →
   coords  = first role location with position  → 'site' (~40%)
             else zip5 centroid                 → 'zip_centroid' (~60%)
   county  = zip5 majority county (works for both)
   specialty = primary NUCC code mapped to the 8 (filter ^[0-9]{6}[A-Z0-9]{4}X$;
               mirror families from npi-web-pilot/mirror_families.json)
   entity  = org NPI (name via 01-Organization) else solo
cells     → every member county × 8 specialties: countyclass tier × requirements radius
weights   → effectiveness 0 · efficiency 0 · distance 0.3 · access remainder
```

Never pandas over the big files. Budget: national build **target < 45 min**, DB ~2–2.5 GB
(providers ~7.53M · entities ~7.5M org+solo · members 2.17M · cells ~30–35K).

**1.2 Gates:** providers = 7,538,602 − 7,715 exclusions (±1%); members exact
(2,166,060 · 3,141 counties · 51 states); 100% providers placed with valid coords (site/centroid
split reported); county coverage ≈100% (orphan ZIPs counted); cells complete per member county ×
8 specialties; roster add/remove round-trip green.

**1.3 Conform Roster + Healthcare Universe to the real DB (testable through the app):**
- Server-side **pagination + search** on the Universe and Roster tables (name / specialty /
  county) — tables now hold millions of rows; no full-pool Python renders.
- Roll-up cards via SQL aggregates (`COUNT`/`GROUP BY`).
- Geography picker keeps its shape: on `--db data/roster_real.db`, `michigan` = 83 real
  counties, `se-michigan` = real Wayne/Oakland/Macomb; `national` enables after Phase 2.
- Add-to-roster unchanged semantically (tag `commercial`, mirror into the live roster), but
  entity lookups become server-side.
- Status bar row counts (providers · members · cells · score).

**1.4 Acceptance (the foundation test):** web app on `roster_real.db` (michigan scope),
search the real universe (e.g. cardiology in Washtenaw), **Add real entities through the UI**,
watch them appear in Roster with LOB badges; the roster starts empty and grows through the app.

**Measured cost (better than the estimates):** scope engine builds are one-off per scope —
SE-Michigan ready ~100 s, full Michigan **4m07s** (vs the 25–35 min feared), michigan search/Add/
remove interactive after that. Add/remove themselves never rebuild; only scope/selection changes
do. Phase 2's prune + cache makes even the build instant.

### Phase 2 — Engine rearchitecture: network-scoped adequacy + access (started 2026-12-01)
*Motivation (measured 2026-11-30/12-01):* the current layout is **O(entities × members)**.
`entity_member_dist` is 4.5 GB resident at Michigan scale, 4.5 PB national; `entity_cell_mask` is
46.7 GB virtual at MI (alive only because untouched pages stay zero-filled). Scope switches:
SE-MI ~100 s, Michigan 4m07s. Optimizer preview 4.2 s at SE-MI; one greedy round at MI scale
(10,451 candidates × roster × 664 cells × 842 words) is hours. `enable_swaps=False` is not a
preference — `_eval_swap` is remove+add per pair and `engine_remove` (`engine.cpp:616`) runs a
full distance recompute.
*Structural change:* **scope comes from networks**, not from the geography picker. The `networks`
row (states, counties, specialties, lobs, weights, radius_mode/radius_mi, suite_weight) already is
a scope spec; the picker becomes a wrapper that builds an ad-hoc one. "National" stops being one
giant scope and becomes many networks. Nomenclature per §2.4 — geometry (substrate) under scoring
(adequacy / access / objective), optimizer above it.

- **2.0 Measure first.** Phase timers inside the build + a C++ bench binary →
  `engine/bench/baseline_<date>.txt` (same discipline as `gpu/bench/`). Every number below is
  judged against it; the estimates here are arithmetic from pair counts, not measurement.
- **2.1 Scope spec + locality.** Canonical `NetworkSpec` → cells, members, provider-in-reach sets.
  First fix the duplicate representations in the `networks` row (`state` vs `states`,
  `radius_mode`/`radius_mi` vs `radii`) and the `"mi:wayne"` → bare-county mapping — a scope hash
  is only safe once one spelling of each field is authoritative. Then county-local bitsets
  (MI masks 46.7 GB → ~150 MB), adequacy_reach prune, squared-chord pass/fail test. C ABI unchanged.
- **2.2 Adequacy incremental.** Per-cell roster union + `uint8` refcounts per (cell, member-in-
  bucket) = 8×M bytes (431 KB at MI, 17 MB national). Score → cached counts; candidate gain →
  `Σ_c popcount(cand_c & ~union_c)`. Remove stops triggering a global recompute.
- **2.3 Access engine proper.** `m1n` updated incrementally on add; on remove, recompute only the
  (member, specialty) pairs the removed entity owned. Distance cache becomes network-local,
  `uint16`, clamped at access_clamp; a no-access sentinel distinct from worst access; normalization
  per network. Delete the P×M `max_distance` scan.
- **2.4 Providers by reach, not county** (§2.4 scoping rule). Land behind a flag; show the score
  move on networks 7 and 8 before it becomes the default.
- **2.5 Cache + retrigger semantics.** `engine/cache/<build_fingerprint>-<scope_hash>.bin`, mmap on
  load, atomic write. Roster add/remove → incremental state only. Network edit (add county /
  specialty) → append those cells. Radii or fingerprint change → rebuild. Roster state is never in
  the cache (replayed as an add-list).
- **2.6 Networks as views over one build.** Not one engine per network: networks 7 and 8 differ
  180× in cells (4 vs 736), and real suites overlap geographically. Shared build + per-network
  view state (its cells' union/refcounts); the flat C ABI survives as an ad-hoc single network.
- **2.7 Optimizer.** Lazy greedy with cached marginal gains + upper-bound prefilter; swaps ranked
  by `gain(out) − loss(in)`, evaluated exactly only for the top-K pairs. Fix `search.py:149`
  (pandas filter + concat per add is quadratic in pool size).
- **2.8 Gates.** Parity vs the numpy oracle at declared tolerances (≤0.01 pt adequacy,
  ≤0.01 mi access); `tests/test_network_scale.py` on network 7 (4 cells) and network 8 (736 cells);
  warm scope switch < 1 s; SE-MI build ≤ 15 s and MI ≤ 60 s single-threaded (threading is 2.9);
  reach-pool flag ON changes no adequacy result that county-scoping got right, only adds coverage.

*Findings to carry:* two SE-MI providers disagree with their own coordinates — id 475356 tagged
`oakland` at 40.42/−111.89 (Utah) and id 389025 tagged `wayne` at 18.21/−67.15 (Puerto Rico), both
`location_confidence='site'`, so coords came from a real NPD role location while county came from
ZIP-majority → the builder needs a county-vs-coords check. And `max_distance` currently conflates
"no provider of this specialty exists" with "provider is absurdly far"; the §2.4 vocabulary forces
them apart.

### Phase 3 — The roster model (the product direction)
- 3.1 Networks are already stored (`networks` table — fixtures 7 and 8); Phase 2.1 gives them a
  canonical scope spec and Phase 2.6 per-network view state. What remains: the UI makes
  Roster/Optimization network-scoped and each network derives its roster by LOB.
- 3.2 Roster-level collective optimizer: add / extend / remove with extension economics
  (suite-weighted gain vs marginal cost; prefer extension).
- 3.3 Networks view = real network list; Roster/Optimization become network-scoped.

### Phase 4 — Real-data operations
- Quarterly NPD re-fetch (last updated 2026-11-03) + PY2026 QHP when published; fingerprint
  invalidates the engine cache.
- Org alias dedup (provider-groups Stage 2–3 techniques); revisit LOB truth if CMS publishes the
  payer-network half (04/05/08/09).
- Optional: multi-specialty provider rows (one row per NPI in v1); effectiveness/efficiency stay
  0 until a claims source exists.

### GPU R&D track — separate pillar (do NOT conflate)
`gpu/PROJECT_PLAN.md` (MacBook control plane / Office 5090 inference / Basement 4080 Super CUDA),
rules in `gpu/AGENTS.md`. Relevant at Phase 2/3 scale; its own parity gates. Not part of this
plan's CPU engine work.

---

## 5. Order of operations (updated 2026-12-01)

1. **Phase 1 — real DB (1.1–1.2) + conform Roster/Universe (1.3–1.4)** — the foundation;
   test adds through the app
2. **Phase 2 — engine rearchitecture** (§2.4 nomenclature, 2.0–2.8): networks define scope;
   geometry substrate + adequacy/access/objective scoring; locality-first bitsets + incremental
   state + cache. National becomes many networks rather than one scope.
3. Phase 3 (networks as the optimizer's objective — `Σ w×score − costs`) — the product direction;
   it sits directly on Phase 2's per-cell union/refcount layout, so it is designed in 2.6.
4. Phase 4 (refresh + dedup) as ops

The synthetic layouts stay as test fixtures (parity tests keep running on `se_michigan`);
real data lives in the separate file `data/roster_real.db`.

---

## 6. Historical records (kept verbatim, not rewritten)

- `docs/AUDIT.md` (2026-05-27) — pre-refactor audit; most findings since fixed. Record.
- `docs/network_report.md` (2026-06-01) — the June 2026 result report. Historical.
- `docs/PLAN.md` (May-2026 and Nov-29 editions) — superseded by this document; preserved in git.
- `docs/PLAN_sqlite-national-scale.md` — removed from the tree 2026-11-30 (Phase 0 done, later
  phases folded here); full text in git at 6293d26.
- `docs/PLAN_national_real_data.md` (2026-11-30) — merged into this document; file removed.
- `docs/ASSESSMENT_npd_qhp_data_layer.md` — evidence/measurement reference (not a plan).
- `AGENTS.md` — agent-facing commands/architecture; refreshed at the end of each session.
- `src/roster_optimizer/explainer.html` + `tools/build_explainer.py` — **retired 2026-12-01**: the
  standalone explainer duplicated the in-app Documentation sub-tabs and had gone stale — it describes
  the synthetic dataset as the data layer (9 "synthetic" mentions, zero references to
  `roster_real.db` or any real row count) and predates the LOB/roster model. `/docs` now 302s to
  `/#docs`. Full text in git at `82304c6`.
- **Engine nomenclature locked 2026-12-01** (owner): coverage-scoring was called *access* in the
  engine/Python and *adequacy* in the UI + `networks.weights`. Locked as **adequacy** (pass/fail
  radius test) and **access** (graded mean nearest-provider distance) under **scoring**, with
  **geometry** as the shared substrate below it and **objective** as the combiner; bounds are
  **adequacy_reach** (derived) and **access_clamp** (chosen). Sub-names are sections of one
  `libengine`, not separate engines. Supersedes "distance score" and the
  distance-engine/optimization-engine phrasing. Code rename (~90 sites) lands with Phase 2.1.

---

## 7. What the UI shows today (2026-11-30)

Left sidebar (five sections, §1). **Roster** (default): payer-level master — roll-up cards +
entity table with LOB badges + inline LOB pill editor (`POST /api/set_lobs`), "X of Y" provider
counts (here · total), and **Remove** per row. **Networks**: network definition — geography picker
+ county checkbox grid + specialty pills + radius override. **Optimization**: headline cards +
objectives panel + roster & recommendations (add/remove/set-aside, Δ-vs-current) + optimize/clear/
undo + recommended plan (debounced auto-preview + explicit run) + status log. **Healthcare
Universe**: the whole national universe (un-scoped) — name/state/specialty/county filters with
state→county cascade, roll-up, Add/Remove per row, `out_of_scope` marking; no LOBs by design.
**Documentation**: in-app sub-tabs — **Hardware Stack** (topology, the three machines, measured timings, as-of stamp) and **Data Layer** (source pins → builder → schema with real counts). Deep-link with `/#docs`; `/docs` 302s there (the standalone `explainer.html` was retired 2026-12-01). Phase 3 makes Roster/Optimization network-scoped — the
structure above is already what that rides on.
