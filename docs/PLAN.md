# Roster Optimizer — The Consolidated Plan (single source)

**Date:** 2026-11-30 (evening) · **Status:** Phase 1 DONE and accepted. Data layer, Roster page and
Healthcare Universe page are solid on real national data. Next: Phase 2 (engine prune + cache),
then Phase 3 (networks + collective optimizer).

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

### Phase 2 — Engine scale-up (interactive scores at real scopes + unlock national)
*Motivation measured 2026-11-30: real-DB scope switches cost minutes (MI 4m07s), optimizer
preview 4.2 s at SE-MI and grows with the pool; goal = warm load under a second, any scope.*
- 2.1 Spatial + specialty-pruned bitsets in `engine/native/engine.cpp`: county-reach prune,
  per-provider specialty filter (today entity-level only), county-bucketed bitsets; C ABI unchanged.
- 2.2 Build-once cache `engine/cache/<fingerprint>.bin` keyed on dataset fingerprint + scope +
  radii — warm loads instant; scope/radius/metric changes invalidate.
- 2.3 Parity + benchmark (`tests/test_national_scale.py`); enable `national` scope on the real DB.

### Phase 3 — The roster model (the product direction)
- 3.1 Networks as stored derived definitions (geography × specialties × thresholds × objective ×
  target LOBs); each derives its pool from the roster by LOB.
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

## 5. Order of operations (updated 2026-11-30)

1. **Phase 1 — real DB (1.1–1.2) + conform Roster/Universe (1.3–1.4)** — the foundation;
   test adds through the app
2. Phase 2.1–2.2 (engine prune + cache) — scores become instant at any real scope
3. Phase 3 (networks + collective optimizer) — the product direction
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
