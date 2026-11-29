# Roster Optimizer — Consolidated Plan

**Date:** November 29, 2026 · **Status:** Phase 0 done; roster model built through the payer-master roster page + split views + Healthcare Universe (2026-11-29). Roster → networks → collective optimizer is the locked product direction.

This document consolidates and supersedes the earlier plans:
- `docs/PLAN_sqlite-national-scale.md` (superseded — its Phase 0 done, Phases 1–3 folded in below)
- `docs/PLAN.md` (May 2026 — historical, replaced by this document)

Historical records (kept, not rewritten): `docs/AUDIT.md`, `docs/network_report.md` —
see *Historical records* below. GPU R&D track (separate pillar): `gpu/PROJECT_PLAN.md`.

---

## 1. The product model — LOCKED 2026-11-29

### 1.1 The roster
Payer-level master set of **contracted entities**. Each entity can be contracted for
**multiple lines of business** (LOBs) — a tag is a *set* (e.g. commercial + medicare +
a regional commercial), not a single value. The roster is shared across all networks of a payer.

### 1.2 Networks — derived from the roster
A network is: **geography × specialties × thresholds × objective × target LOB(s)**.
It is a derived view over the roster — filter entities by LOB membership (+ geography
eligibility), score the subset. A network defines what "good" looks like for that
(service class × region × line of business) — coverage, thresholds, objective function.

### 1.3 The optimizer — roster-level collective optimizer
Changes to the roster **reverberate across the suite**, so the optimizer optimizes at the
**roster level**, not per network. Its actions are:

- **Add an entity** (new contract — higher marginal cost)
- **Extend an entity** to a new LOB or to an existing LOB in a new network (an amendment —
  cheaper; often structurally easier than a new contract)
- **Remove** an entity (when the marginal benefit is negative)

Each candidate action is priced: **suite-weighted score gain − marginal cost**
(new contract vs amendment). Where marginal benefit is comparable, the optimizer **prefers
the extension**. Extensions are the structurally cheaper move and the optimizer should
capture that.

Success metric = **Σ over networks of (network weight × score)** − costs.
Per-network objectives are evidence (breakdowns), not the optimized quantity.

### 1.4 Healthcare Universe
The ecosystem umbrella: all payers × LOBs × networks. Built (2026-11-29) as the
available-entity universe — every entity the payer could contract, under the current
demo scope — as a read-only roll-up + table with an **Add** button per row. There are
no LOBs on this page by design (LOBs are contract-level; they live on the roster).
Adding an entity contracts it to the payer roster (tags it `commercial`, the one LOB
this demo serves) and mirrors it into the live working roster. The ecosystem umbrella
(all payers × LOBs × networks) is still Phase 5 — the universe page is the first
concrete piece.

### 1.5 The UI (sidebar)
Left sidebar, five sections — **Roster** (default — payer-level master) · **Networks**
(network definition — geography picker + counties × specialties × radius selection) ·
**Optimization** (headline cards + objectives + roster & recommendations + plan) ·
**Healthcare Universe** (full available universe + Add-to-roster) · **Documentation**.
All five are built. They become **network-scoped** as the model lands (Phase 5): each
network is a definition plus its derived entity selection.

---

## 2. Locked decisions

### 2.1 The roster model (locked 2026-11-29, this session)
- **Roster:** payer-level master set; entities carry a **set of LOBs**.
- **Optimization:** roster-level collective optimizer — suite-weighted objective.
- **Extension economics:** two action types (new contract vs extension); extension
  preferred when marginal benefit is comparable; the extension rule is the optimizer's
  distinguishing feature.
- **Per-network breakdowns are evidence**, not the optimized quantity.
- **Built 2026-11-29:** the roster table is the payer's contracted set (LOB tags in
  `entities.lobs`); the Roster page renders it (roll-up + entity table with LOB badges);
  split the UI into Roster / Networks / Optimization; the Healthcare Universe page lets
  the user contract new entities into the roster. Remaining: LOBs-as-network-derivation
  (Phase 5.2) and the collective optimizer (Phase 5.3).

### 2.2 Scale / national (locked 2026-11-28)
- **Target scale:** 1M members × 6–10M providers, stratified ~3,100 counties, ~50–150K entities.
- **Data source:** synthetic national dataset first (proves scale, cheap); real data after the gate.
- **Score:** unweighted mean of per-cell coverage percentages (accepted trade-off — NOT a national access metric).
- **Stratification:** population-proportional across counties (combined with unweighted scoring — flagged honestly).
- **Thresholds:** SQLite-only `cells` table; no JSON.
- **Roster naming:** the live selection is the **roster**, everywhere — package, engine
  ABI, CLI keys, web UI, every doc.

### 2.3 NPD real data (deferred 2026-11-29)
NPD Practitioner streaming ingest — see Phase 4. Kept synthetic in the meantime.

---

## 3. Current state (2026-11-29)

**Built and verified (20 tests, `git log` on main):**
- CLI + web UI (`--web`), native C++ bitset engine (only production scoring path)
- SQLite data layer (8 tables) + `--db` flag; synthetic nationwide dataset as dev precursor
- **Geography picker**: SE-Michigan (3 counties) / Michigan (22 counties, default) / Nationwide (disabled — Phase 1 pending)
- **Selection panel**: counties × specialties × dataset-radii-or-global-radius-override — pure filter over (pool, members, thresholds); engine rebuilds over the narrowed dataset; roster + set-asides carried over
- **Payer roster (Phase 5.5)**: `entities.lobs` JSON set tags (schema v2); the roster table (session `default`) is the payer's contracted set; the Roster page renders it (roll-up + LOB badges); `load_payer_roster` + `build_database.py --lobs`
- **Split views**: Roster (payer master) / Networks (definition — geography + selection) / Optimization (cards + objectives + roster & recommendations + plan)
- **Healthcare Universe**: the full available entity set under the current demo scope — roll-up + table + **Add** button per row (contracts to the roster, tags `commercial`); distinct from the contracted roster; no LOBs by design
- **Sidebar navigation**: Roster · Networks · Optimization · Healthcare Universe · Documentation
- Nationwide synthetic dataset built: **140,583 providers · 14,000 entities · 80,000 members · 222 counties · 12 states · 2,442 cells** (default run)

**Built — roster model partial:** LOB tags + payer-level roster + split views + universe
page + Add-to-roster (Phase 5.1/5.5 done; 5.4 partial — Networks is the definition
view, but networks are not yet derived objects tied to a definition).

**Not built — in order of value:**
1. **The roster model** — networks as derived definitions (Phase 5.2), roster-level collective optimizer (add/extend/remove, extension economics — Phase 5.3), Networks + Optimization become network-scoped (Phase 5.4)
2. **National scale** — engine prune + cache (Phase 1); 1M-member run (Phase 2)
3. Real NPD ingest (Phase 4 — deferred)

---

## 4. Phases

### Phase 0 — SQLite storage layer — DONE 2026-11-28
Schema (`entities`, `providers`, `members`, `cells`, `weights`, `roster`, `runs`, `build_info`),
build tool (`tools/build_database.py`, fingerprinting), loader (`database.py`), wiring (CLI/web `--db`),
parity tests. Folds in from the old plan; done.

### Phase 1 — Engine scale-up (the real blocker for national)
**1.1 Spatial + specialty-pruned precompute** (`engine/native/engine.cpp`):
- County-reach prune: skip counties beyond R + extent (cheap extent checks, no distance matrix)
- Specialty prune: skip cells whose specialty isn't in the entity's set (cell-level) AND filter
  per provider (today filters only at entity level — wrong for mixed-specialty entities)
- Local county-bucketed bitsets over ~322 members/county (~6 words, not 122 KB)
- Keep the C ABI (`engine_build` / `engine_score` / etc.) unchanged
- Expected: ~100K entities × ~7 pairs × ~40 providers × ~322 members ≈ 5–13B haversines, ~20–60 s
  single-threaded; ~35 MB bitsets vs ~426 TB today
**1.2 Build-once cache**: flat binary cache `engine/cache/<fingerprint>.bin`, keyed on dataset
fingerprint + scope + radii; warm runs skip the build. This is "build once, store" — the UI loads
instantly; scope/radius/metric changes invalidate.
**1.3 Parity + benchmark**: `tests/test_national_scale.py` (1M members, 6–10M providers) — build
time, scoring latency, memory budget; synthetic parity vs numpy reference (0.0005 target).

### Phase 2 — National data + validation gate
- 2.1 Synthetic national dataset: ~1M members (~322/county), 6–10M providers, ~50–150K entities,
  ~30–35K cells, radii sampled per county, population-proportional stratification, zero-member cells skipped.
- 2.2 Validation gate (must pass before real data): row counts, no invalid coords, roll-up dedup sane;
  engine + app < 4 GB; scoring < ~5 ms/candidate; full optimize < 60 s; plan renders < 500 ms.
- 2.3 Real data decision — deferred on purpose (sourcing + target population are the owner's call).

### Phase 3 — UI/CLI at scale
- Web: plan table capped at ~50 rows (show more/fewer); pool table search + pagination (top 100); status bar (providers · members · cells · score).
- CLI: summary prints DB row counts.
- Explainer page: scale section + merged data-layer section.

### Phase 5 — The roster model (LOCKED — the real product direction)
**5.1 LOB tags in the synthetic generator**: entities get a **set** of LOBs (commercial /
medicare / regional commercial / …). Multi-LOB entities are a first-class case (an entity
contracted for {commercial, medicare}).
**5.2 Networks as derived definitions**: a new `networks` concept — geography × specialties ×
thresholds × objective × target LOB(s) — stored (SQLite), each network deriving its candidate
pool from the roster (filter by LOB).
**5.3 Roster-level collective optimizer** (the engine-level work):
- Actions: add (new contract) / extend (amend an entity's LOB set, adding a LOB) / remove
- Marginal economics: suite-weighted score gain ÷ marginal cost; **prefer extension** when
  marginal benefit is comparable — the distinguishing rule
- Success metric: weighted sum of per-network scores − costs; per-network breakdowns as evidence
**5.4 Networks view in the sidebar**: the Networks section becomes a real list of the payer's
networks — each one shows its objective, the derived selection, and how a proposed roster change
reverberates. The Roster/Optimization views become network-scoped as this lands.
**5.5 Roster view: payer-level master** — the roster becomes the payer-level object (all
contracted entities with their LOB sets); the per-network selection is a derived view.

### Phase 4 — Real provider data (NPD ingest) — DEFERRED 2026-11-29
Source: CMS NPD `06-Practitioner.ndjson.zst` (~845 MB compressed / ~17.2 GB uncompressed,
~10M records). Practitioner has NPI / active / name / address (city/state/zip — NO county,
NO coordinates) / specialty / flags (`cms-identity-verified`, `cms-medicare-enrollment`,
`hhs-in-exclusion-list`, `cms-aligned-with-data-network`). Location has lat/lon but no
Practitioner link (can't be the coordinate source directly). PractitionerRole/Endpoint are
useless for geography. Streaming ingest (zstd + line-by-line parse, filtered to target states),
never a full-file pandas load. Plan: Michigan first, then national via the geography picker;
drop `hhs-in-exclusion-list == true` (free exclusion filter); zip→centroid geocode for
coordinates; members stay synthetic. NPPES flat CSV is the alternative (older, no flags).
Revisit when the synthetic roster-model demo ships and you want real providers.

### GPU R&D track — separate pillar (do NOT conflate)
`gpu/PROJECT_PLAN.md` (three-node design: MacBook control plane / Office 5090 inference /
Basement 4080 Super CUDA). CPU here is Phase 1; the GPU engine is an R&D track with its own
parity gates. Not part of this plan's engine-scale work.

---

## 5. Suggested order of operations

1. Phase 1.1–1.2 (engine prune + cache) — the hard blocker; parity + benchmark green early
2. Phase 2.1–2.2 (synthetic national scale + gate) — before any real data
3. Phase 5.1–5.3 (LOB tags → networks → collective optimizer) — the real product direction
4. Phase 5.4–5.5 (Networks view + payer-level roster) — UI at scale
5. Phase 4 (NPD) when you want real providers

---

## 6. Historical records (kept verbatim, not rewritten)

- **`docs/AUDIT.md`** (2026-05-27) — pre-refactor audit. Most findings fixed since
  (incremental evaluation → native engine, O(n²) cross-join → native bitsets, pool/network
  overlap → SQLite, tests → green). Kept as a record.
- **`docs/network_report.md`** (2026-06-01) — the June 2026 result report (6 entities, 82.39%,
  Monroe-gap analysis). Historical.
- **`docs/PLAN.md` (2026-05-27)** — superseded by this document; content preserved in git.
- **`docs/PLAN_sqlite-national-scale.md`** — superseded by this document; Phase 0 done,
  Phases 1–3 folded into this file; Phase 4 (NPD) preserved.
- **`AGENTS.md`** — agent-facing commands/architecture; refreshed at the end of each session.

---

## 7. What the UI shows today (2026-11-29)

Left sidebar (five sections, §1.5). **Roster** (default): the payer-level master —
roll-up cards (entities · providers · counties · specialties · LOBs · in-scope count) +
entity table with LOB badges (providers · specialties · counties). **Networks**: the
network definition — geography picker + county checkbox grid + specialty pills +
radius override + Apply/Reset. **Optimization**: headline cards (objective/access/distance/roster)
+ objectives panel + roster & recommendations (live roster / set-asides / all pool with
add/remove/set-aside + Δ-vs-current) + optimize/clear/undo + recommended plan + status log.
**Healthcare Universe**: the full available entity set — roll-up cards + entity table,
an **Add** button per row (contracts to the roster — tags `commercial`), no LOBs by design.
**Documentation**: `/docs` explainer page.
