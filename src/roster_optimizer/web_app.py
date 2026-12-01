"""Local single-page web UI for the roster optimizer.

Stdlib http.server + vanilla JS. The optimizer engine is held in-process and
guarded by a lock; every mutating endpoint is serialized through the lock so
the interactive "set aside" flow is race-free.

State sources:
  - native engine          (authoritative for the full weighted formula:
                            coverage, distance, and weighted metric columns)
  - Python entity registry (names, provider counts, specialties)
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pandas as pd

from .fast_engine import NativeEngine
from .search import RosterOptimizer
from .config import OptimizerConfig
from .geography import SCOPES, get_scope
from .database import load_all as _load_all, load_payer_roster as _load_payer_roster
from .schema import SCHEMA_VERSION, create_schema
from .selection import Selection, apply_selection, selection_options, validate as _validate_selection


def _parse_network_row(row) -> dict:
    net = {
        "id": row[0], "name": row[1], "state": row[2],
        "counties": json.loads(row[3] or "[]"),
        "specialties": json.loads(row[4] or "[]"),
        "lobs": json.loads(row[5] or "[]"),
        "suite_weight": row[6],
        "weights": json.loads(row[7] or "{}"),
        "radius_mode": row[8], "radius_mi": row[9], "created_at": row[10],
        "states": json.loads(row[11] or "[]") if len(row) > 11 and row[11] else [],
        "radii": json.loads(row[12] or "{}") if len(row) > 12 and row[12] else {},
    }
    if not net["states"] and net["state"]:
        net["states"] = [str(net["state"]).strip().lower()]
    return net


_NET_COLS = ("id, name, state, counties, specialties, lobs, suite_weight, "
             "weights, radius_mode, radius_mi, created_at, states, radii")

# CMS/state-benchmarked adequacy radii, urban tier (locked v1 benchmarks — same
# constants as tools/build_real_database.py RADII; kept here to pre-fill the
# network editor's per-specialty inputs).
URBAN_RADII = {
    "family_medicine": 10, "internal_medicine": 10, "neurology": 25, "psychiatry": 25,
    "cardiology": 15, "pediatrics": 12, "obstetrics_gynecology": 15, "orthopedics": 15,
}


def _net_geo(net: dict) -> dict[str, list[str]]:
    """Map state -> county-name list (empty list = whole state) for a network.

    Counties are stored 'state:county'; bare names attach to the primary state.
    """
    states = [str(s).strip().lower() for s in (net.get("states") or [])] or \
             ([str(net.get("state") or "").strip().lower()] if net.get("state") else [])
    per: dict[str, list[str]] = {s: [] for s in states}
    primary = states[0] if states else ""
    for c in net.get("counties") or []:
        c = str(c).strip().lower()
        if not c:
            continue
        if ":" in c:
            st, name = c.split(":", 1)
            per.setdefault(st, []).append(name)
        elif primary:
            per.setdefault(primary, []).append(c)
    return {s: sorted(set(v)) for s, v in per.items() if s}


def _net_geo_where(geo: dict[str, list[str]]) -> tuple[str, list]:
    """SQL WHERE fragment matching providers inside a network's geography."""
    clauses: list[str] = []
    params: list = []
    for st, counties in geo.items():
        sub = ["lower(p.state) = ?"]
        pp: list = [st]
        if counties:
            sub.append(f"lower(p.county) IN ({','.join('?' * len(counties))})")
            pp += counties
        clauses.append("(" + " AND ".join(sub) + ")")
        params += pp
    return ("(" + " OR ".join(clauses) + ")" if clauses else "0"), params


def _networks_list(db_path, payer_roster: pd.DataFrame) -> dict:
    """Stored network definitions + roster overlap per network.

    Overlap = roster entities whose LOB tags intersect the network's target LOBs
    (all entities when the network targets no LOB yet) that have providers inside
    the network geography (state · counties · specialties).
    """
    if db_path is None:
        return {"networks": []}
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            f"SELECT {_NET_COLS} FROM networks WHERE session = 'default' ORDER BY id").fetchall()
        nets = [_parse_network_row(r) for r in rows]
        for net in nets:
            cand: list[int] = []
            if len(payer_roster):
                targets = set(net["lobs"])
                for _, r in payer_roster.iterrows():
                    if not targets or (set(r["lobs"]) & targets):
                        cand.append(int(float(r["entity_id"])))  # type: ignore[reportArgumentType]
            overlap = {"entities": 0, "providers_here": 0, "providers_total": 0}
            net["geo"] = _net_geo(net)
            if cand:
                marks = ",".join("?" * len(cand))
                geo_where, geo_params = _net_geo_where(net["geo"])
                where = [f"entity_id IN ({marks})", geo_where]
                params: list = cand + geo_params
                if net["specialties"]:
                    where.append(f"specialty IN ({','.join('?' * len(net['specialties']))})")
                    params += list(net["specialties"])
                n_providers, n_entities = conn.execute(
                    f"SELECT COUNT(*), COUNT(DISTINCT entity_id) FROM providers p "
                    f"WHERE {' AND '.join(where)}", params).fetchone()
                overlap = {
                    "entities": int(n_entities),
                    "providers_here": int(n_providers),
                    "providers_total": int(float(  # type: ignore[reportArgumentType]
                        payer_roster[payer_roster["entity_id"].isin(cand)]["providers"].sum())),
                }
            net["overlap"] = overlap
    finally:
        conn.close()
    return {"networks": nets}


def _save_network(db_path, body: dict) -> tuple[int, str | None]:
    """Insert (or update when body['id'] present) a network definition.

    Returns (network_id, error).
    """
    name = str(body.get("name") or "").strip()
    states = sorted({str(s).strip().lower() for s in (body.get("states") or []) if str(s).strip()})
    if not states and body.get("state"):
        states = [str(body["state"]).strip().lower()]
    if not name or not states:
        return 0, "name and state are required"
    primary = states[0]

    def _county(c: str) -> str:
        c = str(c).strip().lower()
        return c if ":" in c else f"{primary}:{c}"

    counties = sorted({_county(c) for c in (body.get("counties") or []) if str(c).strip()})
    specialties = sorted({str(s).strip() for s in (body.get("specialties") or []) if str(s).strip()})
    lobs = sorted({str(lob).strip() for lob in (body.get("lobs") or []) if str(lob).strip()})
    try:
        suite = float(body.get("suite_weight", 1.0))
    except (TypeError, ValueError):
        suite = 1.0
    weights = body.get("weights") if isinstance(body.get("weights"), dict) else {}
    mode = str(body.get("radius_mode") or "dataset")
    radius_mode = mode if mode in ("dataset", "global", "specialty") else "dataset"
    radius_raw = body.get("radius_mi")
    radius_mi = None
    if radius_raw not in (None, ""):
        try:
            radius_mi = float(radius_raw)
        except (TypeError, ValueError):
            radius_mi = None
    raw = body.get("radii")
    radii: dict[str, float] = {}
    raw_radii = raw if isinstance(raw, dict) else {}
    for sp, v in raw_radii.items():
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f > 0:
            radii[str(sp)] = f
    if radius_mode == "specialty" and not radii:
        radii = dict(URBAN_RADII)
    if radius_mode == "global" and radius_mi is None:
        radius_mi = 15.0
    conn = sqlite3.connect(str(db_path))
    try:
        if body.get("id"):
            conn.execute(
                "UPDATE networks SET name = ?, state = ?, states = ?, counties = ?, specialties = ?, "
                "lobs = ?, suite_weight = ?, weights = ?, radius_mode = ?, radius_mi = ?, radii = ? "
                "WHERE id = ? AND session = 'default'",
                (name, primary, json.dumps(states), json.dumps(counties), json.dumps(specialties), json.dumps(lobs),
                 suite, json.dumps(weights), radius_mode, radius_mi, json.dumps(radii), int(body["id"])))
            nid = int(body["id"])
        else:
            cur = conn.execute(
                "INSERT INTO networks (session, name, state, states, counties, specialties, lobs, "
                "suite_weight, weights, radius_mode, radius_mi, radii) "
                "VALUES ('default', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, primary, json.dumps(states), json.dumps(counties), json.dumps(specialties), json.dumps(lobs),
                 suite, json.dumps(weights), radius_mode, radius_mi, json.dumps(radii)))
            nid = int(cur.lastrowid or 0)
        conn.commit()
    finally:
        conn.close()
    return nid, None

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Roster Optimizer</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         margin: 0; background: #fafaf8; color: #1a1a1a; display: flex; min-height: 100vh; }
  h1 { font-size: 20px; margin: 0 0 4px; letter-spacing: -0.2px; }
  .sub { color: #666; font-size: 13px; margin-bottom: 20px; }
  .sidebar { width: 244px; flex-shrink: 0; background: #0f1c2e; color: #b8c3d8;
             position: sticky; top: 0; height: 100vh; overflow-y: auto;
             display: flex; flex-direction: column; }
  .sidebar .brand { padding: 22px 20px 16px; border-bottom: 1px solid #22304d; }
  .sidebar .brand h1 { color: #fff; font-size: 17px; letter-spacing: -0.3px; margin: 0 0 3px; }
  .sidebar .brand .brand-sub { color: #7f8fa8; font-size: 11px; letter-spacing: 0.4px; text-transform: uppercase; }
  .sidebar .nav { padding: 12px 0; display: flex; flex-direction: column; gap: 2px; }
  .sidebar .nav-item { display: flex; align-items: center; gap: 11px; padding: 11px 20px;
                       color: #b8c3d8; cursor: pointer; text-decoration: none; font-size: 14px;
                       border-left: 3px solid transparent; user-select: none; }
  .sidebar .nav-item:hover { background: #1a2a44; color: #fff; }
  .sidebar .nav-item.active { background: #1e2a4a; color: #5eead4; border-left-color: #5eead4; }
  .sidebar .nav-item .icon { width: 18px; text-align: center; font-size: 15px; opacity: 0.9; }
  .sidebar .nav-item .badge { margin-left: auto; font-size: 9.5px; font-weight: 700; letter-spacing: 0.6px;
                              text-transform: uppercase; color: #8d99ae; background: #2a3a58;
                              padding: 2px 6px; border-radius: 4px; }
  .sidebar .nav-item.active .badge { color: #0f1c2e; background: #5eead4; }
  .sidebar .side-foot { margin-top: auto; padding: 16px 20px; border-top: 1px solid #22304d; font-size: 11px; color: #6d7c96; line-height: 1.5; }
  .main { flex: 1; min-width: 0; padding: 22px 28px; }
  .main-head { display: flex; align-items: baseline; gap: 14px; margin-bottom: 16px; }
  .main-head h1 { font-size: 22px; margin: 0; }
  .main-head .sub { color: #777; font-size: 13px; margin: 0; }
  .view { display: none; }
  .view.active { display: block; }
  .soon { background: #fff; border: 1px dashed #d8d8d0; border-radius: 10px; padding: 28px 26px; max-width: 760px; }
  .soon h2 { font-size: 17px; margin: 0 0 10px; color: #1e2a4a; }
  .soon p { color: #4a5568; font-size: 13.5px; line-height: 1.65; margin: 0 0 8px; }
  .soon .hint { display: inline-block; font-size: 11px; font-weight: 700; letter-spacing: 0.9px; text-transform: uppercase;
                color: #b45309; background: #fff6ea; border-radius: 5px; padding: 4px 10px; margin-bottom: 12px; }
  .soon a { color: #0e7a6f; font-weight: 600; text-decoration: none; }
  .soon a:hover { text-decoration: underline; }
  @media (max-width: 900px) {
    body { flex-direction: column; }
    .sidebar { width: 100%; height: auto; position: static; }
    .sidebar .nav { flex-direction: row; flex-wrap: wrap; gap: 4px; }
    .sidebar .nav-item { border-left: none; border-bottom: 3px solid transparent; padding: 10px 12px; }
    .sidebar .nav-item.active { border-bottom-color: #5eead4; border-left-color: transparent; }
    .sidebar .side-foot { display: none; }
    .main { padding: 16px; }
  }
  .docs-link { color: #0e7a6f; font-weight: 700; text-decoration: none; }
  .docs-link:hover { text-decoration: underline; }
  .doc-tabs { display: flex; gap: 8px; flex-wrap: wrap; }
  .doc-tab { border: 1px solid #cfdcd9; padding: 6px 14px; border-radius: 16px;
             cursor: pointer; font-size: 13px; background: #f2f7f6; color: #31423f; }
  .doc-tab.on { background: #0e7a6f; color: #fff; border-color: #0e7a6f; }
  .doc-fig { border: 1px solid #dfe7e5; border-radius: 10px; padding: 12px 14px;
             margin-bottom: 14px; background: #fbfdfd; }
  .doc-fig h3 { margin: 0 0 8px; font-size: 12px; color: #0b5d54;
                text-transform: uppercase; letter-spacing: 0.06em; }
  .doc-fig svg { width: 100%; height: auto; display: block; }
  .hw-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 12px; }
  .hw-card { border: 1px solid #dfe7e5; border-radius: 10px; padding: 12px 14px; background: #fff; }
  .hw-card h4 { margin: 0 0 2px; font-size: 14px; }
  .hw-card .role { font-size: 11.5px; color: #0e7a6f; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; }
  .hw-card .row { font-size: 12.5px; margin: 3px 0; color: #31423f; }
  .doc-chip { display: inline-block; background: #eef5f4; border: 1px solid #d5e2df;
              border-radius: 10px; padding: 2px 9px; font-size: 11.5px; margin: 3px 3px 0 0; }
  .doc-note { font-size: 12px; color: #5c6b6a; margin-top: 8px; }
  .doc-body table.payer-table { margin-top: 6px; }
  .cards { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 20px; }
  .geo-bar { display: flex; align-items: center; gap: 10px; background: #fff; border: 1px solid #e5e5e0;
             border-radius: 10px; padding: 10px 14px; margin-bottom: 16px; font-size: 13px; }
  .geo-bar label { font-size: 11px; color: #777; text-transform: uppercase; letter-spacing: 0.8px; font-weight: 700; }
  .geo-bar select { font-size: 13px; font-weight: 600; padding: 5px 8px; border-radius: 6px; border: 1px solid #ddd; background: #fafaf8; color: #1e2a4a; cursor: pointer; }
  .geo-bar select:disabled { opacity: 0.55; cursor: default; }
  .geo-bar .muted { font-size: 11.5px; }
  .sel-bar { display: grid; grid-template-columns: 1.35fr 1fr 0.9fr auto; gap: 14px; align-items: start;
             background: #fff; border: 1px solid #e5e5e0; border-radius: 10px; padding: 12px 14px; margin-bottom: 16px; }
  .sel-group > label { display: block; font-size: 11px; color: #777; text-transform: uppercase; letter-spacing: 0.8px; font-weight: 700; margin-bottom: 7px; }
  .sel-checkgrid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 3px 12px; max-height: 150px; overflow-y: auto; padding-right: 4px; }
  .sel-check { display: flex; align-items: center; gap: 6px; font-size: 12px; color: #1e2a4a; padding: 2px 0; cursor: pointer; }
  .sel-check input { margin: 0; accent-color: #0f1c2e; }
  .sel-check .muted { font-size: 10.5px; color: #999; font-variant-numeric: tabular-nums; }
  .sel-pills { display: flex; flex-wrap: wrap; gap: 5px; }
  .sel-pill { display: inline-flex; align-items: center; gap: 5px; font-size: 11.5px; padding: 3px 9px; border-radius: 99px;
              border: 1px solid #e0e0da; background: #fafaf8; color: #4a5568; cursor: pointer; user-select: none; }
  .sel-pill input { margin: 0; accent-color: #0f1c2e; }
  .sel-pill.on { border-color: #0f1c2e; background: #0f1c2e; color: #fff; }
  .sel-pill.on input { accent-color: #5eead4; }
  .sel-pill.on .muted { color: #b8c3d8; }
  .sel-radius .radio-row { display: flex; align-items: center; gap: 7px; font-size: 12px; color: #1e2a4a; padding: 2px 0; cursor: pointer; }
  .sel-radius .radio-row input[type=number] { width: 62px; padding: 4px 6px; border: 1px solid #ddd; border-radius: 6px; font-size: 12px; }
  .sel-radius .radio-row input[type=number]:disabled { opacity: 0.45; }
  .sel-radius .radio-row input[type=radio] { accent-color: #0f1c2e; }
  .sel-actions { display: flex; flex-direction: column; gap: 6px; justify-content: center; }
  .sel-actions .btn { padding: 9px 18px; border-radius: 8px; border: none; background: #0f1c2e; color: #fff; font-size: 12.5px; font-weight: 600; cursor: pointer; white-space: nowrap; }
  .sel-actions .btn:disabled { opacity: 0.5; cursor: default; }
  .sel-actions .btn.ghost { background: #f1f1ed; color: #333; }
  @media (max-width: 1000px) { .sel-bar { grid-template-columns: 1fr 1fr; } }
  @media (max-width: 640px) { .sel-bar { grid-template-columns: 1fr; } }
  .card { background: #fff; border: 1px solid #e5e5e0; border-radius: 10px; padding: 14px; }
  .card .n { font-size: 26px; font-weight: 700; letter-spacing: -0.5px; }
  .card .l { font-size: 11px; color: #777; text-transform: uppercase; letter-spacing: 0.8px; }
  .panel { background: #fff; border: 1px solid #e5e5e0; border-radius: 10px; padding: 16px; margin-bottom: 16px; }
  .panel-title { font-size: 13px; text-transform: uppercase; letter-spacing: 0.8px; color: #555; margin: 0 0 12px; }
  .panel-head { display: flex; gap: 10px; align-items: center; margin: 0 0 14px; flex-wrap: wrap; padding-bottom: 12px; border-bottom: 1px solid #f0f0ec; }
  button { background: #1e2a4a; color: #fff; border: none; border-radius: 6px; padding: 8px 14px;
           font-size: 12.5px; font-weight: 600; cursor: pointer; }
  button:hover { background: #2a3760; }
  button:disabled { opacity: 0.55; cursor: default; }
  button.small { padding: 4px 9px; font-size: 11.5px; border-radius: 5px; }
  button.aside-btn { background: #d97706; }
  button.aside-btn:hover { background: #b45309; }
  button.ghost { background: #fff; color: #333; border: 1px solid #ddd; box-shadow: none; }
  button.ghost:hover { background: #f4f4f1; }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th { text-align: left; font-size: 11px; text-transform: uppercase; color: #777; letter-spacing: 0.6px;
       padding: 0 8px 8px 0; border-bottom: 1px solid #e5e5e0; }
  td { padding: 7px 8px 7px 0; border-bottom: 1px solid #f0f0ec; vertical-align: middle; }
  tr:last-child td { border-bottom: none; }
  .badge { display: inline-block; padding: 2px 8px; background: #eef7f6; color: #0e7a6f; border-radius: 999px;
           font-size: 11px; font-weight: 600; margin-right: 4px; }
  .aside-tag { display: inline-block; padding: 2px 8px; background: #fff6ea; color: #d97706; border-radius: 999px;
               font-size: 11px; font-weight: 600; margin-right: 4px; }
  .delta.pos { color: #0e7a6f; font-weight: 600; white-space: nowrap; }
  .delta.zero { color: #999; }
  .muted { color: #777; font-size: 11.5px; }
  .sec-h { font-size: 12px; font-weight: 700; color: #333; text-transform: uppercase; letter-spacing: 0.5px; }
  .sec-h .muted { font-weight: 400; text-transform: none; letter-spacing: 0; font-size: 11.5px; }
  .obj-row { display: grid; grid-template-columns: minmax(150px, 220px) 1fr 84px 26px; gap: 10px; align-items: center; padding: 7px 0; border-bottom: 1px solid #f0f0ec; }
  .obj-row:last-child { border-bottom: none; }
  .obj-row.readonly { grid-template-columns: minmax(150px, 220px) 1fr; }
  .obj-row .obj-label { font-size: 13px; font-weight: 600; display: flex; align-items: center; gap: 7px; }
  .obj-row .obj-label input[type=checkbox] { width: 15px; height: 15px; accent-color: #0e7a6f; }
  .obj-row .obj-val { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; color: #0e7a6f; font-weight: 700; text-align: right; }
  .obj-row.readonly .obj-val { color: #0f1c2e; }
  .obj-row input[type=range] { width: 100%; accent-color: #1e2a4a; }
  .obj-row.off input[type=range], .obj-row.off .obj-val, .obj-row.off .obj-label { opacity: 0.4; }
  .payer-roster { background: #fbf9f2; border: 1px solid #ece5d3; border-radius: 12px; padding: 14px 16px; margin-bottom: 16px; }
  .payer-roster .panel-title { margin-bottom: 10px; }
  .payer-rollup { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 12px; }
  .payer-rollup .card { flex: 1 1 130px; background: #fff; border-radius: 10px; }
  .payer-rollup .n { color: #0e7a6f; }
  .payer-table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  .payer-table th { text-align: left; color: #999; font-size: 10.5px; text-transform: uppercase; letter-spacing: 0.06em; padding: 6px 8px 6px 0; border-bottom: 1px solid #e8e0cd; }
  .payer-table td { padding: 7px 8px 7px 0; border-bottom: 1px solid #f2ecdf; vertical-align: middle; }
  .payer-table tr:last-child td { border-bottom: none; }
  .universe-toolbar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin: 10px 0; }
  .universe-toolbar input, .universe-toolbar select {
    padding: 7px 9px; border: 1px solid #d8d0bd; border-radius: 8px; background: #fff;
    color: inherit; font: inherit; font-size: 12.5px; min-width: 150px; flex: 1;
  }
  .universe-toolbar input[type="search"] { flex: 2; min-width: 200px; }
  .universe-toolbar .pager-info { font-size: 11.5px; color: #777; white-space: nowrap; }
  .lob-badge { display: inline-block; background: #eef7f6; color: #0e7a6f; border: 1px solid #b8e2dc; border-radius: 999px; padding: 2px 9px; font-size: 10.5px; font-weight: 600; margin-right: 4px; margin-bottom: 2px; }
  .lob-badge.no-lob { background: #f5f5f3; color: #999; border-color: #e2e2de; font-weight: 400; }
  .lob-edit-btn { border: 1px solid transparent; background: none; color: #0e7a6f; font-size: 10.5px; cursor: pointer; padding: 2px 7px; border-radius: 999px; vertical-align: middle; }
  .lob-edit-btn:hover { border-color: #b8e2dc; background: #eef7f6; }
  .lob-edit { display: flex; flex-wrap: wrap; gap: 4px; align-items: center; }
  .lob-pill { border: 1px solid #d5d0c4; background: #faf8f3; color: #8a8577; border-radius: 999px; padding: 2px 9px; font-size: 10.5px; font-weight: 600; cursor: pointer; }
  .lob-pill.on { background: #0e7a6f; border-color: #0e7a6f; color: #fff; }
  .net-card { border: 1px solid #e5e5e0; border-radius: 10px; padding: 12px 14px; margin: 10px 0; background: #fcfbf8; }
  .net-card-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 2px; }
  .lob-new { border: 1px solid #d5d0c4; border-radius: 6px; padding: 3px 7px; font-size: 11px; width: 110px; }
  .muted.in-scope-note { color: #0e7a6f; font-weight: 600; }
  .muted.out-scope-note { color: #c2410c; font-weight: 600; }
  .view-intro { background: #fbf9f2; border: 1px solid #ece5d3; border-radius: 10px; padding: 12px 16px; font-size: 12.5px; line-height: 1.55; color: #4a5568; margin-bottom: 14px; }
  .obj-total { display: flex; gap: 16px; align-items: center; font-size: 11.5px; color: #777; margin-top: 10px; padding-top: 10px; border-top: 1px dashed #e5e5e0; }
  .obj-total b { color: #0e7a6f; }
  details.sec { border-bottom: 1px solid #f0f0ec; padding-bottom: 12px; margin-bottom: 12px; }
  details.sec:last-of-type { border-bottom: none; padding-bottom: 0; margin-bottom: 0; }
  details.sec summary { list-style: none; cursor: pointer; display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 2px 0 8px; user-select: none; }
  details.sec summary::-webkit-details-marker { display: none; }
  details.sec .caret { color: #999; font-size: 11px; transition: transform 0.15s; }
  details.sec:not([open]) .caret { transform: rotate(-90deg); }
  #roster-empty { padding: 2px 0 6px; }
  td.num, th.num { width: 34px; min-width: 34px; text-align: center; color: #0e7a6f; font-weight: 700; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; white-space: nowrap; }
  td.run { color: #55606e; font-size: 11px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; white-space: nowrap; }
  .swap-out { background: #fff6ea; color: #b45309; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; }
  .swap-in  { background: #eef7f6; color: #0e7a6f; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; }
  .swap-arrow { color: #999; margin: 0 6px; font-weight: 700; }
  #plan-section { border-bottom: 1px solid #f0f0ec; padding-bottom: 12px; margin-bottom: 12px; }
  #plan-section .sec-h { margin-bottom: 8px; }
  .final-line { background: #0f1c2e; color: #fff; border-radius: 8px; padding: 10px 14px; font-size: 12px; margin-top: 10px; }
  .final-line .muted { color: #8d99ae; }
  .final-line strong { color: #5eead4; }
  .row-actions button { margin-right: 6px; }
  #log { background: #0f1c2e; color: #b8c3d8; border-radius: 8px; padding: 12px 16px; font-size: 11.5px;
        font-family: ui-monospace, SFMono-Regular, Menlo, monospace; white-space: pre-wrap;
        max-height: 180px; overflow: auto; }
</style>
</head>
<body>
  <aside class="sidebar">
    <div class="brand">
      <h1>Roster Optimizer</h1>
      <div class="brand-sub">Native C++ · coverage engine</div>
    </div>
    <nav class="nav">
      <a class="nav-item active" data-view="roster" href="#"><span class="icon">◐</span>Roster</a>
      <a class="nav-item" data-view="networks" href="#"><span class="icon">◎</span>Networks</a>
      <a class="nav-item" data-view="optimization" href="#"><span class="icon">⚙</span>Optimization</a>
      <a class="nav-item" data-view="universe" href="#"><span class="icon">⚕</span>Healthcare Universe</a>
      <a class="nav-item" data-view="docs" href="#"><span class="icon">▤</span>Documentation</a>
    </nav>
    <div class="side-foot">Real CMS data — 264,731 entities · 2.17M members<br>Native C++ bitset engine · no cloud dependency</div>
  </aside>

  <main class="main">
  <div class="main-head">
    <h1 id="view-title">Roster</h1>
    <p class="sub" id="view-subtitle">Payer-level master roster · contracted entities × LOBs</p>
  </div>

  <div class="view active" data-view="roster">
  <div class="payer-roster" id="payer-roster">
    <h2 class="panel-title">Payer roster <span class="muted" id="payer-count"></span></h2>
    <div class="payer-rollup" id="payer-rollup"></div>
    <table class="payer-table" id="payer-table">
      <thead><tr><th>Entity</th><th>LOBs</th><th title="providers in the current geography · total contracted providers">Providers (here · total)</th><th>Specialties</th><th>Counties</th><th></th></tr></thead>
      <tbody id="payer-rows"></tbody>
    </table>
    <div class="muted" id="payer-empty" style="padding: 8px 0;">— no payer roster contracted yet —</div>
  </div>

  <p class="view-intro">The payer-level master roster — every contracted entity across the payer's networks, tagged with their line-of-business (LOB). The demo scope + network definition live in <strong>Networks</strong>; the optimizer and plan live in <strong>Optimization</strong>.</p>

  </div><!-- /view[roster] -->

  <div class="view" data-view="networks">
    <p class="view-intro">A network is a stored definition — name · target LOBs · geography (state, counties) · specialty scope · thresholds · objective · network weight. Build them here; per-network scoring arrives with the engine cache (Phase 2).</p>

    <div class="panel">
      <h2 class="panel-title" style="display:flex;align-items:center;gap:10px">Networks
        <button class="small" id="net-new">+ New network</button></h2>
      <div id="net-suite-summary" style="margin-bottom:12px"></div>
      <div id="net-empty" class="muted">No networks yet — create the first one.</div>
      <div id="net-list"></div>
    </div>

    <div class="panel" id="net-editor-panel" style="display:none">
      <h2 class="panel-title" id="net-editor-title">New network</h2>
      <div class="net-form">
        <div class="sel-group" style="margin-bottom:10px">
          <label>Name</label>
          <input type="text" id="net-name" placeholder="e.g. SE Michigan — Commercial" size="34">
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>States <span class="muted">type + Enter to add · click a chip to remove</span></label>
          <input type="text" id="net-state-input" list="net-state-list" placeholder="add state…" autocomplete="off" size="14">
          <datalist id="net-state-list"></datalist>
          <div id="net-state-chips" style="margin-top:5px"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Counties <span class="muted">type + Enter to add · click a chip to remove · none selected = all in state</span></label>
          <input type="text" id="net-county-input" list="net-county-list" placeholder="add county…" autocomplete="off" size="22">
          <datalist id="net-county-list"></datalist>
          <div id="net-county-chips" style="margin-top:5px"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Specialties <span class="muted">none selected = all</span></label>
          <div id="net-specialties" class="sel-pills"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Target LOBs <span class="muted">none selected = all LOBs</span></label>
          <div id="net-lobs" class="sel-pills"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Thresholds</label>
          <label class="radio-row"><input type="radio" name="net-radius-mode" value="dataset" checked> Dataset radii — CMS benchmarks per county tier × specialty</label>
          <label class="radio-row"><input type="radio" name="net-radius-mode" value="specialty"> Per specialty — one radius per specialty, uniform across the network</label>
          <div id="net-radii-grid" style="display:none;margin:4px 0 2px 18px"></div>
          <label class="radio-row"><input type="radio" name="net-radius-mode" value="global"> Global — one radius for every specialty, everywhere in the network
            <input type="number" id="net-radius-miles" min="1" max="100" step="1" value="15"> mi</label>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Objective — adequacy + access weights must sum to 1 <span class="muted">(stored, not yet scored)</span></label>
          <div id="net-weights"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Network weight <span class="muted" title="How much this network counts in the objective across all your networks — its share of the collective optimization once the roster optimizer scores the whole suite together (Phase 3). Higher weight = more influence; equal weights = all networks matter equally.">ℹ relative importance in the all-networks objective (used by the collective optimizer)</span></label>
          <input type="number" id="net-suite-weight" min="0" max="10" step="0.1" value="1" size="4">
        </div>
        <div class="sel-actions" style="margin-top:12px">
          <button id="net-save" class="btn">Save network</button>
          <button id="net-cancel" class="btn ghost">Cancel</button>
        </div>
      </div>
    </div>

  </div><!-- /view[networks] -->

  <div class="view" data-view="optimization">
  <div class="cards" id="cards"></div>

  <div class="panel" id="roster-panel">
    <h2 class="panel-title">Roster &amp; recommendations</h2>
    <details class="sec" id="roster-sec" open>
      <summary>
        <span class="sec-h">Current roster <span class="muted" id="roster-count">(0)</span></span>
        <span class="caret">▾</span>
      </summary>
      <div id="roster-empty" class="muted">— empty · hit Optimize below, or add entities in the pool —</div>
      <table class="roster-table" id="roster-table">
        <thead>
          <tr><th>Entity</th><th>Providers</th><th>Specialties</th><th>Δ vs current</th><th></th></tr>
        </thead>
        <tbody id="roster-rows"></tbody>
      </table>
    </details>

    <details class="sec" id="aside-sec">
      <summary>
        <span class="sec-h">Set Asides <span class="muted" id="aside-count">(0)</span></span>
        <span class="caret">▾</span>
      </summary>
      <div id="aside-empty" class="muted">— nothing set aside —</div>
      <table class="roster-table" id="aside-table">
        <thead>
          <tr><th>Entity</th><th>Providers</th><th>Specialties</th><th>Δ vs current</th><th></th></tr>
        </thead>
        <tbody id="aside-rows"></tbody>
      </table>
    </details>

    <details class="sec" id="pool-sec">
      <summary>
        <span class="sec-h">All pool entities <span class="muted" id="pool-count">(0)</span></span>
        <span class="caret">▾</span>
      </summary>
      <table class="pool-table">
        <thead>
          <tr><th>Entity</th><th>Providers</th><th>Specialties</th><th>Δ vs current</th><th></th></tr>
        </thead>
        <tbody id="pool-rows"></tbody>
      </table>
    </details>
  </div>


    <div class="panel" id="objective-panel">
      <h2 class="panel-title">Objectives <span class="muted" id="obj-total"></span></h2>
      <div class="panel-head">
        <button id="optimize-btn">Optimize (Phase 1)</button>
        <button id="clear-btn" class="ghost">Clear roster</button>
        <button id="unaside-btn" class="ghost">Undo all set-asides</button>
        <span class="muted" id="optimizing"></span>
      </div>
      <div id="objective-rows"></div>
      <div class="obj-total" id="objective-total"></div>
    </div>

    <div class="panel" id="plan-panel">
      <div id="plan-section">
        <div class="sec-h">Optimized Roster Plan <span class="muted" id="plan-count"></span><span class="muted" id="plan-updating" style="display:none">— re-optimizing…</span></div>
        <div class="muted" id="plan-hint">— click Optimize (or any add / remove / set-aside) to see the recommended roster in order —</div>
        <table class="plan-table" id="plan-table" style="display:none">
          <thead>
            <tr><th class="num">#</th><th>Entity</th><th>Providers</th><th>Specialties</th><th>Δ added</th><th>Running</th><th></th></tr>
          </thead>
          <tbody id="plan-rows"></tbody>
        </table>
        <div class="final-line" id="plan-final" style="display:none"></div>
      </div>
    </div>

    <div class="panel">
      <h2 class="panel-title">Status log</h2>
      <div id="log">— nothing yet —</div>
    </div>
  </div><!-- /view[optimization] -->

  <div class="view" data-view="universe">
    <p class="view-intro">The full available universe — <strong>every entity nationwide</strong>, independent of the geography scope (the scope only drives the live scoring). LOB tags are contract-level (they live on the roster), so the universe shows none. Click <strong>Add</strong> to contract an entity to the payer roster (it tags <strong>commercial</strong>, the one LOB this demo serves); out-of-scope entities become live in the engine the moment a geography covers them.</p>
    <div class="payer-roster" id="universe-panel">
      <h2 class="panel-title">Healthcare Universe <span class="muted" id="universe-count"></span></h2>
      <div class="payer-rollup" id="universe-rollup"></div>
      <div class="universe-toolbar" id="universe-toolbar">
        <input type="search" id="uni-q" placeholder="Search entity name…">
        <select id="uni-state"><option value="">All states</option></select>
        <select id="uni-specialty"><option value="">All specialties</option></select>
        <input type="search" id="uni-county" list="uni-county-list" placeholder="County (e.g. wayne)…">
        <datalist id="uni-county-list"></datalist>
        <button class="small" id="uni-apply">Apply</button>
        <button class="small ghost" id="uni-reset">Reset</button>
        <button class="small ghost" id="uni-prev">‹ Prev</button>
        <button class="small ghost" id="uni-next">Next ›</button>
        <span class="pager-info" id="uni-page-info"></span>
      </div>
      <table class="payer-table" id="universe-table">
        <thead><tr><th>Entity</th><th>Providers</th><th>Specialties</th><th>Counties</th><th></th></tr></thead>
        <tbody id="universe-rows"></tbody>
      </table>
      <div class="muted" id="universe-empty" style="padding: 8px 0;">— empty —</div>
    </div>
  </div><!-- /view[universe] -->

  <div class="view" data-view="docs">
    <div class="doc-tabs" id="doc-tabs"></div>
    <div id="doc-body" style="margin-top:14px"></div>
  </div><!-- /view[docs] -->

  </main><!-- /main -->

<script>
const state = { score: 0, access: 0, distance: 0, access_weight: 1, distance_weight: 0, weights: {}, urban_radii: {}, plan: null, roster: [], aside: [], rows: [], providers: 0, log: '', scope: null, scopes: [], payer_roster: [], payer_rollup: null, universe_rows: [], universe_total: 0, universe_offset: 0, universe_limit: 50, universe_q: '', universe_state: '', universe_specialty: '', universe_county: '', universe_rollup: null, networks: [] };
let lobEdit = null;  // { entity, lobs } — inline LOB editor on the Roster page
function pct(x) { return Number(x).toFixed(2) + '%'; }
function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }

const VIEW_TITLES = { roster: 'Roster', networks: 'Networks', optimization: 'Optimization', universe: 'Healthcare Universe', docs: 'Documentation' };
const VIEW_SUBS = {
  roster: 'Payer-level master roster · contracted entities × LOBs',
  networks: 'Network definitions — geography × specialties × thresholds × objective',
  optimization: 'Objectives + roster + plan',
  universe: 'The full available universe — every entity the payer could contract from',
  docs: 'How this system is built — diagrams first',
};

function showView(name) {
  document.querySelectorAll('.sidebar .nav-item').forEach(el => {
    el.classList.toggle('active', el.dataset.view === name);
  });
  document.querySelectorAll('.view').forEach(el => {
    el.classList.toggle('active', el.dataset.view === name);
  });
  const title = document.getElementById('view-title');
  if (title) title.textContent = VIEW_TITLES[name] || 'Roster';
  const sub = document.getElementById('view-subtitle');
  if (sub) sub.textContent = VIEW_SUBS[name] || '';
}

document.querySelectorAll('.sidebar .nav-item').forEach(el => {
  el.addEventListener('click', (e) => {
    e.preventDefault();
    showView(el.dataset.view);
  });
});

// Deep link: /#docs, /#roster, /#universe … opens that view on load.
// A second segment picks a Documentation sub-tab: /#docs/scoring
(function openLinkedView() {
  const want = (location.hash || '').replace(/^#/, '').split('/')[0];
  if (!want) return;
  const nav = document.querySelector('.nav-item[data-view="' + want + '"]');
  if (nav) nav.click();
})();

// ---- Documentation sub-tabs -------------------------------------------------
// To add a section: append one entry to DOC_TABS and write its render fn.
const DOC_TABS = [
  { id: 'scoring',   label: 'Scoring Engine',  render: renderDocScoring },
  { id: 'hardware',  label: 'Hardware Stack',  render: renderDocHardware },
  { id: 'datalayer', label: 'Data Layer',      render: renderDocDataLayer },
];
let docTab = 'scoring';

function renderDocs() {
  const bar = document.getElementById('doc-tabs');
  const body = document.getElementById('doc-body');
  if (!bar || !body) return;
  // Deep link: /#docs/scoring · /#docs/hardware · /#docs/datalayer (one-shot)
  const parts = (location.hash || '').split('/');
  if (parts[0] === '#docs' && parts[1]) {
    docTab = parts[1].replace(/[^a-z]/g, '');
    history.replaceState(null, '', '#docs');
  }
  bar.innerHTML = '';
  for (const t of DOC_TABS) {
    const b = document.createElement('div');
    b.className = 'doc-tab' + (t.id === docTab ? ' on' : '');
    b.textContent = t.label;
    b.addEventListener('click', () => { docTab = t.id; renderDocs(); });
    bar.appendChild(b);
  }
  body.innerHTML = (DOC_TABS.find(t => t.id === docTab) || DOC_TABS[0]).render();
}

function fig(title, svg) { return `<div class="doc-fig"><h3>${title}</h3>${svg}</div>`; }
function svgText(x, y, s, attrs) {
  return `<text x="${x}" y="${y}" ${attrs ? `style="${attrs}"` : ''}>${s}</text>`;
}
function svgCard(x, y, w, h, stroke) {
  return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="10" fill="#fff" stroke="${stroke || '#c3d2ce'}" stroke-width="1.4"/>`;
}
function svgArrow(x1, y1, x2, y2, dashed) {
  return `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="#0e7a6f" stroke-width="1.6" ${dashed ? 'stroke-dasharray="5 4"' : ''} marker-end="url(#docArrow)"/>`;
}
const SVG_DEFS = `<defs><marker id="docArrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="#0e7a6f"/></marker></defs>`;
const T_TITLE = 'font-size:14px;font-weight:700;fill:#0b5d54';
const T_SUB = 'font-size:11.5px;fill:#5c6b6a';
const T_BODY = 'font-size:11.5px;fill:#31423f';
const T_LBL = 'font-size:10.5px;fill:#0e7a6f;font-weight:600';

const GEO = {"wayne":{"stats":{"spec":"cardiology","county":"wayne","r":45.0,"rho":21.6,"reach":66.6,"members":8762,"in_reach":1135,"covering":1119,"in_county":371,"cov_in":371,"cov_out_county":621,"cov_out_state":127},"members":[[-83.206,42.2254],[-83.2214,42.2415],[-83.23,42.2443],[-83.2051,42.2527],[-83.2192,42.2577],[-83.2031,42.2692],[-83.5378,42.1219],[-83.528,42.1534],[-83.4829,42.158],[-83.5284,42.1966],[-83.4896,42.1966],[-83.4887,42.207],[-83.5185,42.2158],[-83.4732,42.2098],[-83.4678,42.2337],[-83.4502,42.2269],[-83.464,42.2429],[-83.1484,42.2973],[-83.1916,42.3095],[-83.177,42.2746],[-83.1718,42.2842],[-83.2607,42.3023],[-83.2384,42.2842],[-83.2307,42.2858],[-83.2792,42.2897],[-83.269,42.2935],[-83.2567,42.2985],[-83.246,42.3006],[-83.2454,42.3042],[-83.2444,42.3144],[-83.2829,42.2711],[-83.259,42.277],[-83.246,42.2741],[-83.2802,42.2792],[-83.1723,42.3179],[-83.1868,42.3232],[-83.1687,42.3255],[-83.1832,42.3335],[-83.1824,42.3381],[-83.1842,42.343],[-83.1806,42.3451],[-83.1563,42.3514],[-83.3072,42.314],[-83.2739,42.327],[-83.2911,42.3324],[-83.2728,42.3354],[-83.2925,42.3364],[-83.2825,42.3412],[-83.2672,42.3489],[-83.2678,42.357],[-83.2767,42.3143],[-83.2642,42.3224],[-83.2745,42.0829],[-83.2667,42.0944],[-83.3058,42.1084],[-83.2731,42.1114],[-83.2677,42.1202],[-83.2767,42.1429],[-83.3209,42.3139],[-83.3745,42.3192],[-83.3327,42.3224],[-83.3456,42.3252],[-83.3613,42.3327],[-83.3629,42.3359],[-83.1512,42.1053],[-83.1624,42.1285],[-83.1586,42.1464],[-83.3112,42.2754],[-83.3204,42.2811],[-83.3223,42.2877],[-83.3065,42.29],[-83.3349,42.3041],[-83.2934,42.3058],[-83.1821,42.2222],[-83.1815,42.2262],[-83.1702,42.24],[-83.1858,42.2358],[-83.1637,42.2479],[-83.1957,42.2543],[-83.1635,42.2481],[-83.1654,42.2588],[-83.3808,42.355],[-83.3227,42.3571],[-83.3326,42.3606],[-83.337,42.3604],[-83.3246,42.3672],[-83.3459,42.366],[-83.3885,42.3766],[-83.3882,42.3788],[-83.4195,42.4141],[-83.4138,42.4147],[-83.3407,42.4229],[-83.3405,42.4213],[-83.3685,42.428],[-83.375,42.4293],[-83.3886,42.4372],[-83.4246,42.4384],[-83.4122,42.3845],[-83.4215,42.3878],[-83.3889,42.3889],[-83.3396,42.3903],[-83.4213,42.3992],[-83.401,42.3941],[-83.4062,42.406],[-83.3186,42.3997],[-83.4303,42.4035],[-83.3879,42.0982],[-83.418,42.1315],[-83.4012,42.1625],[-83.4494,42.4263],[-83.5005,42.4315],[-83.4918,42.4365],[-83.4354,42.4045],[-83.4797,42.4073],[-83.4656,42.413],[-83.5227,42.4168],[-83.5221,42.3519],[-83.546,42.3554],[-83.4414,42.3594],[-83.4341,42.3623],[-83.4601,42.3669],[-83.5196,42.367],[-83.4639,42.3689],[-83.5307,42.3778],[-83.4766,42.3743],[-83.454,42.3829],[-83.5288,42.3832],[-83.4501,42.3922],[-83.2234,42.0631],[-83.2183,42.081],[-83.3016,42.15],[-83.3642,42.1715],[-83.4189,42.1854],[-83.318,42.1919],[-83.4153,42.1993],[-83.4216,42.2229],[-83.3197,42.2246],[-83.3475,42.2443],[-83.3478,42.248],[-83.3894,42.2621],[-83.3821,42.264],[-83.2629,42.1917],[-83.2819,42.2006],[-83.2664,42.2048],[-83.2729,42.214],[-83.2799,42.2289],[-83.2689,42.2245],[-83.2585,42.2425],[-83.2367,42.2352],[-83.2927,42.2516],[-83.2598,42.2445],[-83.2369,42.2597],[-83.2641,42.252],[-83.268,42.2596],[-83.2256,42.103],[-83.2208,42.1165],[-83.2516,42.1249],[-83.2506,42.1362],[-83.2003,42.1365],[-83.2431,42.1427],[-83.243,42.1433],[-83.2215,42.148],[-83.2452,42.1485],[-83.1912,42.1538],[-83.3767,42.2694],[-83.3838,42.2716],[-83.3617,42.2739],[-83.3713,42.2822],[-83.4043,42.2841],[-83.4258,42.3125],[-83.397,42.3192],[-83.3905,42.3244],[-83.394,42.3304],[-83.368,42.339],[-83.4027,42.3374],[-83.4133,42.3441],[-83.4065,42.3427],[-83.3398,42.3445],[-83.3585,42.3504],[-83.3498,42.3501],[-83.3412,42.2688],[-83.4043,42.2896],[-83.3894,42.2914],[-83.3535,42.2971],[-83.426,42.2988],[-83.3938,42.3034],[-83.4222,42.3052],[-83.3907,42.3099],[-83.4526,42.3095],[-83.5139,42.3124],[-83.5195,42.3169],[-83.4585,42.3213],[-83.5098,42.3244],[-83.4938,42.3312],[-83.4846,42.3292],[-83.5151,42.3401],[-83.4656,42.3385],[-83.4916,42.3425],[-83.4315,42.3503],[-83.5009,42.2749],[-83.5207,42.2808],[-83.4965,42.2883],[-83.4788,42.2905],[-83.4768,42.2945],[-83.5247,42.2955],[-83.4389,42.3061],[-83.4793,42.3051],[-83.1569,42.1936],[-83.1663,42.2018],[-83.1572,42.2041],[-83.162,42.208],[-83.1601,42.214],[-83.1576,42.2205],[-83.1493,42.2329],[-83.2179,42.168],[-83.1792,42.1769],[-83.2157,42.1786],[-83.1797,42.188],[-83.2103,42.1932],[-83.2045,42.2024],[-83.1901,42.2045],[-83.1876,42.2105],[-83.1812,42.216],[-83.2093,42.2236],[-83.065,42.3411],[-83.0604,42.3478],[-83.053,42.3537],[-83.0701,42.3619],[-83.0819,42.3697],[-83.0701,42.3741],[-83.0846,42.385],[-83.086,42.3906],[-83.0897,42.3978],[-83.098,42.4069],[-83.1051,42.4173],[-83.0966,42.427],[-83.109,42.426],[-83.1016,42.4395],[-83.101,42.4348],[-83.1212,42.3524],[-83.1296,42.3564],[-83.1518,42.3591],[-83.1562,42.3616],[-83.1264,42.365],[-83.1594,42.3683],[-83.127,42.3713],[-83.1238,42.3718],[-83.1505,42.3775],[-83.165,42.3774],[-83.0074,42.4147],[-82.9824,42.4217],[-82.9957,42.4257],[-82.9695,42.4307],[-82.9891,42.4348],[-82.9938,42.439],[-82.9927,42.443],[-82.948,42.4466],[-83.1029,42.3606],[-83.105,42.3702],[-83.1046,42.3755],[-83.1037,42.3826],[-83.1195,42.3874],[-83.0391,42.3385],[-83.0336,42.3414],[-83.0395,42.3508],[-83.0111,42.3527],[-83.0213,42.3545],[-83.0141,42.3614],[-83.0124,42.3611],[-83.0839,42.3375],[-83.077,42.3412],[-83.0779,42.3498],[-83.1083,42.351],[-83.0967,42.3605],[-83.1258,42.3001],[-83.1125,42.3028],[-83.1073,42.3072],[-83.0983,42.3112],[-83.1213,42.3122],[-83.1078,42.3192],[-83.1394,42.3271],[-83.1174,42.3292],[-83.1051,42.3336],[-83.1439,42.335],[-83.1454,42.3418],[-83.1136,42.346],[-83.14,42.3517],[-83.0489,42.3718],[-83.0228,42.3728],[-83.049,42.3885],[-83.0546,42.3918],[-83.0575,42.3956],[-83.0565,42.3976],[-83.0675,42.4019],[-83.0497,42.4055],[-83.0499,42.4095],[-83.0346,42.4175],[-83.0636,42.4187],[-83.0372,42.4242],[-82.9969,42.3853],[-83.0085,42.3881],[-82.9844,42.3938],[-82.9646,42.3954],[-82.9756,42.4023],[-82.9661,42.4002],[-82.9768,42.4062],[-82.9679,42.4166],[-82.9905,42.3575],[-82.9993,42.3593],[-83.0071,42.3635],[-82.9965,42.3682],[-83.0158,42.3709],[-82.9848,42.3754],[-82.9452,42.3638],[-82.9479,42.3702],[-82.9645,42.3825],[-82.9534,42.3925],[-83.0799,42.3269],[-83.0822,42.3277],[-83.1628,42.2574],[-83.1548,42.2765],[-83.1465,42.2634],[-83.1267,42.2749],[-83.2407,42.4097],[-83.2796,42.4142],[-83.2633,42.4172],[-83.2801,42.425],[-83.2471,42.4251],[-83.2837,42.4303],[-83.2292,42.4325],[-83.2827,42.4392],[-83.2366,42.4438],[-83.1645,42.4139],[-83.1658,42.4179],[-83.1663,42.4264],[-83.1685,42.4282],[-83.1591,42.4394],[-83.1685,42.4378],[-83.142,42.4454],[-83.2573,42.3835],[-83.239,42.3876],[-83.2263,42.3979],[-83.2338,42.4029],[-83.2224,42.4051],[-82.941,42.3892],[-82.9498,42.3977],[-82.9255,42.4034],[-82.9448,42.4061],[-82.9539,42.4173],[-82.9396,42.4145],[-82.9282,42.4206],[-82.9192,42.4263],[-82.919,42.4378],[-82.9144,42.4483],[-83.0504,42.3282],[-83.0387,42.3331],[-83.193,42.3667],[-83.2096,42.3733],[-83.2048,42.3736],[-83.2057,42.3877],[-83.2016,42.3837],[-83.1986,42.3987],[-83.1714,42.395],[-83.1814,42.4051],[-83.214,42.4066],[-83.217,42.337],[-83.2013,42.3454],[-83.1865,42.3511],[-83.1882,42.3511],[-83.2058,42.358],[-83.1916,42.3592],[-83.1968,42.3653],[-83.193,42.3652],[-83.2388,42.3718],[-83.1458,42.246],[-83.1399,42.2602],[-82.9255,42.3761],[-82.9445,42.3842],[-82.9216,42.3953],[-83.0175,42.415],[-83.0425,42.427],[-83.0728,42.4317],[-83.0578,42.4333],[-83.0715,42.4372],[-83.0629,42.4403],[-83.0811,42.4433],[-83.0389,42.4479],[-83.1968,42.4134],[-83.1909,42.4228],[-83.2104,42.4236],[-83.1773,42.4323],[-83.1729,42.4323],[-83.1809,42.4429],[-83.2161,42.4421],[-82.8923,42.3998],[-82.9023,42.4098],[-82.9204,42.4199],[-82.9054,42.4288],[-82.9139,42.4395],[-82.9108,42.4474],[-83.1427,42.3847],[-83.126,42.3899],[-83.1208,42.3926],[-83.1262,42.3953],[-83.14,42.4001],[-83.1409,42.4004],[-83.1475,42.4084],[-83.1432,42.4099],[-83.2886,42.3597],[-83.2874,42.3668],[-83.2772,42.3713],[-83.3023,42.3743],[-83.2829,42.3873],[-83.3066,42.3959],[-83.2934,42.4017],[-83.3075,42.4167],[-83.2968,42.4223],[-83.3059,42.4357],[-83.3467,42.2252],[-83.0744,42.405]],"covIn":[[-83.4898,42.2065],[-83.4898,42.2065],[-83.4898,42.2065],[-83.4898,42.2065],[-83.4898,42.2065],[-83.4035,42.1627],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4543,42.316],[-83.2581,42.1383],[-83.3655,42.2742],[-83.3632,42.2787],[-83.4934,42.4102],[-83.2262,42.1436],[-83.2268,42.1628],[-83.4703,42.424],[-83.389,42.3454],[-83.2689,42.2302],[-83.2697,42.2325],[-83.4,42.3814],[-83.4,42.3814],[-83.3424,42.3244],[-83.2553,42.2425],[-83.2553,42.2425],[-83.3307,42.3189],[-83.3683,42.3649],[-83.4136,42.4168],[-83.1806,42.1981],[-83.1806,42.1981],[-83.4218,42.4392],[-83.3763,42.3957],[-83.3119,42.3324],[-83.3119,42.3324],[-83.1869,42.2136],[-83.2511,42.2837],[-83.2626,42.2978],[-83.2626,42.2978],[-83.2151,42.2546],[-83.2541,42.2954],[-83.2541,42.2954],[-83.2541,42.2954],[-83.2081,42.2567],[-83.3298,42.3841],[-83.2028,42.258],[-83.244,42.3023],[-83.3754,42.4349],[-83.3754,42.4349],[-83.3752,42.4363],[-83.1488,42.2103],[-83.214,42.2926],[-83.3363,42.4367],[-83.1942,42.317],[-83.1909,42.3179],[-83.1739,42.3442],[-83.189,42.4166],[-83.1819,42.42],[-83.1819,42.42],[-83.0816,42.3674],[-83.0816,42.3674],[-83.0816,42.3674],[-83.0816,42.3674],[-83.0816,42.3674],[-83.0605,42.3482],[-83.0605,42.3482],[-83.0605,42.3482],[-83.0605,42.3482],[-83.0906,42.3785],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.0599,42.3506],[-83.0599,42.3506],[-83.0762,42.3678],[-83.0762,42.3678],[-83.0573,42.3506],[-83.0573,42.3506],[-83.0573,42.3506],[-83.0573,42.3506],[-83.0573,42.3506],[-83.0573,42.3506],[-83.0573,42.3506],[-83.0573,42.3506],[-83.0573,42.3506],[-83.0573,42.3506],[-83.0583,42.3522],[-83.0583,42.3522],[-83.0583,42.3522],[-83.0583,42.3522],[-83.0583,42.3522],[-83.0583,42.3522],[-83.0545,42.3492],[-83.0541,42.3493],[-83.0529,42.3494],[-83.0529,42.3494],[-83.0767,42.3754],[-83.0767,42.3754],[-83.0767,42.3754],[-83.0767,42.3754],[-83.0767,42.3754],[-83.0767,42.3754],[-83.0767,42.3754],[-83.0767,42.3754],[-83.0767,42.3754],[-83.0536,42.3541],[-83.0536,42.3541],[-83.0536,42.3541],[-83.0536,42.3541],[-83.0536,42.3541],[-83.0536,42.3541],[-83.0497,42.3525],[-83.022,42.3621],[-83.0619,42.4071],[-82.9964,42.3505],[-82.9264,42.3852],[-82.9144,42.383],[-82.9144,42.383],[-82.9144,42.383],[-82.9144,42.383],[-82.9144,42.383],[-82.9144,42.383],[-82.9144,42.383],[-82.9144,42.383],[-82.9196,42.3986],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.915,42.4191],[-82.9142,42.4188],[-82.9142,42.4188],[-82.9142,42.4188],[-82.9142,42.4188],[-82.9142,42.4188],[-82.8993,42.424],[-82.8993,42.424],[-82.8993,42.424],[-82.8993,42.424],[-82.8993,42.424]],"covOut":[[-84.413,42.2457],[-84.3901,42.2479],[-84.0496,41.9128],[-84.0046,41.9649],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7435,42.2408],[-83.7236,42.2291],[-83.7236,42.2291],[-83.3887,41.9255],[-83.7279,42.2814],[-83.7279,42.2814],[-83.7268,42.2811],[-83.7277,42.2821],[-83.7277,42.2821],[-83.7277,42.2821],[-83.706,42.3072],[-83.8739,42.5821],[-83.8739,42.5821],[-83.7942,42.5438],[-83.7942,42.5438],[-83.6303,42.4659],[-83.4845,42.4956],[-83.5006,42.5942],[-83.3249,42.4438],[-83.4514,42.5752],[-83.4067,42.5415],[-83.4067,42.5415],[-83.291,42.4446],[-83.291,42.4446],[-83.291,42.4446],[-83.3507,42.5139],[-83.2869,42.4634],[-83.3206,42.5084],[-83.7723,42.992],[-83.2615,42.4884],[-83.2615,42.4884],[-83.2291,42.4622],[-83.2291,42.4622],[-83.4227,42.6593],[-83.7728,43.0123],[-83.7671,43.0115],[-83.6406,42.89],[-83.6359,42.8941],[-83.7337,43.0159],[-83.6346,42.9247],[-83.1878,42.4992],[-83.7052,43.0215],[-83.1919,42.5176],[-83.1901,42.5177],[-83.2752,42.6148],[-83.2686,42.6087],[-83.2753,42.6157],[-83.2753,42.6157],[-83.2753,42.6157],[-83.3765,42.7285],[-83.1849,42.5366],[-83.1637,42.5186],[-83.1763,42.5601],[-83.149,42.5622],[-83.0852,42.4984],[-83.0852,42.4984],[-83.1703,42.5882],[-83.1703,42.5882],[-83.1163,42.5489],[-83.029,42.5269],[-83.0028,42.5071],[-82.9874,42.5025],[-83.0992,42.6241],[-83.0911,42.6188],[-83.1257,42.6593],[-82.9317,42.4802],[-82.9391,42.5031],[-82.9636,42.5533],[-82.9636,42.5533],[-82.9636,42.5533],[-82.9636,42.5533],[-82.953,42.6157],[-82.8957,42.5866],[-82.8957,42.5866],[-82.8834,42.5959],[-82.434,42.9864],[-82.428,42.9868]],"covState":[[-83.6784,41.5587],[-83.6938,41.5766],[-83.6384,41.5367],[-83.6136,41.543],[-83.6822,41.614],[-83.6325,41.6023],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.7028,41.6729],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6219,41.6123],[-83.6212,41.6193],[-83.6212,41.6193],[-83.6191,41.6775],[-83.6312,41.69],[-83.6451,41.7041],[-83.6467,41.7067],[-83.6092,41.6737],[-83.6235,41.6962],[-83.5943,41.6714],[-83.5943,41.6714],[-83.5943,41.6714],[-83.5943,41.6714],[-83.5943,41.6714],[-83.5943,41.6714],[-83.5943,41.6714],[-83.5943,41.6714],[-83.5943,41.6714],[-83.5943,41.6714],[-83.5943,41.6714],[-83.5943,41.6714],[-83.5943,41.6714],[-83.5943,41.6714],[-83.5414,41.6683],[-83.5414,41.6683],[-83.5414,41.6683],[-83.5414,41.6683],[-83.5414,41.6683],[-83.5414,41.6683],[-83.5414,41.6683],[-83.5414,41.6683],[-83.5414,41.6683],[-83.5414,41.6683],[-83.5414,41.6683],[-83.5414,41.6683],[-83.5414,41.6683],[-83.5414,41.6683],[-83.4866,41.6366],[-83.4515,41.6479],[-82.932,41.5062]],"noncov":[[-84.4236,42.2482],[-84.4414,42.2766],[-84.4394,42.4521],[-84.4308,42.6828],[-82.711,41.4448],[-82.7092,41.4455],[-82.7092,41.4455],[-82.7092,41.4455],[-82.7092,41.4455],[-82.7092,41.4455],[-82.7092,41.4455],[-82.7092,41.4455],[-82.7092,41.4455],[-82.4561,43.0301],[-82.4561,43.0301],[-82.4561,43.0301]],"c":[-83.2225,42.3294],"hw":1.4619,"hh":1.0808},"alger":{"stats":{"spec":"cardiology","county":"alger","r":15.0,"rho":43.9,"reach":58.9,"members":332,"in_reach":14,"covering":0,"in_county":0,"cov_in":0,"cov_out_county":0,"cov_out_state":0},"members":[[-86.8526,46.397],[-86.8516,46.3963],[-86.8377,46.4144],[-86.8408,46.4154],[-86.8374,46.4148],[-86.8401,46.4164],[-86.8363,46.4243],[-86.8399,46.4272],[-86.8322,46.4301],[-86.8406,46.4292],[-86.8298,46.4303],[-86.8361,46.4298],[-86.8339,46.4305],[-86.8376,46.431],[-86.8378,46.4326],[-86.8388,46.4313],[-86.8291,46.4348],[-86.8278,46.4321],[-86.826,46.4353],[-86.8189,46.433],[-86.8116,46.4362],[-86.9417,46.4688],[-86.935,46.4672],[-86.9493,46.4789],[-86.9513,46.4785],[-86.9492,46.4795],[-86.9513,46.4852],[-86.8535,46.1656],[-86.7902,46.1881],[-86.9283,46.1982],[-86.9114,46.2094],[-86.9069,46.2094],[-86.8654,46.2373],[-86.8982,46.2115],[-86.8946,46.2676],[-86.9282,46.2265],[-86.9146,46.2749],[-86.8403,46.2323],[-86.9227,46.2822],[-86.8161,46.2379],[-86.9225,46.2895],[-86.7435,46.2397],[-86.939,46.3164],[-86.9282,46.2479],[-86.9203,46.3184],[-86.9171,46.2521],[-86.894,46.338],[-86.9096,46.2603],[-86.9068,46.3381],[-86.8782,46.2791],[-86.908,46.3578],[-86.9285,46.2977],[-86.9243,46.3185],[-86.9474,46.3331],[-87.0328,46.3911],[-87.0233,46.3951],[-87.0735,46.4075],[-86.9549,46.4188],[-87.1012,46.4215],[-87.1069,46.4303],[-86.9858,46.4256],[-86.9542,46.4399],[-86.9668,46.4317],[-87.1108,46.4906],[-86.9761,46.4584],[-87.0924,46.4907],[-87.035,46.4744],[-87.1018,46.4913],[-87.0432,46.4764],[-87.1108,46.4929],[-87.0485,46.4783],[-86.9777,46.5031],[-87.0493,46.4807],[-86.9818,46.518],[-87.0434,46.4927],[-86.9757,46.5209],[-87.0667,46.4929],[-87.0173,46.5327],[-87.1064,46.4941],[-87.0398,46.5071],[-86.9674,46.5141],[-86.9738,46.3404],[-86.9728,46.3538],[-86.9603,46.3476],[-86.9722,46.3549],[-86.9712,46.3548],[-86.9603,46.3555],[-86.9394,46.3584],[-86.9612,46.3585],[-86.9288,46.3594],[-86.9603,46.3585],[-86.9826,46.3621],[-86.9603,46.3608],[-86.9605,46.3692],[-86.9395,46.362],[-86.9603,46.3767],[-86.9812,46.3621],[-87.0013,46.3802],[-86.929,46.3628],[-86.9801,46.3841],[-86.9288,46.3655],[-87.0013,46.3847],[-86.9606,46.3693],[-86.9793,46.373],[-86.979,46.3784],[-86.9203,46.3792],[-87.0326,46.348],[-85.9797,46.5185],[-85.8952,46.5064],[-85.9304,46.5303],[-85.9859,46.5185],[-85.9891,46.5464],[-86.2229,46.5273],[-85.9892,46.5665],[-86.262,46.5706],[-85.875,46.5684],[-86.2108,46.5741],[-86.2132,46.6037],[-86.2228,46.5889],[-85.9468,46.6343],[-86.1572,46.5928],[-86.2057,46.6443],[-86.2195,46.5981],[-85.9957,46.6501],[-86.1282,46.6171],[-85.9506,46.6645],[-85.8748,46.6203],[-85.9917,46.6646],[-86.1477,46.6436],[-85.994,46.661],[-85.9763,46.6686],[-85.9697,46.6689],[-85.9957,46.6722],[-85.9864,46.6728],[-86.7797,46.2509],[-86.7512,46.2785],[-86.7799,46.253],[-86.7589,46.2934],[-86.7512,46.2785],[-86.6796,46.2934],[-86.7665,46.2896],[-86.7695,46.295],[-86.7174,46.3095],[-86.7439,46.3089],[-86.741,46.312],[-86.7477,46.3091],[-86.7415,46.3301],[-86.7437,46.3148],[-86.8436,46.3324],[-86.7675,46.3329],[-86.8409,46.3324],[-86.6262,46.3873],[-86.6292,46.3835],[-86.631,46.3903],[-86.6309,46.3854],[-86.6154,46.3981],[-86.631,46.3854],[-86.56,46.4024],[-86.7114,46.3918],[-86.6467,46.4034],[-86.6504,46.4031],[-86.6488,46.4039],[-86.6521,46.4036],[-86.6535,46.4045],[-86.6097,46.4038],[-86.6087,46.4054],[-86.6526,46.4043],[-86.6517,46.4061],[-86.6527,46.4043],[-86.656,46.407],[-86.6504,46.4046],[-86.6392,46.4079],[-86.6069,46.4053],[-86.6501,46.4083],[-86.6087,46.4053],[-86.651,46.4083],[-86.6183,46.406],[-86.6562,46.4086],[-86.6576,46.4086],[-86.6548,46.4087],[-86.659,46.4087],[-86.6541,46.409],[-86.6537,46.4089],[-86.6581,46.4093],[-86.6505,46.4091],[-86.6548,46.4104],[-86.657,46.4093],[-86.6166,46.4111],[-86.6569,46.41],[-86.6552,46.4113],[-86.6507,46.4102],[-86.6558,46.4129],[-86.6561,46.4102],[-86.6602,46.4133],[-86.6562,46.4109],[-86.6621,46.4137],[-86.6591,46.411],[-86.6602,46.414],[-86.6567,46.411],[-86.6651,46.4158],[-86.6554,46.4111],[-86.6634,46.4172],[-86.661,46.4125],[-86.6248,46.4191],[-86.6602,46.414],[-86.6646,46.4193],[-86.6608,46.4143],[-86.5687,46.4198],[-86.6631,46.4144],[-86.5741,46.4219],[-86.6613,46.4145],[-86.6635,46.4224],[-86.6628,46.4161],[-86.6257,46.4239],[-86.6639,46.4163],[-86.661,46.4257],[-86.6262,46.4173],[-86.6053,46.4271],[-86.6262,46.4189],[-86.6555,46.4314],[-86.5763,46.4198],[-86.7516,46.4339],[-86.7073,46.4296],[-86.7018,46.4353],[-86.6902,46.4342],[-86.7097,46.4359],[-86.7088,46.4346],[-86.7025,46.4363],[-86.7022,46.4353],[-86.7989,46.4398],[-86.708,46.4356],[-86.6589,46.4401],[-86.7179,46.4399],[-86.655,46.4402],[-86.6704,46.4405],[-86.712,46.4448],[-86.6682,46.4411],[-86.7934,46.457],[-86.7398,46.4423],[-86.7337,46.4649],[-86.7988,46.4432],[-86.712,46.4447],[-86.7988,46.445],[-86.5373,46.4928],[-86.9649,46.1627],[-86.9615,46.1589],[-86.8969,46.1675],[-86.8969,46.1717],[-86.9282,46.1766],[-86.9649,46.1796],[-86.9282,46.1819],[-86.0081,46.5052],[-86.47,46.355],[-86.4668,46.3462],[-86.3861,46.356],[-86.4675,46.3466],[-86.5066,46.3564],[-86.4715,46.3494],[-86.47,46.3566],[-86.47,46.352],[-86.3948,46.3717],[-86.5053,46.3535],[-86.4041,46.3735],[-86.5049,46.368],[-86.49,46.3829],[-86.4699,46.3733],[-86.4809,46.3905],[-86.4146,46.3774],[-86.4117,46.3942],[-86.4699,46.3782],[-86.4804,46.4166],[-86.3724,46.3825],[-86.4805,46.4176],[-86.4984,46.3833],[-86.4162,46.4632],[-86.4056,46.4012],[-86.4675,46.405],[-86.4791,46.4519],[-86.418,46.4614],[-87.0572,46.3437],[-87.0852,46.3574],[-87.1131,46.3476],[-87.0386,46.3693],[-87.0537,46.3534],[-87.0368,46.3838],[-87.0118,46.3657],[-87.0328,46.3883],[-87.1006,46.3729],[-87.1061,46.3753],[-87.0828,46.3765],[-87.0381,46.3873],[-86.9701,46.1951],[-87.0638,46.1974],[-86.9907,46.1953],[-87.0682,46.2266],[-86.97,46.1971],[-87.0463,46.2341],[-86.9543,46.2039],[-86.9906,46.2463],[-86.9485,46.2313],[-87.0875,46.2554],[-87.0022,46.2314],[-87.009,46.2603],[-87.0729,46.2314],[-87.0137,46.2604],[-86.9907,46.2359],[-87.069,46.2605],[-86.9922,46.2603],[-86.9697,46.2681],[-87.0318,46.2604],[-87.0641,46.2762],[-87.0738,46.2605],[-86.9807,46.2966],[-87.0534,46.2638],[-86.9539,46.3113],[-86.9702,46.3074],[-86.9703,46.3155],[-86.6475,46.16],[-86.6164,46.1697],[-86.7162,46.1926],[-86.7378,46.1697],[-86.6443,46.2679],[-86.6612,46.1899],[-86.645,46.2717],[-86.6356,46.2712],[-86.6568,46.3139],[-86.6465,46.3098],[-86.64,46.3103],[-86.621,46.3749],[-86.6178,46.3753],[-86.6283,46.3764],[-86.6246,46.3772]],"covIn":[],"covOut":[],"covState":[],"noncov":[[-87.1053,45.7457],[-87.1053,45.7457],[-87.1053,45.7457],[-87.1053,45.7457],[-87.1053,45.7457],[-87.1053,45.7457],[-87.1053,45.7457],[-87.1053,45.7457],[-87.0798,45.7481],[-87.4167,46.5569],[-87.4167,46.5569],[-87.4167,46.5569],[-87.4167,46.5569],[-87.4167,46.5569]],"c":[-86.7339,46.3867],"hw":1.3867,"hh":0.9565}};

function renderDocScoring() {
  // ============================================================ FIG A: real geography
  const geoPanel = (g, x, y, w, s) => {
    const st = g.stats, c = g.c, hw = g.hw, hh = g.hh, h = w * hh / hw;
    const PX = lon => x + (lon - (c[0] - hw)) / (2 * hw) * w;
    const PY = lat => y + ((c[1] + hh) - lat) / (2 * hh) * h;
    const kdeg = h / (2 * hh);
    const rp = (st.r / 69.0) * kdeg, rpr = (st.reach / 69.0) * kdeg;
    const cx = PX(c[0]), cy = PY(c[1]);
    let o = `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="8" fill="#fbfcfb" stroke="#d3e0dd" stroke-width="1.2"/>`;
    o += `<circle cx="${cx}" cy="${cy}" r="${rpr.toFixed(1)}" fill="none" stroke="#8fa3a0" stroke-width="1.3" stroke-dasharray="6 5"/>`;
    o += `<circle cx="${cx}" cy="${cy}" r="${rp.toFixed(1)}" fill="rgba(14,122,111,0.06)" stroke="#0e7a6f" stroke-width="1.4"/>`;
    for (const p of g.members) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="1.1" fill="#9aa7a5"/>`;
    for (const p of g.noncov) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="2.6" fill="#fff" stroke="#8fa3a0" stroke-width="1.2"/>`;
    for (const p of g.covState) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="2.8" fill="#fff" stroke="#b45309" stroke-width="1.6"/>`;
    for (const p of g.covOut) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="2.8" fill="#fff" stroke="#0e7a6f" stroke-width="1.6"/>`;
    for (const p of g.covIn) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="2.6" fill="#0e7a6f"/>`;
    const sb = 20 / 69.0 * kdeg;
    o += `<line x1="${x + 14}" y1="${y + h - 16}" x2="${(x + 14 + sb).toFixed(1)}" y2="${y + h - 16}" stroke="#31423f" stroke-width="1.6"/>`;
    o += svgText(x + 14, y + h - 22, '20 mi', 'font-size:9px;fill:#31423f');
    o += svgText(cx - 30, cy + 3, `r ${st.r}`, 'font-size:9.5px;font-weight:700;fill:#0b5d54');
    o += svgText(cx + rpr - 42, cy - rpr + 12, `r+ρ ${st.reach}`, 'font-size:9.5px;font-weight:700;fill:#5c6b6a');
    return { svg: o, h };
  };
  let A = '';
  const wa = geoPanel(GEO.wayne, 40, 74, 430);
  const al = geoPanel(GEO.alger, 520, 74, 400);
  A += svgText(40, 40, 'PROVIDERS CROSS COUNTY LINES — PLOTTED FROM roster_real.db', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  A += svgText(40, 62, 'grey dots = members · solid = provider covering a member inside this county · ring = covering but outside the county · amber ring = another state · hollow = in reach, does not cover', T_SUB);
  A += wa.svg + al.svg;
  A += svgText(40, 74 + wa.h + 20, 'Wayne × cardiology — r 45 mi · ρ 21.6 mi · reach 66.6 mi', T_TITLE);
  A += svgText(40, 74 + wa.h + 38, '371 cardiologists in Wayne · 1,135 inside the reach circle · 1,119 of them actually cover a Wayne member', T_BODY);
  A += svgText(40, 74 + wa.h + 54, '→ 748 covering providers (621 in other Michigan counties + 127 in Ohio) would be deleted by county filtering', 'font-size:11.5px;font-weight:700;fill:#b45309');
  A += svgText(520, 74 + al.h + 20, 'Alger × cardiology — r 15 mi · ρ 43.9 mi', T_TITLE);
  A += svgText(520, 74 + al.h + 38, '0 cardiologists in the county · 14 inside the reach circle · 0 of them within 15 mi of a member', T_BODY);
  A += svgText(520, 74 + al.h + 54, '→ adequacy for this cell is 0%, and county filtering could never have found the 14', 'font-size:11.5px;font-weight:700;fill:#b45309');
  const leg = (x, y, kind, label) => {
    const g = { in: '<circle cx="8" cy="-3" r="2.6" fill="#0e7a6f"/>', out: '<circle cx="8" cy="-3" r="2.8" fill="#fff" stroke="#0e7a6f" stroke-width="1.6"/>',
      state: '<circle cx="8" cy="-3" r="2.8" fill="#fff" stroke="#b45309" stroke-width="1.6"/>', mem: '<circle cx="8" cy="-3" r="1.1" fill="#9aa7a5"/>' }[kind];
    return `<g transform="translate(${x},${y})">${g}${svgText(18, 0, label, 'font-size:10px;fill:#31423f')}</g>`;
  };
  const fA = `<svg viewBox="0 0 960 ${Math.round(74 + Math.max(wa.h, al.h) + 72)}" role="img" aria-label="provider reach plotted">${SVG_DEFS}${A}
    ${leg(40, 74 + Math.max(wa.h, al.h) + 68, 'in', 'covers a member, in county')}
    ${leg(210, 74 + Math.max(wa.h, al.h) + 68, 'out', 'covers, other county')}
    ${leg(356, 74 + Math.max(wa.h, al.h) + 68, 'state', 'covers, other state')}
    ${leg(492, 74 + Math.max(wa.h, al.h) + 68, 'mem', 'QHP member')}
  </svg>`;

  // ============================================================ FIG B: one cell's hot state
  const rnd = (seed => () => (seed = (seed * 1103515245 + 12345) & 0x7fffffff))(7);
  const N = 30, SQ = 27, x0 = 40, y0 = 106;
  const rc = [], mA = [], mB = [], un = [];
  for (let i = 0; i < N; i++) {
    const a = rnd() % 4 === 0 ? 1 : 0, b = rnd() % 3 === 0 ? 1 : 0, c = rnd() % 5 === 0 ? 1 : 0;
    mA.push(a); mB.push(b); un.push(c); rc.push(a + b + c);
  }
  let B = svgText(40, 40, 'ONE CELL = ONE (COUNTY × SPECIALTY) — ITS ENTIRE HOT STATE', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  B += svgText(40, 62, 'a cell holds a coverage bitset + a refcount byte per member; Wayne × cardiology = 8,762 members = 137 uint64 words', T_SUB);
  B += svgText(40, 78, 'a 30-member slice, one row per table:', 'font-size:10.5px;fill:#5c6b6a');
  const row = (y, vals, title, colors) => {
    let o = svgText(x0, y - 8, title, 'font-size:10px;font-weight:700;fill:#0b5d54');
    vals.forEach((v, i) => {
      const xx = x0 + i * SQ;
      o += `<rect x="${xx}" y="${y}" width="23" height="23" rx="3" fill="${colors[i]}" stroke="#c3d2ce" stroke-width="0.9"/>`;
      const dark = ['#0e7a6f', '#3ba396', '#8cc7bf', '#d97706'].indexOf(colors[i]) >= 0;
      if (v !== null) o += svgText(xx + 7, y + 16, String(v), `font-size:10px;font-weight:700;fill:${dark ? '#ffffff' : '#0b5d54'}`);
    });
    return o;
  };
  const c0 = '#0e7a6f', c1 = '#ffffff';
  B += row(y0, rc, 'refcount (how many roster contracts cover this member)', rc.map(v => (v === 0 ? '#ffffff' : v === 1 ? '#cfe6e2' : v === 2 ? '#8cc7bf' : '#3ba396')));
  B += row(y0 + 58, un, 'union bitset of the roster', un.map(v => v ? c0 : c1));
  B += row(y0 + 116, mA, 'candidate entity A — its own coverage mask', mA.map(v => v ? c0 : c1));
  B += row(y0 + 174, mB, 'candidate entity B — its own coverage mask', mB.map(v => v ? c0 : c1));
  const gain = mA.map((v, i) => v && !un[i] ? 1 : 0);
  B += row(y0 + 232, gain, 'A AND NOT union → the only work a candidate scores', gain.map(v => v ? '#d97706' : '#f1f5f4'));
  const gN = gain.reduce((a, b) => a + b, 0);
  B += svgText(x0, y0 + 290, `adequacy score  = mean over cells of covered / members  →  cached count, O(1) per cell`, T_BODY);
  B += svgText(x0, y0 + 308, `candidate gain   = popcount(mask AND NOT union)  →  ${gN} new members here; POPTCNT does 64 at a time`, 'font-size:11.5px;font-weight:700;fill:#0b5d54');
  B += svgText(x0, y0 + 326, 'add: OR the mask, refcount++   ·   remove: refcount--, clear the bit only at 0 — nothing recomputed', T_SUB);
  const fB = `<svg viewBox="0 0 960 ${y0 + 344}" role="img" aria-label="bitset and refcount">${SVG_DEFS}${B}</svg>`;

  // ============================================================ FIG C: the two bounds
  const cx0 = 250, cy0 = 232;
  const radii = [[42, 'r = 45 mi  adequacy test (solid)'], [92, 'r + ρ = 66.6  sweep circle (dotted)'], [128, 'D = 90  access clamp (dashed)'], [164, 'D + ρ = 111.6  store radius (faint)']];
  let C = svgText(40, 40, 'TWO BOUNDS, ONE SWEEP', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  C += svgText(40, 62, 'nothing outside r+ρ can ever flip a coverage bit; nothing outside D+ρ can ever change the access score', T_SUB);
  C += `<circle cx="${cx0}" cy="${cy0}" r="164" fill="none" stroke="#c3d2ce" stroke-width="1.2" stroke-dasharray="2 5"/>`;
  C += `<circle cx="${cx0}" cy="${cy0}" r="128" fill="none" stroke="#b45309" stroke-width="1.4" stroke-dasharray="7 5"/>`;
  C += `<circle cx="${cx0}" cy="${cy0}" r="92" fill="none" stroke="#5c6b6a" stroke-width="1.3" stroke-dasharray="5 4"/>`;
  C += `<circle cx="${cx0}" cy="${cy0}" r="42" fill="rgba(14,122,111,0.10)" stroke="#0e7a6f" stroke-width="1.8"/>`;
  for (let i = 0; i < 40; i++) {
    const a = (i / 40) * Math.PI * 2, rr = 14 + (i % 5) * 6;
    C += `<circle cx="${(cx0 + Math.cos(a) * rr).toFixed(1)}" cy="${(cy0 + Math.sin(a) * rr).toFixed(1)}" r="1.4" fill="#9aa7a5"/>`;
  }
  C += `<circle cx="${cx0 + 66}" cy="${cy0 - 52}" r="4" fill="#0e7a6f"/><circle cx="${cx0 - 108}" cy="${cy0 + 54}" r="4" fill="#fff" stroke="#b45309" stroke-width="1.6"/>`;
  C += svgText(cx0 - 64, cy0 - 74, 'provider inside r', 'font-size:9px;fill:#0b5d54');
  C += svgText(cx0 - 176, cy0 + 70, 'provider inside r+ρ only', 'font-size:9px;fill:#8a5a2b');
  radii.forEach(([rr, label], i) => C += svgText(cx0 + rr * 0.72, cy0 - rr * 0.72 - 5, label, i === 0 ? 'font-size:10px;font-weight:700;fill:#0b5d54' : i === 2 ? 'font-size:10px;font-weight:700;fill:#b45309' : 'font-size:10px;fill:#5c6b6a'));
  const bx = 520, by = 100;
  const bar = (y, label, lo, hi, maxv, color, note) => {
    const w1 = lo / maxv * 380, w2 = hi / maxv * 380;
    let o = svgText(bx, y - 6, label, 'font-size:10.5px;font-weight:700;fill:#0b5d54');
    o += `<rect x="${bx}" y="${y}" width="${w2.toFixed(1)}" height="16" rx="4" fill="#eef2f1" stroke="#c3d2ce"/>`;
    o += `<rect x="${bx}" y="${y}" width="${w1.toFixed(1)}" height="16" rx="4" fill="${color}"/>`;
    o += svgText(bx + w2 + 6, y + 12, note, 'font-size:9.5px;fill:#5c6b6a');
    return o;
  };
  C += bar(by, 'cell radius r (all 25,136 cells)', 10, 60, 120, '#0e7a6f', '10 – 60 mi, 10 values');
  C += bar(by + 52, 'county member extent ρ (83 MI counties)', 13.9, 48.3, 120, '#8fa3a0', '13.9 – 48.3, median 20.3');
  C += bar(by + 104, 'access clamp D (chosen, default k·max r)', 60, 90, 120, '#b45309', 'must be ≥ max r in the network');
  C += svgText(bx, by + 168, 'One sweep at max(r, D) + ρ feeds both scores — the pair set is enumerated once.', T_BODY);
  C += svgText(bx, by + 186, 'Providers enter by this circle; cells and members enter by the network geography.', T_SUB);
  const fC = `<svg viewBox="0 0 960 420" role="img" aria-label="the two bounds">${SVG_DEFS}${C}</svg>`;

  // ============================================================ FIG D: bars, what a build pays
  const data = [
    ['SE-Michigan', 296808270, 207354444, '1.43×'],
    ['Michigan', 1965123500, 417796491, '4.70×'],
    ['National', 2381769251160, 24387738430, '97.7×'],
  ];
  const LMIN = Math.log10(1e6), LMAX = Math.log10(1e13), BW = 560;
  const lb = v => Math.max(4, ((Math.log10(v) - LMIN) / (LMAX - LMIN)) * BW);
  let D = svgText(40, 40, 'WHAT ONE ENGINE BUILD PAYS — PAIR TESTS (log scale)', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  const y1 = 78;
  [1e6, 1e8, 1e10, 1e12].forEach((v, i) => {
    const xx = 200 + lb(v);
    D += `<line x1="${xx.toFixed(1)}" y1="${y1 - 12}" x2="${xx.toFixed(1)}" y2="${y1 + 132}" stroke="#eef2f1" stroke-width="1"/>`;
    D += svgText(xx - 8, y1 + 148, v.toExponential(0).replace('e+', 'e'), 'font-size:9px;fill:#8fa3a0');
  });
  data.forEach(([name, t, p, ratio], i) => {
    const yy = y1 + i * 44;
    D += svgText(44, yy + 16, name, 'font-size:11px;font-weight:700;fill:#0b5d54');
    D += `<rect x="200" y="${yy}" width="${lb(t).toFixed(1)}" height="14" rx="3" fill="#b45309"/>`;
    D += svgText(200 + lb(t) + 6, yy + 11, t.toLocaleString(), 'font-size:9.5px;fill:#b45309;font-weight:700');
    D += `<rect x="200" y="${yy + 18}" width="${lb(p).toFixed(1)}" height="14" rx="3" fill="#0e7a6f"/>`;
    D += svgText(200 + lb(p) + 6, yy + 29, p.toLocaleString(), 'font-size:9.5px;fill:#0b5d54;font-weight:700');
    D += `<text x="936" y="${yy + 24}" text-anchor="end" style="font-size:13px;font-weight:700;fill:#0b5d54">${ratio}</text>`;
    D += `<text x="936" y="${yy + 37}" text-anchor="end" style="font-size:8.5px;fill:#5c6b6a">less work</text>`;
  });
  D += svgText(200, y1 + 176, 'amber = today (haversine, with trig, stored)   ·   teal = planned (squared chord, nothing stored)', T_SUB);
  const mem2 = [['SE-Michigan', 0.72e9, 1.64e6], ['Michigan', 4.50e9, 4.73e6], ['National', 4.54e12, 187e6]];
  const y2 = y1 + 214;
  D += svgText(44, y2 - 16, 'hot bytes after one build', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  const fmt = v => v >= 1e12 ? (v / 1e12).toFixed(2) + ' TB' : v >= 1e9 ? (v / 1e9).toFixed(2) + ' GB' : v >= 1e6 ? (v / 1e6).toFixed(2) + ' MB' : v + ' B';
  mem2.forEach(([name, t, p], i) => {
    const yy = y2 + i * 34;
    D += svgText(44, yy + 14, name, 'font-size:10.5px;fill:#31423f');
    D += `<rect x="200" y="${yy}" width="${lb(t).toFixed(1)}" height="10" rx="3" fill="#c98f5a"/>`;
    D += svgText(200 + lb(t) + 6, yy + 9, fmt(t), 'font-size:9px;fill:#8a5a2b');
    D += `<rect x="200" y="${yy + 12}" width="${lb(p).toFixed(1)}" height="10" rx="3" fill="#0e7a6f"/>`;
    D += svgText(200 + lb(p) + 6, yy + 21, fmt(p), 'font-size:9px;fill:#0b5d54');
  });
  D += svgText(200, y2 + 118, 'Michigan’s planned hot state (4.73 MB) fits inside the 9 MB L3 — the engine stops touching RAM.', 'font-size:11.5px;font-weight:700;fill:#0b5d54');
  const fD = `<svg viewBox="0 0 960 ${y2 + 132}" role="img" aria-label="cost bars">${SVG_DEFS}${D}</svg>`;

  // ============================================================ FIG E: cache, SIMD, threads
  let E = svgText(40, 40, 'WHERE THE MACHINE SPENDS IT — CACHE, SIMD, THREADS', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  const lm = Math.log10(1e4), lx = Math.log10(1e10), LW = 230, ebx = 190;
  const lbw = v => ((Math.log10(v) - lm) / (lx - lm)) * LW;
  const rows = [['L1d  32 KB / core', 32768, '#8cc7bf'], ['L2  256 KB / core', 262144, '#5fb3a8'],
                ['L3  9 MB shared', 9437184, '#0e7a6f'], ['planned: Michigan hot state', 4.73e6, '#0e7a6f'],
                ['today: Michigan tables', 4.50e9, '#b45309']];
  E += svgText(40, 96, 'the hierarchy, to scale (log bytes)', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  const cxl = ebx + lbw(9437184);
  E += `<line x1="${cxl.toFixed(1)}" y1="104" x2="${cxl.toFixed(1)}" y2="252" stroke="#0e7a6f" stroke-width="1.2" stroke-dasharray="4 4"/>`;
  E += svgText(cxl - 26, 100, 'L3 ceiling', 'font-size:9px;font-weight:700;fill:#0b5d54');
  rows.forEach(([label, v, col], i) => {
    const y = 118 + i * 28;
    E += svgText(40, y + 11, label, 'font-size:9.5px;fill:#31423f');
    E += `<rect x="${ebx}" y="${y}" width="${lbw(v).toFixed(1)}" height="13" rx="3" fill="${col}"/>`;
    const txt = v >= 1e9 ? (v / 1e9).toFixed(2) + ' GB' : (v / 1e6).toFixed(2) + ' MB';
    const near = Math.abs(ebx + lbw(v) - cxl) < 44;
    E += near ? `<text x="${(ebx + lbw(v) - 8).toFixed(1)}" y="${y + 10}" text-anchor="end" style="font-size:9px;font-weight:700;fill:#ffffff">${txt}</text>`
              : svgText(ebx + lbw(v) + 6, y + 11, txt, `font-size:9px;font-weight:700;fill:${col === '#b45309' ? '#8a5a2b' : '#0b5d54'}`);
  });
  E += svgText(40, 272, 'planned: 4.73 MB, under the ceiling — Michigan stops touching RAM', 'font-size:10px;font-weight:700;fill:#0b5d54');
  E += svgText(40, 288, 'today: 4.50 GB, 477× past L3 — every candidate re-reads RAM', 'font-size:10px;fill:#8a5a2b');
  const sx = 480, sy = 118;
  E += svgText(sx, sy - 20, 'AVX2 — 8 lanes: one chord² compare per 8 members', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  for (let i = 0; i < 8; i++) {
    E += `<rect x="${sx + i * 34}" y="${sy}" width="30" height="26" rx="3" fill="#0e7a6f" opacity="${(0.4 + 0.075 * i).toFixed(2)}"/>`;
    E += svgText(sx + i * 34 + 11, sy + 18, String(i + 1), 'font-size:9px;font-weight:700;fill:#ffffff');
  }
  E += svgText(sx, sy + 46, 'sin/cos precomputed once per provider and member — the pair test is a dot product', 'font-size:9.5px;fill:#31423f');
  E += svgText(sx, sy + 84, 'POPCNT — 64 members per instruction', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  for (let i = 0; i < 32; i++) E += `<rect x="${sx + i * 8.4}" y="${sy + 94}" width="7" height="14" rx="1.5" fill="${i % 3 === 0 ? '#0e7a6f' : '#e4ebe9'}" stroke="#c3d2ce" stroke-width="0.5"/>`;
  E += svgText(sx, sy + 130, 'union build + candidate gain, one 64-bit word at a time', 'font-size:9.5px;fill:#31423f');
  const gy = sy + 168;
  E += svgText(sx, gy, 'rate gates from the measured build', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  const gates = ['7.96M trig calcs/s — today, one thread',
                 '6.96M/s clears Michigan ≤ 60 s — the prune alone is enough',
                 '13.8M/s clears SE-Michigan ≤ 15 s — needs chord² + AVX2',
                 'S9 target ≈ 4–6× on 6 cores, SMT +10–30% (not yet measured)'];
  gates.forEach((s, i) => E += svgText(sx, gy + 20 + i * 18, s, i === 3 ? 'font-size:10px;fill:#8a5a2b' : 'font-size:10px;fill:#31423f'));
  const tx = 40, ty = 366;
  E += svgText(tx, ty - 14, 'thread zones — today one thread; zones 1 and 2 are embarrassingly parallel', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  const zones = [['#0e7a6f', 80, 240], ['#3ba396', 330, 200], ['#8cc7bf', 540, 110]];
  for (let t = 0; t < 12; t++) {
    const y = ty + t * 13;
    E += svgText(tx, y + 10, `t${t + 1}`, 'font-size:8px;fill:#8fa3a0');
    zones.forEach(([col, zx, w]) => E += `<rect x="${zx}" y="${y}" width="${w - 4}" height="10" rx="2" fill="${col}"/>`);
  }
  zones.forEach(([col, zx, w], i) => E += `<rect x="${zx}" y="${ty + 168}" width="10" height="10" rx="2" fill="${col}"/>`
    + svgText(zx + 16, ty + 177, ['zone 1 · build sweep', 'zone 2 · candidate deltas', 'zone 3 · score reduce'][i], 'font-size:9.5px;font-weight:700;fill:#0b5d54'));
  const zn = ['partition providers; per-thread masks', 'merge by OR (adequacy) / min (access)', 'deltas are read-only on the roster',
              'reduce only the winner', '664 cells, one cache line per counter'];
  zn.forEach((s, i) => E += svgText(680, ty + 14 + i * 16, s, 'font-size:9.5px;fill:#5c6b6a'));
  const fE = `<svg viewBox="0 0 960 ${ty + 200}" role="img" aria-label="cpu layout">${SVG_DEFS}${E}</svg>`;

  const note = `<div class="doc-note">Both map panels, every bar and every count on this page come from <code>data/roster_real.db</code> on 2026-12-01 (reach sweep replayed in numpy; plotted points are real member and provider coordinates). The thread multipliers are the only figures that are still arithmetic — they are S9 targets, to be measured in <code>engine/bench/</code>.</div>`;
  return fig('Providers cross county lines', fA) + fig('What one cell holds', fB)
       + fig('The two bounds, one sweep', fC) + fig('What one build pays', fD)
       + fig('The machine: cache, SIMD, threads', fE) + note;
}

function renderDocHardware() {
  const cardS = (x, y, w, h, stroke) =>
    `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="12" fill="#fff" stroke="${stroke || '#c3d2ce'}" stroke-width="1.4" filter="url(#docShadow)"/>`;
  const rule = (x1, x2, y) => `<line x1="${x1}" y1="${y}" x2="${x2}" y2="${y}" stroke="#e0e9e6" stroke-width="1"/>`;
  const T_EYE = 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em';
  const svg = `<svg viewBox="0 0 960 440" role="img" aria-label="hardware topology">${SVG_DEFS}
    <defs><filter id="docShadow" x="-20%" y="-20%" width="140%" height="140%"><feDropShadow dx="0" dy="1.5" stdDeviation="2.5" flood-color="#31423f" flood-opacity="0.13"/></filter></defs>
    ${cardS(24, 170, 190, 100)}
    ${svgText(42, 194, 'CLIENTS', T_EYE)}
    ${svgText(42, 215, 'Browser clients', T_TITLE)}
    ${svgText(42, 234, 'iPad · laptop · workstation', T_BODY)}
    ${svgText(42, 251, 'LAN + Tailscale mesh', T_SUB)}
    ${cardS(268, 62, 300, 290, '#9db8b2')}
    <rect x="268" y="74" width="5" height="266" rx="2.5" fill="#0e7a6f"/>
    ${svgText(290, 92, 'OPTIMIZER RUNTIME', T_EYE)}
    ${svgText(290, 116, 'MacBook Pro 15" (2017)', T_TITLE)}
    ${svgText(290, 138, 'macOS 15.8.1 · Intel Core i7-8750H', T_BODY)}
    ${svgText(290, 156, '6C/12T @ 2.20 GHz · 16 GB DDR4-2400', T_BODY)}
    ${svgText(290, 174, '250 GB SSD · Radeon Pro 555X 4 GB', T_BODY)}
    ${svgText(290, 192, 'the GPU is unused — CPU bitset scoring', T_SUB)}
    ${rule(290, 546, 206)}
    ${svgText(290, 228, 'web app (stdlib http server)', T_BODY)}
    ${svgText(290, 246, 'native C++ engine via ctypes', T_BODY)}
    ${svgText(290, 264, 'roster_real.db · SQLite · 242 MB', T_BODY)}
    ${rule(290, 546, 278)}
    ${svgText(290, 300, 'build → load → score → search', T_LBL)}
    ${svgText(290, 320, 'measured 2026-11-30 · SE-Michigan scope:', T_SUB)}
    ${svgText(290, 337, 'ready ~100 s · preview 4.2 s · state 0.6 s', T_SUB)}
    ${cardS(660, 20, 272, 176)}
    ${svgText(678, 44, 'MODEL INFERENCE · ASSISTANT', T_EYE)}
    ${svgText(678, 66, 'Windows · Ryzen 7 9800X3D', T_TITLE)}
    ${svgText(678, 88, 'RTX 5090 32 GB · 64 GB DDR5-6000', T_BODY)}
    ${rule(678, 914, 102)}
    ${svgText(678, 124, 'Engine — Strata 0.1.70 (GPU)', T_BODY)}
    ${svgText(678, 142, 'Model — Qwen 3.8 Flash Next · IQ3_S', T_BODY)}
    ${svgText(678, 160, '256K ctx · int8 KV · dflash2 · vision', T_SUB)}
    ${svgText(678, 178, 'model resident in VRAM', T_SUB)}
    ${cardS(660, 240, 272, 166)}
    ${svgText(678, 264, 'GPU R&D TARGET', T_EYE)}
    ${svgText(678, 286, 'Windows · Ryzen 7 9800X3D', T_TITLE)}
    ${svgText(678, 308, 'RTX 4080 Super 16 GB · sm_89 pinned', T_BODY)}
    ${rule(678, 914, 322)}
    ${svgText(678, 344, 'engine/phase1 CPU reference — built', T_BODY)}
    ${svgText(678, 362, 'benched 2026-11-25 · 1K → 100K×100K', T_SUB)}
    ${svgText(678, 380, 'Phase 0 bring-up on this box pending', T_SUB)}
    ${svgArrow(214, 214, 268, 214)}
    ${svgText(222, 204, 'browser', T_LBL)}
    ${svgArrow(568, 108, 660, 92)}
    ${svgText(580, 78, 'model API', T_LBL)}
    <path d="M470,352 C545,392 600,388 660,368" fill="none" stroke="#0e7a6f" stroke-width="1.5" stroke-dasharray="5 4" marker-end="url(#docArrow)"/>
    ${svgText(470, 410, 'git + ssh → builds', T_LBL)}
    ${svgText(24, 424, 'as of 2026-12-01 · roster_real.db built 2026-11-30 · fingerprint 970c6aa1…', T_SUB)}
  </svg>`;
  const note = `<div class="doc-note">The optimizer itself is CPU bitset scoring (native C++ via ctypes) — the two Windows boxes are the R&amp;D track for the next engine generation, not a runtime dependency of this app.</div>`;
  return fig('System topology — where everything runs', svg) + note;
}

function renderDocDataLayer() {
  const pipe = `<svg viewBox="0 0 960 300" role="img" aria-label="data pipeline">${SVG_DEFS}
    ${svgCard(30, 20, 250, 250)}
    ${svgText(46, 44, 'Sources — pinned', T_TITLE)}
    ${svgText(46, 66, 'CMS NPD (national provider):', T_BODY)}
    ${svgText(56, 84, '01-Organization.ndjson.zst · 287 MB', T_BODY)}
    ${svgText(56, 101, '02-Location.ndjson.zst · 194 MB', T_BODY)}
    ${svgText(56, 118, '06-Practitioner.ndjson.zst · 849 MB', T_BODY)}
    ${svgText(56, 135, '07-PractitionerRole.ndjson.zst · 901 MB', T_BODY)}
    ${svgText(46, 158, 'SHA256SUMS-pinned in data/sources/', T_SUB)}
    ${svgText(46, 182, 'CMS QHP population sample (SQLite)', T_BODY)}
    ${svgText(46, 199, '(ZIP centroids + county crosswalk)', T_SUB)}
    ${svgText(46, 223, 'NUCC taxonomy → 8 benchmark families', T_BODY)}
    ${svgText(46, 240, '(validated code→label, not requirements col)', T_SUB)}
    ${svgArrow(280, 145, 350, 145)}
    ${svgCard(350, 55, 250, 190, '#0e7a6f')}
    ${svgText(366, 79, 'tools/build_real_database.py', T_TITLE)}
    ${svgText(366, 100, 'streaming ingest → staging tables', T_BODY)}
    ${svgText(366, 118, 'NUCC codes → 8 specialties', T_BODY)}
    ${svgText(366, 136, 'coords: role site, else ZIP centroid', T_BODY)}
    ${svgText(366, 154, 'entity = org name, else solo practitioner', T_BODY)}
    ${svgText(366, 172, 'cells = member county × specialty,', T_BODY)}
    ${svgText(366, 190, 'radius by county tier (urban/sub/rural)', T_BODY)}
    ${svgText(366, 214, 'fingerprint = SHA256 of source set', T_SUB)}
    ${svgArrow(600, 145, 670, 145)}
    ${svgCard(670, 30, 260, 240)}
    ${svgText(686, 54, 'data/roster_real.db', T_TITLE)}
    ${svgText(686, 72, 'schema v6 · 242 MB', T_SUB)}
    ${svgText(686, 96, 'entities     264,731', T_BODY)}
    ${svgText(686, 113, 'providers    837,621', T_BODY)}
    ${svgText(686, 130, 'members    2,166,060', T_BODY)}
    ${svgText(686, 147, 'cells         25,136', T_BODY)}
    ${svgText(686, 164, 'weights · roster · networks', T_BODY)}
    ${svgText(686, 181, 'runs · build_info', T_BODY)}
    ${svgText(686, 206, 'built 2026-11-30', T_SUB)}
    ${svgText(686, 223, 'fingerprint 970c6aa1…', T_SUB)}
    ${svgText(686, 248, 'app reads it directly (SQLite)', T_SUB)}
  </svg>`;
  const er = `<svg viewBox="0 0 960 480" role="img" aria-label="schema diagram">${SVG_DEFS}
    ${svgCard(30, 30, 230, 130, '#0e7a6f')}
    ${svgText(46, 52, 'entities  · 264,731', T_TITLE)}
    ${svgText(46, 72, 'id PK · name UNIQUE', T_BODY)}
    ${svgText(46, 89, 'lobs JSON · kind org|solo', T_BODY)}
    ${svgText(46, 106, 'npi_org (org rows)', T_BODY)}
    ${svgText(46, 128, '107,295 org · 157,436 solo', T_SUB)}
    ${svgArrow(260, 95, 340, 95)}
    ${svgText(272, 86, '1 : N', T_LBL)}
    ${svgCard(340, 20, 270, 190, '#0e7a6f')}
    ${svgText(356, 42, 'providers  · 837,621', T_TITLE)}
    ${svgText(356, 62, 'id PK · entity_id FK → entities', T_BODY)}
    ${svgText(356, 79, 'specialty (8 benchmark families)', T_BODY)}
    ${svgText(356, 96, 'state · county · lat · lon', T_BODY)}
    ${svgText(356, 113, 'effectiveness · efficiency', T_BODY)}
    ${svgText(356, 130, 'npi (practitioner)', T_BODY)}
    ${svgText(356, 147, 'location_confidence:', T_BODY)}
    ${svgText(356, 164, 'site 671,645 · zip_centroid rest', T_SUB)}
    ${svgText(356, 186, 'the searchable universe', T_SUB)}
    ${svgCard(30, 210, 230, 100)}
    ${svgText(46, 232, 'roster', T_TITLE)}
    ${svgText(46, 252, 'entity_id FK · session PK', T_BODY)}
    ${svgText(46, 269, 'role (member)', T_BODY)}
    ${svgText(46, 291, 'payer contracted set (session default)', T_SUB)}
    ${svgArrow(145, 210, 145, 160)}
    ${svgText(152, 190, 'N : 1', T_LBL)}
    ${svgCard(670, 20, 260, 240, '#0e7a6f')}
    ${svgText(686, 42, 'networks  · stored defs', T_TITLE)}
    ${svgText(686, 62, 'id · name · session', T_BODY)}
    ${svgText(686, 79, 'state + states JSON (v5)', T_BODY)}
    ${svgText(686, 96, 'counties JSON (state:county)', T_BODY)}
    ${svgText(686, 113, 'specialties · lobs JSON', T_BODY)}
    ${svgText(686, 130, 'suite_weight (network weight)', T_BODY)}
    ${svgText(686, 147, 'weights JSON (adequacy/access)', T_BODY)}
    ${svgText(686, 164, 'radius_mode dataset|global|specialty', T_BODY)}
    ${svgText(686, 181, 'radius_mi · radii JSON (v6)', T_BODY)}
    ${svgText(686, 204, 'definition only — scored in Phase 2', T_SUB)}
    ${svgText(686, 224, 'geography: [] = whole state(s)', T_SUB)}
    ${svgCard(340, 260, 270, 110)}
    ${svgText(356, 282, 'members  · 2,166,060', T_TITLE)}
    ${svgText(356, 302, 'id · state · county · lat · lon', T_BODY)}
    ${svgText(356, 324, 'QHP sample · 51 states · 3,142 counties', T_SUB)}
    ${svgCard(670, 300, 260, 120)}
    ${svgText(686, 322, 'cells  · 25,136', T_TITLE)}
    ${svgText(686, 342, 'state+county+specialty PK', T_BODY)}
    ${svgText(686, 359, 'radius_mi (dataset tier)', T_BODY)}
    ${svgText(686, 382, 'coverage thresholds per geography', T_SUB)}
    <line x1="610" y1="310" x2="670" y2="330" stroke="#0e7a6f" stroke-width="1.4" stroke-dasharray="5 4"/>
    <line x1="610" y1="300" x2="670" y2="345" stroke="#0e7a6f" stroke-width="1.4" stroke-dasharray="5 4"/>
    ${svgCard(30, 360, 230, 100)}
    ${svgText(46, 382, 'meta tables', T_TITLE)}
    ${svgText(46, 402, 'weights (metric → value)', T_BODY)}
    ${svgText(46, 419, 'runs (optimize history)', T_BODY)}
    ${svgText(46, 436, 'build_info (fingerprint…)', T_BODY)}
    ${svgText(340, 430, 'v5 + v6 columns were added in place with idempotent ALTER TABLE migrations at app startup.', T_SUB)}
    ${svgText(340, 448, 'Engine bitsets: per entity × (county, specialty) — built once, scored by OR + popcount.', T_SUB)}
  </svg>`;
  const sources = `<div class="doc-fig"><h3>Sources</h3>
    <table class="payer-table"><thead><tr><th>Source</th><th>Size</th><th>Role</th></tr></thead><tbody>
      <tr><td>CMS NPD 01-Organization</td><td>287 MB</td><td>org names, org NPI — entity identity</td></tr>
      <tr><td>CMS NPD 02-Location</td><td>194 MB</td><td>practice locations (coords when present)</td></tr>
      <tr><td>CMS NPD 06-Practitioner</td><td>849 MB</td><td>people + NUCC taxonomy → 8 specialties</td></tr>
      <tr><td>CMS NPD 07-PractitionerRole</td><td>901 MB</td><td>practitioner → org + location wiring</td></tr>
      <tr><td>CMS QHP population sample</td><td>SQLite attach</td><td>2.17 M members · ZIP centroids · county crosswalk</td></tr>
      <tr><td>SHA256SUMS</td><td>pinned</td><td>exact source-file fingerprints → DB fingerprint</td></tr>
    </tbody></table>
    <div class="doc-note">Specialty mapping: every practitioner's NUCC qualification codes are regex-matched against the 8 benchmark families (most-specific family wins); practitioners with no match are excluded. The mapping was validated against NPD's own code→display labels — a third-party "requirements" taxonomy column was found to be wrong and is not used.</div>
  </div>`;
  return fig('Ingest pipeline — sources to the single SQLite store', pipe)
       + fig('Schema v6 — the nine tables the app knows', er)
       + sources;
}
renderDocs();

async function api(path, body) {
  const res = await fetch(path, { method: 'POST', headers: {'Content-Type': 'application/json'}, body: body ? JSON.stringify(body) : '{}' });
  return res.json();
}

function rowMap() {
  const m = {};
  for (const r of state.rows || []) m[r.entity] = r;
  return m;
}

function render() {
  const cards = document.getElementById('cards');
  cards.innerHTML = '';
  const entries = [['Objective', pct(state.score), 'weighted score'],
                   ['Adequacy', pct(state.access), 'members within threshold distance'],
                   ['Access', pct(state.distance), 'travel-distance score'],
                   ['Roster', state.roster ? state.roster.length : 0, `${state.aside ? state.aside.length : 0} set aside · ${state.providers || 0} providers`]];
  for (const [n, v, l] of entries) {
    const c = document.createElement('div');
    c.className = 'card';
    c.innerHTML = `<div class="n">${v}</div><div class="l">${n} — ${l}</div>`;
    cards.appendChild(c);
  }
  renderObjectivePanel();
  renderPayerRoster();
  renderUniverse();

  const log = document.getElementById('log');
  if (state.log) log.textContent = state.log;
  renderRoster();
  renderAside();
  renderPlan();
  renderPool();
  fetchUniverse(false);
}

function renderPayerRoster() {
  const rollup = state.payer_rollup || { entities: 0, providers: 0, lob_counts: {}, networks: {} };
  const rows = state.payer_roster || [];

  const count = document.getElementById('payer-count');
  if (count) count.textContent = `(${rows.length})`;

  const rollupEl = document.getElementById('payer-rollup');
  if (rollupEl) {
    rollupEl.innerHTML = '';
    const nets = rollup.networks || { networks: 0, counties: 0, members: 0, county_sample: [] };
    const tc = c => c.charAt(0).toUpperCase() + c.slice(1);
    const netLabel = nets.networks
      ? `served by ${nets.networks} network${nets.networks > 1 ? 's' : ''}` +
        ((nets.county_sample || []).length
          ? ` — ${nets.county_sample.map(tc).join(' · ')}${nets.counties > nets.county_sample.length ? ' · …' : ''}`
          : '')
      : 'no networks defined yet';
    const entries = [['Entities', rows.length, 'contracted'],
                     ['Providers', rollup.providers || 0, 'contracted — all geographies'],
                     ['Counties', nets.counties || 0, netLabel],
                     ['Members', (nets.members || 0).toLocaleString(), 'distinct — served by networks']];
    for (const [n, v, l] of entries) {
      const c = document.createElement('div');
      c.className = 'card';
      c.innerHTML = `<div class="n">${v}</div><div class="l">${n} — ${esc(l)}</div>`;
      rollupEl.appendChild(c);
    }
    const lc = Object.entries(rollup.lob_counts || {});
    const c = document.createElement('div');
    c.className = 'card';
    c.innerHTML = `<div class="n">${rows.length}</div><div class="l">Entities by LOB — ${lc.length ? lc.map(([k, v]) => `${esc(k)} ${v}`).join(' · ') : 'no LOB tags'}</div>`;
    rollupEl.appendChild(c);
  }

  const table = document.getElementById('payer-table');
  const empty = document.getElementById('payer-empty');
  const tbody = document.getElementById('payer-rows');
  table.style.display = rows.length ? 'table' : 'none';
  empty.style.display = rows.length ? 'none' : 'block';
  tbody.innerHTML = '';
  for (const r of rows) {
    const editing = lobEdit && lobEdit.entity === r.entity;
    const lobCell = editing ? lobEditorHtml(r) : lobBadgesHtml(r);
    const inView = state.roster && state.roster.includes(r.entity);
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td><strong>${esc(r.entity)}</strong>${inView ? ' <span class="muted">· in live roster</span>' : ''}</td>
      <td>${lobCell}</td>
      <td>${r.providers_in_scope}<span class="muted"> of ${r.providers}</span></td>
      <td title="${esc((r.specialties || []).join(' · '))}">${(r.specialties || []).length}</td>
      <td title="${esc((r.counties || []).map(c => c.charAt(0).toUpperCase() + c.slice(1)).join(' · '))}">${(r.counties || []).length}</td>
      <td class="row-actions"><button class="small ghost rm-btn" data-e="${esc(r.entity)}" title="Un-contract from the payer roster">Remove</button></td>`;
    if (editing) wireLobEditor(tr, r);
    else {
      const eb = tr.querySelector('.lob-edit-btn');
      if (eb) eb.addEventListener('click', () => {
        lobEdit = { entity: r.entity, lobs: [...(r.lobs || [])] };
        renderPayerRoster();
      });
    }
    const rm = tr.querySelector('.rm-btn');
    if (rm) rm.addEventListener('click', async () => {
      if (!confirm(`Un-contract '${rm.dataset.e}' from the payer roster?`)) return;
      lobEdit = null;
      const data = await api('/api/remove_roster', { entity: rm.dataset.e });
      state.log = data.log || '';
      applyState(data);
      schedulePlan();
    });
    tbody.appendChild(tr);
  }
}

function lobBadgesHtml(r) {
  const badges = r.lobs && r.lobs.length
    ? r.lobs.map(lob => `<span class="lob-badge">${esc(lob)}</span>`).join('')
    : `<span class="lob-badge no-lob">no LOB tag</span>`;
  return `${badges}<button class="lob-edit-btn" title="Change this entity's LOBs">edit</button>`;
}

const LOB_DEFAULTS = ['commercial', 'medicare', 'regional commercial'];
function lobVocab() {
  const v = new Set(LOB_DEFAULTS);
  for (const r of (state.payer_roster || [])) for (const l of (r.lobs || [])) v.add(l);
  return [...v].sort();
}

function lobEditorHtml(r) {
  const sel = lobEdit.lobs;
  const vocab = [...new Set([...lobVocab(), ...sel])].sort();
  const pills = vocab.map(lob =>
    `<button class="lob-pill${sel.includes(lob) ? ' on' : ''}" data-lob="${esc(lob)}">${esc(lob)}</button>`).join('');
  return `<div class="lob-edit">${pills}` +
    `<input class="lob-new" placeholder="add LOB…" maxlength="48` +
    `" title="Type a new LOB and press Enter"><button class="small lob-save">Save</button>` +
    `<button class="small ghost lob-cancel">Cancel</button></div>`;
}

function wireLobEditor(tr, r) {
  tr.querySelectorAll('.lob-pill').forEach(b => b.addEventListener('click', () => {
    const lob = b.dataset.lob;
    const i = lobEdit.lobs.indexOf(lob);
    if (i >= 0) lobEdit.lobs.splice(i, 1); else lobEdit.lobs.push(lob);
    b.classList.toggle('on');
  }));
  const input = tr.querySelector('.lob-new');
  const addNew = () => {
    const lob = input.value.trim().toLowerCase();
    if (!lob) return;
    if (!lobEdit.lobs.includes(lob)) lobEdit.lobs.push(lob);
    renderPayerRoster();
    const ni = document.querySelector('#payer-rows .lob-new');
    if (ni) ni.focus();
  };
  input.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); addNew(); } });
  tr.querySelector('.lob-save').addEventListener('click', async () => {
    const data = await api('/api/set_lobs', { entity: r.entity, lobs: lobEdit.lobs });
    lobEdit = null;
    state.log = data.log || '';
    await refresh();
  });
  tr.querySelector('.lob-cancel').addEventListener('click', () => { lobEdit = null; renderPayerRoster(); });
  input.focus();
}

function renderUniverse() {
  const rows = state.universe_rows || [];
  const total = state.universe_total || 0;
  const rollup = state.universe_rollup || { entities: 0, providers: 0, counties: [], specialties: [], members: 0 };

  const count = document.getElementById('universe-count');
  if (count) count.textContent = `(${total.toLocaleString()} entities)`;

  const rollupEl = document.getElementById('universe-rollup');
  if (rollupEl) {
    rollupEl.innerHTML = '';
    const entries = [['Entities', (rollup.entities || 0).toLocaleString(), 'nationwide — all geographies'],
                     ['Providers', (rollup.providers || 0).toLocaleString(), 'nationwide — all geographies'],
                     ['Specialties', (rollup.specialties || []).length, (rollup.specialties || []).join(' · ')]];
    for (const [n, v, l] of entries) {
      const c = document.createElement('div');
      c.className = 'card';
      c.innerHTML = `<div class="n">${v}</div><div class="l">${n} — ${esc(l)}</div>`;
      rollupEl.appendChild(c);
    }
  }

  // filter selects, rebuilt only when the option set changes (scope/selection changed)
  const spSel = document.getElementById('uni-specialty');
  if (spSel && spSel.dataset.opts !== (rollup.specialties || []).join('|')) {
    spSel.dataset.opts = (rollup.specialties || []).join('|');
    spSel.innerHTML = '<option value="">All specialties</option>' +
      (rollup.specialties || []).map(s => `<option value="${esc(s)}">${esc(s)}</option>`).join('');
  }
  if (spSel) spSel.value = state.universe_specialty || '';
  const stSel = document.getElementById('uni-state');
  if (stSel && stSel.dataset.opts !== (rollup.states || []).join('|')) {
    stSel.dataset.opts = (rollup.states || []).join('|');
    stSel.innerHTML = '<option value="">All states</option>' +
      (rollup.states || []).map(s => `<option value="${esc(s)}">${esc(String(s).toUpperCase())}</option>`).join('');
  }
  if (stSel) stSel.value = state.universe_state || '';
  const coIn = document.getElementById('uni-county');
  const coList = document.getElementById('uni-county-list');
  const counties = (state.universe_state && (rollup.counties_by_state || {})[state.universe_state]) || rollup.counties || [];
  if (coList && coList.dataset.opts !== counties.join('|')) {
    coList.dataset.opts = counties.join('|');
    coList.innerHTML = counties.map(c => `<option value="${esc(c)}">`).join('');
  }
  if (coIn && document.activeElement !== coIn) coIn.value = state.universe_county || '';
  const qIn = document.getElementById('uni-q');
  if (qIn && document.activeElement !== qIn) qIn.value = state.universe_q || '';

  const table = document.getElementById('universe-table');
  const empty = document.getElementById('universe-empty');
  const tbody = document.getElementById('universe-rows');
  table.style.display = rows.length ? 'table' : 'none';
  empty.style.display = rows.length ? 'none' : 'block';
  tbody.innerHTML = '';
  for (const r of rows) {
    const tr = document.createElement('tr');
    const action = r.in_roster
      ? `<button class="small ghost rm-btn" data-e="${esc(r.entity)}" title="Un-contract from the payer roster">Remove</button>`
      : `<button class="small add-btn" data-e="${esc(r.entity)}" title="Add to payer roster">Add</button>`;
    tr.innerHTML = `
      <td><strong>${esc(r.entity)}</strong></td>
      <td>${r.providers}</td>
      <td>${esc((r.specialties || []).join(' · '))}</td>
      <td>${esc((r.counties || []).map(c => c.charAt(0).toUpperCase() + c.slice(1)).join(' · '))}${(r.county_total || 0) > (r.counties || []).length ? ` <span class="muted">+${r.county_total - (r.counties || []).length} more</span>` : ''}</td>
      <td class="row-actions">${action}</td>`;
    const btn = tr.querySelector('.add-btn');
    if (btn) btn.addEventListener('click', async () => {
      const data = await api('/api/add_roster', { entity: btn.dataset.e });
      state.log = data.log || '';
      applyState(data);
      fetchUniverse(false);  // flip the Add/Remove badge on this page
      schedulePlan();
    });
    const rbtn = tr.querySelector('.rm-btn');
    if (rbtn) rbtn.addEventListener('click', async () => {
      if (!confirm(`Un-contract '${rbtn.dataset.e}' from the payer roster?`)) return;
      const data = await api('/api/remove_roster', { entity: rbtn.dataset.e });
      state.log = data.log || '';
      applyState(data);
      fetchUniverse(false);
      schedulePlan();
    });
    tbody.appendChild(tr);
  }

  const info = document.getElementById('uni-page-info');
  const off = state.universe_offset || 0;
  if (info) info.textContent = total ? `${off + 1}–${off + rows.length} of ${total.toLocaleString()}` : '';
  const prev = document.getElementById('uni-prev');
  const next = document.getElementById('uni-next');
  if (prev) prev.disabled = off <= 0;
  if (next) next.disabled = off + rows.length >= total;
}

function fetchUniverse(resetOffset) {
  if (resetOffset) state.universe_offset = 0;
  const p = new URLSearchParams();
  if (state.universe_q) p.set('q', state.universe_q);
  if (state.universe_state) p.set('state', state.universe_state);
  if (state.universe_specialty) p.set('specialty', state.universe_specialty);
  if (state.universe_county) p.set('county', state.universe_county);
  p.set('offset', String(state.universe_offset || 0));
  p.set('limit', String(state.universe_limit || 50));
  return fetch('/api/universe?' + p.toString()).then(r => r.json()).then(data => {
    state.universe_rows = data.rows || [];
    state.universe_total = data.total || 0;
    state.universe_rollup = data.rollup || state.universe_rollup;
    renderUniverse();
  }).catch(() => {});
}

function renderRoster() {
  const tbody = document.getElementById('roster-rows');
  const empty = document.getElementById('roster-empty');
  const table = document.getElementById('roster-table');
  const count = document.getElementById('roster-count');
  const roster = state.roster || [];
  const m = rowMap();
  count.textContent = `(${roster.length})`;
  empty.style.display = roster.length ? 'none' : 'block';
  table.style.display = roster.length ? 'table' : 'none';
  tbody.innerHTML = '';
  for (const e of roster) {
    const r = m[e] || { providers: 0, specialties: [] };
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td><span class="badge">in roster</span><strong>${esc(e)}</strong></td>
      <td>${r.providers}</td>
      <td>${esc(r.specialties.join(' · '))}</td>
      <td><span class="muted">—</span></td>
      <td class="row-actions">
        <button class="small ghost" data-act="remove" data-e="${esc(e)}">Remove</button>
        <button class="small aside-btn" data-act="aside" data-e="${esc(e)}">Set aside</button>
      </td>`;
    tr.querySelectorAll('button').forEach(b => b.addEventListener('click', () => act(b.dataset.act, b.dataset.e)));
    tbody.appendChild(tr);
  }
}

function addBack(entity) {
  (async () => {
    await api('/api/set_aside', { entity, aside: false });
    const data = await api('/api/add', { entity });
    state.log = data.log || '';
    applyState(data);
    schedulePlan();
  })();
}

function renderAside() {
  const tbody = document.getElementById('aside-rows');
  const empty = document.getElementById('aside-empty');
  const table = document.getElementById('aside-table');
  const count = document.getElementById('aside-count');
  const aside = state.aside || [];
  const m = rowMap();
  count.textContent = `(${aside.length})`;
  empty.style.display = aside.length ? 'none' : 'block';
  table.style.display = aside.length ? 'table' : 'none';
  tbody.innerHTML = '';
  for (const e of aside) {
    const r = m[e] || { providers: 0, specialties: [] };
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td><span class="aside-tag">set aside</span><strong>${esc(e)}</strong></td>
      <td>${r.providers}</td>
      <td>${esc(r.specialties.join(' · '))}</td>
      <td><span class="muted">—</span></td>
      <td class="row-actions">
        <button class="small" data-e="${esc(e)}">Add back</button>
      </td>`;
    tr.querySelectorAll('button').forEach(b => b.addEventListener('click', () => addBack(b.dataset.e)));
    tbody.appendChild(tr);
  }
}

function renderPlan() {
  const hint = document.getElementById('plan-hint');
  const table = document.getElementById('plan-table');
  const finalLine = document.getElementById('plan-final');
  const tbody = document.getElementById('plan-rows');
  const planCount = document.getElementById('plan-count');
  const plan = state.plan;
  const added = plan ? plan.added || [] : [];
  const swapped = plan ? plan.swapped || [] : [];
  const total = added.length + swapped.length;
  if (!plan) {
    hint.style.display = 'block';
    table.style.display = 'none';
    finalLine.style.display = 'none';
    planCount.textContent = '';
    tbody.innerHTML = '';
    hint.textContent = "— click Optimize (or any add / remove / set-aside) to see the recommended roster in order —";
    return;
  }
  if (total === 0) {
    hint.style.display = 'block';
    table.style.display = 'none';
    finalLine.style.display = 'none';
    planCount.textContent = '(0)';
    tbody.innerHTML = '';
    hint.textContent = '— nothing recommended — the roster is at its optimum —';
    return;
  }
  hint.style.display = 'none';
  table.style.display = 'table';
  finalLine.style.display = 'block';
  planCount.textContent = `(${total})`;
  const m = rowMap();
  const aside = state.aside || [];
  tbody.innerHTML = '';
  let running = plan.started_score || 0;
  const mkRow = (n, entity, html, delta) => {
    running += delta;
    const r = m[entity] || { providers: 0, specialties: [] };
    const isAside = aside.includes(entity);
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td class="num">${n}</td>
      <td>${html}</td>
      <td>${r.providers}</td>
      <td>${esc(r.specialties.join(' · '))}</td>
      <td><span class="delta pos">+${delta.toFixed(2)}%</span></td>
      <td class="run">→ ${running.toFixed(2)}%</td>
      <td class="row-actions">
        <button class="small" data-act="add" data-e="${esc(entity)}">Add</button>
        <button class="small aside-btn" data-act="aside" data-e="${esc(entity)}">${isAside ? 'Restore' : 'Set aside'}</button>
      </td>`;
    tr.querySelectorAll('button').forEach(b => b.addEventListener('click', () => act(b.dataset.act, b.dataset.e)));
    tbody.appendChild(tr);
  };
  added.forEach((a, i) => mkRow(i + 1, a.entity, `<strong>${esc(a.entity)}</strong>`, a.delta));
  swapped.forEach((sp, i) => mkRow(added.length + i + 1, sp.added,
    `<span class="swap-out">${esc(sp.removed)}</span><span class="swap-arrow">→</span><span class="swap-in">${esc(sp.added)}</span>`,
    sp.delta));
  const startedScore = (plan.started_score != null) ? plan.started_score.toFixed(2) : '—';
  finalLine.innerHTML = `Projected <span class="muted">(${plan.final.length} entities)</span> · <strong>${plan.final_score.toFixed(2)}%</strong> <span class="muted">(started ${startedScore}%)</span>`;
}


function renderPool() {
  const tbody = document.getElementById('pool-rows');
  const count = document.getElementById('pool-count');
  const roster = state.roster || [];
  const aside = state.aside || [];
  const rows = (state.rows || []).filter(r => !roster.includes(r.entity));
  const totalEnt = (state.universe_rollup && state.universe_rollup.entities) || 0;
  count.textContent = rows.length < totalEnt
    ? `(top ${rows.length} by impact · ${totalEnt.toLocaleString()} entities total — search on the Healthcare Universe page)`
    : `(${rows.length})`;
  tbody.innerHTML = '';
  for (const row of rows) {
    const isAside = aside.includes(row.entity);
    const badge = isAside ? '<span class="aside-tag">set aside</span>' : '';
    const d = row.delta;
    const deltaHtml = isAside ? '<span class="muted">—</span>' :
      (d == null ? '<span class="muted">—</span>' :
        (d > 0 ? `<span class="delta pos">+${d.toFixed(1)}</span>` : `<span class="delta zero">0.0</span>`));
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td>${badge}<strong>${esc(row.entity)}</strong></td>
      <td>${row.providers}</td>
      <td>${esc(row.specialties.join(' · '))}</td>
      <td>${deltaHtml}</td>
      <td class="row-actions">
        <button class="small" data-act="add" data-e="${esc(row.entity)}">Add</button>
        <button class="small aside-btn" data-act="aside" data-e="${esc(row.entity)}">${isAside ? 'Restore' : 'Set aside'}</button>
      </td>`;
    tr.querySelectorAll('button').forEach(b => b.addEventListener('click', () => act(b.dataset.act, b.dataset.e)));
    tbody.appendChild(tr);
  }
}

async function refresh() {
  const res = await fetch('/api/state');
  applyState(await res.json());
}

function applyState(data) {
  state.scope = data.scope || null;
  state.scopes = data.scopes || state.scopes || [];
  state.selection = data.selection || null;
  state.selection_counties = data.selection_counties || [];
  state.selection_specialties = data.selection_specialties || [];
  state.score = data.score;
  state.access = data.access;
  state.distance = data.distance;
  state.access_weight = data.access_weight;
  state.distance_weight = data.distance_weight;
  state.weights = data.weights || {};
  state.urban_radii = data.urban_radii || state.urban_radii;
  state.roster = data.roster;
  state.aside = data.aside;
  state.providers = data.providers;
  state.rows = data.rows;
  state.payer_roster = data.payer_roster || [];
  state.payer_rollup = data.payer_rollup || null;
  state.universe_rollup = data.universe_rollup || state.universe_rollup;
  render();
}

// ── objective control ──
function objTotal() {
  return (state.distance_weight || 0) + Object.values(state.weights || {}).reduce((a, b) => a + b, 0);
}

function objRemainder() {
  return Math.max(0, 1 - objTotal());
}

function othersSum(key) {
  let sum = 0;
  if (key === 'distance') {
    for (const w of Object.values(state.weights || {})) sum += w;
  } else {
    sum = state.distance_weight || 0;
    for (const [k, w] of Object.entries(state.weights || {})) if (k !== key) sum += w;
  }
  return sum;
}

function renderObjectivePanel() {
  const host = document.getElementById('objective-rows');
  const total = document.getElementById('objective-total');
  const columns = Object.keys(state.weights || {});
  const maxFor = key => Math.max(0, Math.min(0.95, 0.95 - othersSum(key)));

  let html = '';
  // distance row
  const d = state.distance_weight || 0;
  const dOn = d > 0;
  html += `<div class="obj-row ${dOn ? '' : 'off'}" data-key="distance">
    <span class="obj-label"><input type="checkbox" id="obj-dist-toggle" ${dOn ? 'checked' : ''}> Access (travel distance)</span>
    <input type="range" id="obj-dist-slider" min="0" max="${maxFor('distance').toFixed(2)}" step="0.05" value="${d}">
    <span class="obj-val" id="obj-dist-val">${Math.round(d * 100)}%</span>
  </div>`;
  for (const col of columns) {
    const w = state.weights[col] || 0;
    const on = w > 0;
    const label = col.charAt(0).toUpperCase() + col.slice(1);
    html += `<div class="obj-row ${on ? '' : 'off'}" data-key="${esc(col)}">
      <span class="obj-label"><input type="checkbox" id="obj-col-${esc(col)}-toggle" ${on ? 'checked' : ''}> ${esc(label)}</span>
      <input type="range" id="obj-col-${esc(col)}-slider" min="0" max="${maxFor(col).toFixed(2)}" step="0.05" value="${w}">
      <span class="obj-val" id="obj-col-${esc(col)}-val">${Math.round(w * 100)}%</span>
    </div>`;
  }
  html += `<div class="obj-row readonly" data-key="access">
    <span class="obj-label">Adequacy <span class="muted">— remainder</span></span>
    <span class="obj-val" id="obj-access-val">${Math.round(objRemainder() * 100)}%</span>
  </div>`;
  host.innerHTML = html;

  const distToggle = document.getElementById('obj-dist-toggle');
  const distSlider = document.getElementById('obj-dist-slider');
  distToggle.addEventListener('change', () => {
    if (distToggle.checked) applyObjective('distance', Math.max(0.05, parseFloat(distSlider.value) || 0.3));
    else applyObjective('distance', 0);
  });
  distSlider.addEventListener('change', () => { applyObjective('distance', parseFloat(distSlider.value) || 0); });

  for (const col of columns) {
    const toggle = document.getElementById(`obj-col-${col}-toggle`);
    const slider = document.getElementById(`obj-col-${col}-slider`);
    toggle.addEventListener('change', () => {
      if (toggle.checked) applyObjective(col, Math.max(0.05, parseFloat(slider.value) || 0.15));
      else applyObjective(col, 0);
    });
    slider.addEventListener('change', () => applyObjective(col, parseFloat(slider.value) || 0));
  }

  total.innerHTML = `non-adequacy weights <b>${Math.round(objTotal() * 100)}%</b> · adequacy remainder <b>${Math.round(objRemainder() * 100)}%</b> · instant re-score · re-optimize stays explicit above`;
}

async function applyObjective(key, newVal) {
  const maxVal = Math.max(0, Math.min(0.95, 0.95 - othersSum(key)));
  newVal = Math.min(Math.max(0, newVal), maxVal);
  const newWeights = Object.assign({}, state.weights);
  let newDistance = state.distance_weight || 0;
  if (key === 'distance') newDistance = newVal;
  else newWeights[key] = newVal;
  const payload = { distance: newDistance, columns: newWeights };
  const data = await api('/api/set_weights', payload);
  if (data && data.error) {
    state.log = data.error;
  }
  if (data && !data.error) {
    state.distance_weight = data.distance_weight != null ? data.distance_weight : newDistance;
    state.weights = data.weights || newWeights;
    state.score = data.score != null ? data.score : state.score;
    state.access = data.access != null ? data.access : state.access;
    state.distance = data.distance != null ? data.distance : state.distance;
    state.access_weight = data.access_weight != null ? data.access_weight : state.access_weight;
    state.rows = data.rows || state.rows;
  }
  render();
}

async function act(action, entity) {
  const body = { entity };
  if (action === 'aside') body.aside = !state.aside.includes(entity);
  const path = action === 'add' ? '/api/add' : action === 'remove' ? '/api/remove' : action === 'aside' ? '/api/set_aside' : null;
  if (!path) return;
  const data = await api(path, body);
  state.log = data.log || '';
  applyState(data);
  schedulePlan();
}

let planRequestId = 0;
let planInFlight = false;
let planQueued = false;
let planTimer = null;

// Debounced auto-preview: rapid add/remove bursts coalesce into ONE optimizer run.
function schedulePlan(delay = 700) {
  if (planTimer) clearTimeout(planTimer);
  planTimer = setTimeout(() => { planTimer = null; refreshPlan(); }, delay);
}

async function refreshPlan() {
  if (planInFlight) { planQueued = true; return; }
  planInFlight = true;
  const updating = document.getElementById('plan-updating');
  try {
    do {
      planQueued = false;
      const myId = ++planRequestId;
      if (updating) updating.style.display = 'inline';
      let data = {};
      try {
        data = await api('/api/optimize', { max_rounds: 60, patience: 5 });
      } finally {
        if (myId === planRequestId && updating) updating.style.display = 'none';
      }
      if (myId !== planRequestId) continue;
      state.plan = data.plan || null;
      state.log = data.log || state.log;
      applyState(data);  // the optimize payload already IS the full state
    } while (planQueued);
  } finally {
    planInFlight = false;
  }
}

async function optimize() {
  document.getElementById('optimizing').textContent = 'Running…';
  document.getElementById('optimize-btn').disabled = true;
  try {
    if (planTimer) { clearTimeout(planTimer); planTimer = null; }
    // If a debounced preview is mid-flight, wait for it to settle first.
    while (planInFlight) await new Promise(r => setTimeout(r, 250));
    await refreshPlan();
  } finally {
    document.getElementById('optimizing').textContent = '';
    document.getElementById('optimize-btn').disabled = false;
  }
}

document.getElementById('optimize-btn').addEventListener('click', optimize);
document.getElementById('clear-btn').addEventListener('click', async () => {
  const data = await api('/api/clear');
  state.log = data.log || '';
  applyState(data);
  schedulePlan();
});
document.getElementById('unaside-btn').addEventListener('click', async () => {
  const data = await api('/api/reset_aside');
  state.log = data.log || '';
  applyState(data);
  schedulePlan();
});

document.getElementById('uni-apply').addEventListener('click', () => {
  state.universe_q = (document.getElementById('uni-q').value || '').trim();
  state.universe_state = document.getElementById('uni-state').value;
  state.universe_specialty = document.getElementById('uni-specialty').value;
  state.universe_county = document.getElementById('uni-county').value;
  fetchUniverse(true);
});
document.getElementById('uni-state').addEventListener('change', () => {
  // state propagates to the county typeahead immediately (and clears a county that no longer applies)
  state.universe_state = document.getElementById('uni-state').value;
  state.universe_county = '';
  const coIn = document.getElementById('uni-county'); if (coIn) coIn.value = '';
  renderUniverse();
});
document.getElementById('uni-q').addEventListener('keydown', e => { if (e.key === 'Enter') document.getElementById('uni-apply').click(); });
document.getElementById('uni-county').addEventListener('keydown', e => { if (e.key === 'Enter') document.getElementById('uni-apply').click(); });
document.getElementById('uni-reset').addEventListener('click', () => {
  state.universe_q = ''; state.universe_state = ''; state.universe_specialty = ''; state.universe_county = '';
  const qIn = document.getElementById('uni-q'); if (qIn) qIn.value = '';
  fetchUniverse(true);
});
document.getElementById('uni-prev').addEventListener('click', () => {
  state.universe_offset = Math.max(0, (state.universe_offset || 0) - (state.universe_limit || 50));
  fetchUniverse(false);
});
document.getElementById('uni-next').addEventListener('click', () => {
  const n = (state.universe_offset || 0) + (state.universe_limit || 50);
  if (n < (state.universe_total || 0)) { state.universe_offset = n; fetchUniverse(false); }
});

// ── networks (stored definitions; scoring per-network arrives with Phase 2) ──
let netEdit = null;  // form draft while creating/editing

async function fetchNetworks() {
  const res = await fetch('/api/networks');
  const data = await res.json();
  state.networks = data.networks || [];
  renderNetworks();
}

function netCountyLabel(c, multi) {
  const i = String(c).indexOf(':');
  if (i < 0) return String(c);
  const st = c.slice(0, i), name = c.slice(i + 1);
  return multi ? `${name} (${st})` : name;
}

function renderNetworks() {
  const list = document.getElementById('net-list');
  const empty = document.getElementById('net-empty');
  const summary = document.getElementById('net-suite-summary');
  if (!list) return;
  list.innerHTML = '';
  const nets = state.networks || [];
  if (empty) empty.style.display = nets.length ? 'none' : 'block';
  if (summary) {
    if (nets.length) {
      const wTotal = nets.reduce((s, n) => s + (Number(n.suite_weight) || 0), 0);
      summary.innerHTML = `<table class="payer-table" style="font-size:12px">
        <thead><tr><th>Network</th><th>Geography</th><th>Objective</th>
        <th title="How much each network counts in the objective across all your networks (collective optimizer, Phase 3). Any positive number: ×2 counts twice as much as ×1.">Network weight</th>
        <th title="This network's normalized share of the all-networks objective once weights are divided by their total — the same 0-100% format as the objective weights">Share of objective</th></tr></thead>
        <tbody>${nets.map(n => {
          const sts = (n.states && n.states.length) ? n.states : [n.state];
          const w = n.weights || {};
          const adeq = w.adequacy != null ? Number(w.adequacy)
            : (w.distance != null ? +(1 - Number(w.distance)).toFixed(2) : null);
          const share = wTotal > 0 ? Math.round(((Number(n.suite_weight) || 0) / wTotal) * 100) + '%' : '—';
          return `<tr><td><strong>${esc(n.name)}</strong></td><td>${esc(sts.join(', '))}</td>` +
            `<td>adequacy ${adeq != null ? adeq : '—'} · access ${w.distance != null ? w.distance : '—'}</td>` +
            `<td><strong>×${n.suite_weight}</strong></td><td><strong>${share}</strong></td></tr>`;
        }).join('')}</tbody></table>
        <div class="muted" style="font-size:11px;margin-top:4px">network weight = relative multiplier you set (×2 counts twice as much as ×1); share of objective = that weight normalized over the whole suite — they say the same thing; adding a network rebalances shares, never your ×N inputs</div>`;
    } else summary.innerHTML = '';
  }
  for (const n of nets) {
    const card = document.createElement('div');
    card.className = 'net-card';
    const lobHtml = (n.lobs && n.lobs.length ? n.lobs : ['all LOBs'])
      .map(l => `<span class="lob-badge">${esc(l)}</span>`).join('');
    const spHtml = (n.specialties && n.specialties.length ? n.specialties : ['all specialties'])
      .map(s => `<span class="lob-badge">${esc(s)}</span>`).join('');
    const sts = (n.states && n.states.length) ? n.states : [n.state];
    const multi = sts.length > 1;
    const geo = `${sts.join(', ')} · ` + (n.counties && n.counties.length
      ? `${n.counties.length} counties${n.counties.length <= 8 ? ' (' + esc(n.counties.map(c => netCountyLabel(c, multi)).join(', ')) + ')' : ''}`
      : 'all counties');
    const rr = Object.values(n.radii || {}).map(Number).filter(v => v > 0);
    const radius = n.radius_mode === 'global' ? `global ${n.radius_mi} mi`
      : n.radius_mode === 'specialty' ? (rr.length ? `specialty radii ${Math.min(...rr)}–${Math.max(...rr)} mi` : 'specialty radii')
      : 'dataset radii';
    const w = n.weights || {};
    const adeq = w.adequacy != null ? Number(w.adequacy)
      : (w.distance != null ? +(1 - Number(w.distance)).toFixed(2) : null);
    const wsum = `adequacy ${adeq != null ? adeq : '—'} · access ${w.distance != null ? w.distance : '—'}`;
    const suiteBadge = `<span class="lob-badge" title="Network weight — how much this network counts in the objective across all your networks">weight ×${n.suite_weight}</span>`;
    card.innerHTML = `
      <div class="net-card-head"><strong>${esc(n.name)}</strong>
        <span class="row-actions">
          <button class="small ghost" data-edit="${n.id}">Edit</button>
          <button class="small ghost" data-del="${n.id}">Delete</button>
        </span></div>
      <div class="muted" style="font-size:11.5px;margin:2px 0 4px">${geo} · ${radius} · objective: ${esc(wsum)}</div>
      <div>${suiteBadge} ${lobHtml}</div>
      <div style="margin-top:3px">${spHtml}</div>
      <div class="muted" style="margin-top:4px">roster overlap: <strong>${n.overlap.entities}</strong> entities ·
        <strong>${Number(n.overlap.providers_here).toLocaleString()}</strong> providers in geography
        (of ${Number(n.overlap.providers_total).toLocaleString()} contracted under these LOBs)</div>`;
    const eb = card.querySelector('[data-edit]');
    eb.addEventListener('click', () => openNetEditor(n));
    const db = card.querySelector('[data-del]');
    db.addEventListener('click', async () => {
      if (!confirm(`Delete network '${n.name}'?`)) return;
      const data = await api('/api/delete_network', { id: n.id });
      state.networks = data.networks || [];
      state.log = data.log || '';
      renderNetworks();
    });
    list.appendChild(card);
  }
}

function openNetEditor(n) {
  const roll = state.universe_rollup || {};
  const base = n ? JSON.parse(JSON.stringify(n)) : {
    id: null, name: '',
    states: [],
    counties: [], specialties: [], lobs: [], suite_weight: 1,
    weights: { adequacy: +(1 - (state.distance_weight || 0.3)).toFixed(2),
               distance: state.distance_weight || 0.3, columns: {} },
    radius_mode: 'dataset', radius_mi: null, radii: null,
  };
  if (n && !(base.states && base.states.length)) base.states = base.state ? [base.state] : ['mi'];
  if (!base.weights) base.weights = { adequacy: 0.7, distance: 0.3, columns: {} };
  if (!base.weights.columns) base.weights.columns = {};
  if (!base.radii) base.radii = null;
  delete base.overlap;
  netEdit = base;
  document.getElementById('net-editor-panel').style.display = 'block';
  document.getElementById('net-editor-title').textContent = n ? `Edit — ${n.name}` : 'New network';
  document.getElementById('net-name').value = base.name || '';
  document.getElementById('net-suite-weight').value = base.suite_weight;
  document.getElementById('net-radius-miles').value = base.radius_mi || 15;
  document.querySelectorAll('input[name="net-radius-mode"]').forEach(r => { r.checked = (r.value === base.radius_mode); });
  updateNetRadiusUI();
  renderNetStates();
  updateNetCountyList();
  renderNetChips();
  renderNetPills('net-specialties', 'specialties', (roll.specialties || []).slice().sort());
  renderNetPills('net-lobs', 'lobs', lobVocab());
  renderNetWeights();
  document.getElementById('net-editor-panel').scrollIntoView({ behavior: 'smooth', block: 'start' });
}

function renderNetStates() {
  const chips = document.getElementById('net-state-chips');
  chips.innerHTML = netEdit.states.map(s =>
    `<button class="lob-pill on" data-s="${esc(s)}" style="margin:0 4px 3px 0">${esc(s)} ×</button>`).join('');
  chips.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
    netEdit.states = netEdit.states.filter(s => s !== b.dataset.s);
    netEdit.counties = netEdit.counties.filter(c => !String(c).startsWith(b.dataset.s + ':'));
    renderNetStates(); renderNetChips(); updateNetCountyList();
  }));
  const roll = state.universe_rollup || {};
  const list = document.getElementById('net-state-list');
  list.innerHTML = (roll.states || []).filter(s => !netEdit.states.includes(s))
    .map(s => `<option value="${esc(s)}">`).join('');
}

function updateNetCountyList() {
  const byState = (state.universe_rollup && state.universe_rollup.counties_by_state) || {};
  const list = document.getElementById('net-county-list');
  const multi = netEdit.states.length > 1;
  const sel = new Set(netEdit.counties);
  const opts = [];
  for (const st of netEdit.states) {
    for (const c of (byState[st] || [])) {
      const key = `${st}:${c}`;
      if (!sel.has(key) && !sel.has(c)) opts.push(`<option value="${esc(netCountyLabel(key, multi))}">`);
    }
  }
  list.innerHTML = opts.join('');
}

function renderNetChips() {
  const chips = document.getElementById('net-county-chips');
  const multi = netEdit.states.length > 1;
  chips.innerHTML = netEdit.counties.map(c =>
    `<button class="lob-pill on" data-c="${esc(c)}" style="margin:0 4px 3px 0">${esc(netCountyLabel(c, multi))} ×</button>`).join('');
  chips.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
    netEdit.counties = netEdit.counties.filter(c => c !== b.dataset.c);
    renderNetChips();
    updateNetCountyList();
  }));
}

function renderNetPills(elId, key, vocab) {
  const el = document.getElementById(elId);
  el.innerHTML = vocab.map(v =>
    `<button class="lob-pill${netEdit[key].includes(v) ? ' on' : ''}" data-v="${esc(v)}" style="margin:0 4px 3px 0">${esc(v)}</button>`).join('');
  el.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
    const v = b.dataset.v;
    netEdit[key] = netEdit[key].includes(v) ? netEdit[key].filter(x => x !== v) : [...netEdit[key], v];
    renderNetPills(elId, key, vocab);
  }));
}

function renderNetWeights() {
  const el = document.getElementById('net-weights');
  const acc = netEdit.weights.distance != null ? Number(netEdit.weights.distance) : 0.3;
  const adeq = netEdit.weights.adequacy != null ? Number(netEdit.weights.adequacy) : +(1 - acc).toFixed(2);
  el.innerHTML = `<label class="radio-row">adequacy <input type="number" data-w="adequacy" min="0" max="1" step="0.05" value="${adeq}" size="4"></label>` +
    `<label class="radio-row">access <input type="number" data-w="distance" min="0" max="1" step="0.05" value="${acc}" size="4"></label>` +
    `<span class="muted" id="net-w-sum"></span>`;
  const upd = () => {
    const a = Number(el.querySelector('[data-w="adequacy"]').value) || 0;
    const d = Number(el.querySelector('[data-w="distance"]').value) || 0;
    const ok = Math.abs(a + d - 1) <= 0.011;
    el.querySelector('#net-w-sum').textContent = ok ? '✓ sum 1' : `sum ${+(a + d).toFixed(2)} — must be 1`;
    netEdit.weights = { adequacy: a, distance: d, columns: netEdit.weights.columns || {} };
  };
  el.querySelectorAll('input').forEach(inp => inp.addEventListener('input', upd));
  upd();
}

function updateNetRadiusUI() {
  const mode = netEdit.radius_mode;
  document.getElementById('net-radii-grid').style.display = mode === 'specialty' ? 'block' : 'none';
  document.getElementById('net-radius-miles').disabled = mode !== 'global';
  if (mode === 'global') {
    netEdit.radius_mi = Number(document.getElementById('net-radius-miles').value) || 15;
  }
  if (mode === 'specialty' && !(netEdit.radii && Object.keys(netEdit.radii).length)) {
    netEdit.radii = { ...(state.urban_radii || {}) };  // pre-fill from CMS urban benchmarks
  }
  renderNetRadii();
}

function renderNetRadii() {
  const el = document.getElementById('net-radii-grid');
  const radii = netEdit.radii || {};
  const specs = Object.keys({ ...(state.urban_radii || {}), ...radii }).sort();
  el.innerHTML = specs.map(sp =>
    `<label class="radio-row">${esc(sp)} <input type="number" data-r="${esc(sp)}" min="1" max="200" step="1" value="${radii[sp] != null ? radii[sp] : (state.urban_radii || {})[sp] || ''}" size="4"> mi</label>`).join('');
  el.querySelectorAll('input').forEach(inp => inp.addEventListener('input', () => {
    netEdit.radii = netEdit.radii || {};
    const v = Number(inp.value);
    if (v > 0) netEdit.radii[inp.dataset.r] = v; else delete netEdit.radii[inp.dataset.r];
  }));
}

document.getElementById('net-new').addEventListener('click', () => openNetEditor(null));
document.getElementById('net-cancel').addEventListener('click', () => {
  netEdit = null;
  document.getElementById('net-editor-panel').style.display = 'none';
});
const netStateInput = document.getElementById('net-state-input');
netStateInput.addEventListener('keydown', (e) => {
  if (e.key !== 'Enter') return;
  if (!netEdit) return;
  const roll = state.universe_rollup || {};
  const v = netStateInput.value.trim().toLowerCase();
  const opts = roll.states || [];
  const hit = opts.includes(v) ? v : opts.find(s => s.startsWith(v));
  if (hit && !netEdit.states.includes(hit)) {
    netEdit.states = [...netEdit.states, hit].sort();
    renderNetStates(); renderNetChips(); updateNetCountyList();
  }
  netStateInput.value = '';
});
const netCountyInput = document.getElementById('net-county-input');
netCountyInput.addEventListener('keydown', (e) => {
  if (e.key !== 'Enter') return;
  const raw = netCountyInput.value.trim().toLowerCase();
  if (!raw || !netEdit) return;
  const byState = (state.universe_rollup && state.universe_rollup.counties_by_state) || {};
  let key = null;
  const m = raw.match(/^([^(]+)\\((\\w{2})\\)\\s*$/);        // "wayne (mi)" from the datalist
  if (m) key = `${m[2]}:${m[1].trim()}`;
  else if (raw.includes(':')) key = raw;
  else {
    for (const st of netEdit.states) {
      const opts = byState[st] || [];
      const hit = opts.includes(raw) ? raw : opts.find(c => c.startsWith(raw));
      if (hit) { key = `${st}:${hit}`; break; }
    }
  }
  if (key && !netEdit.counties.includes(key)) {
    netEdit.counties = [...netEdit.counties, key].sort();
    renderNetChips();
    updateNetCountyList();
  }
  netCountyInput.value = '';
});
document.querySelectorAll('input[name="net-radius-mode"]').forEach(r =>
  r.addEventListener('change', (e) => { netEdit.radius_mode = e.target.value; updateNetRadiusUI(); }));
document.getElementById('net-radius-miles').addEventListener('input', (e) => {
  if (netEdit) netEdit.radius_mi = Number(e.target.value);
});
document.getElementById('net-save').addEventListener('click', async () => {
  if (!netEdit) return;
  const payload = {
    id: netEdit.id,
    name: document.getElementById('net-name').value.trim(),
    states: netEdit.states,
    counties: netEdit.counties,
    specialties: netEdit.specialties,
    lobs: netEdit.lobs,
    suite_weight: Number(document.getElementById('net-suite-weight').value) || 1,
    weights: netEdit.weights,
    radius_mode: netEdit.radius_mode,
    radius_mi: netEdit.radius_mi,
    radii: netEdit.radii || {},
  };
  if (!payload.name) { state.log = 'Network needs a name'; return; }
  if (!payload.states.length) { state.log = 'Network needs at least one state'; return; }
  const wa = Number(netEdit.weights.adequacy), wd = Number(netEdit.weights.distance);
  if (!(Math.abs(wa + wd - 1) <= 0.011)) { state.log = 'Objective weights must sum to 1'; return; }
  const data = await api('/api/save_network', payload);
  if (data.error) { state.log = data.error; return; }
  state.networks = data.networks || [];
  state.log = data.log || '';
  netEdit = null;
  document.getElementById('net-editor-panel').style.display = 'none';
  renderNetworks();
});

refresh();
fetchNetworks();
</script>
</body>
</html>
"""


class _State:
    """In-process app state (single-threaded via a lock)."""

    def __init__(self, pool, members, thresholds, weights=None, initial_roster=None, distance_weight=0.0, scope=None, selection=None, options=None, payer_roster=None, db_path=None):
        self.scope = scope
        self.db_path = db_path
        self._nat_rollup = None
        self._member_census: dict[tuple[str, str], int] | None = None
        self.payer_roster = payer_roster if payer_roster is not None else pd.DataFrame()
        self.scope_info = None
        if scope:
            self.scope_info = {"id": scope["id"], "label": scope["label"], "description": scope["description"], "enabled": scope["enabled"]}
        self.selection = selection
        if options is not None:
            self._county_options, self._specialty_options = options
        else:
            self._county_options, self._specialty_options = selection_options(thresholds, pool, members)
        self.pool = pool.copy()
        self.pool["entity"] = self.pool["entity"].astype(str).str.lower()
        self.members = members
        self.thresholds = thresholds
        self.weights = dict(weights or {})
        self.distance_weight = float(distance_weight)
        self.engine = NativeEngine(members, self.pool, thresholds)
        self.engine.set_objective(self.weights, self.distance_weight)
        # Seed the live roster (from the database) into the engine
        if initial_roster is not None and len(initial_roster) > 0:
            for entity in initial_roster["entity"].astype(str).str.lower().unique():
                self.engine.add(entity)

    def rebuild_optimizer(self, max_rounds=60, patience=5, enable_swaps=False):
        """Create a fresh optimizer over the current engine roster + set-asides."""
        roster_entities = self.engine.roster_entities()
        roster_df = self.pool[self.pool["entity"].isin(roster_entities)].copy()
        aside = self.engine.aside_entities()
        config = OptimizerConfig(
            max_rounds=max_rounds,
            patience=patience,
            enable_swaps=enable_swaps,
            metric_weights=self.weights,
            distance_weight=self.distance_weight,
            verbosity=0,
        )
        optimizer = RosterOptimizer(
            self.pool, self.members, self.thresholds, roster_df, config,
            native=self.engine,
        )
        return optimizer

    def _ensure_member_census(self) -> dict[tuple[str, str], int]:
        """(state, county) -> member count over the full national census. One scan, cached."""
        if self._member_census is None:
            census: dict[tuple[str, str], int] = {}
            if self.db_path is not None:
                conn = sqlite3.connect(str(self.db_path))
                try:
                    for st, ct, n in conn.execute(
                            "SELECT lower(state), county, COUNT(*) FROM members GROUP BY 1,2"):
                        census[(str(st), str(ct).lower())] = int(n)
                finally:
                    conn.close()
            self._member_census = census
        return self._member_census

    def _network_coverage(self) -> dict:
        """Distinct counties / members served by the union of stored network geographies."""
        census = self._ensure_member_census()
        coverage: set[tuple[str, str]] = set()
        states: set[str] = set()
        n_nets = 0
        if self.db_path is not None:
            conn = sqlite3.connect(str(self.db_path))
            try:
                rows = conn.execute(
                    "SELECT id, name, state, counties, specialties, lobs, suite_weight, "
                    "weights, radius_mode, radius_mi, created_at, states "
                    "FROM networks WHERE session = 'default'").fetchall()
            finally:
                conn.close()
            for r in rows:
                n_nets += 1
                net = _parse_network_row(r)
                for st, counties in _net_geo(net).items():
                    states.add(st)
                    if counties:
                        coverage.update((st, c) for c in counties)
                    else:  # whole state: every county the census knows for it
                        coverage.update(k for k in census if k[0] == st)
        members = sum(census.get(k, 0) for k in coverage)
        sample = sorted({c for _, c in coverage})
        return {"networks": n_nets, "counties": len(coverage), "members": int(members),
                "states": sorted(states), "county_sample": sample[:6]}

    def _universe_rollup(self) -> dict:
        """Universe roll-up over the FULL national universe (un-scoped by design:
        geography scopes the engine/scoring, not what can be browsed/contracted).
        Members stay scoped — they belong to the scoring side. Computed once per DB."""
        if self._nat_rollup is None:
            if self.db_path is None:  # synthetic/no-db fallback
                self._nat_rollup = {
                    "entities": int(self.pool["entity"].nunique()),
                    "providers": int(len(self.pool)),
                    "specialties": sorted(str(s) for s in self.pool["specialty"].dropna().unique()),
                    "counties": sorted(str(c) for c in self.pool["county"].dropna().unique()),
                    "states": sorted({str(s) for s in self.pool["state"].dropna().unique()}),
                    "counties_by_state": {
                        str(st): sorted({str(c) for c in g["county"].dropna().unique()})
                        for st, g in self.pool.groupby("state")
                    },
                }
            else:
                conn = sqlite3.connect(str(self.db_path))
                try:
                    entities = conn.execute("SELECT COUNT(DISTINCT entity_id) FROM providers").fetchone()[0]
                    providers = conn.execute("SELECT COUNT(*) FROM providers").fetchone()[0]
                    specialties = [r[0] for r in conn.execute(
                        "SELECT DISTINCT specialty FROM providers ORDER BY 1")]
                    sc_rows = conn.execute(
                        "SELECT DISTINCT state, county FROM providers "
                        "WHERE county IS NOT NULL ORDER BY 1, 2").fetchall()
                finally:
                    conn.close()
                counties_by_state: dict = {}
                for st, co in sc_rows:
                    counties_by_state.setdefault(str(st), []).append(str(co))
                self._nat_rollup = {"entities": int(entities), "providers": int(providers),
                                    "specialties": specialties,
                                    "counties": [c for st in sorted(counties_by_state) for c in counties_by_state[st]],
                                    "states": sorted(counties_by_state),
                                    "counties_by_state": counties_by_state}
        return {**self._nat_rollup, "members": int(len(self.members))}

    def universe_query(self, q: str = "", specialty: str = "", county: str = "",
                       state: str = "", offset: int = 0, limit: int = 50) -> dict:
        """Server-side search/pagination over the full national universe.

        The universe is deliberately NOT geography-scoped: every entity in the
        database is searchable/contractable from any scope. The current scope only
        decides which entities the live engine covers — rows outside it carry
        out_of_scope=True and no delta (they score once a geography covers them).
        Sorted by national provider count, descending.
        """
        offset = max(0, int(offset or 0))
        limit = max(1, min(int(limit or 50), 200))
        roster_lower = {str(n).lower() for n in self.payer_roster["name"]} \
            if len(self.payer_roster) else set()
        pool_names = set(self.engine.entity_stats())  # engine keys are lowercased
        current_weighted = self.engine.weighted_score()

        if self.db_path is None:  # synthetic/no-db fallback: query the scoped pool
            pool = self.pool
            names = pool["entity"].astype(str)
            mask = pd.Series(True, index=pool.index)
            if q:
                mask &= names.str.lower().str.contains(q.lower(), na=False)
            if specialty:
                mask &= names.isin(set(pool.loc[pool["specialty"] == specialty, "entity"]))
            if state:
                mask &= pool["state"].astype(str).str.lower() == state.strip().lower()
            if county:
                mask &= names.isin(set(pool.loc[pool["county"] == county, "entity"]))
            agg = pool[mask].groupby("entity").agg(
                providers=("id", "count"),
                specialties=("specialty", lambda s: sorted(set(s))),
                counties=("county", lambda s: sorted(set(s))),
            )
            ordered = sorted(agg.index.tolist(), key=lambda e: -int(agg.loc[e]["providers"]))
            total = len(ordered)
            page = []
            for entity in ordered[offset:offset + limit]:
                r = agg.loc[entity]
                in_roster = str(entity).lower() in roster_lower
                delta = None if in_roster else self.engine.weighted_score_candidate(entity) - current_weighted
                page.append({"entity": entity, "providers": int(r["providers"]),
                             "specialties": list(r["specialties"]), "counties": list(r["counties"]),
                             "in_roster": in_roster, "out_of_scope": False,
                             "delta": round(delta, 2) if delta is not None else None})
            return {"rows": page, "total": total, "offset": offset, "limit": limit,
                    "rollup": self._universe_rollup()}

        where = ["1=1"]
        params: list = []
        if q:
            where.append("lower(e.name) LIKE ?")
            params.append(f"%{q.lower()}%")
        if state:
            where.append("lower(p.state) = ?")
            params.append(state.strip().lower())
        if specialty:
            where.append("p.specialty = ?")
            params.append(specialty)
        if county:
            where.append("lower(p.county) = ?")
            params.append(county.strip().lower())
        w = " AND ".join(where)
        # Provider-level conditions reused for the page detail query so that when the
        # user narrows by state/county/specialty, the displayed counts+counties are the
        # matching ones (not the entity's national footprint).
        pcond, pparams = ["1=1"], []
        if state:
            pcond.append("lower(state) = ?")
            pparams.append(state.strip().lower())
        if specialty:
            pcond.append("specialty = ?")
            pparams.append(specialty)
        if county:
            pcond.append("lower(county) = ?")
            pparams.append(county.strip().lower())
        pw = " AND ".join(pcond)

        conn = sqlite3.connect(str(self.db_path))
        try:
            total = conn.execute(
                f"SELECT COUNT(DISTINCT e.id) FROM entities e "
                f"JOIN providers p ON p.entity_id = e.id WHERE {w}", params).fetchone()[0]
            head = conn.execute(
                f"SELECT e.id, e.name, COUNT(*) AS n FROM entities e "
                f"JOIN providers p ON p.entity_id = e.id WHERE {w} "
                f"GROUP BY e.id, e.name ORDER BY n DESC, e.name LIMIT ? OFFSET ?",
                (*params, limit, offset)).fetchall()
            details: dict = {}
            if head:
                marks = ",".join("?" * len(head))
                for eid, sp, co in conn.execute(
                        f"SELECT entity_id, specialty, county FROM providers "
                        f"WHERE entity_id IN ({marks}) AND {pw}",
                        [r[0] for r in head] + pparams):
                    d = details.setdefault(eid, {"sp": set(), "co": set()})
                    d["sp"].add(str(sp))
                    if co:
                        d["co"].add(str(co))
        finally:
            conn.close()

        page = []
        for eid, name, n in head:
            d = details.get(eid, {"sp": set(), "co": set()})
            all_counties = sorted(d["co"])
            name_l = str(name).lower()
            in_roster = name_l in roster_lower
            out_of_scope = name_l not in pool_names
            delta = None
            if not in_roster and not out_of_scope:
                delta = self.engine.weighted_score_candidate(name) - current_weighted
            page.append({
                "entity": str(name),
                "providers": int(n),
                "specialties": sorted(d["sp"]),
                "counties": all_counties[:10],
                "county_total": len(all_counties),
                "in_roster": in_roster,
                "out_of_scope": out_of_scope,
                "delta": round(delta, 2) if delta is not None else None,
            })
        return {"rows": page, "total": total, "offset": offset, "limit": limit,
                "rollup": self._universe_rollup()}

    def state_json(self, log=""):
        stats = self.engine.entity_stats()
        current = self.engine.score()
        cur_distance = self.engine.distance_score()
        current_weighted = self.engine.weighted_score()
        rows = []
        roster_set = set(self.engine.roster_entities())
        aside_set = set(self.engine.aside_entities())
        # Rows for the recommendation UI: top 2000 entities by provider count + everything
        # in the live roster / set-asides. Delta evaluation is per-entity, so it stays capped
        # even when the scoped pool holds millions of providers (real-data conformance, Phase 1.3).
        top = sorted(stats, key=lambda e: -stats[e]["providers"])[:2000]
        wanted = list(dict.fromkeys([*top, *roster_set, *aside_set]))
        for entity in wanted:
            st = stats.get(entity, {"providers": 0, "specialties": []})
            delta = None
            if entity not in roster_set and entity not in aside_set:
                delta = self.engine.weighted_score_candidate(entity) - current_weighted
            rows.append({
                "entity": entity,
                "providers": st["providers"],
                "specialties": st["specialties"],
                "delta": round(delta, 2) if delta is not None else None,
            })
        rows.sort(key=lambda r: (-(r["delta"] or 0)))
        non_access_w = self.distance_weight + sum(self.weights.values())
        payer_roster = []
        in_scope = 0
        _lob_counts: dict[str, int] = {}
        scope_pool_counts = self.pool["entity"].astype(str).str.lower().value_counts().to_dict()
        for _, r in self.payer_roster.iterrows():
            providers_here = int(scope_pool_counts.get(str(r["name"]).lower(), 0))
            payer_roster.append({
                "entity": r["name"],
                "lobs": list(r["lobs"]),
                "providers": int(r["providers"]),
                "providers_in_scope": providers_here,
                "specialties": list(r["specialties"]),
                "counties": list(r["counties"]),
                "state": r["state"],
            })
            for lob in (r["lobs"] or ["(no LOB tag)"]):
                _lob_counts[lob] = _lob_counts.get(lob, 0) + 1
            # How much of this entity is visible in the current (scope/selection) view?
            in_scope += 1 if providers_here else 0
        payer_rollup = {
            "entities": len(payer_roster),
            "providers": sum(r["providers"] for r in payer_roster),
            "lob_counts": dict(sorted(_lob_counts.items())),
            "in_scope": in_scope,
            "networks": self._network_coverage(),
        }
        universe_rollup = self._universe_rollup()
        return {
            "scope": getattr(self, "scope_info", None),
            "payer_roster": payer_roster,
            "payer_rollup": payer_rollup,
            "universe_rollup": universe_rollup,
            "scopes": [{"id": sc["id"], "label": sc["label"], "description": sc["description"], "enabled": sc["enabled"]} for sc in SCOPES],
            "selection": {
                "counties": (list(self.selection.counties) if self.selection and self.selection.counties else None),
                "specialties": (list(self.selection.specialties) if self.selection and self.selection.specialties else None),
                "radius_miles": (self.selection.radius_miles if self.selection else None),
                "describe": (self.selection.describe() if self.selection else "all counties · all specialties"),
            },
            "selection_counties": self._county_options,
            "selection_specialties": self._specialty_options,
            "score": round(current_weighted, 2),
            "access": round(current, 2),
            "distance": round(cur_distance, 2),
            "access_weight": round(max(0.0, 1.0 - non_access_w), 3),
            "distance_weight": self.distance_weight,
            "weights": dict(self.weights),
            "urban_radii": URBAN_RADII,
            "roster": self.engine.roster_entities(),
            "aside": self.engine.aside_entities(),
            "providers": int(len(self.pool)),
            "members": int(len(self.members)),
            "cells": self.engine.cell_count,
            "rows": rows,
            "log": log,
        }


class OptimizerHandler(BaseHTTPRequestHandler):
    server_version = "RosterOptimizer/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002
        return  # keep console clean

    # ---- plumbing ----

    @property
    def app_state(self) -> _State:
        return self.server.app_state  # type: ignore[attr-defined]

    @property
    def lock(self) -> threading.Lock:
        return self.server.app_lock  # type: ignore[attr-defined]

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, html: str):
        body = html.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/")
        if path == "" or path == "/":
            self._send_html(200, HTML)
            return
        if path == "/docs":
            # The standalone explainer was retired 2026-12-01: Documentation now
            # lives in the app (Hardware Stack / Data Layer sub-tabs).
            self.send_response(302)
            self.send_header("Location", "/#docs")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/api/state":
            with self.lock:
                self._send_json(200, self.app_state.state_json())
            return
        if path == "/api/universe":
            qs = parse_qs(urlparse(self.path).query)
            with self.lock:
                self._send_json(200, self.app_state.universe_query(
                    q=(qs.get("q") or [""])[0],
                    specialty=(qs.get("specialty") or [""])[0],
                    county=(qs.get("county") or [""])[0],
                    state=(qs.get("state") or [""])[0],
                    offset=int((qs.get("offset") or ["0"])[0] or 0),
                    limit=int((qs.get("limit") or ["50"])[0] or 50),
                ))
            return
        if path == "/api/networks":
            with self.lock:
                self._send_json(200, _networks_list(
                    self.server.app_db_path, self.app_state.payer_roster))  # type: ignore[attr-defined]
            return
        self._send_json(404, {"error": "not found", "path": path})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        body = self._read_body()
        entity = body.get("entity")

        with self.lock:
            state = self.app_state

            if path == "/api/add_roster":
                entity = body.get("entity")
                if not entity:
                    self._send_json(400, {"error": "missing entity"})
                    return
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                try:
                    conn = sqlite3.connect(str(db_path))
                    try:
                        row = conn.execute(
                            "SELECT id, lobs FROM entities WHERE lower(name) = lower(?)",
                            (entity,),
                        ).fetchone()
                        if not row:
                            self._send_json(404, {"error": f"unknown entity '{entity}'"})
                            return
                        entity_id, lobs_json = row
                        try:
                            lobs_list = json.loads(lobs_json or "[]")
                        except json.JSONDecodeError:
                            lobs_list = []
                        tag_commercial = not lobs_list
                        if tag_commercial:
                            lobs_list = ["commercial"]
                            conn.execute("UPDATE entities SET lobs = ? WHERE id = ?",
                                         (json.dumps(lobs_list), entity_id))
                        already_in = conn.execute(
                            "SELECT 1 FROM roster WHERE entity_id = ? AND session = 'default'",
                            (entity_id,),
                        ).fetchone()
                        if not already_in:
                            conn.execute(
                                "INSERT INTO roster (entity_id, session, role) VALUES (?, 'default', 'member')",
                                (entity_id,),
                            )
                        conn.commit()
                    finally:
                        conn.close()
                except Exception as e:
                    self._send_json(500, {"error": f"could not update the roster: {e}"})
                    return
                # Mirror the addition into the live working roster
                try:
                    state.engine.add(entity)
                except Exception:
                    pass
                state.payer_roster = _load_payer_roster(db_path)
                tagged = " (commercial)" if tag_commercial else ""
                log = (f"'{entity}' already on roster" if already_in
                       else f"Added '{entity}'{tagged} to roster")
                self._send_json(200, state.state_json(log=log))
                return
            if path == "/api/remove_roster":
                entity = body.get("entity")
                if not entity:
                    self._send_json(400, {"error": "missing entity"})
                    return
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                try:
                    conn = sqlite3.connect(str(db_path))
                    try:
                        row = conn.execute(
                            "SELECT id FROM entities WHERE lower(name) = lower(?)",
                            (entity,),
                        ).fetchone()
                        if not row:
                            self._send_json(404, {"error": f"unknown entity '{entity}'"})
                            return
                        entity_id = row[0]
                        deleted = conn.execute(
                            "DELETE FROM roster WHERE entity_id = ? AND session = 'default'",
                            (entity_id,),
                        ).rowcount
                        conn.commit()
                    finally:
                        conn.close()
                except Exception as e:
                    self._send_json(500, {"error": f"could not update the roster: {e}"})
                    return
                # Drop it from the live working roster too (no-op if not in scope)
                with contextlib.suppress(Exception):
                    state.engine.remove(entity)
                state.payer_roster = _load_payer_roster(db_path)
                log = (f"Removed '{entity}' from roster" if deleted
                       else f"'{entity}' was not on the roster")
                self._send_json(200, state.state_json(log=log))
                return
            if path == "/api/save_network":
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                nid, err = _save_network(db_path, body)
                if err:
                    self._send_json(400, {"error": err})
                    return
                payload = _networks_list(db_path, state.payer_roster)
                payload["log"] = f"Saved network '{str(body.get('name')).strip()}'"
                self._send_json(200, payload)
                return
            if path == "/api/delete_network":
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                net_id = body.get("id")
                if not net_id:
                    self._send_json(400, {"error": "missing id"})
                    return
                conn = sqlite3.connect(str(db_path))
                try:
                    conn.execute("DELETE FROM networks WHERE id = ? AND session = 'default'",
                                 (int(net_id),))
                    conn.commit()
                finally:
                    conn.close()
                payload = _networks_list(db_path, state.payer_roster)
                payload["log"] = "Network deleted"
                self._send_json(200, payload)
                return
            if path == "/api/set_lobs":
                entity = body.get("entity")
                raw_lobs = body.get("lobs")
                if not entity or not isinstance(raw_lobs, list):
                    self._send_json(400, {"error": "missing entity or lobs"})
                    return
                lobs: list[str] = []
                for lob in raw_lobs:
                    if not isinstance(lob, str):
                        continue
                    lob = lob.strip().lower()[:48]
                    if lob and lob not in lobs:
                        lobs.append(lob)
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                try:
                    conn = sqlite3.connect(str(db_path))
                    try:
                        row = conn.execute(
                            "SELECT id FROM entities WHERE lower(name) = lower(?)",
                            (entity,),
                        ).fetchone()
                        if not row:
                            self._send_json(404, {"error": f"unknown entity '{entity}'"})
                            return
                        conn.execute("UPDATE entities SET lobs = ? WHERE id = ?",
                                     (json.dumps(lobs), row[0]))
                        conn.commit()
                    finally:
                        conn.close()
                except Exception as e:
                    self._send_json(500, {"error": f"could not update LOBs: {e}"})
                    return
                state.payer_roster = _load_payer_roster(db_path)
                log = (f"'{entity}' LOBs → {' · '.join(sorted(lobs))}" if lobs
                       else f"'{entity}' LOBs cleared")
                self._send_json(200, state.state_json(log=log))
                return
            if path == "/api/add":
                ok = entity and state.engine.add(entity)
                self._send_json(200, state.state_json(log=f"Added '{entity}' to roster" if ok else f"Could not add '{entity}'"))
                return
            if path == "/api/remove":
                ok = entity and state.engine.remove(entity)
                self._send_json(200, state.state_json(log=f"Removed '{entity}'" if ok else f"Could not remove '{entity}'"))
                return
            if path == "/api/set_aside":
                aside = bool(body.get("aside", True))
                ok = entity and state.engine.set_aside(entity, aside)
                self._send_json(200, state.state_json(
                    log=f"Set aside '{entity}'" if (ok and aside) else f"Restored '{entity}'" if ok else f"Unknown entity '{entity}'"))
                return
            if path == "/api/clear":
                state.engine.clear()
                self._send_json(200, state.state_json(log="Roster cleared"))
                return
            if path == "/api/reset_aside":
                for ent in state.engine.aside_entities():
                    state.engine.set_aside(ent, False)
                self._send_json(200, state.state_json(log="Set-asides cleared"))
                return
            if path == "/api/set_weights":
                distance_w = float(body.get("distance", self.app_state.distance_weight))
                raw_columns = body.get("columns") if isinstance(body.get("columns"), dict) else {}
                columns = {}
                for col, w in raw_columns.items():
                    try:
                        w = float(w)
                    except (TypeError, ValueError):
                        continue
                    if 0.0 <= w < 1.0:
                        columns[str(col)] = w
                total = sum(columns.values()) + distance_w
                if not 0.0 <= distance_w < 1.0:
                    self._send_json(400, {"error": "distance weight must be in [0, 1)"})
                    return
                if total >= 1.0:
                    self._send_json(400, {"error": f"weights sum to {total:.2f} (< 1.0 required; access gets remainder)"})
                    return
                state.weights = columns
                state.distance_weight = distance_w
                state.engine.set_objective(columns, distance_w)
                self._send_json(200, state.state_json(log="Objectives updated"))
                return
            if path == "/api/set_geography":
                scope_id = body.get("scope")
                try:
                    new_scope = get_scope(scope_id)
                except ValueError as e:
                    self._send_json(400, {"error": str(e)})
                    return
                if not new_scope["enabled"]:
                    self._send_json(400, {"error": f"Geography '{new_scope['label']}' is not runnable yet: {new_scope['description']}"})
                    return
                # Carry over the current roster + set-asides that exist in the new scope
                old_roster = list(self.app_state.engine.roster_entities())
                old_aside = list(self.app_state.engine.aside_entities())
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                try:
                    new_pool, new_members, new_thresholds, _ = _load_all(db_path, scope=new_scope)
                except Exception as e:
                    self._send_json(500, {"error": f"Failed to load geography: {e}"})
                    return
                new_state = _State(new_pool, new_members, new_thresholds,
                                   weights=self.app_state.weights,
                                   initial_roster=None,
                                   distance_weight=self.app_state.distance_weight,
                                   scope=new_scope,
                                   payer_roster=self.app_state.payer_roster,
                                   db_path=db_path)
                new_entities = set(new_pool["entity"].astype(str).str.lower().unique())
                added = 0
                for e in old_roster:
                    if e.lower() in new_entities:
                        new_state.engine.add(e)
                        added += 1
                for e in old_aside:
                    if e.lower() in new_entities:
                        new_state.engine.set_aside(e, True)
                self.server.app_state = new_state  # type: ignore[attr-defined]
                scope_label = new_scope["label"]
                carried = f" · roster carried over ({added} entities)" if added else ""
                self._send_json(200, new_state.state_json(log=f"Geography expanded → {scope_label} ({len(new_pool)} providers, {new_pool['entity'].nunique()} entities, {len(new_members)} members){carried}"))
                return
            if path == "/api/set_selection":
                counties = body.get("counties")
                specialties = body.get("specialties")
                radius = body.get("radius")
                try:
                    # Presence of the key is meaningful: null/absent = dataset default,
                    # [] = explicit empty (rejected), [...] = selection.
                    sel = Selection(
                        counties=None if counties is None else list(counties),
                        specialties=None if specialties is None else list(specialties),
                        radius_miles=float(radius) if radius is not None else None,
                    )
                    _validate_selection(sel)
                except (ValueError, TypeError) as e:
                    self._send_json(400, {"error": str(e)})
                    return
                state = self.app_state
                old_roster = list(state.engine.roster_entities())
                old_aside = list(state.engine.aside_entities())
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                try:
                    scoped_pool, scoped_members, scoped_thresholds, _ = _load_all(db_path, scope=state.scope)
                except Exception as e:
                    self._send_json(500, {"error": f"Failed to load geography: {e}"})
                    return
                options = selection_options(scoped_thresholds, scoped_pool, scoped_members)
                try:
                    new_pool, new_members, new_thresholds = apply_selection(
                        scoped_pool, scoped_members, scoped_thresholds, sel)
                except ValueError as e:
                    self._send_json(400, {"error": str(e)})
                    return
                new_state = _State(new_pool, new_members, new_thresholds,
                                   weights=state.weights,
                                   initial_roster=None,
                                   distance_weight=state.distance_weight,
                                   scope=state.scope,
                                   selection=sel,
                                   options=options,
                                   payer_roster=state.payer_roster,
                                   db_path=db_path)
                new_entities = set(new_pool["entity"].astype(str).str.lower().unique())
                carried = 0
                for e in old_roster:
                    if e.lower() in new_entities:
                        new_state.engine.add(e)
                        carried += 1
                for e in old_aside:
                    if e.lower() in new_entities:
                        new_state.engine.set_aside(e, True)
                self.server.app_state = new_state  # type: ignore[attr-defined]
                carried_note = f" · roster carried over ({carried})" if carried else ""
                self._send_json(200, new_state.state_json(log=f"Selection applied → {sel.describe()} ({len(new_pool)} providers, {new_pool['entity'].nunique()} entities, {len(new_members)} members, {new_state.engine.cell_count} cells){carried_note}"))
                return
            if path == "/api/optimize":
                start = time.time()
                optimizer = state.rebuild_optimizer(
                    max_rounds=int(body.get("max_rounds", 60)),
                    patience=int(body.get("patience", 5)),
                    enable_swaps=bool(body.get("enable_swaps", False)),
                )
                started = sorted(optimizer.roster_entities)
                started_score = optimizer.score()
                result = optimizer.optimize()
                elapsed = time.time() - start
                # Revert the engine back to the pre-run roster — the plan is a
                # preview; the user applies it via the per-row buttons.
                state.engine.clear()
                for e in started:
                    state.engine.add(e)
                summary = (
                    f"Phase 1: +{len(result.entities_added)} entities (not applied)"
                    + (f" | Phase 2: {len(result.entities_swapped)} swaps (not applied)" if result.entities_swapped else "")
                    + f" | Projected score {result.score:.2f}% (access {result.access_score:.2f}%) | "
                    + f"{elapsed:.1f}s"
                )
                payload = state.state_json(log=summary)
                payload["result"] = {
                    "score": round(result.score, 2),
                    "access_score": round(result.access_score, 2),
                    "entities_added": len(result.entities_added),
                    "roster_entities": sorted(result.roster_entities),
                    "elapsed": round(result.elapsed, 1),
                }
                payload["plan"] = {
                    "started": started,
                    "started_score": started_score,
                    "added": [{"entity": e, "delta": d} for e, d in result.additions],
                    "swapped": [{"removed": i, "added": o, "delta": d} for i, o, d in result.swaps],
                    "final": sorted(result.roster_entities),
                    "final_score": result.score,
                }
                self._send_json(200, payload)
                return

        self._send_json(404, {"error": "not found", "path": path})


def run_web_app(
    pool: pd.DataFrame,
    members: pd.DataFrame,
    thresholds: dict,
    weights: dict[str, float] | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    initial_roster: pd.DataFrame | None = None,
    distance_weight: float = 0.0,
    db_path=None,
    scope=None,
    payer_roster=None,
):
    state = _State(pool, members, thresholds, weights, initial_roster, distance_weight, scope=scope, payer_roster=payer_roster, db_path=db_path)
    if db_path is not None:
        # Additive migration: guarantees v4 tables (networks) exist on older DBs.
        conn = sqlite3.connect(str(db_path))
        try:
            create_schema(conn)
            conn.execute("INSERT OR REPLACE INTO build_info (key, value) VALUES ('schema_version', ?)",
                         (str(SCHEMA_VERSION),))
            conn.commit()
        finally:
            conn.close()
    server = ThreadingHTTPServer((host, port), OptimizerHandler)
    server.app_state = state  # type: ignore[attr-defined]
    server.app_db_path = db_path  # type: ignore[attr-defined]
    server.app_scope = scope  # type: ignore[attr-defined]
    server.app_lock = threading.Lock()  # type: ignore[attr-defined]
    print(f"Roster Optimizer UI → http://{host}:{port}/")
    if scope:
        print(f"  Geography: {scope['label']} ({scope['description']})")
    print(f"  {len(pool)} providers · {pool['entity'].nunique()} entities · "
          f"{len(members)} members · {state.engine.cell_count} cells")
    if len(state.payer_roster) > 0:
        print(f"  Payer roster: {len(state.payer_roster)} entities · "
              f"{state.payer_roster['providers'].sum()} providers · "
              f"LOBs: {sorted({lob for lobs in state.payer_roster['lobs'] for lob in lobs})}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down…")
    finally:
        server.server_close()
        state.engine.__del__()


def serve_from_files(pool: pd.DataFrame, members: pd.DataFrame, thresholds: dict, weights: dict[str, float] | None = None, host: str = "127.0.0.1", port: int = 8765):
    """Load data and serve the web app (entry point used by main.py --web)."""
    run_web_app(pool, members, thresholds, weights, host, port)
