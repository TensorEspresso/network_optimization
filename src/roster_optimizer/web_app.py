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

function renderDocScoring() {
  // Text is wrapped to the card width: ~4.75 px per glyph at font-size 9.5,
  // with 12 px padding on each side. Heights follow the wrapped line count.
  const wrapText = (s, maxc) => {
    const words = s.split(' '); const out = []; let cur = '';
    for (const wd of words) {
      if (!cur.length) cur = wd;
      else if ((cur + ' ' + wd).length <= maxc) cur += ' ' + wd;
      else { out.push(cur); cur = wd; }
    }
    if (cur) out.push(cur);
    return out;
  };
  const chipRows = (w, lines) => {
    const maxc = Math.floor((w - 24) / 4.75);
    const rows = [];
    for (const raw of lines) {
      const kind = raw[0] === '~' ? 'sub' : raw[0] === '!' ? 'hot' : 'body';
      for (const seg of wrapText(raw.replace(/^[~!]/, ''), maxc)) rows.push([seg, kind]);
    }
    return rows;
  };
  const chipH = (w, lines) => 46 + chipRows(w, lines).length * 15;
  const chip = (x, y, w, title, lines) => {
    const rows = chipRows(w, lines);
    let s = svgCard(x, y, w, chipH(w, lines), '#c3d2ce');
    s += svgText(x + 12, y + 18, title, 'font-size:11px;font-weight:700;fill:#0b5d54');
    let yy = y + 36;
    for (const [seg, kind] of rows) {
      const st = kind === 'sub' ? 'font-size:9.5px;fill:#5c6b6a'
               : kind === 'hot' ? 'font-size:9.5px;font-weight:700;fill:#b45309'
               : 'font-size:9.5px;fill:#31423f';
      s += svgText(x + 12, yy, seg, st); yy += 15;
    }
    return s;
  };
  const band = (y, h, accent, fill) =>
    `<rect x="24" y="${y}" width="912" height="${h}" rx="12" fill="${fill || '#f6f8f8'}" stroke="#d3e0dd" stroke-width="1.4"/>` +
    `<rect x="24" y="${y}" width="912" height="4" rx="2" fill="${accent}"/>`;
  const rowH = (xs, w, groups) => Math.max(...groups.map(g => chipH(w, g)));

  // ---- Fig 1: the two journeys -----------------------------------------------
  const pGroups = [
    ['the network row is the scope:', 'states · counties · specialties · LOBs',
     'cells + members enter by geography', '!providers enter by REACH, not county',
     '~(selection.py:104 filters the pool by county today)',
     'Wayne × cardiology: 371 in-county,', '1,135 inside r+ρ (r=45, ρ=21.6)',
     'SE-Michigan: +4,371 providers just outside'],
    ['lat/lon → sin, cos (float32)', '12 B/row · 26,049 MI rows = 0.36 MB',
     'grid-bucketed for the sweep', '~never re-decoded from SQLite again',
     'grouped by entity_id — the contract', '~(entity 2092 carries 713 provider rows:'],
    ['for cell c: reach = radius(c) + ρ', 'ρ = member extent of the county',
     '~MI ρ: 13.9–48.3 mi, median 20.3', 'exact by triangle inequality —',
     'nothing outside can flip a bit', 'MI mean 307.8 providers per cell', '~(median 104, max 5,676)'],
    ['dot product vs member sin/cos', '!no sin/cos/atan2 per pair',
     'inside radius(c) → coverage bit', 'inside clamp D → distance candidate',
     'writes only into the two hot tables', '!never an entity × member matrix',
     '~(that matrix costs 4.50 GB at MI)'],
  ];
  const mGroups = [
    ['QHP points already carry (state, county)', 'the county is the cell unit;',
     'the ~5 mi bucket is the prune unit', 'county-local index 0 … m_c−1',
     '~(Wayne has 8,762 members)', 'ρ = that county’s extent — it feeds', '~the provider reach radius'],
    ['sin, cos float32 — 8 B/member', 'struct-of-arrays per bucket:',
     'sin[], cos[], nearest[]', '~≈ 500-member bucket = 16 KB →', '~lives in L1/L2',
     'cell members kept contiguous in memory'],
    ['adequacy: one bit in that cell’s', 'coverage bitset',
     'access: one slot in nearest[(member,', '~specialty)]',
     'a member belongs to 8 cells (one per', 'specialty)',
     '!so per-member cost is ×8 — and that', '!is the whole budget'],
  ];
  const hGroups = [
    ['union bitset of covered members', 'uint8 refcount per member',
     'add: OR the entity’s mask, refcount++', 'remove: refcount--, clear the bit',
     '~only when it reaches 0', 'score: cached covered_c — O(1) per cell',
     'candidate: popcount(cand AND NOT union)', '!MI: 0.05 MB bits + 0.43 MB refcounts',
     '~(today: re-OR every roster mask on', '~every call, engine.cpp:170)'],
    ['nearest distance + owner id +', 'second nearest, per (member, specialty)',
     'uint16 miles, clamped at clamp D', 'remove the owner → second nearest',
     '~becomes the nearest',
     '“no provider” ≠ “provider is far”', '!→ a distinct no_access sentinel',
     '!MI: 3.45 MB · national: 104 MB', '~(replaces entity_member_dist: E×M', '~doubles, 4.50 GB at MI)'],
    ['weighted = w₁·adequacy + w₂·access', 'access normalized per network',
     '~against its own best/worst singleton', '~roster (0–100)',
     'today both networks: 0.7 / 0.3', '~(networks.weights)',
     'cost terms land later (O3) — ascent', '~only until then',
     'UI labels: Adequacy · Access · Weighted'],
  ];
  const pW = 196, mW = 264, hW = 288;
  const pY = 34, pCY = pY + 52, pH = rowH([40, 252, 464, 676], pW, pGroups);
  const bandA = pCY + pH - pY + 16;
  const mY = pY + bandA + 10, mCY = mY + 52, mH = rowH([40, 320, 600], mW, mGroups);
  const bandB = mCY + mH - mY + 16;
  const hY = mY + bandB + 10, hCY = hY + 40, hHH = rowH([40, 336, 632], hW, hGroups);
  const bandC = hCY + hHH - hY + 16;
  const f1H = hY + bandC + 24;
  const f1 = `<svg viewBox="0 0 960 ${f1H}" role="img" aria-label="scoring engine data flow">${SVG_DEFS}
    ${svgText(24, 22, 'ONE PROVIDER · ONE MEMBER — WHAT ACTUALLY HAPPENS TO THEM', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em')}
    ${band(pY, bandA, '#0e7a6f')}
    ${svgText(40, pY + 22, 'PROVIDER  ·  providers row — 837,621 national / 26,049 Michigan', 'font-size:11px;font-weight:700;fill:#0b5d54')}
    ${svgText(40, pY + 38, 'entity_id · specialty · state/county · lat/lon · effectiveness · location_confidence', T_SUB)}
    ${chip(40, pCY, pW, '1 · scope filter', pGroups[0])}
    ${chip(252, pCY, pW, '2 · encode once', pGroups[1])}
    ${chip(464, pCY, pW, '3 · reach enumeration', pGroups[2])}
    ${chip(676, pCY, pW, '4 · squared-chord test', pGroups[3])}
    <line x1="236" y1="${pCY + 30}" x2="252" y2="${pCY + 30}" stroke="#0e7a6f" stroke-width="1.6" marker-end="url(#docArrow)"/>
    <line x1="448" y1="${pCY + 30}" x2="464" y2="${pCY + 30}" stroke="#0e7a6f" stroke-width="1.6" marker-end="url(#docArrow)"/>
    <line x1="660" y1="${pCY + 30}" x2="676" y2="${pCY + 30}" stroke="#0e7a6f" stroke-width="1.6" marker-end="url(#docArrow)"/>
    ${band(mY, bandB, '#16243d', '#f7f8fa')}
    ${svgText(40, mY + 22, 'MEMBER  ·  members row — 2,166,060 national / 53,839 Michigan', 'font-size:11px;font-weight:700;fill:#0b5d54')}
    ${svgText(40, mY + 38, 'id · state · county · lat/lon — one QHP population point; the roster never touches members', T_SUB)}
    ${chip(40, mCY, mW, '1 · county + bucket', mGroups[0])}
    ${chip(320, mCY, mW, '2 · encode once, SoA', mGroups[1])}
    ${chip(600, mCY, mW, '3 · read by two sections', mGroups[2])}
    <line x1="304" y1="${mCY + 30}" x2="320" y2="${mCY + 30}" stroke="#0e7a6f" stroke-width="1.6" marker-end="url(#docArrow)"/>
    <line x1="584" y1="${mCY + 30}" x2="600" y2="${mCY + 30}" stroke="#0e7a6f" stroke-width="1.6" marker-end="url(#docArrow)"/>
    ${band(hY, bandC, '#0e7a6f', '#ffffff')}
    ${svgText(40, hY + 22, 'THE HOT STATE — everything else is derived, cached or transient', 'font-size:11px;font-weight:700;fill:#0b5d54')}
    ${chip(40, hCY, hW, 'adequacy state  (per cell)', hGroups[0])}
    ${chip(336, hCY, hW, 'access state  (per member × specialty)', hGroups[1])}
    ${chip(632, hCY, hW, 'objective  (what the optimizer climbs)', hGroups[2])}
    ${svgArrow(184, mY + bandB, 184, hCY - 4)}${svgArrow(736, mY + bandB, 736, hCY - 4)}
    <path d="M940,${pY + 30} C956,${pY + 90} 956,${mY - 6} 940,${hCY - 4}" fill="none" stroke="#0e7a6f" stroke-width="1.5" stroke-dasharray="5 4" marker-end="url(#docArrow)"/>
    ${svgText(24, f1H - 8, 'plain = already in the code today · amber = the change being planned · grey = aside or estimate · measured 2026-12-01', T_SUB)}
  </svg>`;

  // ---- Fig 2: pair-test and memory budget ------------------------------------
  const rows = [
    ['SE-Michigan', '296,808,270', '207,354,444', '1.43×', '0.72 GB', '1.64 MB'],
    ['Michigan', '1,965,123,500', '417,796,491', '4.70×', '4.50 GB', '4.73 MB'],
    ['National', '2,381,769,251,160', '24,387,738,430', '97.7×', '4.54 TB', '187 MB'],
  ];
  const cx = [44, 190, 386, 574, 660, 818];
  const cellTxt = (i, y, s, b) => svgText(cx[i], y, s, b ? 'font-size:10.5px;font-weight:700;fill:#0b5d54' : 'font-size:10.5px;fill:#31423f');
  let tbl = svgCard(30, 52, 900, 172, '#c3d2ce') +
    svgText(44, 76, 'DISTANCE WORK PER ENGINE BUILD', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  ['scope', 'today: trig calcs', 'planned: chord² tests', 'ratio', 'hot bytes today', 'hot bytes planned']
    .forEach((h, i) => { tbl += cellTxt(i, 102, h, true); });
  tbl += '<line x1="44" y1="110" x2="916" y2="110" stroke="#e0e9e6" stroke-width="1"/>';
  let ry = 134;
  for (const r of rows) { r.forEach((v, i) => { tbl += cellTxt(i, ry, v, i === 3); }); ry += 30; }
  const b2 = [
    ['the biggest single win is a deletion',
     ['!1.40B of Michigan’s 1.97B trig calcs (71%)', 'go to the max_distance scan — a scan',
      'that exists only to produce one scalar:', 'the worst distance in the dataset.',
      'Clamp D replaces it.', '~(SE-Michigan: 207M of 297M;', '~national: 1.81T of 2.38T)']],
    ['the prune is not what you’d guess',
     ['at state scope it buys 1.4–4.7× on pair', 'tests — reach circles overlap heavily',
      'in dense counties', '!its real value there: 4.50 GB → 4.73 MB,',
      'and providers by reach, not by county', 'at national scope it is 97.7× — the',
      '~difference between an engine and no engine']],
    ['cache residency is the goal',
     ['L3 on this box = 9 MB', 'Michigan hot state = 4.73 MB → L3-resident',
      'national = 187 MB → it is not', '!so national runs as many networks (S7),',
      '~each one’s view state back inside the cache']],
  ];
  const b2H = Math.max(...b2.map(g => chipH(292, g[1])));
  const f2H = 52 + 172 + 44 + b2H + 44;
  const f2 = `<svg viewBox="0 0 960 ${f2H}" role="img" aria-label="pair test and memory budget">${SVG_DEFS}
    ${svgText(24, 24, 'MEASURED 2026-12-01 · REACH SWEEP REPLAYED OVER roster_real.db', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em')}
    ${tbl}
    ${svgText(44, 250, 'today = the max_distance provider×member scan (engine.cpp:431) + the entity×member matrix (engine.cpp:439) — both haversine, with trig', T_SUB)}
    ${svgText(44, 268, 'planned = one reach sweep per cell: providers inside radius+ρ tested against that county’s members — no trig, nothing stored', T_SUB)}
    ${chip(30, 288, 292, b2[0][0], b2[0][1])}
    ${chip(334, 288, 292, b2[1][0], b2[1][1])}
    ${chip(638, 288, 292, b2[2][0], b2[2][1])}
    ${svgText(24, f2H - 10, 'pair-test counts come from the reach sweep over the live DB (county centroid + ρ); the “today” column is those same row counts against the loops named above', T_SUB)}
  </svg>`;

  // ---- Fig 3: hardware -------------------------------------------------------
  const hw = ['this box — the scoring host',
    ['Intel i7-8750H (2018 mobile)', '6 physical cores · 12 threads',
     '2.20 GHz base · 4.10 GHz turbo', 'L1d 32 KB · L2 256 KB per core', 'L3 9 MB shared',
     '16 GB DDR4-2400, 2 channels', '~≈ 38.4 GB/s peak memory bandwidth',
     'ISA available: AVX2 · BMI2 · POPCNT', '!ISA used today: baseline SSE2',
     '!engine/CMakeLists.txt builds -O3 only —', '~no -march, no threads, no OpenMP',
     '~(the GPU on this box plays no part)']];
  const l1 = ['lever 1 — instructions',
    ['haversine (sin, cos, atan2 per pair)', '!→ squared-chord: 3 mul + 2 add + cmp',
     'AVX2 = 8 float32 lanes = 8 members/op', 'POPCNT = 64 members per coverage op',
     'measured today: 1.97B trig calcs in the', '4m07s Michigan build = 7.96M calcs/s',
     '!gate Michigan ≤ 60 s needs 6.96M/s', '~→ the reach prune alone clears that',
     '!gate SE-Michigan ≤ 15 s needs 13.8M/s', '~→ needs the cheaper per-test work',
     '~first cut: -march=native + chord², then', '~re-measure before believing anything']];
  const l2 = ['lever 2 — memory and cache',
    ['county-local bit indexing: a cell’s mask', 'is m_c/8 bytes, not E × m_c/8',
     '(the 46.7 GB virtual at Michigan fix)', 'members grouped in ~5 mi buckets, SoA:',
     'sin[], cos[], nearest[] — one bucket ≈ 16 KB',
     'provider lists per cell contiguous, prefetched',
     '!kill the temp vector allocated per cell', '!per call (engine.cpp:170) — use',
     '!thread-local scratch', 'Michigan hot state 4.73 MB vs 9 MB L3:',
     '~the working set becomes cache-resident']];
  const z1 = ['zone 1 · build sweep',
    ['partition providers into chunks, one per core',
     'thread-local (cell, member) update buffers',
     'merge = min-reduce on nearest, OR on coverage',
     '!no locks, no atomics in the inner loop',
     '!false sharing: pad counters to a cache line',
     'this is where Michigan’s 4m07s lives', '~≈ 4–6× from 6 physical cores']]
  const z2 = ['zone 2 · candidate delta sweep',
    ['engine_score_candidate is READ-ONLY on', 'the roster state — nothing to sync',
     'partition the 10,451 Michigan candidates', 'across cores; reduce only the winner',
     'measured today: ~2,000 candidate deltas', '= 0.6 s (/api/state), preview 4.2 s,',
     '~single-threaded — this is the loop the', '~optimizer hammers']];
  const z3 = ['zone 3 · score reduce',
    ['per-cell partials (covered count, distance', 'sum), then one combine pass — 664',
     'Michigan cells over 12 threads ≈ 55 each',
     'hyperthreading: the sweep is ALU-bound,',
     '~so SMT adds ~10–30%, not another 2×',
     '~national: 24.4B tests = 51 min at today’s',
     '~scalar rate → ~16 min at 25M/s →',
     '~≈ 1.4 min on 12 threads — arithmetic,', '~not measurement']];
  const topH = Math.max(chipH(240, hw[1]), chipH(320, l1[1]), chipH(308, l2[1]));
  const zY = 38 + topH + 26, zH = Math.max(chipH(288, z1[1]), chipH(288, z2[1]), chipH(298, z3[1]));
  const f3H = zY + 26 + zH + 34;
  const f3 = `<svg viewBox="0 0 960 ${f3H}" role="img" aria-label="cpu performance plan">${SVG_DEFS}
    ${svgText(24, 24, 'SQUEEZING THE HARDWARE — INSTRUCTION, CACHE, THREAD', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em')}
    ${chip(30, 38, 240, hw[0], hw[1])}
    ${chip(286, 38, 320, l1[0], l1[1])}
    ${chip(622, 38, 308, l2[0], l2[1])}
    ${band(zY, zH + 26, '#16243d', '#f7f8fa')}
    ${svgText(40, zY + 20, 'lever 3 — threads (S9: only after the layout lands, so the speedup is attributed to the right change)', 'font-size:11px;font-weight:700;fill:#0b5d54')}
    ${chip(40, zY + 30, 288, z1[0], z1[1])}
    ${chip(336, zY + 30, 288, z2[0], z2[1])}
    ${chip(632, zY + 30, 298, z3[0], z3[1])}
    ${svgText(24, f3H - 10, 'thread multipliers are targets for S9 and get measured in engine/bench/ — the pair-test and byte figures are measured 2026-12-01', T_SUB)}
  </svg>`;

  const note = `<div class="doc-note">Everything numeric here was measured against <code>data/roster_real.db</code> on 2026-12-01 by replaying the reach sweep in numpy (county centroid + ρ), except the thread multipliers, which are arithmetic and belong to S9. Two earlier planning figures were wrong and are corrected here: the national entity×member store is <b>4.54 TB</b>, not 4.5 PB, and the <b>8.3×</b> reach figure was entity×cells, not pair tests — the measured pair-test ratios are 1.43× / 4.70× / 97.7× above. Reach pruning at state scope is a memory and correctness change; national scope is where it becomes an existence proof.</div>`;
  return fig('Scoring Engine — the two journeys', f1) + fig('The budget — what one build actually pays', f2) + fig('The hardware — instruction, cache, thread', f3) + note;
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
