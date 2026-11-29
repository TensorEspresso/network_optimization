#!/usr/bin/env python3
"""Build docs/explainer.html — a self-contained, flowchart-style walkthrough of
how the Roster Optimizer actually works.

The page is generated, not hand-edited — this script is the source of truth.
Output: src/roster_optimizer/explainer.html (committed; served at /docs).
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "src" / "roster_optimizer" / "explainer.html"

# ── palette (matches docs/architecture.svg + the app) ──────────────────────────
INK = "#1a2438"
MUTED = "#55606e"
NAVY = "#16243d"
TEAL = "#0e7a6f"
TEAL_LIGHT = "#eef7f6"
TEAL_STROKE = "#b9d8d2"
NAVY_LIGHT = "#f4f6f9"
NAVY_STROKE = "#dde3ec"
AMBER = "#b45309"
AMBER_LIGHT = "#fff6ea"
AMBER_STROKE = "#f2ddc2"
LINE = "#e5e5e0"
BG = "#fafaf8"

def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))

def defs(marker_id="arrow", color="#55606e"):
    return (
        f'<defs><marker id="{marker_id}" viewBox="0 0 10 10" refX="9" refY="5" '
        f'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        f'<path d="M 0 1 L 9 5 L 0 9 z" fill="{color}"/></marker></defs>'
    )

def rect(x, y, w, h, fill="#ffffff", stroke=LINE, sw=1.5, rx=10, dash=None):
    dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
    return f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{dash_attr}/>'

def bar(x, y, w, h=5, fill=TEAL, rx=2.5):
    return f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" stroke="none"/>'

def txt(x, y, content, size=11, fill=MUTED, weight="400", anchor="start", mono=False, opacity=1.0, ls=None):
    fam = "ui-monospace, SFMono-Regular, Menlo, monospace" if mono else "-apple-system, BlinkMacSystemFont, Segoe UI, Roboto, sans-serif"
    ls_attr = f' letter-spacing="{ls}"' if ls else ""
    return (
        f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" fill="{fill}" '
        f'text-anchor="{anchor}" opacity="{opacity}" font-family="{fam}"{ls_attr}>{esc(content)}</text>'
    )

def arrow(x1, y1, x2, y2, marker_id="arrow", color="#55606e", sw=1.8, dash=None):
    dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
    return f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="{sw}"{dash_attr} marker-end="url(#{marker_id})"/>'

def hline(x1, y1, x2):
    return f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y1}" stroke="{LINE}" stroke-width="1"/>'

def pill(x, y, w, text, fill, stroke, color, fs=9, weight="700", h=20):
    return (
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{h/2}" fill="{fill}" stroke="{stroke}" stroke-width="1.2"/>'
        + txt(x + w/2, y + h/2 + fs/2 - 2, text, size=fs, fill=color, weight=weight, anchor="middle")
    )

def dot(x, y, r, fill="#ffffff", stroke=None, sw=1, dash=None):
    dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
    stroke_attr = f' stroke="{stroke}" stroke-width="{sw}"' if stroke else ' stroke="none"'
    return f'<circle cx="{x}" cy="{y}" r="{r}" fill="{fill}"{stroke_attr}{dash_attr}/>'

def bits(x, y, flags, sq=16, gap=2, rx=4):
    out = []
    for i, f in enumerate(flags):
        bx = x + i * (sq + gap)
        fill = TEAL if f else "#eceef2"
        stroke = TEAL if f else "#d6dbe4"
        out.append(f'<rect x="{bx}" y="{y}" width="{sq}" height="{sq}" rx="{rx}" fill="{fill}" stroke="{stroke}" stroke-width="1"/>')
    return "".join(out)

def card_title(x, y, kicker, title, color=NAVY):
    return (
        txt(x, y, kicker, size=10, fill=color, weight="800", ls="1.5")
        + txt(x, y + 22, title, size=19, fill=INK, weight="800")
    )

def svg_card(title, kicker, body, w=1180, h=620, accent=TEAL, kicker_color=None):
    """A labeled diagram card with a title bar."""
    kicker_color = kicker_color or accent
    return f'''<div class="diagram">
<svg viewBox="0 0 {w} {h}" role="img" aria-label="{esc(title)}" xmlns="http://www.w3.org/2000/svg">
{defs()}
<rect width="{w}" height="{h}" fill="#ffffff"/>
{bar(0, 0, w, h=6, fill=accent)}
{txt(28, 40, kicker, size=10, fill=kicker_color, weight="800", ls="1.5")}
{txt(28, 66, title, size=20, fill=INK, weight="800")}
{hline(28, 84, w - 28)}
{body}
</svg></div>'''

def codeline(text, y, x=28, size=11.5, color="#3a4a5e", ls=None):
    fam = "ui-monospace, SFMono-Regular, Menlo, monospace"
    return (
        f'<rect x="{x - 10}" y="{y - size - 5}" width="1130" height="{size + 12}" rx="6" fill="#f6f7fb" stroke="#e9ebf2" stroke-width="1"/>'
        f'<text x="{x}" y="{y}" font-size="{size}" font-weight="400" fill="{color}" font-family="{fam}">{esc(text)}</text>'
    )


# ── diagram 1: master architecture ────────────────────────────────────────────
def d_master():
    B = []
    # precondition strip — the dataset is a footnote, the schema is the project
    B.append(txt(28, 62, "PRECONDITION — A DATASET MUST EXIST FIRST", size=9, fill=MUTED, weight="700", ls="1.2"))
    B.append(txt(28, 78, "the synthetic generator (tools/) is a footnote — never part of the runtime path", size=8.5, fill=MUTED, opacity=0.9))
    datasets = [
        ("pool", "providers", "entity · specialty · lat·lon · effectiveness · efficiency"),
        ("members", "population", "id · state · county · lat·lon"),
        ("cells", "access rules", "state → county → specialty → radius (mi)"),
        ("weights", "objective", "column weights (optional) — access gets the remainder"),
    ]
    xs = [28, 315, 602, 889]
    for (name, role, desc), x in zip(datasets, xs):
        B.append(rect(x, 92, 268, 56, fill="#f7f7f4", stroke="#d6d9de", sw=1.3, rx=9, dash="5 4"))
        B.append(txt(x + 12, 114, name, size=12, fill=INK, weight="700"))
        B.append(txt(x + 12, 131, role, size=8, fill=TEAL, weight="700", ls="0.5"))
        B.append(txt(x + 12, 145, desc, size=7.5, fill=MUTED))
    B.append(arrow(590, 152, 590, 176))
    # data layer — the dominant band
    B.append(rect(28, 180, 1124, 112, fill="#f6f7fb", stroke="#e3e7f0", rx=12))
    B.append(bar(28, 180, 1124, 5, NAVY))
    B.append(txt(48, 208, "DATA LAYER — THE DATABASE SCHEMA", size=11, fill=NAVY, weight="800", ls="1.5"))
    B.append(txt(48, 229, "data/roster.db — database.load_all()", size=12.5, fill=INK, weight="700"))
    acts = [
        ("SCHEMA", "8 tables · build_info fingerprint"),
        ("LOAD", "load_all() → the same tuple"),
        ("ROSTER", "initial roster · live state"),
        ("ENGINE", "no data file is read at runtime"),
    ]
    x0 = 48
    for i, (t, d) in enumerate(acts):
        x = x0 + i * 292
        B.append(pill(x, 244, 108, t, "#16243d", "#16243d", "#ffffff", fs=7.5))
        B.append(txt(x, 278, d, size=8.5, fill=MUTED))
    B.append(arrow(590, 296, 590, 322))
    # engine split
    B.append(rect(28, 326, 548, 168, fill=TEAL_LIGHT, stroke=TEAL_STROKE, rx=12))
    B.append(bar(28, 326, 548, 5, TEAL))
    B.append(txt(48, 354, "NATIVE ENGINE (only path)", size=10.5, fill=TEAL, weight="800", ls="1"))
    B.append(txt(48, 374, "fast_engine.py → libengine.dylib", size=11, fill=INK, weight="700", mono=True))
    B.append(txt(48, 394, "C ABI · ctypes · one-time bitset precompute", size=9.5, fill=MUTED))
    B.append(txt(48, 412, "score = OR in-roster masks + popcount", size=9.5, fill=MUTED, mono=True))
    B.append(txt(48, 430, "weighted objective (coverage+distance+metrics) — one native call", size=9.5, fill=MUTED))
    B.append(pill(48, 448, 360, "native — ~0.11 ms/candidate vs ~1.1 ms Python", "#0e7a6f", "#0e7a6f", "#ffffff", fs=8.5, h=22))
    B.append(rect(604, 326, 548, 168, fill=NAVY_LIGHT, stroke=NAVY_STROKE, rx=12))
    B.append(bar(604, 326, 548, 5, NAVY))
    B.append(txt(624, 354, "NUMPY REFERENCE (parity oracle)", size=10.5, fill=NAVY, weight="800", ls="1"))
    B.append(txt(624, 374, "scoring.py → numpy (pure)", size=11, fill=INK, weight="700", mono=True))
    B.append(txt(624, 394, "per-cell haversine → min over providers", size=9.5, fill=MUTED))
    B.append(txt(624, 412, "no production path — parity oracle only", size=9.5, fill=MUTED))
    B.append(txt(624, 430, "no sklearn · no threads · no prefilter", size=9.5, fill=MUTED))
    B.append(pill(624, 448, 340, "parity oracle — coverage 0.0005 · weighted 0.0002 pt", "#16243d", "#16243d", "#ffffff", fs=8.5, h=22))
    B.append(arrow(590, 498, 590, 524))
    # search loop
    B.append(rect(28, 528, 1124, 104, fill="#ffffff", stroke=LINE, rx=12))
    B.append(bar(28, 528, 1124, 5, "#16243d"))
    B.append(txt(48, 556, "SEARCH LOOP · search.py", size=11, fill=NAVY, weight="800", ls="1.5"))
    B.append(txt(48, 576, "RosterOptimizer — one path, the native engine", size=12, fill=INK, weight="700"))
    B.append(pill(48, 592, 300, "PHASE 1 — greedy additions", "#16243d", "#16243d", "#ffffff", fs=8.5, h=22))
    B.append(txt(48, 626, "best Δ candidate each round · patience + convergence stop", size=9.5, fill=MUTED))
    B.append(pill(410, 592, 300, "PHASE 2 — swap refinement", "#b45309", "#b45309", "#ffffff", fs=8.5, h=22))
    B.append(txt(410, 626, "in×out pairs · first-improvement | steepest · swap_only", size=9.5, fill=MUTED))
    B.append(pill(772, 592, 356, "one weighted objective — one engine", "#0e7a6f", "#0e7a6f", "#ffffff", fs=8.5, h=22))
    B.append(txt(772, 626, "score = access + distance + metrics — engine-owned", size=9.5, fill=MUTED))
    B.append(arrow(590, 636, 590, 662))
    # surfaces
    B.append(rect(28, 666, 548, 104, fill="#f6f7fb", stroke="#e3e7f0", rx=12))
    B.append(bar(28, 666, 548, 5, TEAL))
    B.append(txt(48, 694, "CLI · main.py", size=13, fill=INK, weight="800"))
    B.append(txt(48, 714, "python -m roster_optimizer (or run-optimizer)", size=9.5, fill=MUTED, mono=True))
    B.append(txt(48, 734, "JSON output · per-invocation", size=9.5, fill=MUTED))
    B.append(txt(48, 752, "no server — one-shot run", size=9, fill=MUTED, opacity=0.8))
    B.append(rect(604, 666, 548, 104, fill="#faf7f2", stroke="#eadfc8", rx=12))
    B.append(bar(604, 666, 548, 5, "#d97706"))
    B.append(txt(624, 694, "WEB UI · web_app.py", size=13, fill=INK, weight="800"))
    B.append(txt(624, 714, "stdlib HTTP + vanilla JS · single-page", size=9.5, fill=MUTED))
    B.append(txt(624, 734, "interactive set-aside re-optimization loop", size=9.5, fill=MUTED))
    B.append(txt(624, 752, "GET / · /api/state · POST add / remove / set_aside / optimize …", size=8.5, fill=MUTED, mono=True))
    return f'<svg viewBox="0 0 1180 782" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Master architecture">{defs()}<rect width="1180" height="782" fill="#fafaf8"/>{"".join(B)}</svg>'

# ── diagram 2: data layer ──────────────────────────────────────────────────────
def d_data_layer():
    B = []
    B.append(txt(28, 40, "THE DATA LAYER — THE DATABASE SCHEMA", size=10, fill=TEAL, weight="800", ls="1.5"))
    B.append(txt(28, 58, "one store, eight tables — the only data the app ever sees", size=8.5, fill=MUTED))
    # precondition — the dataset, footnoted
    B.append(rect(28, 72, 1124, 44, fill="#f7f7f4", stroke="#d6d9de", sw=1.3, rx=9, dash="5 4"))
    B.append(txt(44, 90, "PRECONDITION — THE DATASET IS A FOOTNOTE", size=8, fill=MUTED, weight="800", ls="1.1"))
    B.append(txt(44, 106, "synthetic generator (tools/synthetic_data.py) → tools/build_database.py · dev/demo convenience · never read at runtime", size=8, fill=MUTED))
    # the schema band — the dominant element
    B.append(rect(28, 126, 1124, 186, fill="#0f1c2e", stroke="#1e3355", rx=12))
    B.append(bar(28, 126, 1124, h=5, fill=TEAL))
    B.append(txt(48, 152, "data/roster.db — the canonical store", size=13, fill="#ffffff", weight="800", mono=True))
    B.append(txt(48, 172, "the project owns the schema — this is what the app reads", size=9, fill="#a9b6cc"))
    col1 = [("entities", "150"), ("providers", "1,601"), ("members", "1,000"), ("cells", "33")]
    col2 = [("weights", "2"), ("roster", "live roster"), ("runs", "placeholder"), ("build_info", "fingerprint · counts")]
    for i, (label, value) in enumerate(col1):
        y = 198 + i * 28
        B.append(txt(48, y, label, size=10, fill="#7dd3c8", weight="700", mono=True))
        B.append(txt(200, y, value, size=10, fill="#e8eef8", weight="600", mono=True))
    for i, (label, value) in enumerate(col2):
        y = 198 + i * 28
        B.append(txt(590, y, label, size=10, fill="#7dd3c8", weight="700", mono=True))
        B.append(txt(740, y, value, size=10, fill="#e8eef8", weight="600", mono=True))
    # bottom band
    B.append(rect(28, 322, 1124, 52, fill=TEAL_LIGHT, stroke=TEAL_STROKE, rx=10))
    B.append(bar(28, 322, 1124, h=5, fill=TEAL))
    B.append(txt(48, 346, "database.load_all() → (pool, members, thresholds, initial_roster)", size=11, fill=TEAL, weight="800", mono=True))
    B.append(txt(48, 364, "the SAME tuple the app consumes — CLI, web UI, engine, demo · the only data source", size=9, fill=MUTED))
    return f'<svg viewBox="0 0 1180 384" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Data layer">{defs()}<rect width="1180" height="384" fill="#fafaf8"/>{"".join(B)}</svg>'

def d_engine_build():
    B = []
    B.append(txt(28, 96, "ONE-TIME AT STARTUP — the whole point of the native engine", size=9, fill=TEAL, weight="800", ls="1.2"))
    steps = [
        ("1", "GROUP", "providers grouped by entity — 150 entities × ~11 providers each"),
        ("2", "CELLS", "each cell = (county × specialty) with its radius in radians — 33 cells (3 counties × 11 specialties)"),
        ("3", "SPECIALTY CHECK", "entity's specialty set vs cell's specialty — skip mismatched cells"),
        ("4", "HAVERSINE", "for each provider in the entity: haversine distance to every member of the cell's county"),
        ("5", "BITSET SET", "if distance ≤ cell radius → set that member's bit in the entity's mask"),
    ]
    x = 28
    for i, (num, t, desc) in enumerate(steps):
        y = 108 + i * 74
        B.append(circle_num(x, y, num))
        B.append(rect(x + 44, y - 18, 1030, 58, fill="#ffffff", stroke=LINE, rx=9))
        B.append(txt(x + 60, y + 2, t, size=12, fill=NAVY, weight="800", ls="0.8"))
        B.append(txt(x + 60, y + 22, desc, size=10.5, fill=MUTED))
        if i < 4:
            B.append(arrow(x + 16, y + 26, x + 16, y + 56, sw=2))
    # result band
    B.append(rect(28, 500, 1130, 76, fill=TEAL_LIGHT, stroke=TEAL_STROKE, rx=12))
    B.append(bar(28, 500, 1130, 5, TEAL))
    B.append(txt(48, 528, "THE OUTPUT — entity_cell_mask[entity][cell]", size=12, fill=TEAL, weight="800"))
    B.append(txt(48, 550, "150 entities × 33 cells × 16 words (1,000 members ÷ 64) = 633,600 B ≈ 0.6 MB of bitsets — built once, never rebuilt", size=10, fill=INK))
    B.append(txt(48, 567, "a member bit set for a cell ⇔ some provider of the entity covers that member within the threshold radius", size=9, fill=MUTED))
    return f'<svg viewBox="0 0 1180 610" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Engine build time">{defs()}<rect width="1180" height="610" fill="#fafaf8"/>{"".join(B)}</svg>'

def circle_num(x, y, num):
    return (
        f'<circle cx="{x+16}" cy="{y+8}" r="16" fill="#16243d" stroke="#16243d" stroke-width="1.5"/>'
        f'<text x="{x+16}" y="{y+13}" font-size="14" font-weight="800" fill="#ffffff" text-anchor="middle">{num}</text>'
    )

# ── diagram 3b: distance engine — query time ─────────────────────────────────
def d_engine_query():
    B = []
    B.append(txt(28, 96, "EVERY SCORING CALL — microseconds instead of recomputing haversine distances", size=9, fill=TEAL, weight="800", ls="1.2"))
    B.append(rect(28, 108, 540, 96, fill="#ffffff", stroke=LINE, rx=10))
    B.append(txt(48, 132, "score()", size=14, fill=NAVY, weight="800", mono=True))
    B.append(txt(48, 152, "current roster state — in-roster entity flags", size=10, fill=MUTED))
    B.append(txt(48, 172, "no rebuild — just the flags", size=9, fill=MUTED, opacity=0.8))
    B.append(arrow(568, 156, 620, 156))
    B.append(rect(624, 108, 528, 96, fill="#ffffff", stroke=LINE, rx=10))
    B.append(txt(644, 132, "cell loop — 33 cells", size=14, fill=NAVY, weight="800"))
    B.append(txt(644, 152, "for each cell: OR masks of in-roster entities", size=10, fill=MUTED))
    B.append(txt(644, 170, "covered = popcount(OR)   ·   acc = covered ÷ members-in-cell-county", size=10, fill=MUTED, mono=True))
    B.append(txt(28, 232, "★", size=16, fill=TEAL, weight="800"))
    B.append(txt(56, 234, "the mask already only sets bits for the cell's county — OR + popcount is the entire computation", size=10.5, fill=INK))
    B.append(arrow(282, 216, 282, 248, sw=2))
    B.append(rect(28, 250, 1124, 70, fill=TEAL_LIGHT, stroke=TEAL_STROKE, rx=10))
    B.append(bar(28, 250, 1124, 5, TEAL))
    B.append(txt(48, 278, "score = mean over all cells of acc", size=14, fill=TEAL, weight="800", mono=True))
    B.append(txt(48, 300, "33 cells × covered ÷ total → mean × 100  ·  ≈ 0.6 s per full optimize run", size=10, fill=MUTED))
    # candidate / swap band
    B.append(rect(28, 340, 540, 132, fill="#ffffff", stroke=LINE, rx=10))
    B.append(txt(48, 364, "score_candidate(entity)", size=14, fill=NAVY, weight="800", mono=True))
    B.append(txt(48, 384, "same cell loop, with the candidate's mask OR'd in", size=10, fill=MUTED))
    B.append(txt(48, 402, "ignored if entity is already in roster or set aside", size=10, fill=MUTED))
    B.append(txt(48, 424, "delta = candidate_score − current score", size=11, fill=TEAL, weight="700", mono=True))
    B.append(rect(604, 340, 548, 132, fill="#ffffff", stroke=LINE, rx=10))
    B.append(txt(624, 364, "score_candidate / swaps", size=14, fill=NAVY, weight="800", mono=True))
    B.append(txt(624, 384, "swap = remove insider mask → OR outsider → score → restore", size=10, fill=MUTED))
    B.append(txt(624, 402, "add = OR candidate · remove = clear bit · clear = all flags off", size=10, fill=MUTED))
    B.append(txt(624, 424, "set_aside = flag flip — excluded everywhere, no rebuild", size=10, fill=AMBER, weight="700"))
    # bottom
    B.append(rect(28, 494, 1124, 52, fill="#ffffff", stroke=LINE, rx=9))
    B.append(txt(48, 517, "score_candidate is the primitive behind every optimizer round", size=11, fill=INK, weight="700"))
    B.append(txt(48, 535, "the whole web UI's 'Optimize' button, and every row's Add, is one bitset query", size=9.5, fill=MUTED))
    return f'<svg viewBox="0 0 1180 566" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Engine query time">{defs()}<rect width="1180" height="566" fill="#fafaf8"/>{"".join(B)}</svg>'

# ── diagram 3c: distance engine — coverage, drawn ─────────────────────────────
def d_engine_geometry():
    B = []
    B.append(txt(28, 38, "COVERAGE, DRAWN — WHAT HAPPENS INSIDE THE SWEEP", size=10, fill=TEAL, weight="800", ls="1.4"))
    B.append(txt(28, 56, "one cell · one entity · 14 members — the whole computation in one frame", size=8.5, fill=MUTED))

    # ── left panel: the geometry ──
    B.append(rect(28, 68, 540, 390, fill="#ffffff", stroke="#e3e7f0", rx=12))
    B.append(bar(28, 68, 540, 5, TEAL))
    B.append(txt(48, 94, "1 · THE GEOMETRY — ONE CELL", size=10.5, fill=NAVY, weight="800", ls="0.8"))
    B.append(txt(48, 112, "oakland × cardiology · radius 15 mi — 14 members in the county", size=9, fill=MUTED))
    # county blob
    B.append(rect(46, 126, 440, 306, fill="#f2f7f4", stroke="#b9d8d2", sw=1.5, rx=34))
    # radius circles (under everything)
    B.append(dot(240, 246, 90, fill="none", stroke=TEAL, sw=1.6, dash="6 6"))
    B.append(dot(330, 316, 90, fill="none", stroke=NAVY, sw=1.6, dash="6 6"))
    # members
    members = [
        (140,176,False,"m0"), (200,166,True,"m1"), (280,174,True,"m2"),
        (350,171,False,"m3"), (405,201,False,"m4"), (130,246,False,"m5"),
        (215,251,True,"m6"), (300,246,True,"m7"), (395,261,True,"m8"),
        (150,316,False,"m9"), (240,311,True,"m10"), (330,326,True,"m11"),
        (410,306,True,"m12"), (205,371,False,"m13"),
    ]
    for x, y, covered, name in members:
        B.append(dot(x, y, 5, fill=(TEAL if covered else "#cbd5e1"), stroke="#ffffff", sw=1))
    # wayne member — outside the cell's county
    B.append(dot(520, 200, 4.5, fill="#c4ccd8", stroke="#9aa3af", sw=0.75))
    B.append(txt(520, 218, "wayne — not this cell", size=7.5, fill=MUTED, anchor="middle"))
    # providers
    B.append(dot(240, 246, 8, fill=TEAL, stroke="#ffffff", sw=2))
    B.append(dot(330, 316, 8, fill=NAVY, stroke="#ffffff", sw=2))
    # county + coverage footer inside the blob
    B.append(txt(66, 404, "oakland county", size=8.5, fill=TEAL, weight="700", ls="0.8"))
    B.append(txt(66, 424, "covered 8 of 14", size=9, fill=INK, weight="700", mono=True))
    # legend — the two providers + the radius circle
    B.append(dot(48, 448, 4, fill=TEAL))
    B.append(dot(72, 448, 4, fill=NAVY))
    B.append(txt(82, 452, "P1 / P2 — entity 042's providers · dashed circle = the cell's 15-mi radius", size=7.5, fill=MUTED, mono=True))
    # ── right panel: the bitset ──
    B.append(rect(616, 68, 536, 390, fill="#ffffff", stroke="#e3e7f0", rx=12))
    B.append(bar(616, 68, 536, 5, TEAL))
    B.append(txt(636, 94, "2 · THE BITSET — ENTITY 042's MASK", size=10.5, fill=NAVY, weight="800", ls="0.8"))
    B.append(txt(636, 112, "bit i = member i · only this county's 14 members can be set", size=9, fill=MUTED))
    # legend (right margin)
    B.append(rect(1022, 128, 22, 22, fill=TEAL, stroke=TEAL, rx=5))
    B.append(txt(1052, 143, "covered", size=8.5, fill=INK, weight="700"))
    B.append(rect(1022, 158, 22, 22, fill="#eceef2", stroke="#d6dbe4", rx=5))
    B.append(txt(1052, 173, "uncovered", size=8.5, fill=INK, weight="700"))
    # bits — 2 rows of 7
    bit_flags_042 = [False, True, True, False, False, False, True, True, True, False, True, True, True, False]
    for i, f in enumerate(bit_flags_042):
        row = i // 7
        col = i % 7
        x = 636 + col * 55
        y = 128 + row * 55
        B.append(f'<rect x="{x}" y="{y}" width="46" height="46" rx="8" fill="{TEAL if f else "#eceef2"}" stroke="{TEAL if f else "#d6dbe4"}" stroke-width="1.2"/>')
        B.append(txt(x + 23, y + 29, f"m{i}", size=10, fill=("#ffffff" if f else "#55606e"), weight="700", anchor="middle", mono=True))
    # popcount block
    B.append(txt(636, 252, "popcount(mask)", size=9, fill=MUTED, mono=True))
    B.append(txt(636, 288, "8 of 14", size=26, fill=TEAL, weight="800", mono=True))
    B.append(txt(636, 318, "cell access = 57%", size=11.5, fill=INK, weight="700", mono=True))
    B.append(bar(636, 340, 200, h=4, fill=TEAL, rx=2))
    # arrow between the two panels
    B.append(arrow(570, 258, 612, 258, sw=3))
    # ── bottom band: the OR ──
    B.append(rect(28, 470, 1124, 114, fill=TEAL_LIGHT, stroke=TEAL_STROKE, rx=12))
    B.append(bar(28, 470, 1124, 5, TEAL))
    B.append(txt(48, 496, "3 · THE OR — HOW THE CELL'S ACCESS SCORE IS BUILT", size=10, fill=NAVY, weight="800", ls="0.8"))
    B.append(txt(48, 514, "OR of the in-roster entity masks for this cell — then popcount", size=8.5, fill=MUTED, mono=True))
    # entity 042 strip
    B.append(txt(48, 534, "entity 042", size=8.5, fill=TEAL, weight="800", mono=True))
    flags_042 = [False, True, True, False, False, False, True, True, True, False, True, True, True, False]
    B.append(bits(48, 542, flags_042, sq=16, gap=2))
    # OR node
    B.append(dot(325, 550, 13, fill=NAVY, stroke="none"))
    B.append(txt(325, 554, "OR", size=8.5, fill="#ffffff", weight="800", anchor="middle"))
    # entity 007 strip
    B.append(txt(350, 534, "entity 007", size=8.5, fill=NAVY, weight="800", mono=True))
    flags_007 = [True, True, False, True, False, True, False, True, True, True, False, True, True, False]
    B.append(bits(350, 542, flags_007, sq=16, gap=2))
    # combined strip
    B.append(txt(620, 534, "combined", size=8.5, fill=TEAL, weight="800", mono=True))
    flags_comb = [True, True, True, True, False, True, True, True, True, True, True, True, True, False]
    B.append(bits(620, 542, flags_comb, sq=16, gap=2))
    # popcount
    B.append(txt(894, 544, "popcount = 12", size=13, fill=TEAL, weight="800", mono=True))
    B.append(txt(894, 566, "access = 12/14 = 86%", size=8.5, fill=MUTED, mono=True))
    return f'<svg viewBox="0 0 1180 594" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Coverage drawn">{defs()}<rect width="1180" height="594" fill="#fafaf8"/>{"".join(B)}</svg>'

# ── diagram 4: numpy reference ────────────────────────────────────────────────

# ── diagram: where the bits live (data structure) ────────────────────────────
def d_data_structure():
    RED = "#dc2626"
    B = []
    B.append(txt(28, 42, "WHERE THE BITS LIVE — TODAY vs PHASE 1", size=10, fill=TEAL, weight="800", ls="1.5"))

    # left panel: today — full-space nested vector
    LX, LW = 28, 530
    B.append(rect(LX, 58, LW, 436, fill="#fdf5f3", stroke="#ecc9bf", rx=13))
    B.append(bar(LX, 58, LW, h=5, fill=RED))
    B.append(txt(LX + 20, 90, "TODAY — FULL-SPACE NESTED VECTOR", size=10.5, fill=RED, weight="800", ls="0.7"))
    B.append(pill(LX + 20, 106, 118, "entity 042", fill=NAVY, stroke=NAVY, color="#ffffff", fs=10))
    B.append(txt(LX + 152, 119, "entity_cell_mask[42][cell] → uint64[0 … 15,624]", size=9.5, fill="#7f1d1d", mono=True))
    rows = [
        ("cell 0004 · wayne × cardiology", "15,625 words · 125 KB", "#e7ecf3", "#31435c", "#4a352b"),
        ("cell 0005 · oakland × neurology", "15,625 words · 125 KB", "#e7ecf3", "#31435c", "#4a352b"),
        ("cell 0006 · macomb × cardiology — pruned", "all zeros · 125 KB wasted", "#eceef2", "#9aa3af", "#8b9099"),
    ]
    for i, (label, note, strip, note_color, label_color) in enumerate(rows):
        y = 148 + i * 100
        B.append(txt(LX + 20, y + 12, label, size=10.5, fill=label_color, weight="600"))
        B.append(rect(LX + 20, y + 22, LW - 40, 24, fill=strip, stroke="#d6dbe4", sw=1, rx=6))
        B.append(txt(LX + 20 + (LW - 40) / 2, y + 38, note, size=9.5, fill=note_color, weight="700", anchor="middle", mono=True))
    B.append(txt(LX + 20, 410, "100K entities × 34K cells × 125 KB", size=11, fill=RED, weight="800"))
    B.append(txt(LX + 20, 430, "≈ 426 TB — pruned cells stored as zeros", size=10, fill="#7f1d1d", weight="600"))

    # arrow between panels
    B.append(arrow(LX + LW + 6, 270, LX + LW + 44, 270, sw=2.5, color="#55606e"))

    # right panel: phase 1 — sparse per-entity list
    RX, RW = 618, 534
    B.append(rect(RX, 58, RW, 436, fill="#f0fbf5", stroke="#c5e9d3", rx=13))
    B.append(bar(RX, 58, RW, h=5, fill=TEAL))
    B.append(txt(RX + 20, 90, "PHASE 1 — SPARSE PER-ENTITY LIST", size=10.5, fill=TEAL, weight="800", ls="0.7"))
    B.append(pill(RX + 20, 106, 118, "entity 042", fill=NAVY, stroke=NAVY, color="#ffffff", fs=10))
    B.append(txt(RX + 152, 119, "entity 042 → {(county × specialty) → uint64[0 … 5]}", size=9.5, fill="#065f46", mono=True))
    pairs = ["wayne × cardiology", "oakland × cardiology", "macomb × cardiology", "wayne × neurology"]
    for i, label in enumerate(pairs):
        y = 150 + i * 56
        B.append(txt(RX + 20, y + 15, label, size=10.5, fill="#065f46", weight="700"))
        for j in range(6):
            bx = RX + 232 + j * 25
            B.append(rect(bx, y + 2, 21, 17, fill="#34d399", stroke="#0e7a6f", sw=0.8, rx=3.5))
        B.append(txt(RX + 472, y + 15, "6 words", size=9.5, fill="#0e7a6f", weight="800", mono=True))
    B.append(txt(RX + 20, 388, "~7 pairs × 6 words × 8 B", size=11, fill=TEAL, weight="800"))
    B.append(txt(RX + 20, 408, "≈ 35 MB total — nothing stored for pruned pairs", size=10, fill="#065f46", weight="600"))

    B.append(rect(28, 510, 1124, 34, fill=TEAL_LIGHT, stroke=TEAL_STROKE, rx=9))
    B.append(txt(48, 531, "Same scoring math, same C ABI — only the layout and the skip-set change.", size=11, fill=TEAL, weight="700"))

    return f'<svg viewBox="0 0 1180 548" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Data structure — today vs phase 1">{defs()}<rect width="1180" height="548" fill="#ffffff"/>{"".join(B)}</svg>'


def d_numpy_reference():
    B = []
    B.append(txt(28, 96, "THE REFERENCE PATH — same semantics, different substrate", size=9, fill=NAVY, weight="800", ls="1.2"))
    B.append(rect(28, 108, 540, 130, fill="#ffffff", stroke=LINE, rx=10))
    B.append(bar(28, 108, 540, 5, "#1e2a4a"))
    B.append(txt(48, 134, "compute_coverage()", size=13, fill=NAVY, weight="800", mono=True))
    B.append(txt(48, 154, "per (county, specialty) — plain numpy, no sklearn", size=10, fill=MUTED))
    B.append(txt(48, 172, "haversine matrix → min over providers → covered count", size=10, fill=MUTED, mono=True))
    B.append(txt(48, 190, "coverage % per cell — the reference's unit of measurement", size=9, fill=MUTED, opacity=0.85))
    B.append(arrow(568, 172, 620, 172))
    B.append(rect(624, 108, 528, 130, fill="#ffffff", stroke=LINE, rx=10))
    B.append(bar(624, 108, 528, 5, "#1e2a4a"))
    B.append(txt(644, 134, "tests + demo", size=13, fill=NAVY, weight="800", mono=True))
    B.append(txt(644, 154, "parity oracle — native proven against it (0.0005 pt · weighted 0.0002 pt)", size=10, fill=MUTED))
    B.append(txt(644, 172, "per-cell coverage table in the demo script", size=10, fill=MUTED, mono=True))
    B.append(txt(644, 190, "shares no code with the native engine — independent oracle", size=9, fill=MUTED, opacity=0.85))
    B.append(arrow(280, 242, 280, 274, sw=2))
    B.append(rect(28, 280, 1124, 150, fill=NAVY_LIGHT, stroke=NAVY_STROKE, rx=12))
    B.append(txt(48, 308, "THE CONTRACT — identical coverage semantics", size=11.5, fill=NAVY, weight="800", ls="0.5"))
    B.append(txt(48, 332, "same haversine math · same radius convention · same cell iteration", size=10.5, fill=INK))
    B.append(txt(48, 356, "same coverage rule — member covered if ANY provider within threshold distance", size=10.5, fill=INK))
    B.append(pill(48, 376, 340, "parity is proven every run — tests/test_native_parity.py", "#16243d", "#16243d", "#ffffff", fs=8, h=22))
    B.append(txt(48, 416+9, "the reference is a test oracle, not a second production path — the native engine never calls it", size=9.5, fill=MUTED))
    # bottom
    B.append(rect(28, 448, 540, 56, fill="#ffffff", stroke=LINE, rx=10))
    B.append(txt(48, 472, "why it exists", size=11.5, fill=NAVY, weight="800"))
    B.append(txt(48, 490, "an independent implementation of the same semantics — never trusted in production", size=9.5, fill=MUTED))
    B.append(rect(604, 448, 548, 56, fill="#ffffff", stroke=LINE, rx=10))
    B.append(txt(624, 472, "the cost", size=11.5, fill=AMBER, weight="800"))
    B.append(txt(624, 490, "~0.06 s per full-pool access eval vs ~0.1 ms native (~600×) — weighted ~1.1 ms vs ~0.11 ms", size=9.5, fill=MUTED))
    return f'<svg viewBox="0 0 1180 528" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="numpy reference">{defs()}<rect width="1180" height="528" fill="#fafaf8"/>{"".join(B)}</svg>'

# ── diagram 5: search loop ─────────────────────────────────────────────────────
def d_search():
    B = []
    # phase 1 column
    B.append(txt(28, 96, "PHASE 1 — greedy additions", size=12, fill=TEAL, weight="800", ls="1"))
    p1_steps = [
        ("round", "generate candidates", "outside entities, delta > 0, sorted by delta desc"),
        ("", "score each candidate", "engine_score_candidate − current"),
        ("", "pick the best", "steepest = argmax  ·  first-improvement = first that improves"),
        ("", "stop checks", "convergence: relative improvement < threshold → stop  ·  no improvement → patience++ → stop at limit"),
        ("", "commit", "add entity to roster → new score → next round"),
    ]
    y = 112
    top_y = y
    for i, (t, desc, det) in enumerate(p1_steps):
        B.append(rect(28, y, 545, 58, fill="#ffffff", stroke=LINE, rx=9))
        B.append(txt(44, y + 15, t if t else "STEP " + str(i+1), size=9, fill=TEAL, weight="800", ls="1"))
        B.append(txt(44, y + 31, desc, size=11, fill=INK, weight="700"))
        B.append(txt(44, y + 48, det, size=8.5, fill=MUTED))
        if i < 4:
            B.append(arrow(62, y + 58, 62, y + 75, sw=1.7))
        y += 76
    # back-arrow loop note
    B.append(txt(28, y + 2, "loop until max_rounds / patience / convergence", size=9, fill=MUTED, opacity=0.85, mono=True))
    # phase 2 column
    B.append(txt(640, 96, "PHASE 2 — swap refinement", size=12, fill=AMBER, weight="800", ls="1"))
    B.append(rect(640, 108, 512, 66, fill="#ffffff", stroke=LINE, rx=9))
    B.append(txt(656, 132, "in × out pairs", size=12, fill=INK, weight="700"))
    B.append(txt(656, 150, "every roster entity × every candidate — same stop rules, commit = remove insider + add outsider", size=9.5, fill=MUTED))
    B.append(arrow(896, 174, 896, 196, sw=1.6))
    B.append(rect(640, 200, 512, 192, fill="#ffffff", stroke=LINE, rx=9))
    B.append(txt(656, 224, "same loop, different commit", size=12, fill=INK, weight="700"))
    B.append(txt(656, 244, "swap = replace a roster entity that underperforms", size=10, fill=MUTED))
    B.append(txt(656, 262, "with a better outsider — roster size stays fixed", size=10, fill=MUTED))
    B.append(pill(656, 282, 240, "enable_swaps (default off)", "#b45309", "#b45309", "#ffffff", fs=8.5, h=22))
    B.append(pill(908, 282, 240, "swap_only mode", "#16243d", "#16243d", "#ffffff", fs=8.5, h=22))
    B.append(txt(656, 330, "first improvement or steepest — same as phase 1", size=9.5, fill=MUTED))
    B.append(txt(656, 354, "commit = remove insider mask → OR outsider → score → record delta", size=9.5, fill=MUTED, mono=True))
    B.append(txt(656, 374, "→ the swap is recorded as a plan row (removed → added)", size=8.5, fill=AMBER, weight="700"))
    # bottom band: weighted objective
    B.append(rect(28, 508, 1124, 112, fill="#ffffff", stroke=LINE, rx=12))
    B.append(bar(28, 508, 1124, 5, NAVY))
    B.append(txt(48, 538, "THE OBJECTIVE", size=10, fill=NAVY, weight="800", ls="1.5"))
    B.append(txt(48, 562, "score = access × mean cell coverage + distance × county score + Σ column weight × metric", size=11, fill=INK, weight="700", mono=True))
    B.append(txt(48, 582, "access = 1 − Σ weights (remainder)  ·  normalized via pool min/max  ·  engine-owned — one native call", size=10.5, fill=INK, weight="600", mono=True))
    B.append(txt(48, 606, "weights: access = 1 − Σ weights  ·  access-only when no weights configured  ·  set via engine_set_objective", size=9.5, fill=MUTED))
    return f'<svg viewBox="0 0 1180 648" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Search loop">{defs()}<rect width="1180" height="648" fill="#fafaf8"/>{"".join(B)}</svg>'

# ── diagram 6: web loop ───────────────────────────────────────────────────────
def d_webui():
    B = []
    B.append(txt(28, 96, "THE INTERACTIVE LOOP — why the native engine exists", size=9, fill=AMBER, weight="800", ls="1.2"))
    # step 1
    B.append(rect(28, 108, 268, 66, fill="#16243d", stroke="#16243d", rx=10))
    B.append(txt(44, 134, "click Optimize", size=15, fill="#ffffff", weight="800"))
    B.append(txt(44, 156, "POST /api/optimize", size=9.5, fill="#b8c3d8", mono=True))
    B.append(arrow(296, 141, 344, 141, color="#55606e", sw=2))
    # step 2
    B.append(rect(348, 108, 400, 66, fill="#ffffff", stroke=LINE, rx=10))
    B.append(txt(364, 134, "optimizer runs — preview only", size=11.5, fill=NAVY, weight="700"))
    B.append(txt(364, 152, "engine is reverted after the run", size=10, fill=MUTED))
    B.append(txt(364, 167, "(clear + re-add pre-run roster) — roster unchanged", size=9, fill=MUTED, opacity=0.85, mono=True))
    B.append(arrow(752, 141, 800, 141, color="#55606e", sw=2))
    # step 3
    B.append(rect(804, 108, 348, 66, fill="#ffffff", stroke=LINE, rx=10))
    B.append(txt(820, 134, "plan renders", size=14, fill=NAVY, weight="800"))
    B.append(txt(820, 152, "ordered recommendations", size=10, fill=MUTED))
    B.append(txt(820, 167, "Δ added · running totals · chain to final score", size=8.5, fill=TEAL, weight="700", mono=True))
    # loop back
    B.append(arrow(604, 174, 604, 208, color="#55606e", sw=2, dash="5 4"))
    B.append(txt(628, 202, "user acts — plan stays visible and re-renders", size=10, fill=MUTED, mono=True))
    # action grid
    B.append(txt(28, 236, "THE SIX ACTIONS", size=9, fill=MUTED, weight="800", ls="1.5"))
    acts = [
        ("Add", "plan row or pool row — commits entity into the roster", TEAL, "#0e7a6f"),
        ("Set aside", "remove + exclude — the down-vote that re-drives re-optimization", AMBER, "#b45309"),
        ("Remove", "roster row — hard drop from the roster", NAVY, "#16243d"),
        ("Clear", "empty the roster — start from scratch", MUTED, "#55606e"),
        ("Undo set-asides", "restore every aside — roster comes back untouched", MUTED, "#55606e"),
        ("Add back", "aside row — restore + add the entity to the roster", TEAL, "#0e7a6f"),
    ]
    for i, (t, d, color, cvar) in enumerate(acts):
        x = 28 + (i % 3) * 380
        y = 250 + (i // 3) * 82
        B.append(rect(x, y, 360, 70, fill="#ffffff", stroke=LINE, rx=9))
        B.append(rect(x, y + 17, 5, 36, fill=color, stroke="none", rx=2))
        B.append(txt(x + 18, y + 30, t, size=11.5, fill=INK, weight="800"))
        B.append(txt(x + 18, y + 50, d, size=8.5, fill=MUTED))
    # bottom band
    B.append(rect(28, 428, 1124, 104, fill=TEAL_LIGHT, stroke=TEAL_STROKE, rx=12))
    B.append(bar(28, 428, 1124, 5, TEAL))
    B.append(txt(48, 456, "WHY IT IS FAST", size=10, fill=TEAL, weight="800", ls="1.2"))
    B.append(txt(48, 478, "a set-aside is a flag flip — the engine never recomputes anything; weighted score = one native call", size=11.5, fill=INK, weight="700"))
    B.append(txt(48, 502, "the whole re-optimize lands in ~0.5 s and /api/state re-renders in ~0.04 s — so the user can push the edge and see the effect immediately", size=10.5, fill=MUTED))
    B.append(txt(48, 518, "the roster stays in the roster; the plan is a preview; the roster and score only change when the user commits", size=9, fill=MUTED, opacity=0.8))
    return f'<svg viewBox="0 0 1180 546" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Web UI interactive loop">{defs()}<rect width="1180" height="546" fill="#fafaf8"/>{"".join(B)}</svg>'

# ── diagram 7: CLI ────────────────────────────────────────────────────────────
def d_cli():
    B = []
    B.append(rect(28, 108, 250, 60, fill="#16243d", stroke="#16243d", rx=10))
    B.append(txt(44, 132, "args", size=11, fill="#b8c3d8", weight="800", ls="1"))
    B.append(txt(44, 152, "--db", size=10, fill="#ffffff", mono=True))
    B.append(arrow(284, 138, 344, 138, color="#55606e", sw=2))
    B.append(rect(348, 108, 260, 60, fill="#ffffff", stroke=LINE, rx=10))
    B.append(txt(364, 134, "database.load_all()", size=11, fill=NAVY, weight="800", mono=True))
    B.append(txt(364, 152, "pool · members · thresholds · roster", size=9.5, fill=MUTED))
    B.append(arrow(612, 138, 672, 138, color="#55606e", sw=2))
    B.append(rect(676, 108, 280, 60, fill="#ffffff", stroke=LINE, rx=10))
    B.append(txt(692, 134, "engine selection", size=13, fill=NAVY, weight="800"))
    B.append(txt(692, 152, "native engine — required", size=9.5, fill=MUTED))
    B.append(arrow(960, 138, 1004, 138, color="#55606e", sw=2))
    B.append(rect(1008, 108, 148, 60, fill=TEAL_LIGHT, stroke=TEAL_STROKE, rx=10))
    B.append(txt(1022, 134, "optimize", size=14, fill=TEAL, weight="800"))
    B.append(txt(1022, 152, "phase 1 → 2", size=9.5, fill=MUTED))
    B.append(arrow(554, 174, 554, 208, color="#55606e", sw=2))
    B.append(rect(28, 214, 1124, 96, fill="#f6f7fb", stroke="#e3e7f0", rx=12))
    B.append(txt(48, 242, "THE RESULT", size=10, fill=NAVY, weight="800", ls="1.2"))
    B.append(txt(48, 266, "score · access · phases · additions · swaps · roster entities", size=12, fill=INK, weight="700"))
    B.append(txt(48, 290, "→ JSON (--output) or stdout log — reusable, CI-friendly, diffable", size=10, fill=MUTED))
    # args table
    B.append(rect(28, 330, 1124, 40, fill="#ffffff", stroke=LINE, rx=9))
    B.append(txt(48, 356, "--quick", size=10.5, fill=TEAL, weight="800", mono=True))
    B.append(txt(176, 356, "10 rounds · no swaps · verbosity 1 — the fast smoke test", size=10, fill=MUTED))
    B.append(txt(660, 356, "--enable-swaps · --swap-only · --search-mode steepest", size=10.5, fill=AMBER, weight="800", mono=True))
    B.append(rect(28, 382, 1124, 40, fill="#ffffff", stroke=LINE, rx=9))
    B.append(txt(48, 408, "--db", size=10.5, fill=TEAL, weight="800", mono=True))
    B.append(txt(176, 408, "SQLite store — defaults to data/roster.db", size=10, fill=MUTED))
    B.append(txt(660, 408, "--min/--max-entity-size", size=10.5, fill=AMBER, weight="800", mono=True))
    B.append(rect(28, 434, 1124, 40, fill="#ffffff", stroke=LINE, rx=9))
    B.append(txt(48, 460, "--time-budget", size=10.5, fill=TEAL, weight="800", mono=True))
    B.append(txt(176, 460, "wall-clock cutoff per phase — stop cleanly, keep the plan", size=10, fill=MUTED))
    B.append(txt(660, 460, "--web · --web-host · --web-port", size=10.5, fill=AMBER, weight="800", mono=True))
    return f'<svg viewBox="0 0 1180 496" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="CLI flow">{defs()}<rect width="1180" height="496" fill="#fafaf8"/>{"".join(B)}</svg>'

# ── diagram 8: GPU track ──────────────────────────────────────────────────────
def d_gpu():
    B = []
    B.append(txt(28, 96, "A SEPARATE R&D TRACK — not on the Office 5090", size=9, fill=AMBER, weight="800", ls="1.2"))
    # three nodes
    B.append(rect(28, 108, 340, 150, fill="#ffffff", stroke=LINE, rx=12))
    B.append(bar(28, 108, 340, 5, TEAL))
    B.append(txt(48, 134, "MacBook — HOST", size=11, fill=TEAL, weight="800", ls="1"))
    B.append(txt(48, 156, "this app · native C++ engine", size=11.5, fill=INK, weight="700"))
    B.append(txt(48, 176, "macOS 15.8.1 · Intel i7-8750H", size=9.5, fill=MUTED))
    B.append(txt(48, 194, "web UI served on LAN/Tailscale", size=9.5, fill=MUTED))
    B.append(txt(48, 214, "dev + demo platform", size=9, fill=MUTED, opacity=0.85))
    B.append(rect(408, 108, 340, 150, fill="#ffffff", stroke=LINE, rx=12))
    B.append(bar(408, 108, 340, 5, "#1e2a4a"))
    B.append(txt(428, 134, "RTX 5090 — MODEL INFERENCE", size=11, fill=NAVY, weight="800", ls="1"))
    B.append(txt(428, 156, "Office PC · 32 GB · 9800X3D", size=11.5, fill=INK, weight="700"))
    B.append(txt(428, 176, "used for the model — never for GPU scoring", size=9.5, fill=MUTED))
    B.append(txt(428, 194, "no CUDA kernels on this machine", size=9.5, fill=MUTED))
    B.append(txt(428, 214, "the native engine is a CPU bitset engine", size=9, fill=MUTED, opacity=0.85))
    B.append(rect(788, 108, 340, 150, fill="#ffffff", stroke=AMBER_STROKE, rx=12))
    B.append(bar(788, 108, 340, 5, AMBER))
    B.append(txt(808, 134, "RTX 4080 Super — BASEMENT PC", size=11, fill=AMBER, weight="800", ls="1"))
    B.append(txt(808, 156, "native Windows · sm_89", size=11.5, fill=INK, weight="700"))
    B.append(txt(808, 176, "custom CUDA scoring kernel", size=9.5, fill=MUTED))
    B.append(txt(808, 194, "16 GB VRAM · 9800X3D · no WSL", size=9.5, fill=MUTED))
    B.append(txt(808, 214, "the phase-1 scoring kernel port lives here", size=9, fill=MUTED, opacity=0.85))
    # arrows between top nodes
    B.append(arrow(368, 176, 408, 176, color="#55606e", sw=2))
    B.append(arrow(748, 176, 788, 176, color="#55606e", sw=2))
    # phases
    B.append(txt(28, 292, "THE ROADMAP", size=9, fill=MUTED, weight="800", ls="1.5"))
    phases = [
        ("Phase 0", "bring-up", "VS 2022 · CUDA 12.8+", "· CMake + Ninja", "#55606e", "#f4f6f9"),
        ("Phase 1", "CPU ref + kernel", "PyTorch baseline +", "bitset kernel, C ABI", TEAL, TEAL_LIGHT),
        ("Phase 2", "benchmark", "Naive CPU vs PyTorch", "vs custom CUDA · sm_89", AMBER, AMBER_LIGHT),
        ("Phase 3", "three-node demo", "MacBook host · 5090", "inference · 4080 Super", NAVY, NAVY_LIGHT),
    ]
    for i, (ph, t, d, d2, color, fill) in enumerate(phases):
        x = 28 + i * 284
        B.append(rect(x, 308, 272, 122, fill=fill, stroke=LINE, rx=10))
        B.append(bar(x, 308, 272, 5, color))
        B.append(txt(x + 14, 330, ph, size=11, fill=color, weight="800", ls="1"))
        B.append(txt(x + 14, 352, t, size=12.5, fill=INK, weight="700"))
        B.append(txt(x + 14, 374, d, size=9.5, fill=MUTED))
        B.append(txt(x + 14, 390, d2, size=9.5, fill=MUTED))
    return f'<svg viewBox="0 0 1180 458" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="GPU track">{defs()}<rect width="1180" height="458" fill="#fafaf8"/>{"".join(B)}</svg>'

CSS = """
  :root { color-scheme: light; --bg:#fafaf8; --card:#ffffff; --line:#e5e5e0; --ink:#1a2438;
          --muted:#55606e; --navy:#16243d; --teal:#0e7a6f; --amber:#b45309; --amber2:#d97706; }
  * { box-sizing: border-box; }
  html { scroll-behavior: smooth; }
  body { margin:0; background:var(--bg); color:var(--ink);
         font-family:-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         font-size:15px; line-height:1.6; }
  .topbar { position:sticky; top:0; z-index:50; background:rgba(22,36,61,.96);
            backdrop-filter:blur(10px); border-bottom:1px solid rgba(255,255,255,.08); }
  .topbar-inner { max-width:1360px; margin:0 auto; display:flex; align-items:center; gap:14px;
                  padding:0 20px; height:52px; }
  .brand { color:#fff; font-weight:800; letter-spacing:-.2px; text-decoration:none; font-size:14.5px; white-space:nowrap; }
  .brand small { color:#8d99ae; font-weight:600; margin-left:6px; font-size:11.5px; }
  .nav { display:flex; gap:2px; overflow-x:auto; scrollbar-width:none; -webkit-overflow-scrolling:touch; flex:1; }
  .nav::-webkit-scrollbar { display:none; }
  .nav a { color:#c3cbda; text-decoration:none; font-size:10.5px; font-weight:600; padding:6px 8px;
           border-radius:6px; white-space:nowrap; transition:.15s; letter-spacing:.1px; }
  .nav a:hover { color:#fff; background:rgba(255,255,255,.08); }
  .nav a.active { color:#fff; background:#0e7a6f; }
  .app-link { color:#fff; text-decoration:none; font-size:11.5px; font-weight:700; background:#0e7a6f;
              padding:7px 12px; border-radius:6px; white-space:nowrap; }
  .wrap { max-width:1360px; margin:0 auto; padding:0 20px; }
  .hero { background:linear-gradient(160deg, #16243d 0%, #1e3355 58%, #0e7a6f 175%);
          color:#fff; padding:64px 0 52px; margin-bottom:0; }
  .hero-kicker { color:#7dd3c8; font-size:11px; letter-spacing:2.5px; font-weight:800; text-transform:uppercase; }
  h1 { font-size:clamp(34px, 6vw, 52px); line-height:1.08; letter-spacing:-1.2px; margin:14px 0 18px; font-weight:800; max-width:900px; }
  .hero p.sub { font-size:17.5px; color:#c6d2e4; max-width:760px; line-height:1.55; }
  .hero-stats { display:flex; flex-wrap:wrap; gap:10px; margin-top:30px; }
  .hero-stat { background:rgba(255,255,255,.07); border:1px solid rgba(255,255,255,.14); border-radius:10px;
               padding:10px 14px; min-width:130px; }
  .hero-stat b { display:block; font-size:19px; letter-spacing:-.3px; }
  .hero-stat span { font-size:10.5px; color:#a9b6cc; text-transform:uppercase; letter-spacing:1.1px; font-weight:700; }
  section.doc { padding:52px 0 10px; scroll-margin-top:70px; }
  .kicker { color:var(--teal); font-size:11px; letter-spacing:2px; font-weight:800; text-transform:uppercase;
            display:flex; align-items:center; gap:10px; }
  .kicker::before { content:""; width:26px; height:2px; background:var(--teal); display:inline-block; border-radius:2px; }
  h2 { font-size:29px; letter-spacing:-.6px; margin:10px 0 6px; font-weight:800; line-height:1.15; }
  .lede { color:var(--muted); font-size:15.5px; max-width:940px; margin:0 0 20px; line-height:1.6; }
  .lede b { color:var(--ink); }
  .diagram { background:#fff; border:1px solid var(--line); border-radius:16px; overflow:hidden;
             box-shadow:0 1px 2px rgba(22,36,61,.05), 0 8px 28px rgba(22,36,61,.06); margin:18px 0 26px; }
  .diagram svg { display:block; width:100%; height:auto; }
  .note { background:#fffdf6; border:1px solid #ead9b0; border-radius:12px; padding:16px 20px; margin:22px 0; }
  .note .n-kicker { color:#8a5a17; font-size:10.5px; font-weight:800; letter-spacing:1.2px; text-transform:uppercase; }
  .note p { margin:6px 0 0; color:#4d4427; font-size:14px; }
  .cols { display:grid; grid-template-columns:1fr 1fr; gap:16px; margin:18px 0; }
  .cols.three { grid-template-columns:repeat(3, 1fr); }
  .cols.four { grid-template-columns:repeat(4, 1fr); }
  @media (max-width:1100px) { .cols.four { grid-template-columns:repeat(2, 1fr); } }
  .tile { background:#fff; border:1px solid var(--line); border-radius:14px; padding:18px 20px; }
  .tile h3 { margin:0 0 6px; font-size:14.5px; letter-spacing:-.2px; }
  .tile p { margin:0; color:var(--muted); font-size:12.5px; line-height:1.5; }
  .tile .tag { display:inline-block; font-family:ui-monospace, Menlo, monospace; font-size:10.5px; color:var(--teal);
               background:#eef7f6; border:1px solid #b9d8d2; border-radius:5px; padding:1px 7px; margin-bottom:8px; }
  ul.tight { margin:0; padding-left:20px; color:var(--muted); font-size:14px; line-height:1.65; }
  ul.tight li { margin-bottom:6px; }
  .mono { font-family:ui-monospace, SFMono-Regular, Menlo, monospace; }
  code { font-family:ui-monospace, SFMono-Regular, Menlo, monospace; background:#eef0f5; padding:1px 6px;
         border-radius:5px; font-size:12.5px; border:1px solid #e2e6ee; }
  .cmdline { display:block; background:#0f1c2e; color:#d8e2f2; border-radius:10px; padding:14px 18px;
             font-family:ui-monospace, SFMono-Regular, Menlo, monospace; font-size:12.5px; overflow-x:auto;
             margin:14px 0; white-space:pre; scrollbar-width:thin; }
  .cmdline .c { color:#7d8aa0; }
  .steps { counter-reset:step; list-style:none; padding:0; margin:0; }
  .steps li { position:relative; padding:0 0 22px 66px; border-left:2px solid var(--line); margin-left:14px; }
  .steps li:last-child { border-left-color:transparent; padding-bottom:6px; }
  .steps li::before { counter-increment:step; content:counter(step); position:absolute; left:-15px; top:0;
              width:28px; height:28px; border-radius:50%; background:#16243d; color:#fff; font-weight:800;
              font-size:13px; display:grid; place-items:center; border:2px solid #fafaf8; }
  .steps li strong { display:block; font-size:15.5px; letter-spacing:-.2px; margin-bottom:2px; }
  .steps li p { margin:0; color:var(--muted); font-size:13px; line-height:1.55; }
  table.spec { width:100%; border-collapse:collapse; font-size:12.5px; background:#fff; border:1px solid var(--line);
               border-radius:12px; overflow:hidden; margin:14px 0 22px; }
  table.spec th { text-align:left; background:#f6f7fb; color:#44516b; font-size:10.5px; text-transform:uppercase;
                  letter-spacing:1px; padding:9px 12px; border-bottom:1px solid var(--line); }
  table.spec td { padding:9px 12px; border-bottom:1px solid #f0f0ec; color:#2b3542; vertical-align:top; }
  table.spec tr:last-child td { border-bottom:none; }
  table.spec td:first-child { font-family:ui-monospace, Menlo, monospace; font-weight:700; color:#16243d; white-space:nowrap; }
  .perf-grid { display:grid; grid-template-columns:repeat(3, 1fr); gap:14px; margin:18px 0 22px; }
  .perf-grid .p { background:#fff; border:1px solid var(--line); border-radius:14px; padding:16px 18px; }
  .perf-grid .n { font-size:25px; font-weight:800; letter-spacing:-.6px; }
  .perf-grid .n small { font-size:13px; font-weight:700; color:var(--muted); margin-left:2px; }
  .perf-grid .l { font-size:11px; color:var(--muted); text-transform:uppercase; letter-spacing:1.2px; margin-top:6px; font-weight:700; }
  footer { background:#16243d; color:#8d99ae; text-align:center; padding:34px 20px; font-size:12.5px; margin-top:46px; }
  footer b { color:#fff; }
  @media (max-width:1100px) { .nav { display:none; } }
  @media (max-width:900px) { .cols, .cols.three, .perf-grid { grid-template-columns:1fr 1fr; } }
  @media (max-width:640px) { .cols, .cols.three, .perf-grid { grid-template-columns:1fr; } .topbar-inner { gap:10px; } .nav { display:none; } }
  @media (max-width:640px) { table.spec { font-size:11px; } table.spec td:first-child { white-space:normal; } }
  .footer-chips { display:flex; justify-content:center; gap:8px; flex-wrap:wrap; margin-top:10px; }
  .chip { border:1px solid rgba(255,255,255,.18); border-radius:999px; padding:4px 12px; font-size:10.5px; color:#c3cbda; }
  .chip.teal { border-color:#2a9b8c; color:#7dd3c8; }
  .chip.amber { border-color:#e0a05c; color:#f3c58a; }
"""

BODY = """<body>
<header class="topbar"><div class="topbar-inner">
  <a class="brand" href="/">Roster Optimizer<small>· how it works</small></a>
  <nav class="nav" id="nav">
    <a href="#big-picture">Big picture</a>
    <a href="#hardware">Hardware</a>
    <a href="#data-layer">Data layer</a>
    <a href="#engine">Distance engine</a>
    <a href="#bitset-depth">Bitset in depth</a>
    <a href="#reference">numpy reference</a>
    <a href="#search">Search loop</a>
    <a href="#webui">Web UI</a>
    <a href="#cli">CLI</a>
    <a href="#gpu">GPU track</a>
    <a href="#journey">Journey</a>
    <a href="#performance">Performance</a>
    <a href="#layout">Repo layout</a>
  </nav>
  <a class="app-link" href="/">Live app →</a>
</div></header>

<main class="wrap">

<section class="hero" style="margin:0 -20px 30px -20px; padding:64px 20px 52px; border-radius:0 0 18px 18px;">
  <div class="hero-kicker">How it works</div>
  <h1>The Roster Optimizer, in detail</h1>
  <p class="sub">A provider-roster optimizer for a nationwide synthetic market. Health insurance providers
  keep a roster, then create networks from it — this app optimizes the roster. This page walks
  through every element — the data layer, the distance engine, the search loop, the web UI —
  in flowchart form, so the whole system can be understood at a glance and read at full depth.</p>
  <div class="hero-stats">
    <div class="hero-stat"><b>140,583</b><span>providers</span></div>
    <div class="hero-stat"><b>80,000</b><span>members</span></div>
    <div class="hero-stat"><b>2,442</b><span>cells (county × specialty)</span></div>
    <div class="hero-stat"><b>14,000</b><span>entities</span></div>
    <div class="hero-stat"><b>0.17s</b><span>phase 1 (native)</span></div>
    <div class="hero-stat"><b>99.88%</b><span>projected score</span></div>
  </div>
</section>

<section id="big-picture" class="doc">
  <div class="kicker">The big picture</div>
  <h2>Five layers, one journey</h2>
  <p class="lede">A provider keeps a roster of contracting entities, then creates networks from
  that roster. The optimizer answers with the roster that covers the most members within the
  access thresholds — networks are derived from it, not the object we optimize. The journey
  never repeats: <b>load → score → search → surface</b>. Everything below exists to make that
  journey fast.</p>
  @@MASTER@@
  <div class="note">
    <div class="n-kicker">Why a native engine</div>
    <p>The interactive web UI calls the engine <b>dozens of times per round</b> — one score per candidate,
    one score per swap, one re-score after every set-aside. At that rate, recomputing haversine
    distances per candidate is the bottleneck that kills interactivity. The native engine precomputes the one
    expensive quantity (coverage bitsets) once, and every re-score is an OR + a popcount.</p>
  </div>
</section>

<section id="hardware" class="doc">
  <div class="kicker">1 · The hardware — two tracks</div>
  <h2>Modest hardware, real-time work</h2>
  <p class="lede">The app — CLI, engine, interactive web UI — runs on a <b>2017 MacBook Pro</b>: 16 GB of
  soldered DDR4, an i7-8750H, an SSD. That modest hardware is the demo's draw &mdash; a modest box doing
  real-time work. The GPU track &mdash; the CUDA scoring kernel &mdash; runs separately on the Basement PC.</p>
  <table class="spec">
    <thead>
      <tr><th></th><th>CPU track &mdash; MacBook (host)</th><th>GPU track &mdash; Basement PC</th></tr>
    </thead>
    <tbody>
      <tr><td>Machine</td><td>MacBook Pro 2017 &middot; 15-inch</td><td>Basement PC &middot; Windows</td></tr>
      <tr><td>Role</td><td>Runs the app &mdash; native engine + web UI</td><td>CUDA scoring kernel bring-up (Phase 1+)</td></tr>
      <tr><td>CPU</td><td>Intel Core i7-8750H &middot; 6C/12T @ 2.20GHz</td><td>AMD Ryzen 7 9800X3D</td></tr>
      <tr><td>RAM</td><td>16 GB DDR4 &middot; 2400MHz &middot; non-upgradeable</td><td>32 GB DDR5-6000</td></tr>
      <tr><td>GPU</td><td>Intel UHD 630 &middot; AMD Radeon Pro 555X &middot; 4 GB</td><td>RTX 4080 Super &middot; 16 GB VRAM</td></tr>
      <tr><td>Storage</td><td>250 GB SSD &middot; 233 Gi volume</td><td>&mdash; (not recorded)</td></tr>
      <tr><td>Stack</td><td>macOS 15.8.1 &middot; Python 3.9.6 &middot; C++ native engine (CMake 4.4.3 &middot; clang 17 &middot; ctypes)</td>
          <td>Windows &middot; VS 2022 &middot; CUDA 12.8+ &middot; CMake + Ninja &middot; sm_89 (no WSL)</td></tr>
    </tbody>
  </table>
  <div class="note">
    <div class="n-kicker">Why it matters</div>
    <p>The modest MacBook is the whole point: it runs the full interactive loop &mdash; load, score,
    search, surface &mdash; with no exotic hardware in the path. The Basement PC builds the CUDA port that
    is the app's future engine.</p>
  </div>
</section>

<section id="data-layer" class="doc">
  <div class="kicker">2 · The data layer</div>
  <h2>One canonical store — the database schema</h2>
  <p class="lede">All optimizer data lives in SQLite. The schema — eight tables — is the <b>entire
  data layer</b>: there is no CSV, no JSON, no data file and no ingestion step in the runtime path. The
  CLI, the web UI, the engine and the demo all consume the same store through the same
  <code>database.load_all</code>, through the same
  <code>(pool, members, thresholds, initial_roster)</code> tuple.</p>
  @@DATA_LAYER@@

  <h3 style="font-size:17px; margin:26px 0 4px; letter-spacing:-.3px;">The schema</h3>
  <table class="spec">
    <thead>
      <tr><th>Table</th><th>Primary key</th><th>Columns</th><th>Purpose</th></tr>
    </thead>
    <tbody>
      <tr><td><code>entities</code></td><td>id</td><td>name</td>
          <td>Deduped entity names — stable ids 1..N</td></tr>
      <tr><td><code>providers</code></td><td>id</td>
          <td>entity_id FK, specialty, state, county, lat, lon, effectiveness, efficiency</td>
          <td>One row per provider; <code>id</code> is the DB's row key</td></tr>
      <tr><td><code>members</code></td><td>id</td><td>state, county, lat, lon</td>
          <td>One row per member</td></tr>
      <tr><td><code>cells</code></td><td>(state, county, specialty)</td><td>radius_mi</td>
          <td>Thresholds — SQLite-only</td></tr>
      <tr><td><code>weights</code></td><td>metric</td><td>value</td>
          <td>One row per metric</td></tr>
      <tr><td><code>roster</code></td><td>(entity_id, session)</td><td>role</td>
          <td>The live roster</td></tr>
      <tr><td><code>runs</code></td><td>id</td><td>config, score, created_at</td>
          <td>Placeholder — nothing writes yet</td></tr>
      <tr><td><code>build_info</code></td><td>key</td><td>value</td>
          <td>schema_version, fingerprint, counts, built_at</td></tr>
    </tbody>
  </table>

  <h3 style="font-size:14px; margin:26px 0 4px; letter-spacing:.2px; color:var(--muted);">Precursor — the dataset <span style="font-weight:400; letter-spacing:0;">(footnote)</span></h3>
  <p class="lede" style="font-size:13px; margin-bottom:14px;">A dataset must exist for the DB to be built — this is the
  one thing that is <i>not</i> part of the project. In this repo that is the synthetic generator
  (<code>tools/synthetic_data.py</code> → <code>tools/build_database.py</code>): seeded, deterministic, in memory —
  150 entities, 1,601 providers, 1,000 members, 33 cells. It exists so development and demos have a store to
  exercise; it is never read at runtime, never shipped, and never the app's source of truth — the schema is.
  Swapping in real data means replacing this generator and rebuilding; nothing in the app changes.</p>

  <h3 style="font-size:17px; margin:26px 0 4px; letter-spacing:-.3px;">How the pieces fit</h3>
  <ul class="tight">
    <li><b><code>entities</code> is the deduped master.</b> Providers reference entities by <code>entity_id</code>,
    and the engine's entity index becomes <code>entities.id</code> (Phase 1) — one table, no double bookkeeping.</li>
    <li><b><code>cells</code> holds the thresholds.</b> One row per (state × county × specialty) — every radius
    the app uses, stored as data, not config.</li>
    <li><b><code>roster</code> holds the live roster</b> — loaded as the initial roster, seeded at build time via
    <code>--roster</code> (a dev convenience, not a runtime input). The CLI runs phase 1 against it; the web UI seeds the engine with it. Write-through
    session persistence (web UI → DB) is Phase 3.</li>
    <li><b><code>build_info</code> fingerprints the DB.</b> Every build stores a SHA-256 of what it wrote, so the app
    can tell when the DB must be rebuilt — the key the engine cache (Phase 1.2) keys on.</li>
    <li><b>Indices</b> on <code>providers(entity_id)</code>, <code>providers(specialty)</code>,
    <code>providers(state, county)</code> and <code>members(state, county)</code>.</li>
  </ul>
  <div class="note">
    <div class="n-kicker">Parity check</div>
    <p><code>tests/test_database.py</code> verifies the schema round-trip — entities, providers, members, cells,
    weights, roster — and that rebuilds are idempotent and reloads stable. The CLI and web UI run against the same database.</p>
  </div>
</section>

<section id="engine" class="doc">
  <div class="kicker">3 · The distance engine</div>
  <h2>Bitset coverage — the heart of the app</h2>
  <p class="lede">The native engine replaces "compute distance to every member" with a <b>one-time bitset
  precompute</b> plus a <b>microsecond query</b>. The entire performance story of this repo lives here.
  What happens visually, in one frame:</p>
  @@ENGINE_GEOMETRY@@

  <h3 style="font-size:17px; margin:26px 0 4px; letter-spacing:-.3px;">Build time — once at startup</h3>
  <p class="lede" style="font-size:14px; margin-bottom:14px;">For every cell (county × specialty) and every entity, the engine decides
  which members the entity covers — and writes the answer down as a bitset.</p>
  @@ENGINE_BUILD@@

  <h3 style="font-size:17px; margin:26px 0 4px; letter-spacing:-.3px;">Query time — every scoring call</h3>
  <p class="lede" style="font-size:14px; margin-bottom:14px;">Scoring means OR-ing the in-roster bitsets together per cell and
  counting covered bits. Candidate scoring is the same loop with the candidate's mask OR'd in — that is
  the only arithmetic behind a greedy step.</p>
  @@ENGINE_QUERY@@

  <div class="cols three">
    <div class="tile"><span class="tag">build</span><h3>~0.07 s</h3>
      <p>150 entities × 33 cells × ~11 providers × ~334 members of that cell's county — one haversine sweep, done once.</p></div>
    <div class="tile"><span class="tag">query</span><h3>~µs per candidate</h3>
      <p>OR of ≤N masks + one popcount per cell. No allocations, no tree building, no queries.</p></div>
    <div class="tile"><span class="tag">memory</span><h3>~0.6 MB</h3>
      <p>150 entities × 33 cells × 16 words (1,000 members ÷ 64) × 8 bytes — comfortably cache-resident.</p></div>
  </div>

  <div class="note">
    <div class="n-kicker">Set aside is a flag flip</div>
    <p>Set-aside and remove never touch the bitsets. A set-aside entity is removed from the roster and
    excluded from candidate scoring — a boolean, not a rebuild. That is what makes the whole interactive
    loop instant.</p>
  </div>
</section>

<section id="bitset-depth" class="doc">
  <div class="kicker">4 · The bitset in depth</div>
  <h2>Where the bits live</h2>
  <p class="lede">Every engine question — memory, scale, pruning — is a question about data structure.
  Today the engine stores one flat array per (entity × cell). Phase 1 stores one tiny list per entity.
  Same math, same C ABI — only where the bits live changes.</p>
  @@DATA_STRUCTURE@@

  <h3 style="font-size:17px; margin:26px 0 4px; letter-spacing:-.3px;">OR — one coordinate space per cell</h3>
  <p class="lede" style="font-size:14px; margin-bottom:14px;">Bit positions only mean something inside one cell. OR-ing the
  bitset of an entity for <b>wayne × cardiology</b> with the bitset for <b>oakland × neurology</b> would place bit 5
  (member 5 of wayne) next to bit 5 (member 5 of oakland) — different members. The scoring loop never does that: it
  ORs only bitsets for the cell currently under test, and an entity contributes only the bitset matching that
  cell. An entity with no bitset for the cell under test contributes nothing — there is no zero-bitset being
  OR-d in. The OR panel's dark line in the diagram is the rule: <b>same coordinate space — bit i = member i in
  wayne</b>.</p>

  <h3 style="font-size:17px; margin:26px 0 4px; letter-spacing:-.3px;">Specialty pruning — the cell-iteration skip, twice</h3>
  <p class="lede" style="font-size:14px; margin-bottom:14px;">The engine skips the <b>cell itself</b> when the cell's
  specialty isn't in the entity's specialty set — the cell loop, not just the member loop. Reach is the other
  axis: a cell whose county is unreachable from the entity's providers is skipped the same way. Two prunes,
  one per axis.</p>
  <div class="note">
    <div class="n-kicker">One honest gap</div>
    <p>Inside a <b>surviving</b> cell, the current engine iterates all providers of the entity. The numpy reference
    (<code>scoring.py</code>) uses only the cell's specialty providers. The synthetic dev data is single-specialty per
    entity so parity passes anyway, but at national scale a mixed-specialty entity would be overcounted. Phase 1 must
    add the <b>per-provider filter</b> before the pruned build can claim parity with the reference.</p>
  </div>

  <h3 style="font-size:17px; margin:26px 0 4px; letter-spacing:-.3px;">Scale math — the two numbers</h3>
  <div class="cols three">
    <div class="tile"><span class="tag">naive</span><h3>~426 TB</h3>
      <p>1M members → 15,625 words → 125 KB per entity-cell; ~34,100 cells (3,100 counties × 11 specialties);
      100K entities × 34,100 cells × 125 KB.</p></div>
    <div class="tile"><span class="tag">pruned</span><h3>~35 MB</h3>
      <p>~322 members/county → 6 words (48 B) per surviving (county × specialty) pair; ~7 pairs per entity;
      100K × ~7 × 48 B.</p></div>
    <div class="tile"><span class="tag">the ~7</span><h3>estimated</h3>
      <p>60–100 providers/entity ÷ ~2 specialties → ~30–50 providers per specialty, clustered near the home
      region → ~3–4 counties reachable per specialty → 2 × ~3.5 ≈ ~7 pairs. Phase 2's synthetic national proof
      will print the real distribution.</p></div>
  </div>
</section>

<section id="reference" class="doc">
  <div class="kicker">5 · The numpy reference</div>
  <h2>The independent path that proves the engine</h2>
  <p class="lede"><code>scoring.py</code> is a pure-numpy reimplementation — same objective, same semantics,
  <b>no shared code</b> with the native engine — and serves as the <b>parity reference</b> for it.</p>
  @@REFERENCE@@
  <div class="cols two">
    <div class="tile"><span class="tag">compute_coverage</span><h3>Coverage, independently</h3>
      <p>Per (county, specialty) cell: a haversine matrix between the county's members and the roster's specialty
      providers, then <code>min</code> over providers per member. The reference's unit of measurement is the same
      per-cell coverage percentage the native engine computes.</p></div>
    <div class="tile"><span class="tag">access_score</span><h3>Independent oracle</h3>
      <p>Mean of the per-cell coverage percentages — the same top-line score the native engine produces. Used by
      the parity test and the demo; never in the production path.</p></div>
  </div>
  <div class="note">
    <div class="n-kicker">Parity rule</div>
    <p>The native engine matches the reference to <b>0.0005 percentage points</b> of absolute score — same haversine math,
    floating-point noise only. The full weighted objective (access + distance + metric columns) matches to
    <b>0.0002 percentage points</b>. Proven every CI run by <code>tests/test_native_parity.py</code>.</p>
  </div>
</section>
"""

BODY += """
<section id="search" class="doc">
  <div class="kicker">6 · The search loop</div>
  <h2>Two phases, one objective</h2>
  <p class="lede"><code>RosterOptimizer</code> is a two-phase local search. Phase 1 <b>builds</b> the
  roster greedily; phase 2 <b>refines</b> it by swapping. Both phases stop on the same three rules —
  max rounds, a convergence threshold, and patience.</p>
  @@SEARCH@@
  <div class="cols three">
    <div class="tile"><span class="tag">phase 1 · construct</span><h3>Greedy additions</h3>
      <p>Every round: rank outside entities by delta → score the best → commit. Stops at patience (default 5) or when the
      best improvement is under the convergence threshold.</p></div>
    <div class="tile"><span class="tag">phase 2 · refine</span><h3>Swap refinement</h3>
      <p>Roster-size stays fixed: trade a roster entity for an outsider. <code>enable_swaps</code> is off by default;
      <code>swap_only</code> runs phase 2 alone.</p></div>
    <div class="tile"><span class="tag">search mode</span><h3>First-improvement vs steepest</h3>
      <p>First-improvement (default) commits the first improving candidate; steepest evaluates the whole ranked list and
      commits the best. Same loop, same stop rules — different per-round search depth.</p></div>
  </div>
  <div class="note">
    <div class="n-kicker">The weighted objective</div>
    <p>Score = <b>access weight × mean cell coverage</b> + <b>distance weight × county-scoped mean-distance</b> + Σ column
    weight × normalized metric (0–100 via pool min/max). The access weight is implicit: <code>1 − Σ weights</code>. The
    distance objective — per (county, specialty) cell: mean distance of county members to the nearest roster provider of
    that specialty, mean across cells, normalized across all singleton rosters (computed once at engine build), inverted
    0–100 — is enabled with <code>--distance-weight</code> on the CLI or the Objectives panel in the web UI. With no weights,
    the score is pure access — mean per-cell coverage × 100. The entire formula is owned by the native engine —
    <code>engine_set_objective</code> sets the session weights; <code>engine_score_weighted</code> and
    <code>engine_score_weighted_candidate</code> compute it.</p>
  </div>
</section>

<section id="webui" class="doc">
  <div class="kicker">7 · The web UI</div>
  <h2>The interactive re-optimization loop</h2>
  <p class="lede">The web UI is the reason the native engine exists. It is a stdlib HTTP server + a vanilla JS
  single-page app — no framework, no build step — served on LAN/Tailscale for iPad.</p>
  @@WEBUI@@

  <div class="cols four">
    <div class="tile"><span class="tag">non-destructive</span><h3>Optimize is a preview</h3>
      <p>After each run the engine is reverted to the pre-run roster (clear + re-add started entities) — the roster and score
      never move until the user commits with the buttons.</p></div>
    <div class="tile"><span class="tag">plan</span><h3>Ordered recommendations</h3>
      <p>The plan is a live roster projected forward: per-row Δ added + a running total chained to the projected final score,
      continuous numbering across additions and swaps.</p></div>
    <div class="tile"><span class="tag">objectives</span><h3>Live objective control</h3>
      <p>The Objectives panel shows access (remainder), distance and each column metric with a toggle + slider. Changing
      an objective re-scores the current roster <b>instantly</b>; re-optimizing stays an explicit click. Session weights
      live in memory; the <code>weights</code> table stays a build-time default.</p></div>
    <div class="tile"><span class="tag">state</span><h3>One in-process state</h3>
      <p>The server holds the engine and a single <code>threading.Lock</code>. Every action → state re-renders; every action
      → the plan re-optimizes automatically.</p></div>
  </div>

  <h3 style="font-size:17px; margin:26px 0 4px; letter-spacing:-.3px;">API surface</h3>
  <ul class="tight" style="columns: 2; gap: 24px; margin-top: 8px;">
    <li><code>GET /</code> — the app</li>
    <li><code>GET /api/state</code> — roster, score, aside, plan-ready payload + log</li>
    <li><code>POST /api/add</code> — commit an entity</li>
    <li><code>POST /api/remove</code> — drop an entity</li>
    <li><code>POST /api/set_aside</code> — down-vote / restore</li>
    <li><code>POST /api/clear</code> — empty the roster</li>
    <li><code>POST /api/reset_aside</code> — undo all set-asides</li>
    <li><code>POST /api/optimize</code> — run the optimizer as a preview</li>
    <li><code>POST /api/set_weights</code> — update session objective weights</li>
  </ul>
</section>
"""

BODY += """
<section id="cli" class="doc">
  <div class="kicker">8 · The CLI</div>
  <h2>One-shot runs, same engine</h2>
  <p class="lede">The CLI is the reusable half of the app — same engine, same search loop, one snapshot of the result. It is what
  you reach for in batch runs and CI.</p>
  @@CLI@@
  <div class="cols three">
    <div class="tile"><span class="tag">main.py</span><h3>argparse → run</h3>
      <p><code>--db</code> is the one data flag — it defaults to <code>data/roster.db</code>. Everything else is optional polish.</p></div>
    <div class="tile"><span class="tag">native</span><h3>Only path</h3>
      <p>The CLI and web UI both run on the native engine — there is no fallback path and no flag to pick.</p></div>
    <div class="tile"><span class="tag">--quick</span><h3>Smoke test</h3>
      <p>10 rounds, no swaps — seconds of compute, a sane sanity check after any engine or data change.</p></div>
  </div>
</section>

<section id="gpu" class="doc">
  <div class="kicker">9 · The GPU track</div>
  <h2>The R&amp;D pillar behind this repo</h2>
  <p class="lede">The repo is two pillars merged into one: the <b>application</b> (this page) and the
  <b>GPU provider-access engine</b> — a three-node R&amp;D track whose phase-1 kernel (bitset scoring, C ABI) is the very
  engine that powers this app today.</p>
  @@GPU@@
  <div class="note">
    <div class="n-kicker">No GPU code on the 5090</div>
    <p>The Office PC's RTX 5090 is for model inference only — the native engine is a CPU bitset engine and stays that way.
    The CUDA port lives on the Basement PC's RTX 4080 Super, <b>native Windows</b>, <code>-arch=sm_89</code>, no WSL.</p>
  </div>
</section>

<section id="journey" class="doc">
  <div class="kicker">10 · A journey</div>
  <h2>One session, end to end</h2>
  <ol class="steps">
    <li><strong>Load the market</strong><p>The web UI starts: <code>database.load_all()</code> loads the SQLite store —
      pool · members · thresholds · roster — and <code>engine_build()</code> sweeps every provider × every cell — one haversine pass, ~0.07 s.</p></li>
    <li><strong>Optimize — the preview</strong><p>The user clicks Optimize. The optimizer runs <b>non-destructively</b>: the roster is the same as
      before; the plan is a projected future. ~0.6 s for phase 1.</p></li>
    <li><strong>Read the plan</strong><p>The ordered list shows each entity, its Δ, and the running total — chained to the projected score
      (e.g. 99.88%). The roster stays at its current score.</p></li>
    <li><strong>Set aside something</strong><p>The plan recommends an entity the user disagrees with — a set-aside down-votes it. A flag flip in
      the engine; <b>the plan re-optimizes</b>, chained to the new projection.</p></li>
    <li><strong>Add what survives</strong><p>The user commits the entities they like row by row — the roster grows, the score rises, the plan
      shrinks.</p></li>
    <li><strong>Undo later</strong><p>The user reconsiders an entity: the Set Asides section lists it with an <b>Add back</b> button — restore + add.
      Everything else is reversible: clear, undo set-asides, remove.</p></li>
  </ol>
</section>
"""

BODY += """
<section id="performance" class="doc">
  <div class="kicker">11 · Performance</div>
  <h2>Numbers, not adjectives</h2>
  <div class="perf-grid">
    <div class="p"><div class="n">0.17<small>s</small></div><div class="l">Phase 1 · native</div></div>
    <div class="p"><div class="n">0.042<small>s</small></div><div class="l">web-UI /api/state — full re-render</div></div>
    <div class="p"><div class="n">0.107<small>ms</small></div><div class="l">weighted candidate — native (vs ~1.1 ms Python)</div></div>
    <div class="p"><div class="n">0.0005<small>pt</small></div><div class="l">coverage parity — native vs numpy</div></div>
    <div class="p"><div class="n">0.0002<small>pt</small></div><div class="l">weighted objective parity — native vs numpy</div></div>
    <div class="p"><div class="n">~0.07<small>s</small></div><div class="l">per full-pool eval — numpy reference</div></div>
    <div class="p"><div class="n">0.16<small>s</small></div><div class="l">Native engine build (+ metric precompute)</div></div>
    <div class="p"><div class="n">33</div><div class="l">cells · 1,601 providers · 1,000 members</div></div>
    <div class="p"><div class="n">0.2<small>s</small></div><div class="l">full CLI run — --quick (native)</div></div>
  </div>
  <div class="note">
    <div class="n-kicker">The one perf trap that mattered — now closed</div>
    <p>The weighted objective — column metrics combined with coverage and distance — was the one piece that stayed in Python:
    a pandas concat per candidate (~1.1 ms each, ~165 ms per full pool). It is now a single native call
    (<code>engine_score_weighted_candidate</code>, ~0.11 ms, ~16 ms per full pool): the engine tracks per-entity metric sums
    at build time, running roster totals incrementally on add/remove, and the session weights via <code>engine_set_objective</code>
    (O(1), no recompute). The numpy <code>weighted_score()</code> in <code>scoring.py</code> is kept as the parity reference only.</p>
  </div>
</section>

<section id="layout" class="doc">
  <div class="kicker">12 · Repo layout</div>
  <h2>Where everything lives</h2>
  <pre class="cmdline">roster_optimization/
├── src/roster_optimizer/      <span class="c"># the app</span>
│   ├── main.py                 <span class="c"># CLI entry — args → run</span>
│   ├── search.py               <span class="c"># two-phase local search — native weighted formula</span>
│   ├── scoring.py              <span class="c"># numpy reference — parity oracle</span>
│   ├── fast_engine.py          <span class="c"># ctypes bridge → libengine (native)</span>
│   ├── schema.py               <span class="c"># DB schema (8 tables, 4 indices)</span>
│   ├── database.py             <span class="c"># load_all — canonical tuples</span>
│   ├── web_app.py              <span class="c"># stdlib HTTP server + single-page UI</span>
│   └── explainer.html          <span class="c"># this page (generated)</span>
├── engine/native/              <span class="c"># the distance engine</span>
│   ├── engine.h / engine.cpp   <span class="c"># C ABI + bitset precompute</span>
│   └── CMakeLists.txt          <span class="c"># cmake build → libengine.dylib / .so / .dll</span>
├── engine/phase1/              <span class="c"># GPU track — CPU reference (C++)</span>
├── gpu/                        <span class="c"># three-node R&amp;D track (docs, plans, benchmarks)</span>
├── data/                       <span class="c"># the dataset lives here — SQLite only (roster.db, gitignored)</span>
├── tests/                      <span class="c"># parity + native engine tests</span>
├── tools/                      <span class="c"># docs build + DB build (precursor — synthetic_data.py, build_database.py)</span>
├── docs/                       <span class="c"># architecture diagram + audit</span>
└── notebooks/                  <span class="c"># exploration (dev + test)</span></pre>
</section>

</main>
<footer>
  <b>Roster Optimizer</b> — one repo, two pillars: the application and the GPU engine R&amp;D track.
  <div class="footer-chips">
    <span class="chip teal">native C++ engine · bitset scoring</span>
    <span class="chip amber">GPU track · sm_89 · native Windows</span>
    <span class="chip">synthetic nationwide market</span>
  </div>
</footer>
<script>
(function () {
  const bars = document.querySelectorAll('.nav a');
  const sections = [...document.querySelectorAll('section.doc[id]')];
  const links = [...bars];
  const byId = new Map(sections.map(s => [s.id, s]));
  const navFor = (id) => links.find(a => a.getAttribute('href') === '#' + id);
  function activate(id) {
    links.forEach(a => a.classList.remove('active'));
    const a = navFor(id); if (a) a.classList.add('active');
  }
  const obs = new IntersectionObserver((entries) => {
    const cur = entries.filter(e => e.isIntersecting).sort((a, b) => b.intersectionRatio - a.intersectionRatio)[0];
    if (cur) activate(cur.target.id);
  }, { rootMargin: '-45% 0px -50% 0px' });
  sections.forEach(s => obs.observe(s));
})();
</script>
</body>
</html>
"""

def main():
    html = BODY
    html = html.replace("@@MASTER@@", d_master())
    html = html.replace("@@DATA_LAYER@@", d_data_layer())
    html = html.replace("@@ENGINE_GEOMETRY@@", d_engine_geometry())
    html = html.replace("@@ENGINE_BUILD@@", d_engine_build())
    html = html.replace("@@ENGINE_QUERY@@", d_engine_query())
    html = html.replace("@@DATA_STRUCTURE@@", d_data_structure())
    html = html.replace("@@REFERENCE@@", d_numpy_reference())
    html = html.replace("@@SEARCH@@", d_search())
    html = html.replace("@@WEBUI@@", d_webui())
    html = html.replace("@@CLI@@", d_cli())
    html = html.replace("@@GPU@@", d_gpu())
    html = "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"UTF-8\">\n<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n<title>How the Roster Optimizer Works</title>\n<meta name=\"description\" content=\"A detailed, flowchart-style walkthrough of the Roster Optimizer — data layer, distance engine, search loop, web UI.\">\n<style>" + CSS + "</style>\n</head>\n" + html + "\n"
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(html)
    print(f"wrote {OUT} ({len(html)} chars)")

if __name__ == "__main__":
    main()
