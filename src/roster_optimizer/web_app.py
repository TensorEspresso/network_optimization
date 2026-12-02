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
import hashlib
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
from .database import (load_all as _load_all, load_members, load_payer_roster as _load_payer_roster,
                       load_pool, load_thresholds, _scope_where)
from .schema import SCHEMA_VERSION, create_schema
from .scope import derive_scope_from_networks, empty_scope
from .selection import Selection, apply_selection, selection_options, validate as _validate_selection


def _parse_network_row(row) -> dict:
    net = {
        "id": row[0], "name": row[1], "state": row[2],
        "counties": json.loads(row[3] or "[]"),
        "specialties": json.loads(row[4] or "[]"),
        "lobs": json.loads(row[5] or "[]"),
        "suite_weight": row[6],
        "weights": _normalize_weights(json.loads(row[7] or "{}")),
        "radius_mode": row[8], "radius_mi": row[9], "created_at": row[10],
        "states": json.loads(row[11] or "[]") if len(row) > 11 and row[11] else [],
        "radii": json.loads(row[12] or "{}") if len(row) > 12 and row[12] else {},
    }
    if not net["states"] and net["state"]:
        net["states"] = [str(net["state"]).strip().lower()]
    return net


_NET_COLS = ("id, name, state, counties, specialties, lobs, suite_weight, "
             "weights, radius_mode, radius_mi, created_at, states, radii")

# Networks were first stored with the objective weights under the legacy keys
# "distance" (what the UI calls access) plus a dead "columns" map. Read both
# spellings, present one vocabulary, and never re-emit the legacy keys.
def _normalize_weights(raw: dict) -> dict:
    access = raw.get("access", raw.get("distance", 0.0))
    out = {"adequacy": float(raw.get("adequacy") or 0.0), "access": float(access or 0.0)}
    if raw.get("columns"):
        out["columns"] = raw["columns"]
    return out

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
        counts = {int(r[0]): int(r[1]) for r in conn.execute(
            "SELECT network_id, COUNT(*) FROM network_entities GROUP BY network_id")}
        hashes = {int(r[0]): _membership_hash(r[1]) for r in conn.execute(
            "SELECT network_id, group_concat(entity_id, ',') FROM network_entities "
            "GROUP BY network_id")}
        scores = {}
        for r in conn.execute("SELECT network_id, scored_at, membership_hash, entities, adequacy, "
                              "access, weighted, radius_text, detail FROM network_scores"):
            try:
                objective = _stored_objective(json.loads(r[8] or "{}"))
            except (ValueError, TypeError):
                objective = None
            scores[int(r[0])] = {"scored_at": r[1], "membership_hash": r[2], "entities": r[3],
                                 "adequacy": r[4], "access": r[5], "weighted": r[6],
                                 "radius_text": r[7], "objective": objective}
        for net in nets:
            nid = int(net["id"])
            net["entity_count"] = counts.get(nid, 0)
            net["membership_hash"] = hashes.get(nid, _membership_hash(""))
            net["radius"] = _radius_in_force(net)
            sc = scores.get(nid)
            if sc:
                sc["stale_reasons"] = _score_staleness(
                    sc["membership_hash"], net["membership_hash"],
                    sc.get("radius_text"), net["radius"]["text"],
                    sc.pop("objective"), _objective_sig(net.get("weights")))
                sc["stale"] = bool(sc["stale_reasons"])
            net["score"] = sc
    finally:
        conn.close()
    return {"networks": nets}


def _net_rec(out: dict, eid: int) -> dict:
    return out.setdefault(eid, {"in_networks": [], "scope_networks": []})


def _roster_network_counts(db_path, entity_ids: list[int]) -> dict[int, dict]:
    """Per payer-roster entity, two different claims kept apart:
      in_networks    -- networks the entity is a MEMBER of (network_entities), with
                        the servicing counts stored by the rescore (schema v8)
      scope_networks -- networks whose geography + specialty set merely reaches it

    The reach count uses the same filter the score uses (_net_geo_where + specialty
    IN), so it is the number that *could* move that network's score if the entity
    were added — not the count against the demo geography scope.
    """
    out: dict[int, dict] = {}
    if db_path is None or not entity_ids:
        return out
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(f"SELECT {_NET_COLS} FROM networks "
                            "WHERE session = 'default' ORDER BY id").fetchall()
        marks = ",".join("?" * len(entity_ids))
        for r in rows:
            net = _parse_network_row(r)
            geo_where, geo_params = _net_geo_where(_net_geo(net))
            where = [f"entity_id IN ({marks})", geo_where]
            params: list = list(entity_ids) + geo_params
            if net["specialties"]:
                where.append(f"specialty IN ({','.join('?' * len(net['specialties']))})")
                params += list(net["specialties"])
            for eid, cnt in conn.execute(
                    f"SELECT entity_id, COUNT(*) FROM providers p "
                    f"WHERE {' AND '.join(where)} GROUP BY entity_id", params):
                _net_rec(out, int(eid))["scope_networks"].append(
                    {"id": int(net["id"]), "name": str(net["name"]), "rows": int(cnt)})
        try:
            for eid, nid, name, srows, servicing, served, mtot, detail in conn.execute(
                    "SELECT ne.entity_id, ne.network_id, n.name, nes.scope_rows, "
                    "nes.servicing_providers, nes.members_served, nes.members_total, nes.detail "
                    "FROM network_entities ne JOIN networks n ON n.id = ne.network_id "
                    "LEFT JOIN network_entity_service nes ON nes.network_id = ne.network_id "
                    "AND nes.entity_id = ne.entity_id "
                    f"WHERE ne.entity_id IN ({marks})", list(entity_ids)).fetchall():
                d = json.loads(detail or "{}")
                _net_rec(out, int(eid))["in_networks"].append({
                    "id": int(nid), "name": str(name), "rows": int(srows or 0),
                    "servicing": servicing, "served": served, "members_total": mtot,
                    "scored": servicing is not None, "cells": d.get("cells") or {},
                    "provider_ids": d.get("provider_ids"), "member_ids": d.get("member_ids"),
                    "truncated": bool(d.get("truncated"))})
        except sqlite3.OperationalError:
            pass  # pre-v8 database: no service table yet
    finally:
        conn.close()
    for rec in out.values():
        ins = rec["in_networks"]
        exact = all(i["provider_ids"] is not None and i["member_ids"] is not None for i in ins)
        rec["union_exact"] = exact
        if exact:
            prows: set = set()
            mrows: set = set()
            for i in ins:
                prows.update(i["provider_ids"])
                mrows.update(i["member_ids"])
            rec["servicing_providers"], rec["members_served"] = len(prows), len(mrows)
        else:
            rec["servicing_providers"] = sum(i["servicing"] or 0 for i in ins)
            rec["members_served"] = sum(i["served"] or 0 for i in ins)
        rec["members_total"] = max((i["members_total"] or 0) for i in ins) if ins else 0
    return out


# ---------------------------------------------------------------------------
# Network membership: entities contracted INTO one network, and the stored score
# for that network. The payer roster is the whole contracted set; a network is a
# slice of it, and what the network scores on is exactly its own entity set.
# ---------------------------------------------------------------------------

_RADIUS_LABEL = {
    "global": "Network radius — one value for every cell in the network",
    "specialty": "Network radii — one value per specialty, everywhere in the network",
    "dataset": "Build radii — one per county × specialty, from the data-layer build",
}

# Short form for compact display (the panel line, chips); _RADIUS_LABEL is the
# editor wording where the explanation belongs.
_RADIUS_SHORT = {
    "global": "Network radius",
    "specialty": "Network radii per specialty",
    "dataset": "Build radii",
}


def _membership_hash(concat: str | None) -> str:
    """Stable fingerprint of a network's entity set (staleness flag)."""
    ids = sorted(int(x) for x in str(concat or "").split(",") if x.strip().isdigit())
    return hashlib.sha1(",".join(str(i) for i in ids).encode()).hexdigest()[:12]


def _objective_sig(weights: dict | None) -> dict:
    """The objective a stored score was computed under, in comparable form
    (same derivation _score_network uses)."""
    nw = dict(weights or {})
    return {"objective": {k: float(v) for k, v in sorted(nw.items())
                          if k not in ("distance", "access", "columns")},
            "access_weight": float(nw.get("access") or nw.get("distance") or 0.0)}


def _objective_same(a: dict | None, b: dict | None) -> bool:
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    try:
        oa, ob = a["objective"], b["objective"]
        if oa.keys() != ob.keys():
            return False
        if any(abs(oa[k] - ob[k]) > 1e-9 for k in oa):
            return False
        return abs(a["access_weight"] - b["access_weight"]) <= 1e-9
    except (KeyError, AttributeError, TypeError):
        return False


def _stored_objective(detail: dict | None) -> dict | None:
    """Read the objective out of a stored score's detail JSON.

    _score_network writes the objective under the key "adequacy" (a legacy name:
    adequacy is the weight the network never sets directly). Normalise it here so
    the staleness check compares like with like instead of failing on a key name.
    """
    if not isinstance(detail, dict):
        return None
    w = detail.get("weights")
    if not isinstance(w, dict):
        return None
    inner = w.get("objective", w.get("adequacy"))
    if not isinstance(inner, dict):
        inner = {}
    try:
        return {"objective": {str(k): float(v) for k, v in inner.items()},
                "access_weight": float(w.get("access_weight") or 0.0)}
    except (TypeError, ValueError):
        return None


def _score_staleness(stored_hash: str, current_hash: str, stored_radius: str | None,
                     current_radius: str, stored_objective: dict | None,
                     current_objective: dict | None) -> list[str]:
    """Why a STORED network score no longer describes the network.

    Membership was the only trigger checked originally, but an edited radius or
    objective invalidates the stored numbers just as completely — the score is a
    function of all three.
    """
    reasons = []
    if stored_hash != current_hash:
        reasons.append("entities in this network changed")
    if stored_radius and stored_radius != current_radius:
        reasons.append("the radius rule changed")
    if stored_objective is not None and not _objective_same(stored_objective, current_objective):
        reasons.append("the objective changed")
    return reasons


def _load_network(conn, network_id: int) -> dict | None:
    row = conn.execute(f"SELECT {_NET_COLS} FROM networks WHERE id = ?",
                       (int(network_id),)).fetchone()
    return _parse_network_row(row) if row else None


def _radius_in_force(net: dict) -> dict:
    """The ONE radius rule this network scores with. Only one can be in force."""
    mode = str(net.get("radius_mode") or "dataset")
    if mode == "global":
        mi = float(net.get("radius_mi") or 15.0)
        return {"mode": mode, "label": _RADIUS_LABEL[mode], "short": _RADIUS_SHORT[mode], "miles": mi, "per_specialty": {},
                "text": f"{mi:g} mi — every cell"}
    if mode == "specialty":
        radii = {str(k): float(v) for k, v in (net.get("radii") or {}).items() if v}
        return {"mode": mode, "label": _RADIUS_LABEL[mode], "short": _RADIUS_SHORT[mode], "miles": None, "per_specialty": radii,
                "text": (" · ".join(f"{k.replace('_', ' ')} {v:g} mi" for k, v in sorted(radii.items()))
                         or "no radii set")}
    return {"mode": "dataset", "label": _RADIUS_LABEL["dataset"], "short": _RADIUS_SHORT["dataset"], "miles": None, "per_specialty": {},
            "text": "per cell, from cells.radius_mi"}


def _network_detail(db_path, network_id: int, payer_roster: pd.DataFrame) -> dict:
    """Definition + entities in the network + pickable roster candidates + stored score."""
    if db_path is None:
        return {"error": "no database"}
    conn = sqlite3.connect(str(db_path))
    try:
        net = _load_network(conn, network_id)
        if not net:
            return {"error": f"no network {network_id}"}
        net["geo"] = _net_geo(net)
        geo_where, geo_params = _net_geo_where(net["geo"])
        spec_where, spec_params = "", []
        if net["specialties"]:
            spec_where = f" AND specialty IN ({','.join('?' * len(net['specialties']))})"
            spec_params = list(net["specialties"])

        def in_scope(entity_ids: list[int]) -> dict[int, tuple[int, int]]:
            if not entity_ids:
                return {}
            marks = ",".join("?" * len(entity_ids))
            rows = conn.execute(
                f"SELECT entity_id, COUNT(*), COUNT(DISTINCT specialty) FROM providers p "
                f"WHERE entity_id IN ({marks}) AND {geo_where}{spec_where} GROUP BY entity_id",
                list(entity_ids) + geo_params + spec_params).fetchall()
            return {int(r[0]): (int(r[1]), int(r[2])) for r in rows}

        mine = conn.execute(
            "SELECT ne.entity_id, e.name, e.lobs, e.kind, e.npi_org, ne.added_at "
            "FROM network_entities ne LEFT JOIN entities e ON e.id = ne.entity_id "
            "WHERE ne.network_id = ? ORDER BY e.name", (int(network_id),)).fetchall()
        mine_ids = [int(r[0]) for r in mine]
        mine_scope = in_scope(mine_ids)
        entities = [{"entity_id": int(r[0]), "name": r[1] or f"entity {r[0]}",
                     "lobs": json.loads(r[2] or "[]"), "kind": r[3], "npi_org": r[4],
                     "added_at": r[5],
                     "rows_in_scope": mine_scope.get(int(r[0]), (0, 0))[0],
                     "specialties_in_scope": mine_scope.get(int(r[0]), (0, 0))[1]}
                    for r in mine]

        targets = {str(x).lower() for x in net["lobs"]}
        cand_ids: list[int] = []
        if len(payer_roster):
            for _, r in payer_roster.iterrows():
                elobs = {str(x).lower() for x in (r["lobs"] or [])}
                eid = int(float(r["entity_id"]))  # type: ignore[reportArgumentType]
                if eid in mine_ids:
                    continue
                if not targets or (elobs & targets):
                    cand_ids.append(eid)
        cand_scope = in_scope(cand_ids)
        candidates = []
        for eid in cand_ids:
            nm = conn.execute("SELECT name, lobs FROM entities WHERE id = ?", (eid,)).fetchone()
            if not nm:
                continue
            candidates.append({"entity_id": eid, "name": nm[0], "lobs": json.loads(nm[1] or "[]"),
                               "rows_in_scope": cand_scope.get(eid, (0, 0))[0]})
        candidates.sort(key=lambda c: (-c["rows_in_scope"], c["name"]))

        cells = conn.execute(
            f"SELECT COUNT(*) FROM cells p WHERE {geo_where}{spec_where}",
            geo_params + spec_params).fetchone()[0]
        members = conn.execute(
            f"SELECT COUNT(*) FROM members p WHERE {geo_where}", geo_params).fetchone()[0]
        radius_now = _radius_in_force(net)
        stored = conn.execute(
            "SELECT scored_at, membership_hash, entities, provider_rows, members, cells, "
            "adequacy, access, weighted, radius_mode, radius_text, detail "
            "FROM network_scores WHERE network_id = ?", (int(network_id),)).fetchone()
        score: dict | None = None
        if stored:
            keys = ("scored_at", "membership_hash", "entities", "provider_rows", "members", "cells",
                    "adequacy", "access", "weighted", "radius_mode", "radius_text", "detail")
            score = dict(zip(keys, stored))   # widened: staleness keys added below
            try:
                stored_objective = _stored_objective(json.loads(stored[11] or "{}"))
            except (ValueError, TypeError):
                stored_objective = None
            score["stale_reasons"] = _score_staleness(
                stored[1], _membership_hash(",".join(str(i) for i in mine_ids)),
                stored[10], radius_now["text"], stored_objective,
                _objective_sig(net.get("weights")))
            score["stale"] = bool(score["stale_reasons"])
        return {"network": net, "radius": radius_now, "entities": entities,
                "candidates": candidates, "score": score,
                "scope_counts": {"cells": int(cells), "members": int(members)}}
    finally:
        conn.close()


def _network_detail_safe(db_path, network_id: int, payer_roster: pd.DataFrame) -> dict:
    try:
        return _network_detail(db_path, network_id, payer_roster)
    except Exception as e:  # never kill the response over a detail query
        return {"error": f"network_detail failed: {e}"}


def _network_membership_edit(db_path, network_id: int, entity: str, add: bool) -> tuple[bool, str]:
    """Add/remove one entity to a network's own membership. Returns (ok, message)."""
    conn = sqlite3.connect(str(db_path))
    try:
        net = _load_network(conn, network_id)
        if not net:
            return False, f"no network {network_id}"
        row = conn.execute("SELECT id, name FROM entities WHERE lower(name) = lower(?) OR id = ?",
                           (entity, entity if str(entity).isdigit() else -1)).fetchone()
        if not row:
            return False, f"unknown entity '{entity}'"
        entity_id, name = int(row[0]), row[1]
        if add:
            on_roster = conn.execute("SELECT 1 FROM roster WHERE entity_id = ? AND session = 'default'",
                                     (entity_id,)).fetchone()
            ins = conn.execute("INSERT OR IGNORE INTO network_entities (network_id, entity_id) "
                               "VALUES (?, ?)", (int(network_id), entity_id)).rowcount
            conn.commit()
            note = "" if on_roster else " (not on the payer roster)"
            return True, (f"Added '{name}' to network {net['name']}{note}" if ins
                          else f"'{name}' already in {net['name']}")
        deleted = conn.execute("DELETE FROM network_entities WHERE network_id = ? AND entity_id = ?",
                              (int(network_id), entity_id)).rowcount
        conn.commit()
        return True, (f"Removed '{name}' from {net['name']}" if deleted
                      else f"'{name}' was not in {net['name']}")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Servicing counts (schema v8), computed inside the rescore pass:
#   servicing providers = the entity's records inside this network's geography +
#       specialty scope that sit within the radius in force of >=1 network member
#   members served      = distinct network members within that radius of >=1 of
#       the entity's records
# The provider-side count is nearly saturated on dense member samples (measured:
# REGENTS 139/139 at every radius 1-25 mi), so both are stored: the member-side
# count is the one that discriminates. Id sets are stored too, so an entity in
# several networks can be shown as a union without double-counting records or
# members. Pair budget keeps a rescore bounded; over budget the run is flagged
# truncated in `detail` rather than reporting a partial number as final.
# ---------------------------------------------------------------------------

_SERVICE_PAIR_BUDGET = 250_000_000
_SERVICE_ID_CAP = 20_000
_EARTH_R_MI = 3958.8


def _haversine_mi(lat1, lon1, lat2, lon2):
    import numpy as np
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dp, dl = np.radians(lat2 - lat1), np.radians(lon2 - lon1)
    a = np.sin(dp / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * _EARTH_R_MI * np.arcsin(np.sqrt(np.clip(a, 0, 1)))


def _entity_service(pool, members, thresholds, memberships, budget=_SERVICE_PAIR_BUDGET,
                    cap=_SERVICE_ID_CAP):
    """Per-entity {scope_rows, servicing_providers, members_served, detail} for one network."""
    import numpy as np
    th = {(str(st).lower(), str(co).lower(), str(sp)): float(r)
          for st, cos in thresholds.items() for co, inner in cos.items() for sp, r in inner.items()}
    mcty = members["county"].astype(str).str.lower().to_numpy()
    mlat = members["lat"].astype(float).to_numpy()
    mlon = members["lon"].astype(float).to_numpy()
    mid = members["id"].to_numpy()
    by_county = {co: np.flatnonzero(mcty == co) for co in np.unique(mcty)}
    p_state = pool["state"].astype(str).str.lower().to_numpy()
    p_cty = pool["county"].astype(str).str.lower().to_numpy()
    p_spec = pool["specialty"].astype(str).to_numpy()
    p_ent = pool["entity"].astype(str).str.lower().to_numpy()
    p_lat = pool["lat"].astype(float).to_numpy()
    p_lon = pool["lon"].astype(float).to_numpy()
    p_id = pool["id"].to_numpy()
    used, truncated, rows = 0, False, []
    for eid, name in memberships:
        if not name:
            continue
        sel = np.flatnonzero(p_ent == str(name).lower())
        groups: dict[tuple, list] = {}
        for i in sel:
            groups.setdefault((p_state[i], p_cty[i], p_spec[i]), []).append(int(i))
        scope_rows, serviced, pids = 0, 0, []
        served, cells = set(), {}
        for (st, co, sp), idxs in groups.items():
            rad = th.get((st, co, sp))
            if rad is None:
                continue  # record sits outside this network's cells
            scope_rows += len(idxs)
            msel = by_county.get(co)
            if msel is None or not len(msel):
                continue  # no members in that county: it services nobody
            used += len(idxs) * len(msel)
            cov = np.zeros(len(msel), dtype=bool)
            step = max(1, 4_000_000 // len(msel))
            for start in range(0, len(idxs), step):
                blk = idxs[start:start + step]
                d = _haversine_mi(p_lat[blk][:, None], p_lon[blk][:, None],
                                  mlat[msel][None, :], mlon[msel][None, :])
                hits = d <= rad
                row_hit = hits.any(axis=1)
                serviced += int(row_hit.sum())
                pids.extend(int(p_id[b]) for b, h in zip(blk, row_hit) if h)
                cov |= hits.any(axis=0)
            cells[f"{co}|{sp}"] = [int(cov.sum()), int(len(msel))]
            served.update(int(mid[m]) for m in msel[cov])
            if used > budget:
                truncated = True
        if len(th) <= 32:
            # small networks: also report the cells the entity has NO record in, so a
            # hole (0 of 8,762 members for a specialty it never staffs in a county)
            # is visible instead of merely absent from the tooltip
            for (st, co, sp) in th:
                if (st, co, sp) in groups:
                    continue
                msel = by_county.get(co)
                if msel is not None and len(msel):
                    cells[f"{co}|{sp}"] = [0, int(len(msel))]
        rows.append((int(eid), scope_rows, serviced, len(served), len(members), json.dumps({
            "cells": cells,
            "provider_ids": sorted(pids) if len(pids) <= cap else None,
            "member_ids": sorted(served) if len(served) <= cap else None,
            "truncated": truncated,
        })))
    return {"rows": rows, "truncated": truncated}


def _score_network(db_path, network_id: int) -> dict:
    """Score one network on its own entity set and STORE the result.

    One radius rule is applied (never two), cells are restricted to the network's
    specialty scope, and members/cells are scoped by geography while the provider
    pool is scoped by state + specialty only — provider county is never a filter.
    """
    t0 = time.time()
    conn = sqlite3.connect(str(db_path))
    try:
        net = _load_network(conn, network_id)
    finally:
        conn.close()
    if not net:
        return {"error": f"no network {network_id}"}
    geo = _net_geo(net)
    scope: dict = {"states": {str(s).lower() for s in geo}}
    counties = sorted({c for cs in geo.values() for c in cs})
    if counties:
        scope["counties"] = set(counties)
    conn = sqlite3.connect(str(db_path))
    try:
        pool = load_pool(conn, scope)
        members = load_members(conn, scope)
        thresholds = load_thresholds(conn, scope)
        mine = conn.execute(
            "SELECT ne.entity_id, e.name FROM network_entities ne "
            "LEFT JOIN entities e ON e.id = ne.entity_id WHERE ne.network_id = ?",
            (int(network_id),)).fetchall()
    finally:
        conn.close()
    specs = [str(s) for s in (net["specialties"] or [])]
    if specs:
        pool = pool[pool["specialty"].isin(specs)].reset_index(drop=True)
        thresholds = {st: {co: {sp: r for sp, r in inner.items() if sp in specs}
                           for co, inner in cos.items() if any(sp in specs for sp in inner)}
                      for st, cos in thresholds.items()}
        thresholds = {st: cos for st, cos in thresholds.items() if cos}
    radius = _radius_in_force(net)
    if radius["mode"] == "global":
        for cos in thresholds.values():
            for inner in cos.values():
                for sp in list(inner):
                    inner[sp] = radius["miles"]
    elif radius["mode"] == "specialty":
        for cos in thresholds.values():
            for inner in cos.values():
                for sp in list(inner):
                    if sp in radius["per_specialty"]:
                        inner[sp] = radius["per_specialty"][sp]
    names = [str(r[1]).lower() for r in mine if r[1]]
    net_weights = dict(net["weights"] or {})
    weights = {k: float(v) for k, v in net_weights.items()
               if k not in ("distance", "access", "columns")}
    access_weight = float(net_weights.get("access") or net_weights.get("distance") or 0.0)
    pool["entity"] = pool["entity"].astype(str).str.lower()
    n_cells = sum(len(inner) for cos in thresholds.values() for inner in cos.values())
    try:
        engine = NativeEngine(members, pool, thresholds)
    except Exception as e:
        return {"error": f"engine build failed: {e}"}
    engine.set_objective(weights, access_weight)
    added = sum(1 for nm in names if engine.add(nm))
    out = {
        "network_id": int(network_id), "name": net["name"],
        "entities_on_roster": added, "entities_requested": len(names),
        "provider_rows": int(len(pool)), "members": int(len(members)), "cells": int(n_cells),
        "adequacy": round(float(engine.score()), 2),
        "access": round(float(engine.distance_score()), 2),
        "weighted": round(float(engine.weighted_score()), 2),
        "weights": {"adequacy": weights, "access_weight": access_weight},
        "radius_mode": radius["mode"], "radius_text": radius["text"],
        "elapsed": round(time.time() - t0, 1),
    }
    del engine
    conn = sqlite3.connect(str(db_path))
    try:
        ids = sorted(int(r[0]) for r in mine)
        if added == 0:
            # nothing in the network: no score to store, so the UI keeps saying
            # "not scored - add entities" instead of showing 0.00 as if it were a result
            conn.execute("DELETE FROM network_scores WHERE network_id = ?", (int(network_id),))
        else:
            conn.execute(
                "INSERT OR REPLACE INTO network_scores (network_id, scored_at, membership_hash, "
                "entities, provider_rows, members, cells, adequacy, access, weighted, radius_mode, "
                "radius_text, detail) VALUES (?, datetime('now'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (int(network_id), _membership_hash(",".join(str(i) for i in ids)), added,
                 out["provider_rows"], out["members"], out["cells"], out["adequacy"], out["access"],
                 out["weighted"], radius["mode"], radius["text"], json.dumps(out)))
        service = _entity_service(pool, members, thresholds, mine)
        conn.execute("DELETE FROM network_entity_service WHERE network_id = ?", (int(network_id),))
        conn.executemany(
            "INSERT OR REPLACE INTO network_entity_service (network_id, entity_id, scope_rows, "
            "servicing_providers, members_served, members_total, detail, scored_at, membership_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'), ?)",
            [(int(network_id), *r, _membership_hash(",".join(str(i) for i in ids)))
             for r in service["rows"]])
        conn.commit()
        out["service_entities"] = len(service["rows"])
        out["service_truncated"] = bool(service["truncated"])
    finally:
        conn.close()
    return out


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

    # D2: counties are stored BARE lowercase — the same spelling as cells.county
    # and members.county. A 'mi:wayne' input is accepted, but the state part folds
    # into `states` (authoritative) and the prefix is never stored.
    def _county(c: str) -> str:
        text = str(c).strip().lower()
        if ":" in text:
            st, name = text.split(":", 1)
            if st and st not in states:
                states.append(st)
            return name
        return text

    counties = sorted({_county(c) for c in (body.get("counties") or []) if str(c).strip()})
    states = sorted(set(states))
    primary = states[0]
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
  .obj-row { display: grid; grid-template-columns: minmax(104px, 1fr) minmax(64px, 1.15fr) 44px 20px; gap: 8px; align-items: center; padding: 7px 0; border-bottom: 1px solid #f0f0ec; }
  .obj-row:last-child { border-bottom: none; }
  .obj-row.readonly { grid-template-columns: minmax(104px, 1fr) 44px; justify-content: space-between; }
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
  .rail .obj-total { display: block; line-height: 1.6; }
  .obj-off-line { font-size: 11.5px; color: #8a939c; margin-top: 7px; }
  .obj-off-line button { margin: 0 3px 0 0; }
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

  /* U3 design tokens: one metric strip per view, a right rail, compact tables.
     Lists never sit inline in a table cell again — counts carry the list in title. */
  .strip { display: flex; flex-wrap: wrap; background: #fff; border: 1px solid #e5e5e0;
           border-radius: 10px; margin-bottom: 14px; overflow: hidden; }
  .strip .s { flex: 1 1 0; min-width: 132px; padding: 11px 14px; border-right: 1px solid #eceae4; }
  .strip .s:last-child { border-right: none; }
  .strip .v { font-size: 19px; font-weight: 700; letter-spacing: -0.4px; color: #0e7a6f; }
  .strip .v small { font-size: 11.5px; font-weight: 600; color: #8a939c; }
  .strip .k { font-size: 11px; color: #55606b; margin-top: 1px; }
  .split { display: grid; grid-template-columns: minmax(0,1fr) 262px; gap: 14px; align-items: start; }
  @media (max-width: 1180px) { .split { grid-template-columns: 1fr; } }
  .rail { display: flex; flex-direction: column; gap: 12px; }
  .rail .panel { margin-bottom: 0; }
  .rail .panel h3 { font-size: 11.5px; text-transform: uppercase; letter-spacing: .7px;
                    color: #555; margin: 0 0 8px; }
  .lines { display: flex; flex-direction: column; gap: 7px; }
  .line { display: flex; justify-content: space-between; gap: 10px; font-size: 12.5px; }
  .line b { font-variant-numeric: tabular-nums; }
  .hint { font-size: 11.5px; color: #8a939c; margin: 9px 0 0; line-height: 1.5; }
  .compact td { height: 32px; padding: 7px 8px 7px 0; }
  .compact th.num, .compact td.num { text-align: right; font-variant-numeric: tabular-nums;
                                     white-space: nowrap; }
  .compact td.nm { max-width: 250px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .compact th { white-space: nowrap; }
  .compact th.num { white-space: normal; }
  .compact td.num .muted { font-size: 11px; }
  .compact td.num { padding: 6px 8px; }
  .compact td .lob-badge { white-space: nowrap; display: inline-block; margin: 0 3px 2px 0; }
  .lob-badge.reach { border-style: dashed; color: #8a939c; background: #f4f4f2; }
  .cnt { border-bottom: 1px dotted #c8ccd0; cursor: help; white-space: nowrap; padding-left: 5px; }
  .tabs { display: flex; gap: 2px; border-bottom: 1px solid #eceae4; margin-bottom: 12px; }
  .tabs button { background: none; color: #666; border: none; border-bottom: 2px solid transparent;
                 padding: 7px 12px; font-size: 12px; font-weight: 600; }
  .tabs button:hover { background: none; color: #0e7a6f; }
  .tabs button.on { color: #0e7a6f; border-bottom-color: #0e7a6f; }
  .status { margin-left: auto; font-size: 11.5px; color: #8a939c; display: flex; gap: 8px;
            align-items: center; white-space: nowrap; }
  .status .dot { width: 7px; height: 7px; border-radius: 99px; background: #16a34a; display: inline-block; }
  .status b { font-size: 12px; font-weight: 700; letter-spacing: 0.2px; color: #0e7a6f; }
  .status .logline { max-width: 340px; overflow: hidden; text-overflow: ellipsis; }
  .status.busy .dot { background: #d97706; animation: statusPulse 1.1s ease-in-out infinite; }
  .status.busy b { color: #b45309; }
  .status.err .dot { background: #dc2626; }
  .status.err b { color: #b91c1c; }
  @keyframes statusPulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.3; } }
  .infobtn { border: 1px solid #e5e5e0; background: #fff; color: #8a939c; border-radius: 99px;
             width: 19px; height: 19px; padding: 0; font-size: 11px; line-height: 1; cursor: pointer; }
  .infobtn:hover { background: #fff; color: #0e7a6f; }
  .defline { font-size: 12.5px; color: #55606b; margin: 2px 0 6px; }
  .scoreline { display: flex; gap: 16px; align-items: baseline; font-size: 12px; margin-top: 8px;
               padding-top: 8px; border-top: 1px dashed #eceae4; color: #55606b; flex-wrap: wrap; }
  .scoreline b { font-size: 15px; font-variant-numeric: tabular-nums; color: #1a1a1a; }
  .planbar { background: #0f1c2e; color: #dfe6f0; border-radius: 8px; padding: 9px 13px;
             font-size: 12px; margin-top: 10px; }
  .planbar b { color: #5eead4; }
  .tgl { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: #55606b;
         border: 1px solid #e5e5e0; border-radius: 7px; padding: 5px 9px; background: #fff;
         cursor: pointer; }
  .tgl input { margin: 0; }
  .net-card { border-left: 3px solid #0e7a6f; }
  .net-card.unscored { border-left-color: #d9b98c; }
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
      <a class="nav-item" data-view="optimization" href="#"><span class="icon">⚙</span>Optimization<span class="badge">soon</span></a>
      <a class="nav-item" data-view="universe" href="#"><span class="icon">⚕</span>Healthcare Universe</a>
      <a class="nav-item" data-view="docs" href="#"><span class="icon">▤</span>Documentation</a>
    </nav>
    <div class="side-foot">Real CMS data — 264,731 entities · 2.17M members<br>Native C++ bitset engine · no cloud dependency</div>
  </aside>

  <main class="main">
  <div class="main-head">
    <h1 id="view-title">Roster</h1>
    <p class="sub" id="view-subtitle">Payer-level master roster · contracted entities × LOBs</p>
    <div class="status" id="app-status"></div>
  </div>

  <div class="view active" data-view="roster">
  <div class="strip" id="payer-strip"></div>
  <div class="split">
    <div class="payer-roster" id="payer-roster" style="margin-bottom:0">
      <h2 class="panel-title">Payer roster <span class="muted" id="payer-count"></span>
        <button class="infobtn" title="Every contracted entity across the payer, tagged with line of business. Geography and specialty scope live on the network, not here.">i</button>
      </h2>
      <table class="payer-table compact" id="payer-table">
        <thead><tr><th>Entity</th><th>LOB</th>
          <th class="num" title="records inside a network this entity belongs to that sit within the radius in force of at least one member of that network; union across networks, deduplicated">Servicing</th>
          <th class="num" title="distinct members of those networks within that radius of at least one of this entity's records">Members served</th>
          <th>Specialties</th><th>Counties</th><th>Network</th><th></th></tr></thead>
        <tbody id="payer-rows"></tbody>
      </table>
      <div class="muted" id="payer-empty" style="padding: 8px 0;">— no payer roster contracted yet —</div>
      <p class="hint">Hover a count for the per-network breakdown. <strong>Servicing providers</strong> counts records inside a network the entity belongs to that reach at least one of that network's members within its radius; <strong>Members served</strong> counts the members reached — that is the number that shows a real gap. A network name followed by <em>?</em> reaches the entity but the entity is not in it.</p>
    </div>
    <div class="rail" id="roster-rail"></div>
  </div>
  </div><!-- /view[roster] -->

  <div class="view" data-view="networks">
    <div class="panel">
      <h2 class="panel-title" style="display:flex;align-items:center;gap:10px">Networks
        <button class="small" id="net-new">+ New network</button>
        <button class="infobtn" title="A network is a stored definition — geography, specialties, LOBs, the radius rule in force, objective weights, network weight. Its score is computed once and stored; it is re-computed when the entities in the network change, not on every page load.">i</button></h2>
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
          <label>Radius</label>
          <label class="radio-row"><input type="radio" name="net-radius-mode" value="dataset" checked> Build radii — one per county × specialty, taken from the data-layer build</label>
          <label class="radio-row"><input type="radio" name="net-radius-mode" value="specialty"> Network radii per specialty — one value per specialty, same everywhere in the network</label>
          <div id="net-radii-grid" style="display:none;margin:4px 0 2px 18px"></div>
          <label class="radio-row"><input type="radio" name="net-radius-mode" value="global"> Network radius — one value for every cell in the network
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
    <div class="panel" style="max-width:880px">
      <h2 class="panel-title">Under construction</h2>
      <p class="sub" style="margin:8px 0 16px">The optimization section — a single shared roster,
      its objectives, the candidate lists and the plan — is switched off while the basics are settled.
      Nothing in this section runs, and nothing anywhere runs by itself: no optimization, no
      automatic rescoring.</p>
      <div class="strip">
        <div class="s"><div class="v">Roster</div><div class="k">contract entities and LOBs — working</div></div>
        <div class="s"><div class="v">Networks</div><div class="k">save a definition, score it, stored scores — working</div></div>
        <div class="s"><div class="v">Universe</div><div class="k">browse every entity — working</div></div>
      </div>
      <p class="hint" style="margin-top:16px">Two decisions decide what comes back here:
        <b>one roster</b> — the tab will show and score exactly your contracted list, so Add / Remove
        there change the contracts themselves instead of a throwaway copy; and the
        <b>combined score across networks</b> — one number weighted by each network's weight, which needs
        a rule for an entity that helps more than one network.</p>
      <p class="hint">A network's own score is unaffected: press <i>Score this network now</i> on a
      network, and it is stored and reused until its entities, radius rule or objective change.</p>
    </div>
  </div><!-- /view[optimization] -->

  <div class="view" data-view="universe">
    
    <div class="strip" id="universe-strip"></div>
    <div class="payer-roster" id="universe-panel" style="margin-bottom:0">
      <h2 class="panel-title">Healthcare Universe <span class="muted" id="universe-count"></span>
        <button class="infobtn" title="Every entity nationwide, independent of the geography scope — the scope only drives live scoring. LOB tags are contract-level and live on the roster, so the universe shows none. Add contracts an entity to the payer roster; out-of-scope entities go live in the engine the moment a geography covers them.">i</button>
      </h2>
      <div class="universe-toolbar" id="universe-toolbar">
        <input type="search" id="uni-q" placeholder="Search entity name (filters as you type)…">
        <select id="uni-state"><option value="">All states</option></select>
        <select id="uni-specialty"><option value="">All specialties</option></select>
        <select id="uni-sort" title="Order of the list">
          <option value="providers">Most providers</option>
          <option value="providers_asc">Fewest providers</option>
          <option value="name">Name A–Z</option>
        </select>
        <input type="search" id="uni-county" list="uni-county-list" placeholder="County (e.g. wayne)…">
        <datalist id="uni-county-list"></datalist>
        <button class="small" id="uni-apply">Apply</button>
        <button class="small ghost" id="uni-reset">Reset</button>
        <button class="small ghost" id="uni-prev">‹ Prev</button>
        <button class="small ghost" id="uni-next">Next ›</button>
        <span class="pager-info" id="uni-page-info"></span>
      </div>
      <table class="payer-table compact" id="universe-table">
        <thead><tr><th>Entity</th><th class="num">Providers</th>
          <th>Specialties</th><th>Counties</th><th>States</th><th></th></tr></thead>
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
const state = { score: 0, access: 0, distance: 0, access_weight: 1, distance_weight: 0, weights: {}, urban_radii: {}, plan: null, roster: [], aside: [], rows: [], providers: 0, log: '', scope: null, scopes: [], payer_roster: [], payer_rollup: null, universe_rows: [], universe_total: 0, universe_offset: 0, universe_limit: 50, universe_q: '', universe_state: '', universe_specialty: '', universe_county: '', universe_rollup: null, universe_sort: 'providers', universe_in_scope: false, networks: [], engine: null };
let lobEdit = null;  // { entity, lobs } — inline LOB editor on the Roster page
function pct(x) { return (x === null || x === undefined) ? '—' : Number(x).toFixed(2) + '%'; }
function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }

const VIEW_TITLES = { roster: 'Roster', networks: 'Networks', optimization: 'Optimization · under construction', universe: 'Healthcare Universe', docs: 'Documentation' };
const VIEW_SUBS = {
  roster: 'Payer-level master roster · contracted entities × LOBs',
  networks: 'Network definitions — each with its own geography, specialties, radius rule and objective',
  optimization: 'Under construction — nothing here runs; contract entities on Roster, score networks on Networks',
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
  const parts = (location.hash || '').replace(/^#/, '').split('/');
  const want = parts[0];
  if (!want) return;
  // The nav click handlers are attached inside DOMContentLoaded — a click fired
  // at parse time lands on nothing, so the deep link has to wait for them.
  const go = () => {
    const nav = document.querySelector('.nav-item[data-view="' + want + '"]');
    if (nav) nav.click();
    // A second segment on #networks opens that network's membership panel, once the
    // async network list has actually rendered (/api/networks takes a couple seconds).
    if (want === 'networks' && parts[1]) {
      let tries = 0;
      const open = () => {
        const btn = document.querySelector('button[data-detail="' + parts[1] + '"]');
        if (btn) { btn.click(); return; }
        if (++tries < 40) setTimeout(open, 250);
      };
      open();
    }
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', go);
  else go();
})();

// ---- Documentation sub-tabs -------------------------------------------------
// To add a section: append one entry to DOC_TABS and write its render fn.
const DOC_TABS = [
  { id: 'hardware',  label: 'Hardware Stack',  render: renderDocHardware },
  { id: 'datalayer', label: 'Data Layer',      render: renderDocDataLayer },
  { id: 'scoring',   label: 'Scoring Engine',  render: renderDocScoring },
];
// Still the default selection even though it now sits last in the strip.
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

const GEO = {"wayne":{"stats":{"county":"wayne","spec":"cardiology","r":15.0,"rho":21.6,"reach":36.6,"members":8762,"reach_providers":718,"covering":709,"in_county":371,"cov_in":371,"cov_out_county":338,"cov_out_state":0,"roster_pool":104,"roster_covering":104,"covered_members":8762,"roster_covered_members":4431,"mean_nearest":1.49,"roster_mean_nearest":13.93,"max_nearest":6.3},"members":[[-83.206,42.2254],[-83.2214,42.2415],[-83.2222,42.2458],[-83.2148,42.2532],[-83.2301,42.2574],[-83.1978,42.269],[-83.493,42.1011],[-83.5336,42.1525],[-83.4223,42.1533],[-83.4452,42.1762],[-83.4862,42.2027],[-83.4918,42.2062],[-83.5423,42.2038],[-83.5292,42.2066],[-83.4942,42.2168],[-83.4579,42.248],[-83.466,42.2297],[-83.4775,42.2589],[-83.197,42.302],[-83.178,42.27],[-83.1695,42.2821],[-83.1718,42.287],[-83.2609,42.2831],[-83.2356,42.2862],[-83.2578,42.2869],[-83.2749,42.2907],[-83.2623,42.2944],[-83.2455,42.2997],[-83.2419,42.3019],[-83.278,42.3088],[-83.2574,42.3132],[-83.2896,42.2718],[-83.2917,42.2732],[-83.2654,42.275],[-83.2592,42.2811],[-83.1772,42.3187],[-83.1795,42.3234],[-83.1736,42.3262],[-83.1751,42.3319],[-83.1846,42.3384],[-83.1714,42.3441],[-83.1855,42.348],[-83.1563,42.3514],[-83.3072,42.314],[-83.3047,42.3277],[-83.2738,42.3313],[-83.3109,42.3333],[-83.2901,42.3363],[-83.2946,42.341],[-83.2767,42.3502],[-83.2929,42.3532],[-83.2601,42.3136],[-83.2566,42.3215],[-83.2508,42.3257],[-83.3199,42.0941],[-83.2921,42.1067],[-83.2749,42.1124],[-83.2868,42.1176],[-83.2825,42.1294],[-83.3133,42.3127],[-83.3453,42.3171],[-83.3594,42.3214],[-83.3462,42.327],[-83.3202,42.33],[-83.3458,42.3333],[-83.353,42.3396],[-83.1494,42.1229],[-83.1668,42.1375],[-83.163,42.1562],[-83.3137,42.2784],[-83.3226,42.2831],[-83.3184,42.2861],[-83.3335,42.3012],[-83.306,42.3055],[-83.2933,42.3079],[-83.193,42.2236],[-83.1933,42.2364],[-83.1882,42.2403],[-83.1674,42.245],[-83.1721,42.2397],[-83.1761,42.2434],[-83.1862,42.2669],[-83.1707,42.2598],[-83.3593,42.355],[-83.3196,42.357],[-83.3326,42.3606],[-83.337,42.3604],[-83.337,42.3627],[-83.3231,42.3694],[-83.3906,42.3762],[-83.393,42.3817],[-83.4019,42.4139],[-83.3246,42.4177],[-83.3984,42.4179],[-83.3845,42.4207],[-83.3288,42.4273],[-83.3819,42.4324],[-83.3631,42.4353],[-83.368,42.4371],[-83.3991,42.3841],[-83.4282,42.3862],[-83.3513,42.388],[-83.322,42.3938],[-83.3202,42.3984],[-83.3664,42.4004],[-83.3999,42.3967],[-83.4106,42.398],[-83.3784,42.4018],[-83.4285,42.4076],[-83.3823,42.1207],[-83.3292,42.134],[-83.4155,42.1795],[-83.4916,42.4268],[-83.4597,42.432],[-83.5212,42.3997],[-83.4657,42.4056],[-83.4402,42.4086],[-83.5433,42.4138],[-83.4915,42.4191],[-83.4799,42.3527],[-83.5257,42.3557],[-83.5088,42.3602],[-83.493,42.3644],[-83.5425,42.367],[-83.4583,42.3671],[-83.484,42.3692],[-83.5151,42.3778],[-83.5346,42.3797],[-83.463,42.3785],[-83.5288,42.3832],[-83.4925,42.3916],[-83.2286,42.0675],[-83.2472,42.081],[-83.3045,42.1495],[-83.2733,42.1757],[-83.3196,42.183],[-83.3377,42.1866],[-83.3259,42.1931],[-83.3866,42.2198],[-83.3799,42.2352],[-83.3243,42.2317],[-83.4143,42.2454],[-83.3876,42.2556],[-83.3759,42.2642],[-83.2969,42.1891],[-83.2726,42.1962],[-83.2553,42.2061],[-83.2724,42.2119],[-83.2974,42.2182],[-83.2986,42.2225],[-83.2473,42.2408],[-83.2825,42.2465],[-83.2619,42.2378],[-83.2977,42.2415],[-83.2697,42.2457],[-83.235,42.2612],[-83.2646,42.2668],[-83.2811,42.2663],[-83.2392,42.1059],[-83.1903,42.1174],[-83.2238,42.1263],[-83.2515,42.1299],[-83.1767,42.1403],[-83.1905,42.1437],[-83.2541,42.1441],[-83.1903,42.1467],[-83.1886,42.1502],[-83.2102,42.1539],[-83.3633,42.2672],[-83.3722,42.2749],[-83.4264,42.2788],[-83.3923,42.28],[-83.4043,42.2841],[-83.4033,42.3123],[-83.4107,42.3186],[-83.4028,42.3241],[-83.3955,42.3284],[-83.3828,42.3338],[-83.3997,42.3411],[-83.4154,42.3438],[-83.3567,42.3448],[-83.4215,42.3438],[-83.4099,42.3473],[-83.3812,42.3521],[-83.3671,42.3529],[-83.3883,42.2893],[-83.3837,42.2932],[-83.3813,42.2963],[-83.3678,42.2977],[-83.3491,42.3],[-83.3537,42.3053],[-83.3605,42.3097],[-83.504,42.307],[-83.469,42.311],[-83.4563,42.315],[-83.4767,42.3178],[-83.4861,42.322],[-83.4372,42.3287],[-83.506,42.3333],[-83.4391,42.3369],[-83.4945,42.3346],[-83.4927,42.339],[-83.4683,42.3435],[-83.5046,42.2674],[-83.4663,42.2759],[-83.4608,42.2843],[-83.4693,42.2884],[-83.524,42.2905],[-83.448,42.2929],[-83.4446,42.301],[-83.5228,42.3064],[-83.4476,42.3055],[-83.1757,42.1941],[-83.1663,42.2018],[-83.1572,42.2041],[-83.162,42.208],[-83.1601,42.214],[-83.1663,42.2233],[-83.1552,42.2319],[-83.2489,42.1674],[-83.2117,42.1724],[-83.1783,42.1839],[-83.2076,42.1868],[-83.1929,42.1928],[-83.221,42.1967],[-83.2264,42.203],[-83.2025,42.2121],[-83.1928,42.2153],[-83.1864,42.2202],[-83.0564,42.3379],[-83.066,42.345],[-83.0696,42.3524],[-83.0564,42.3585],[-83.0626,42.3651],[-83.0721,42.3706],[-83.0851,42.3776],[-83.0894,42.3872],[-83.0972,42.3935],[-83.0899,42.4025],[-83.1074,42.4144],[-83.0978,42.4225],[-83.0839,42.4294],[-83.0969,42.4278],[-83.084,42.4319],[-83.0928,42.439],[-83.1275,42.3531],[-83.1452,42.356],[-83.158,42.3599],[-83.1581,42.3619],[-83.1348,42.3671],[-83.1341,42.3684],[-83.1541,42.3702],[-83.1498,42.3754],[-83.1273,42.3776],[-83.1548,42.3774],[-82.9995,42.4165],[-82.998,42.4209],[-82.9957,42.4257],[-82.9795,42.4306],[-82.9961,42.4357],[-82.9902,42.4395],[-82.9982,42.4419],[-82.9678,42.4462],[-82.9553,42.4501],[-83.1141,42.369],[-83.0969,42.3742],[-83.1038,42.3806],[-83.1091,42.385],[-83.0205,42.3361],[-83.0369,42.3408],[-83.0402,42.3451],[-83.0252,42.3514],[-83.0167,42.3562],[-83.0266,42.3568],[-83.0103,42.3599],[-83.0415,42.3654],[-83.079,42.3422],[-83.0788,42.3482],[-83.0858,42.3473],[-83.1038,42.3524],[-83.1224,42.2893],[-83.1063,42.2965],[-83.1293,42.3046],[-83.1101,42.3093],[-83.1226,42.3116],[-83.1322,42.3131],[-83.108,42.3207],[-83.1185,42.3262],[-83.1451,42.3298],[-83.1285,42.3328],[-83.137,42.337],[-83.1081,42.3429],[-83.1247,42.3462],[-83.1123,42.3525],[-83.0584,42.3743],[-83.0671,42.3803],[-83.0709,42.3895],[-83.0517,42.3921],[-83.06,42.3947],[-83.047,42.3988],[-83.0675,42.4019],[-83.0542,42.4064],[-83.0568,42.4101],[-83.0648,42.4162],[-83.0682,42.4187],[-83.0754,42.4238],[-82.996,42.3852],[-82.9955,42.3894],[-83.026,42.3927],[-83.0045,42.3932],[-83.0056,42.3967],[-82.9959,42.4072],[-82.9909,42.4113],[-82.9852,42.4133],[-82.9827,42.3539],[-83.0076,42.3587],[-82.9888,42.3647],[-82.981,42.3677],[-83.0018,42.3698],[-83.0103,42.3728],[-82.9822,42.3784],[-82.9561,42.3673],[-82.946,42.3721],[-82.9686,42.3879],[-83.0762,42.3223],[-83.0754,42.3249],[-83.0661,42.3302],[-83.1643,42.2652],[-83.1487,42.2881],[-83.1356,42.2714],[-83.1303,42.2788],[-83.2809,42.4112],[-83.2536,42.4148],[-83.2825,42.4209],[-83.2695,42.4252],[-83.2533,42.4257],[-83.2472,42.4294],[-83.2464,42.4359],[-83.263,42.4394],[-83.2721,42.4429],[-83.1428,42.414],[-83.1593,42.4189],[-83.1383,42.4234],[-83.1685,42.4282],[-83.1591,42.4394],[-83.1534,42.4427],[-83.1524,42.4449],[-83.227,42.3832],[-83.2625,42.3906],[-83.2622,42.393],[-83.2374,42.4002],[-83.2326,42.4064],[-82.947,42.3874],[-82.9589,42.3975],[-82.9563,42.4014],[-82.937,42.4046],[-82.9267,42.413],[-82.9273,42.42],[-82.9311,42.4172],[-82.9359,42.425],[-82.9386,42.4338],[-82.945,42.4444],[-82.9238,42.4506],[-83.0449,42.3317],[-83.045,42.3377],[-83.2034,42.3684],[-83.1951,42.3763],[-83.1827,42.3842],[-83.2111,42.3815],[-83.2017,42.3852],[-83.2085,42.4002],[-83.1976,42.4025],[-83.1941,42.4066],[-83.2226,42.329],[-83.2303,42.3377],[-83.2244,42.3462],[-83.2437,42.3485],[-83.2359,42.3565],[-83.178,42.3585],[-83.236,42.3636],[-83.2117,42.3623],[-83.203,42.3652],[-83.2251,42.3721],[-83.1529,42.2441],[-83.1526,42.2628],[-82.9346,42.3758],[-82.9445,42.3842],[-82.9216,42.3953],[-83.0235,42.4136],[-83.0523,42.4279],[-83.0608,42.4307],[-83.0307,42.4339],[-83.0427,42.4347],[-83.0504,42.4395],[-83.0656,42.4421],[-83.0247,42.4469],[-83.2184,42.4128],[-83.2063,42.4158],[-83.1959,42.4229],[-83.1882,42.4308],[-83.1843,42.4377],[-83.2022,42.4349],[-83.196,42.4401],[-82.9038,42.3947],[-82.907,42.4067],[-82.9168,42.4137],[-82.8889,42.4273],[-82.9036,42.432],[-82.8808,42.444],[-83.1578,42.3821],[-83.1476,42.3881],[-83.1172,42.3912],[-83.1238,42.3943],[-83.1522,42.3962],[-83.1379,42.3998],[-83.1598,42.406],[-83.1427,42.4096],[-83.2612,42.3434],[-83.3001,42.3613],[-83.2862,42.3668],[-83.3024,42.3705],[-83.2981,42.3755],[-83.2823,42.3893],[-83.3023,42.3982],[-83.2935,42.4029],[-83.3111,42.4189],[-83.2994,42.4257],[-83.3058,42.4348],[-83.3467,42.2252],[-83.0744,42.405]],"covIn":[[-83.1942,42.317],[-83.5282,42.3064],[-82.915,42.4191],[-83.2045,42.2062],[-83.0529,42.3494],[-83.4876,42.3143],[-82.915,42.4191],[-83.4898,42.2065],[-83.0816,42.3674],[-83.0756,42.365],[-82.915,42.4191],[-83.5282,42.3064],[-83.0906,42.3785],[-83.0756,42.365],[-83.1909,42.3179],[-83.5282,42.3064],[-83.5282,42.3064],[-82.9144,42.383],[-83.5282,42.3064],[-83.166,42.3044],[-82.9142,42.4188],[-83.0605,42.3482],[-83.0756,42.365],[-83.0583,42.3522],[-82.915,42.4191],[-83.4543,42.316],[-83.2689,42.2302],[-83.4898,42.2065],[-83.2275,42.3213],[-83.0816,42.3674],[-83.2626,42.2978],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-82.8993,42.424],[-82.915,42.4191],[-83.0583,42.3522],[-83.0756,42.365],[-83.4876,42.3143],[-83.3655,42.2742],[-83.1488,42.2103],[-83.3307,42.3189],[-83.3752,42.4363],[-83.3119,42.3324],[-83.3119,42.3324],[-83.4423,42.3593],[-83.2081,42.2567],[-83.0573,42.3506],[-82.915,42.4191],[-83.0762,42.3678],[-82.915,42.4191],[-83.0767,42.3754],[-82.8993,42.424],[-82.915,42.4191],[-83.0816,42.3674],[-82.9136,42.3817],[-82.915,42.4191],[-83.0583,42.3522],[-83.0573,42.3506],[-83.2018,42.2137],[-83.0536,42.3541],[-83.5282,42.3064],[-83.4218,42.4392],[-83.0536,42.3541],[-83.5282,42.3064],[-83.0756,42.365],[-83.2626,42.443],[-83.0583,42.3522],[-83.5282,42.3064],[-83.0599,42.3506],[-83.0756,42.365],[-83.0767,42.3754],[-83.0641,42.3445],[-83.0756,42.365],[-83.5282,42.3064],[-82.915,42.4191],[-83.0536,42.3541],[-83.3754,42.4349],[-83.1739,42.3442],[-82.9142,42.4188],[-82.915,42.4191],[-83.4876,42.3143],[-82.9264,42.3852],[-83.5282,42.3064],[-83.0767,42.3754],[-82.9196,42.3986],[-83.0583,42.3522],[-83.0573,42.3506],[-82.915,42.4191],[-82.915,42.4191],[-83.0767,42.3754],[-83.0756,42.365],[-83.4,42.3814],[-83.0767,42.3754],[-83.5282,42.3064],[-83.0767,42.3754],[-83.0573,42.3506],[-83.0536,42.3541],[-83.1488,42.2103],[-82.9144,42.383],[-83.5042,42.2676],[-82.9144,42.383],[-83.244,42.3023],[-82.915,42.4191],[-83.4028,42.3903],[-83.0756,42.365],[-82.9142,42.4188],[-82.8993,42.424],[-82.9142,42.4188],[-82.8993,42.424],[-83.3424,42.3244],[-82.9142,42.4188],[-82.9142,42.4188],[-83.0536,42.3541],[-83.0756,42.365],[-83.2626,42.2978],[-83.0756,42.365],[-82.915,42.4191],[-83.5282,42.3064],[-82.915,42.4191],[-83.0563,42.4077],[-83.0599,42.3506],[-83.2,42.4308],[-83.2511,42.2837],[-83.2172,42.1366],[-83.4898,42.2065],[-83.0756,42.365],[-83.0762,42.3678],[-83.0536,42.3541],[-83.0756,42.365],[-83.5282,42.3064],[-83.3754,42.4349],[-83.5282,42.3064],[-83.0816,42.3674],[-83.0756,42.365],[-83.0756,42.365],[-83.0599,42.3506],[-83.2697,42.2325],[-83.0756,42.365],[-82.915,42.4191],[-83.5282,42.3064],[-83.2268,42.1628],[-83.1806,42.1981],[-83.2689,42.2302],[-83.0756,42.365],[-82.915,42.4191],[-83.5282,42.3064],[-83.0583,42.3522],[-83.5282,42.3064],[-83.0573,42.3506],[-83.3363,42.4367],[-82.8993,42.424],[-83.0585,42.3526],[-83.0529,42.3494],[-82.915,42.4191],[-83.0767,42.3754],[-83.2541,42.2954],[-83.0756,42.365],[-83.022,42.3621],[-83.0541,42.3493],[-83.2081,42.2567],[-83.4898,42.2065],[-83.0767,42.3754],[-83.4136,42.4168],[-83.2028,42.258],[-83.2697,42.2325],[-83.0756,42.365],[-83.0605,42.3482],[-83.5282,42.3064],[-83.0573,42.3506],[-82.915,42.4191],[-83.389,42.3454],[-83.3413,42.4124],[-83.0583,42.3522],[-83.0536,42.3541],[-82.915,42.4191],[-83.0573,42.3506],[-83.5282,42.3064],[-83.5282,42.3064],[-83.0756,42.365],[-83.244,42.3023],[-83.5282,42.3064],[-83.0756,42.365],[-83.214,42.2926],[-82.8993,42.424],[-83.4,42.3814],[-83.4844,42.3714],[-83.0529,42.3494],[-82.915,42.4191],[-82.915,42.4191],[-83.244,42.3023],[-83.0605,42.3482],[-82.915,42.4191],[-83.0816,42.3674],[-83.0756,42.365],[-83.5282,42.3064],[-83.0255,42.3371],[-83.0573,42.3506],[-83.0756,42.365],[-83.4,42.3814],[-83.0767,42.3754],[-83.0756,42.365],[-82.9144,42.383],[-82.915,42.4191],[-83.2541,42.2954],[-83.0605,42.3482],[-83.2581,42.1383],[-83.0756,42.365],[-83.4898,42.2065],[-82.915,42.4191],[-82.915,42.4191],[-83.2553,42.2425],[-82.9142,42.4188],[-83.1869,42.2136],[-83.5282,42.3064],[-83.3754,42.4349],[-83.0536,42.3541],[-83.5282,42.3064],[-82.9964,42.3505],[-83.4703,42.424],[-83.4876,42.3143],[-83.0767,42.3754],[-83.4898,42.2065],[-83.0816,42.3674],[-83.0605,42.3482],[-83.0573,42.3506],[-82.915,42.4191],[-83.3655,42.2742],[-83.0605,42.3482],[-82.915,42.4191]],"covOut":[[-83.7942,42.5438],[-83.0852,42.4984],[-82.9636,42.5533],[-83.0852,42.4984],[-82.9636,42.5533],[-82.8957,42.5866],[-83.0852,42.4984],[-83.0852,42.4984],[-82.9636,42.5533],[-82.9636,42.5533],[-82.8957,42.5866],[-82.953,42.6157],[-83.0852,42.4984],[-83.0032,42.5071],[-82.9074,42.4833],[-82.8957,42.5866],[-82.9636,42.5533],[-82.9636,42.5533],[-82.9636,42.5533],[-82.9824,42.5224],[-83.0852,42.4984],[-83.0852,42.4984],[-82.9636,42.5533],[-82.9636,42.5533],[-83.0911,42.6188],[-83.28,42.5156],[-83.5006,42.5942],[-83.168,42.6352],[-83.4067,42.5415],[-83.291,42.4446],[-83.2615,42.4884],[-83.6303,42.4659],[-83.6303,42.4659],[-83.1901,42.5177],[-83.4067,42.5415],[-83.1163,42.5489],[-83.2615,42.4884],[-83.2615,42.4884],[-83.1703,42.5882],[-83.2615,42.4884],[-83.3487,42.5243],[-83.2753,42.6157],[-83.28,42.5156],[-83.291,42.4446],[-83.291,42.4446],[-83.3206,42.5084],[-83.4845,42.4956],[-83.1901,42.5177],[-83.2055,42.4591],[-83.6303,42.4659],[-83.1163,42.5489],[-83.2753,42.6157],[-83.4067,42.5415],[-83.3249,42.4438],[-83.4067,42.5415],[-83.6303,42.4659],[-83.291,42.4446],[-83.2615,42.4884],[-83.291,42.4446],[-83.2055,42.4591],[-83.1703,42.5882],[-83.1703,42.5882],[-83.3206,42.5084],[-83.291,42.4446],[-83.291,42.4446],[-83.1849,42.5366],[-83.4384,42.5068],[-83.7389,42.2343],[-83.6506,42.2667],[-83.7434,42.2436],[-83.7236,42.2291],[-83.7236,42.2291],[-83.7236,42.2291],[-83.7236,42.2291],[-83.706,42.3072],[-83.7277,42.2821],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7277,42.2821],[-83.7389,42.2343],[-83.7277,42.2821],[-83.7236,42.2291],[-83.7277,42.2821],[-83.7389,42.2343],[-83.706,42.3072],[-83.7277,42.2821],[-83.7389,42.2343],[-83.7236,42.2291],[-83.7389,42.2343],[-83.6926,42.3079]],"covState":[],"noncov":[[-83.0368,42.7139],[-83.4227,42.6593],[-83.4194,42.7443],[-83.3765,42.7285],[-83.4227,42.6593],[-83.4227,42.6593],[-83.4032,42.66],[-83.1508,42.6816],[-83.1526,42.6818]],"roster":[[-83.7959,42.5437],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.2753,42.6157],[-83.2753,42.6157],[-83.2753,42.6157],[-83.2753,42.6157],[-83.7279,42.2814],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7435,42.2408],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7434,42.2436],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7435,42.2408],[-83.7279,42.2814],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7268,42.2811],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7435,42.2408],[-83.7268,42.2811],[-83.7389,42.2343],[-83.7435,42.2408],[-83.7279,42.2814],[-83.7268,42.2811],[-83.7268,42.2811],[-83.7389,42.2343],[-83.7435,42.2408],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7279,42.2814],[-83.7434,42.2436],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7435,42.2408],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7268,42.2811],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7268,42.2811],[-83.7389,42.2343],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.5282,42.3064],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.5282,42.3064],[-83.5282,42.3064],[-83.4876,42.3143]],"c":[-83.2225,42.3294],"hw":0.7889,"hh":0.5832},"washtenaw":{"stats":{"county":"washtenaw","spec":"cardiology","r":15.0,"rho":22.7,"reach":37.7,"members":1469,"reach_providers":605,"covering":358,"in_county":138,"cov_in":138,"cov_out_county":220,"cov_out_state":0,"roster_pool":105,"roster_covering":101,"covered_members":1465,"roster_covered_members":1465,"mean_nearest":3.32,"roster_mean_nearest":4.28,"max_nearest":16.6},"members":[[-83.8506,42.2267],[-83.7699,42.2403],[-83.8743,42.2406],[-83.7748,42.2427],[-83.7569,42.2449],[-83.7674,42.2493],[-83.7472,42.2482],[-83.7579,42.251],[-83.7756,42.252],[-83.767,42.249],[-83.7685,42.2514],[-83.7607,42.2556],[-83.7926,42.2569],[-83.7603,42.2541],[-83.7734,42.2598],[-83.7877,42.2624],[-83.7728,42.2599],[-83.781,42.2622],[-83.8251,42.2653],[-83.7782,42.2655],[-83.8382,42.2656],[-83.7663,42.2673],[-83.7704,42.268],[-83.7812,42.2686],[-83.7887,42.2699],[-83.7579,42.2704],[-83.7513,42.2702],[-83.7702,42.2709],[-83.7558,42.2718],[-83.7716,42.2726],[-83.7635,42.2733],[-83.7582,42.2739],[-83.7591,42.2747],[-83.7719,42.2752],[-83.764,42.2762],[-83.7508,42.2762],[-83.7656,42.2765],[-83.7646,42.2779],[-83.7643,42.2781],[-83.7802,42.2783],[-83.755,42.2786],[-83.7656,42.2791],[-83.7519,42.2793],[-83.8426,42.2805],[-83.7568,42.2806],[-83.7602,42.283],[-83.7497,42.2838],[-83.835,42.2829],[-83.791,42.2834],[-83.7495,42.2857],[-83.7715,42.286],[-83.7531,42.284],[-83.7924,42.2863],[-83.7806,42.288],[-83.7741,42.286],[-83.7799,42.2869],[-83.7582,42.2901],[-83.7601,42.2904],[-83.7712,42.2882],[-83.757,42.2918],[-83.7749,42.2925],[-83.8092,42.2923],[-83.7712,42.2939],[-83.8044,42.2943],[-83.7868,42.2944],[-83.7781,42.2994],[-83.8146,42.2955],[-83.7809,42.297],[-83.7628,42.3028],[-83.7681,42.3038],[-83.8349,42.2986],[-83.7749,42.3164],[-83.796,42.3286],[-83.8052,42.3084],[-83.7972,42.3114],[-83.822,42.3128],[-83.8183,42.3302],[-83.8112,42.3412],[-83.7299,42.2448],[-83.7234,42.2483],[-83.7423,42.2467],[-83.7084,42.2472],[-83.7084,42.2497],[-83.7224,42.2507],[-83.7004,42.2489],[-83.6959,42.2521],[-83.7257,42.2534],[-83.7068,42.2502],[-83.7252,42.2507],[-83.7137,42.2547],[-83.7157,42.2521],[-83.6971,42.2541],[-83.7368,42.2577],[-83.7154,42.2604],[-83.7131,42.2572],[-83.7239,42.2585],[-83.7184,42.2631],[-83.7116,42.2612],[-83.7276,42.2616],[-83.7287,42.2645],[-83.707,42.2656],[-83.7339,42.2636],[-83.731,42.2644],[-83.7071,42.267],[-83.7393,42.2662],[-83.6903,42.2669],[-83.7165,42.2698],[-83.7025,42.2705],[-83.7356,42.269],[-83.7271,42.2716],[-83.7455,42.2718],[-83.7437,42.2709],[-83.7186,42.2717],[-83.7346,42.2765],[-83.7462,42.2769],[-83.7036,42.2728],[-83.7149,42.2777],[-83.7412,42.2784],[-83.7345,42.2743],[-83.723,42.2754],[-83.7489,42.2796],[-83.7485,42.281],[-83.7322,42.2766],[-83.7444,42.2813],[-83.7384,42.2814],[-83.7504,42.2806],[-83.7443,42.2813],[-83.7437,42.2832],[-83.7413,42.2838],[-83.7438,42.2825],[-83.7436,42.286],[-83.747,42.29],[-83.7466,42.2882],[-83.6953,42.2825],[-83.7338,42.2878],[-83.7162,42.2857],[-83.7347,42.2877],[-83.6965,42.2912],[-83.6841,42.2933],[-83.732,42.29],[-83.7411,42.2912],[-83.7314,42.2971],[-83.687,42.2929],[-83.742,42.2934],[-83.7295,42.3],[-83.726,42.3013],[-83.7391,42.2966],[-83.7155,42.2969],[-83.6982,42.3073],[-83.7151,42.2973],[-83.6875,42.2975],[-83.6899,42.3119],[-83.6516,42.3134],[-83.7238,42.3005],[-83.7012,42.3151],[-83.7132,42.3166],[-83.6449,42.3035],[-83.6963,42.307],[-83.6596,42.32],[-83.7166,42.3211],[-83.7075,42.3106],[-83.7644,42.3228],[-83.7325,42.3332],[-83.6999,42.3151],[-83.779,42.3184],[-83.663,42.3714],[-83.653,42.3209],[-83.7022,42.332],[-83.6806,42.3709],[-83.714,42.1952],[-83.7434,42.1981],[-83.7656,42.2051],[-83.7043,42.2048],[-83.7386,42.2071],[-83.7452,42.212],[-83.7622,42.2153],[-83.777,42.2179],[-83.7321,42.2149],[-83.7659,42.2208],[-83.7717,42.2283],[-83.725,42.2237],[-83.7217,42.2264],[-83.7702,42.2306],[-83.7355,42.2309],[-83.7621,42.23],[-83.7449,42.232],[-83.7198,42.2346],[-83.751,42.2341],[-83.7223,42.2342],[-83.7119,42.2359],[-83.7651,42.237],[-83.7219,42.2387],[-83.7187,42.2398],[-83.6857,42.2408],[-83.7509,42.2411],[-83.7013,42.2433],[-83.6915,42.2452],[-83.6701,42.2462],[-83.6689,42.2461],[-83.6659,42.2511],[-83.6662,42.2511],[-83.7385,42.275],[-83.729,42.2853],[-83.5459,42.2034],[-83.9459,42.2653],[-84.016,42.2584],[-84.039,42.2969],[-84.0513,42.3057],[-84.0692,42.3034],[-84.0212,42.3054],[-84.036,42.3153],[-84.0149,42.3186],[-84.0228,42.3094],[-84.0165,42.3204],[-84.0239,42.3241],[-84.054,42.3134],[-84.0241,42.3163],[-83.9925,42.3515],[-84.0205,42.3186],[-84.0518,42.3241],[-84.013,42.3253],[-84.025,42.3553],[-83.9992,42.3854],[-83.9501,42.3128],[-83.9388,42.3197],[-83.8716,42.323],[-83.8519,42.3232],[-83.8833,42.3328],[-83.8752,42.3354],[-83.8885,42.3344],[-83.8818,42.3345],[-83.8803,42.3391],[-83.8862,42.3367],[-83.8875,42.3389],[-83.9221,42.348],[-83.8755,42.3505],[-83.8626,42.3499],[-83.9197,42.3667],[-83.9571,42.3844],[-83.901,42.371],[-83.8684,42.3877],[-83.8538,42.3927],[-84.0073,42.386],[-84.0145,42.416],[-84.0726,42.0959],[-84.0149,42.103],[-84.1179,42.1123],[-84.0215,42.1322],[-84.1105,42.1483],[-84.042,42.1496],[-84.0295,42.1517],[-84.032,42.181],[-83.9522,42.2057],[-84.0198,42.177],[-84.0594,42.2093],[-83.6808,42.0856],[-83.6781,42.0878],[-83.675,42.0868],[-83.6941,42.0907],[-83.6841,42.0926],[-83.6871,42.0893],[-83.6785,42.094],[-83.6978,42.1276],[-83.7272,42.1147],[-83.6325,42.1275],[-83.6745,42.1544],[-83.6124,42.4316],[-83.6074,42.3918],[-83.5868,42.4059],[-83.9058,42.418],[-83.9084,42.4231],[-83.5952,42.3719],[-83.5596,42.3766],[-83.5734,42.3887],[-83.8719,42.0873],[-83.8544,42.0955],[-83.7481,42.1486],[-83.7849,42.1356],[-83.8283,42.1473],[-83.7784,42.1574],[-83.7972,42.1587],[-83.7704,42.157],[-83.7921,42.1626],[-83.7733,42.1652],[-83.7971,42.1599],[-83.7849,42.1617],[-83.78,42.1685],[-83.7899,42.1711],[-83.781,42.1662],[-83.8254,42.1724],[-83.7743,42.1736],[-83.7738,42.1689],[-83.7671,42.1701],[-83.8522,42.1829],[-83.739,42.1883],[-83.7917,42.1749],[-83.7989,42.194],[-83.7906,42.2038],[-83.7737,42.1842],[-83.7038,42.192],[-83.7968,42.1974],[-83.6978,42.4036],[-83.6644,42.4189],[-83.6269,42.4325],[-83.8104,42.3833],[-83.8045,42.3976],[-83.8491,42.4131],[-83.7528,42.4169],[-83.7624,42.4208],[-83.8267,42.4251],[-83.7962,42.424],[-83.5786,42.0854],[-83.5455,42.1338],[-83.5619,42.1558],[-83.5463,42.1736],[-83.5818,42.1685],[-83.6539,42.1707],[-83.6628,42.1746],[-83.5806,42.1828],[-83.5711,42.185],[-83.6436,42.1873],[-83.6,42.1929],[-83.614,42.1877],[-83.5756,42.1932],[-83.6504,42.1974],[-83.6143,42.198],[-83.6909,42.1952],[-83.5797,42.2005],[-83.6875,42.2014],[-83.5623,42.1976],[-83.6538,42.1985],[-83.5814,42.2041],[-83.6351,42.2079],[-83.5639,42.2008],[-83.6023,42.2126],[-83.6797,42.2172],[-83.6913,42.2055],[-83.614,42.2064],[-83.6677,42.2227],[-83.6231,42.2253],[-83.6481,42.2164],[-83.6682,42.2284],[-83.6284,42.2301],[-83.6661,42.2235],[-83.6571,42.2289],[-83.6455,42.2343],[-83.6302,42.2314],[-83.6324,42.2324],[-83.6557,42.2361],[-83.633,42.2365],[-83.6233,42.2339],[-83.6106,42.2351],[-83.668,42.2389],[-83.6264,42.2371],[-83.6216,42.2383],[-83.6799,42.2397],[-83.6332,42.2401],[-83.6641,42.2408],[-83.6148,42.2409],[-83.6129,42.2411],[-83.6175,42.242],[-83.6225,42.2421],[-83.6131,42.2429],[-83.6146,42.2433],[-83.6326,42.2436],[-83.6205,42.2442],[-83.6426,42.2452],[-83.6132,42.2439],[-83.6246,42.2444],[-83.6175,42.2462],[-83.6141,42.2471],[-83.6581,42.245],[-83.64,42.2476],[-83.636,42.2481],[-83.6185,42.2457],[-83.619,42.2474],[-83.657,42.2499],[-83.6183,42.2503],[-83.6644,42.2543],[-83.6497,42.2517],[-83.659,42.2532],[-83.651,42.2614],[-83.6456,42.2554],[-83.6573,42.2578],[-83.5658,42.213],[-83.5604,42.2149],[-83.566,42.2144],[-83.568,42.2169],[-83.5701,42.217],[-83.5799,42.2192],[-83.5793,42.22],[-83.5818,42.2227],[-83.5753,42.2246],[-83.5673,42.2266],[-83.5818,42.2271],[-83.5889,42.2263],[-83.5522,42.2264],[-83.5664,42.2343],[-83.5989,42.2324],[-83.5826,42.2347],[-83.5801,42.2351],[-83.5971,42.2367],[-83.5842,42.2394],[-83.5771,42.2425],[-83.5877,42.2395],[-83.6024,42.243],[-83.6093,42.2455],[-83.6062,42.2443],[-83.584,42.2453],[-83.5996,42.2492],[-83.6086,42.2464],[-83.6037,42.247],[-83.5805,42.2527],[-83.5964,42.2535],[-83.578,42.2522],[-83.5744,42.2547],[-83.6238,42.2578],[-83.6224,42.2572],[-83.6165,42.2577],[-83.5907,42.2624],[-83.5827,42.2644],[-83.5507,42.2598],[-83.5822,42.2642],[-83.5806,42.2745],[-83.5971,42.2665],[-83.5993,42.2694],[-83.5858,42.2728],[-83.8279,42.0815],[-83.9793,42.1038],[-84.1092,42.0795]],"covIn":[[-83.7279,42.2814],[-83.7277,42.2821],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7277,42.2821],[-83.6506,42.2667],[-83.7236,42.2291],[-83.7434,42.2436],[-83.7389,42.2343],[-83.7236,42.2291],[-83.7236,42.2291],[-83.7279,42.2814],[-83.706,42.3072],[-83.7236,42.2291],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7236,42.2291],[-83.7279,42.2814],[-83.7236,42.2291],[-83.7236,42.2291],[-83.7389,42.2343],[-83.706,42.3072],[-83.706,42.3072],[-83.7277,42.2821],[-83.7277,42.2821],[-83.7277,42.2821],[-83.7277,42.2821],[-83.7389,42.2343],[-83.7236,42.2291],[-83.7277,42.2821],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7277,42.2821],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7277,42.2821],[-83.7389,42.2343],[-83.7277,42.2821],[-83.7236,42.2291],[-83.7277,42.2821],[-83.7277,42.2821],[-83.7277,42.2821],[-83.7277,42.2821],[-83.7236,42.2291],[-83.7389,42.2343],[-83.7277,42.2821],[-83.706,42.3072],[-83.7389,42.2343],[-83.7236,42.2291],[-83.7277,42.2821],[-83.7268,42.2811],[-83.7277,42.2821],[-83.7389,42.2343],[-84.0194,42.3142],[-83.7236,42.2291],[-83.7389,42.2343],[-83.7236,42.2291],[-83.7277,42.2821],[-83.706,42.3072],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.6926,42.3079]],"covOut":[[-84.3901,42.2479],[-84.3868,42.2508],[-84.3934,42.2497],[-84.3905,42.2492],[-83.8739,42.5821],[-83.8739,42.5821],[-83.7942,42.5438],[-83.7477,42.5186],[-83.8739,42.5821],[-83.8739,42.5821],[-83.5006,42.5942],[-83.5006,42.5942],[-83.4067,42.5415],[-83.291,42.4446],[-83.4393,42.4673],[-83.291,42.4446],[-83.6303,42.4659],[-83.3249,42.4438],[-83.4067,42.5415],[-83.3249,42.4438],[-83.6303,42.4659],[-83.3249,42.4438],[-83.4067,42.5415],[-83.3633,42.5138],[-83.4067,42.5415],[-83.6112,42.6043],[-83.6303,42.4659],[-83.4067,42.5415],[-83.4067,42.5415],[-83.3249,42.4438],[-83.4067,42.5415],[-83.291,42.4446],[-83.291,42.4446],[-83.291,42.4446],[-83.291,42.4446],[-83.4067,42.5415],[-83.291,42.4446],[-83.3206,42.5084],[-83.291,42.4446],[-83.4384,42.5068],[-83.4876,42.3143],[-83.5282,42.3064],[-83.2541,42.2954],[-83.5282,42.3064],[-83.5282,42.3064],[-83.2689,42.2302],[-83.5282,42.3064],[-83.3683,42.3649],[-83.3763,42.3957],[-83.3307,42.3189],[-83.5282,42.3064],[-83.3119,42.3324],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.3763,42.3957],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.5282,42.3064],[-83.3424,42.3244],[-83.2626,42.2978],[-83.2553,42.2425],[-83.4898,42.2065],[-83.5282,42.3064],[-83.3754,42.4349],[-83.2626,42.2978],[-83.5282,42.3064],[-83.5282,42.3064],[-83.2541,42.2954],[-83.5282,42.3064],[-83.2541,42.2954],[-83.4898,42.2065],[-83.3424,42.3244],[-83.5282,42.3064],[-83.389,42.3454],[-83.5282,42.3064],[-83.5282,42.3064],[-83.4,42.3814],[-83.2626,42.2978],[-83.4,42.3814],[-83.2581,42.1383],[-83.2553,42.2425],[-83.5282,42.3064],[-83.3754,42.4349],[-83.4703,42.424],[-83.4898,42.2065],[-83.3655,42.2742]],"covState":[],"noncov":[[-84.4414,42.2766],[-83.0852,42.4984],[-83.0852,42.4984],[-83.0852,42.4984],[-83.0852,42.4984],[-83.0854,42.4947],[-83.4227,42.6593],[-83.2291,42.4622],[-83.1919,42.5176],[-83.2615,42.4884],[-83.2753,42.6157],[-83.2615,42.4884],[-83.28,42.5156],[-83.1253,42.4503],[-83.1703,42.5882],[-83.2753,42.6157],[-83.2753,42.6157],[-83.4227,42.6593],[-83.3666,42.6497],[-83.2055,42.4591],[-83.2753,42.6157],[-83.2752,42.6148],[-83.1703,42.5882],[-83.0529,42.3494],[-83.0756,42.365],[-83.0529,42.3494],[-83.0756,42.365],[-83.0816,42.3674],[-83.0816,42.3674],[-83.0573,42.3506],[-83.1488,42.2103],[-83.0573,42.3506],[-83.0767,42.3754],[-83.2151,42.2546],[-83.2018,42.2137],[-83.0536,42.3541],[-83.0599,42.3506],[-83.0767,42.3754],[-83.0536,42.3541],[-83.0767,42.3754],[-83.0767,42.3754],[-83.0767,42.3754],[-83.0536,42.3541],[-83.0756,42.365],[-83.0583,42.3522],[-83.0497,42.3525],[-83.0599,42.3506],[-83.2172,42.1366],[-83.0756,42.365],[-83.0756,42.365],[-83.0756,42.365],[-83.2268,42.1628],[-83.0756,42.365],[-83.0573,42.3506],[-83.0756,42.365],[-83.0767,42.3754],[-83.0756,42.365],[-83.0583,42.3522],[-83.0607,42.4012],[-83.0816,42.3674],[-83.0756,42.365],[-83.244,42.3023],[-83.0816,42.3674],[-83.0255,42.3371],[-83.0583,42.3522],[-83.1819,42.42],[-83.0756,42.365],[-83.0767,42.3754],[-83.0605,42.3482],[-83.0536,42.3541]],"roster":[[-83.7959,42.5437],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.7942,42.5438],[-83.2753,42.6157],[-83.2753,42.6157],[-83.2753,42.6157],[-83.2753,42.6157],[-83.7279,42.2814],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7435,42.2408],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7434,42.2436],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7435,42.2408],[-83.7279,42.2814],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7268,42.2811],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7435,42.2408],[-83.7268,42.2811],[-83.7389,42.2343],[-83.7435,42.2408],[-83.7279,42.2814],[-83.7268,42.2811],[-83.7268,42.2811],[-83.7389,42.2343],[-83.7435,42.2408],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7279,42.2814],[-83.7434,42.2436],[-83.7389,42.2343],[-84.0207,42.3109],[-83.7279,42.2814],[-83.7435,42.2408],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7268,42.2811],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7389,42.2343],[-83.7279,42.2814],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7389,42.2343],[-83.7268,42.2811],[-83.7389,42.2343],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.5282,42.3064],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.4876,42.3143],[-83.5282,42.3064],[-83.5282,42.3064],[-83.4876,42.3143]],"c":[-83.736,42.2574],"hw":0.8125,"hh":0.6014}};
  const N7 = {"network":{"id":7,"name":"Test MI Comm","state":"mi","counties":["washtenaw","wayne"],"specialties":["cardiology","family_medicine"],"lob":["commercial"],"radius_mode":"global","radius":15.0},"one":{"cells":[{"county":"washtenaw","spec":"cardiology","r":15.0,"r_dataset":30.0,"rho":22.7,"reach":37.7,"members":1469,"reach_providers":105,"covering":101,"covered_members":1465,"frac":0.9973,"in_county_providers":138,"entities_covering":1},{"county":"washtenaw","spec":"family_medicine","r":15.0,"r_dataset":15.0,"rho":22.7,"reach":37.7,"members":1469,"reach_providers":54,"covering":51,"covered_members":1465,"frac":0.9973,"in_county_providers":282,"entities_covering":1},{"county":"wayne","spec":"cardiology","r":15.0,"r_dataset":45.0,"rho":21.6,"reach":36.6,"members":8762,"reach_providers":104,"covering":104,"covered_members":4431,"frac":0.5057,"in_county_providers":371,"entities_covering":1},{"county":"wayne","spec":"family_medicine","r":15.0,"r_dataset":30.0,"rho":21.6,"reach":36.6,"members":8762,"reach_providers":53,"covering":52,"covered_members":2804,"frac":0.32,"in_county_providers":964,"entities_covering":1}],"adequacy":70.51,"access_mi":9.57},"universe":{"cells":[{"county":"washtenaw","spec":"cardiology","r":15.0,"r_dataset":30.0,"rho":22.7,"reach":37.7,"members":1469,"reach_providers":605,"covering":358,"covered_members":1465,"frac":0.9973,"in_county_providers":138,"entities_covering":127},{"county":"washtenaw","spec":"family_medicine","r":15.0,"r_dataset":15.0,"rho":22.7,"reach":37.7,"members":1469,"reach_providers":1423,"covering":878,"covered_members":1469,"frac":1.0,"in_county_providers":282,"entities_covering":363},{"county":"wayne","spec":"cardiology","r":15.0,"r_dataset":45.0,"rho":21.6,"reach":36.6,"members":8762,"reach_providers":718,"covering":709,"covered_members":8762,"frac":1.0,"in_county_providers":371,"entities_covering":235},{"county":"wayne","spec":"family_medicine","r":15.0,"r_dataset":30.0,"rho":21.6,"reach":36.6,"members":8762,"reach_providers":1630,"covering":1551,"covered_members":8762,"frac":1.0,"in_county_providers":964,"entities_covering":625}],"adequacy":99.93,"access_mi":1.79,"entities":817,"provider_rows":3165},"stored":{"adequacy":67.35,"access":88.8,"weighted":73.78,"scored_at":"2026-12-02 01:56:21","hash":"3895a2d047f5","entities":1,"provider_rows":1755,"radius_text":"15 mi \u2014 every cell","weights":{"adequacy":0.7,"distance":0.3,"columns":{}}},"members_net":[{"id":2092,"name":"REGENTS OF THE UNIVERSITY OF MICHIGAN (Organization-1003878539)","rows":139,"specs":2}],"rows_by_spec":[{"specialty":"internal_medicine","rows":376},{"specialty":"pediatrics","rows":251},{"specialty":"neurology","rows":100},{"specialty":"cardiology","rows":89},{"specialty":"obstetrics_gynecology","rows":70},{"specialty":"family_medicine","rows":50},{"specialty":"orthopedics","rows":28},{"specialty":"psychiatry","rows":5}]};

function renderDocScoring() {
  // =============================================================== STEP 0 · the journey
  const nodes = [
    ['network', 'Test MI Comm', '2 counties · 2 specialties · r 15'],
    ['cells', '4 cells', 'county × specialty'],
    ['people', '20,462 visits', '10,231 members × 2 specialties'],
    ['reach', '3,165 providers', '718 reach one Wayne cell'],
    ['score', '70.5 → 99.9', 'same cells, different roster'],
    ['hardware', '48.2M → 23.6M', 'pair tests, no trig'],
  ];
  let J = '';
  nodes.forEach(([k, big, sub], i) => {
    const x = 40 + i * 152;
    J += svgCard(x, 54, 138, 92, i === 4 ? '#0e7a6f' : '#c3d2ce');
    J += `<rect x="${x}" y="54" width="138" height="4" rx="2" fill="${['#8fa3a0', '#0e7a6f', '#0e7a6f', '#0e7a6f', '#b45309', '#31423f'][i]}"/>`;
    J += svgText(x + 10, 76, `STEP ${i + 1} · ${k.toUpperCase()}`, 'font-size:8.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.06em');
    J += svgText(x + 10, 100, big, 'font-size:14px;font-weight:700;fill:#0b5d54');
    J += svgText(x + 10, 128, sub, 'font-size:9px;fill:#5c6b6a');
    if (i < 5) J += svgArrow(x + 141, 100, x + 188, 100);
  });
  J += svgText(40, 178, 'One real network from data/roster_real.db, followed all the way down to the cores that run it.', T_SUB);
  const f0 = `<svg viewBox="0 0 960 196" role="img" aria-label="journey">${SVG_DEFS}${J}</svg>`;

  // =============================================================== STEP 1 · network → cells
  const net = N7.network;
  let S1 = svgText(40, 40, 'THE NETWORK DEFINES THE CELLS — AND THE RADIUS', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  S1 += svgCard(40, 62, 300, 292);
  S1 += svgText(56, 86, net.name, 'font-size:13px;font-weight:700;fill:#0b5d54');
  const sc = N7.stored, mem = N7.members_net, shortName = n => n.split(' (')[0];
  const specRows = N7.rows_by_spec.filter(r => net.specialties.includes(r.specialty))
    .map(r => r.specialty + ' ' + r.rows).join(' · ');
  const w = sc.weights;
  const defRows = [
    ['state', net.state, 'k'], ['counties', net.counties.join(', '), 'k'],
    ['specialties', net.specialties.join(', '), 'k'], ['LOB', net.lob.join(', '), 'k'],
    ['network radius', net.radius + ' mi — every cell', 'hot'],
    ['', 'one radius, set on the network row; it replaces the per-cell build radii.', 'g'],
    ['', 'exactly one radius rule is ever in force — never both', 'g'],
    ['in this network', mem.length + ' contracted entity', 'hot'],
    ['', mem.map(m => shortName(m.name)).join(', '), 'g'],
    ['providers within scope', mem.reduce((a, m) => a + m.rows, 0).toLocaleString(), 'k'],
    ['', "inside the geography + specialties: " + specRows, 'g'],
    ['stored score', sc.adequacy + ' adequacy · ' + sc.access + ' access', 'k'],
    ['', 'weighted ' + sc.weighted + ' at ' + w.adequacy + ' / ' + w.distance +
     ' · scored on demand from the network page', 'g'],
    ['', 'scored ' + sc.scored_at.slice(0, 16) + ' · hash ' + sc.hash, 'g'],
  ];
  defRows.forEach(([k, v, kind], i) => {
    const y = 106 + i * 16;
    if (kind === 'g') { S1 += svgText(64, y, v, 'font-size:8.5px;fill:#8fa3a0'); return; }
    S1 += svgText(56, y, k, 'font-size:9.5px;fill:#8fa3a0');
    S1 += svgText(164, y, v, kind === 'hot' ? 'font-size:9.5px;font-weight:700;fill:#b45309'
      : kind === 'amb' ? 'font-size:9.5px;font-weight:700;fill:#5c6b6a' : 'font-size:9.5px;fill:#31423f');
  });
  S1 += svgArrow(344, 170, 366, 170);
  const tile = (key, x, y, w) => {
    const g = GEO[key], st = g.stats;
    const hh = g.hh, hw = g.hw, h = w * hh / hw;
    const PX = lon => x + (lon - (g.c[0] - hw)) / (2 * hw) * w, PY = lat => y + ((g.c[1] + hh) - lat) / (2 * hh) * h;
    let o = `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="8" fill="#f6f9f8" stroke="#d3e0dd" stroke-width="1.1"/>`;
    for (const p of g.members) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="1.5" fill="#7d918e"/>`;
    o += svgText(x + 10, y + 18, st.county, 'font-size:11px;font-weight:700;fill:#0b5d54');
    o += svgText(x + 10, y + h - 10, st.members.toLocaleString() + ' members', 'font-size:9.5px;fill:#5c6b6a');
    return { svg: o, h };
  };
  const tW = tile('wayne', 372, 62, 218), tA = tile('washtenaw', 610, 62, 218);
  S1 += tW.svg + tA.svg;
  S1 += svgText(372, 62 + tW.h + 18, 'each county is scored once per specialty — members are shared, cells are not', 'font-size:9.5px;fill:#5c6b6a');
  S1 += svgText(40, 368, 'the universe — 817 entities / 3,165 providers that COULD be contracted — is the search space,', 'font-size:9.5px;fill:#5c6b6a');
  S1 += svgText(40, 382, 'not this network. steps 2 to 4 sweep it; the score above belongs to the contracted entities only.', 'font-size:9.5px;fill:#5c6b6a');
  const chips = [['wayne', 'cardiology', '8,762'], ['wayne', 'family medicine', '8,762'],
                 ['washtenaw', 'cardiology', '1,469'], ['washtenaw', 'family medicine', '1,469']];
  S1 += svgText(40, 404, 'the four cells this network will score', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  chips.forEach(([cty, spec, nmem], i) => {
    const x = 40 + i * 224;
    S1 += svgCard(x, 416, 214, 76, '#c3d2ce');
    S1 += `<rect x="${x}" y="416" width="214" height="4" rx="2" fill="#0e7a6f"/>`;
    S1 += svgText(x + 12, 440, `${cty} × ${spec}`, 'font-size:10.5px;font-weight:700;fill:#0b5d54');
    S1 += svgText(x + 12, 458, nmem + ' members', 'font-size:9.5px;fill:#31423f');
    S1 += svgText(x + 12, 476, 'scored at the network radius: 15 mi', 'font-size:9px;fill:#8a5a2b');
    if (i < 3) S1 += svgArrow(x + 216, 454, x + 222, 454);
  });
  S1 += svgText(40, 534, '2 counties × 2 specialties = 4 cells · 20,462 member-visits. Network 8 is the same machinery at 736 cells and 41,059 visits — cell count is the cost driver.', T_BODY);
  const f1 = `<svg viewBox="0 0 960 552" role="img" aria-label="network to cells">${SVG_DEFS}${S1}</svg>`;

  // =============================================================== STEP 2 · inside a cell
  const geoPanel = (g, x, y, w) => {
    const st = g.stats, c = g.c, hw = g.hw, hh = g.hh, h = w * hh / hw;
    const PX = lon => x + (lon - (c[0] - hw)) / (2 * hw) * w;
    const PY = lat => y + ((c[1] + hh) - lat) / (2 * hh) * h;
    const kdeg = h / (2 * hh), rp = (st.r / 69.0) * kdeg, rpr = (st.reach / 69.0) * kdeg;
    const cx = PX(c[0]), cy = PY(c[1]);
    let o = `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="8" fill="#fbfcfb" stroke="#d3e0dd" stroke-width="1.2"/>`;
    o += `<circle cx="${cx}" cy="${cy}" r="${rpr.toFixed(1)}" fill="none" stroke="#8fa3a0" stroke-width="1.3" stroke-dasharray="6 5"/>`;
    o += `<circle cx="${cx}" cy="${cy}" r="${rp.toFixed(1)}" fill="rgba(14,122,111,0.07)" stroke="#0e7a6f" stroke-width="1.6"/>`;
    for (const p of g.members) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="1.1" fill="#9aa7a5"/>`;
    for (const p of g.noncov) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="2.6" fill="#fff" stroke="#8fa3a0" stroke-width="1.2"/>`;
    for (const p of g.covState) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="2.8" fill="#fff" stroke="#b45309" stroke-width="1.6"/>`;
    for (const p of g.covOut) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="2.8" fill="#fff" stroke="#0e7a6f" stroke-width="1.6"/>`;
    for (const p of g.covIn) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="2.6" fill="#0e7a6f"/>`;
    for (const p of g.roster) o += `<rect x="${(PX(p[0]) - 3).toFixed(1)}" y="${(PY(p[1]) - 3).toFixed(1)}" width="6" height="6" rx="1" fill="#16243d" stroke="#ffffff" stroke-width="1"/>`;
    const sb = 5 / 69.0 * kdeg;
    o += `<line x1="${x + 14}" y1="${y + h - 16}" x2="${(x + 14 + sb).toFixed(1)}" y2="${y + h - 16}" stroke="#31423f" stroke-width="1.6"/>`;
    o += svgText(x + 14, y + h - 22, '5 mi', 'font-size:9px;fill:#31423f');
    o += svgText(cx - 30, cy - rp - 12, 'r 15 · adequacy test', 'font-size:9.5px;font-weight:700;fill:#0b5d54;stroke:#ffffff;stroke-width:4;paint-order:stroke');
    o += svgText(cx + rpr - 116, cy - rpr + 13, `r+ρ ${st.reach} · sweep`, 'font-size:9.5px;font-weight:700;fill:#5c6b6a;stroke:#ffffff;stroke-width:4;paint-order:stroke');
    return { svg: o, h };
  };
  const pW = geoPanel(GEO.wayne, 40, 76, 430), pA = geoPanel(GEO.washtenaw, 500, 76, 420);
  let S2 = svgText(40, 40, 'INSIDE ONE CELL — MEMBERS, PROVIDERS, AND THE RADIUS THAT DECIDES', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  S2 += svgText(40, 62, 'scoring runs on the network: cell → its members → providers that service the cell · one sweep feeds both scores · the r test decides coverage', T_SUB);
  S2 += pW.svg + pA.svg;
  const base2 = 76 + Math.max(pW.h, pA.h);
  const stW = GEO.wayne.stats, stA = GEO.washtenaw.stats;
  const cap = (x, lines) => lines.map(([t, style, dy], i) => svgText(x, base2 + 20 + i * dy, t, style)).join('');
  S2 += cap(40, [['wayne × cardiology — pool = the network universe', T_TITLE, 19],
                 [`sweep r+ρ ${stW.reach} mi → ${stW.reach_providers} candidates → ${stW.covering} pass the r 15 test`, T_BODY, 18],
                 ['adequacy reads the pass/fail bit → 8,762 / 8,762 members covered', 'font-size:11.5px;font-weight:700;fill:#0b5d54', 17],
                 ['access reads the nearest distance → mean 1.49 mi, furthest member 6.3 mi', 'font-size:11.5px;font-weight:700;fill:#0b5d54', 16],
                 ['371 in Wayne · 338 in other counties · 56 entities reach Wayne from outside only', 'font-size:11px;fill:#8a5a2b', 16],
                 ['squares = one-entity roster: 104 providers → 4,431 / 8,762, mean 13.93 mi', 'font-size:11px;fill:#b45309', 16],
                 ['the cell is the network’s; coverage depends on which entities you contract', T_SUB, 16]]);
  S2 += cap(500, [['washtenaw × cardiology — pool = the network universe', T_TITLE, 19],
                  [`sweep r+ρ ${stA.reach} mi → ${stA.reach_providers} candidates → ${stA.covering} pass the r 15 test`, T_BODY, 18],
                  ['adequacy → 1,465 / 1,469 members covered', 'font-size:11.5px;font-weight:700;fill:#0b5d54', 17],
                  ['access → mean 3.32 mi; 4 members at 16.6 mi, nobody inside 15', 'font-size:11.5px;font-weight:700;fill:#0b5d54', 16],
                  [`138 filed in Washtenaw · 220 in other counties`, 'font-size:11px;fill:#8a5a2b', 16],
                  ['squares = one-entity roster: 105 providers → 1,465 / 1,469, mean 4.28 mi', 'font-size:11px;fill:#b45309', 16],
                  ['same members, same radius — only the contracted entities differ', T_SUB, 16]]);
  const leg2 = (x, y, kind, label) => {
    const g = { in: '<circle cx="8" cy="-3" r="2.6" fill="#0e7a6f"/>', out: '<circle cx="8" cy="-3" r="2.8" fill="#fff" stroke="#0e7a6f" stroke-width="1.6"/>',
      state: '<circle cx="8" cy="-3" r="2.8" fill="#fff" stroke="#b45309" stroke-width="1.6"/>', mem: '<circle cx="8" cy="-3" r="1.1" fill="#9aa7a5"/>',
      ros: '<rect cx="8" x="4" y="-7" width="8" height="8" rx="1.5" fill="#16243d" stroke="#ffffff" stroke-width="1"/>',
      hol: '<circle cx="8" cy="-3" r="2.6" fill="#fff" stroke="#8fa3a0" stroke-width="1.2"/>' }[kind];
    return `<g transform="translate(${x},${y})">${g}${svgText(18, 0, label, 'font-size:10px;fill:#31423f')}</g>`;
  };
  const ly = base2 + 132;
  const f2 = `<svg viewBox="0 0 960 ${Math.round(ly + 14)}" role="img" aria-label="cell geography">${SVG_DEFS}${S2}
    ${leg2(40, ly, 'in', 'covers, in county')}${leg2(190, ly, 'out', 'covers, other county')}
    ${leg2(340, ly, 'hol', 'in sweep, does not cover')}${leg2(500, ly, 'mem', 'QHP member')}
    ${leg2(596, ly, 'ros', 'provider of a contracted entity (roster)')}${leg2(830, ly, 'state', 'other state (0 at r 15)')}</svg>`;

  // =============================================================== STEP 3 · what "covered" means
  const rnd = (seed => () => (seed = (seed * 1103515245 + 12345) & 0x7fffffff))(7);
  const NB = 30, SQ = 27, x3 = 40, y3 = 106;
  const rc = [], mA = [], mB = [], un = [];
  for (let i = 0; i < NB; i++) { const a = rnd() % 4 === 0 ? 1 : 0, b = rnd() % 3 === 0 ? 1 : 0, c = rnd() % 5 === 0 ? 1 : 0; mA.push(a); mB.push(b); un.push(c); rc.push(a + b + c); }
  let S3 = svgText(40, 40, 'HOW A CELL REMEMBERS COVERAGE — BITS AND REFERENCE COUNTS', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  S3 += svgText(40, 62, 'wayne × cardiology holds 8,762 members = 137 uint64 words; the roster keeps one bit per member, not one row per provider', T_SUB);
  S3 += svgText(40, 78, 'a 30-member slice, one row per table:', 'font-size:10.5px;fill:#5c6b6a');
  const row3 = (y, vals, title, colors) => {
    let o = svgText(x3, y - 8, title, 'font-size:10px;font-weight:700;fill:#0b5d54');
    vals.forEach((v, i) => {
      const xx = x3 + i * SQ;
      o += `<rect x="${xx}" y="${y}" width="23" height="23" rx="3" fill="${colors[i]}" stroke="#c3d2ce" stroke-width="0.9"/>`;
      const dark = ['#0e7a6f', '#3ba396', '#8cc7bf', '#d97706'].indexOf(colors[i]) >= 0;
      if (v !== null) o += svgText(xx + 7, y + 16, String(v), `font-size:10px;font-weight:700;fill:${dark ? '#ffffff' : '#0b5d54'}`);
    });
    return o;
  };
  S3 += row3(y3, rc, 'refcount — how many contracted entities reach this member', rc.map(v => (v === 0 ? '#ffffff' : v === 1 ? '#cfe6e2' : v === 2 ? '#8cc7bf' : '#3ba396')));
  S3 += row3(y3 + 58, un, 'union bitset of the roster', un.map(v => v ? '#0e7a6f' : '#ffffff'));
  S3 += row3(y3 + 116, mA, 'candidate entity A — its own coverage mask, built once', mA.map(v => v ? '#0e7a6f' : '#ffffff'));
  S3 += row3(y3 + 174, mB, 'candidate entity B — its own coverage mask, built once', mB.map(v => v ? '#0e7a6f' : '#ffffff'));
  const gain = mA.map((v, i) => v && !un[i] ? 1 : 0);
  S3 += row3(y3 + 232, gain, 'A AND NOT union — the only thing a candidate can change', gain.map(v => v ? '#d97706' : '#f1f5f4'));
  S3 += svgText(x3, y3 + 290, `adequacy counts covered members per cell → cached integer, read in O(1)`, T_BODY);
  S3 += svgText(x3, y3 + 308, `candidate gain = popcount(mask AND NOT union) → ${gain.reduce((a, b) => a + b, 0)} new members here, and POPCNT does 64 at a time`, 'font-size:11.5px;font-weight:700;fill:#0b5d54');
  S3 += svgText(x3, y3 + 326, 'add: OR the mask and refcount++ · remove: refcount--, clear the bit only at 0 — nothing is recomputed', T_SUB);
  const f3 = `<svg viewBox="0 0 960 ${y3 + 344}" role="img" aria-label="bitset">${SVG_DEFS}${S3}</svg>`;

  // =============================================================== STEP 4 · the score
  const one = N7.one.cells, uni2 = N7.universe.cells;
  let S4 = svgText(40, 40, 'THE SCORE IS TWO MEANS OVER THE SAME FOUR CELLS', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  S4 += svgText(40, 62, 'same network, same radius, two rosters — this is the gap the optimizer walks', T_SUB);
  const y4 = 100, bw = 300;
  S4 += svgText(210, y4 - 10, 'share of the cell’s members covered', 'font-size:9.5px;fill:#8fa3a0');
  one.forEach((c, i) => {
    const y = y4 + i * 56;
    S4 += svgText(40, y + 12, `${c.county} × ${c.spec === 'family_medicine' ? 'family med' : 'cardiology'}`, 'font-size:10.5px;font-weight:700;fill:#0b5d54');
    S4 += `<rect x="210" y="${y}" width="${(c.frac * bw).toFixed(1)}" height="13" rx="3" fill="#b45309"/>`;
    S4 += svgText(210 + c.frac * bw + 6, y + 11, `${(c.frac * 100).toFixed(2)}%  ·  ${c.covered_members.toLocaleString()}/${c.members.toLocaleString()}`, 'font-size:9.5px;font-weight:700;fill:#8a5a2b');
    const u = uni2[i];
    S4 += `<rect x="210" y="${y + 17}" width="${(u.frac * bw).toFixed(1)}" height="13" rx="3" fill="#0e7a6f"/>`;
    S4 += svgText(210 + u.frac * bw + 6, y + 28, `${(u.frac * 100).toFixed(2)}%  ·  ${u.covered_members.toLocaleString()}/${u.members.toLocaleString()}`, 'font-size:9.5px;font-weight:700;fill:#0b5d54');
    S4 += `<line x1="${210 + bw}" y1="${y - 6}" x2="${210 + bw}" y2="${y + 34}" stroke="#eef2f1" stroke-width="1"/>`;
  });
  S4 += svgText(210, y4 + 4 * 56 + 6, 'amber = roster of one entity (Regents of Michigan: 139 providers within scope)', 'font-size:9.5px;fill:#8a5a2b');
  S4 += svgText(210, y4 + 4 * 56 + 22, 'teal  = roster of all 817 universe entities — the ceiling the search climbs toward', 'font-size:9.5px;fill:#0b5d54');
  const rx = 690, ry = 96;
  const stat = (y, label, v1, v2, note) => {
    let o = svgText(rx, y, label, 'font-size:10.5px;font-weight:700;fill:#0b5d54');
    o += svgText(rx, y + 22, v1, 'font-size:19px;font-weight:700;fill:#b45309');
    o += svgText(rx + 96, y + 22, v2, 'font-size:19px;font-weight:700;fill:#0e7a6f');
    o += svgText(rx, y + 40, note, 'font-size:9px;fill:#5c6b6a');
    return o;
  };
  S4 += svgCard(rx - 18, ry - 24, 268, 344, '#c3d2ce');
  S4 += svgText(rx, ry - 4, net.name + ', scored', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.06em');
  S4 += stat(ry + 24, 'adequacy', '70.51', '99.93', '100 × mean of the four shares above');
  S4 += stat(ry + 100, 'raw access', '9.57 mi', '1.79 mi', 'mean distance to the nearest contracted provider');
  S4 += `<text x="${rx}" y="${ry + 190}" style="font-size:10.5px;font-weight:700;fill:#0b5d54">access, graded 0–100</text>`;
  S4 += svgText(rx, ry + 210, 'the raw mile figures above are mapped between the', 'font-size:9px;fill:#5c6b6a');
  S4 += svgText(rx, ry + 224, 'network’s own norms (engine.cpp:475–505); I did not', 'font-size:9px;fill:#5c6b6a');
  S4 += svgText(rx, ry + 238, 'replay that normalization, so no value is shown here.', 'font-size:9px;fill:#8a5a2b');
  S4 += svgText(rx, ry + 262, 'weighted score', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  S4 += svgText(rx, ry + 284, '0.7 × adequacy + 0.3 × access', 'font-size:12px;font-weight:700;fill:#31423f');
  S4 += svgText(rx, ry + 302, 'weights stored on the network row', 'font-size:9px;fill:#5c6b6a');

  const cl4 = ['Washtenaw is nearly covered by one entity because it is that entity’s home county; Wayne is not.',
               'The only way Wayne moves is a provider set that actually reaches Wayne members —',
               'which is what the reach sweep enumerates, and what the union bitset prices at one instruction per 64 members.'];
  cl4.forEach((s, i) => S4 += svgText(40, y4 + 4 * 56 + 52 + i * 18, s, 'font-size:11.5px;fill:#31423f'));
  const f4 = `<svg viewBox="0 0 960 ${y4 + 4 * 56 + 104}" role="img" aria-label="score">${SVG_DEFS}${S4}</svg>`;

  // =============================================================== STEP 5 · cost
  const LMIN = Math.log10(1e5), LMAX = Math.log10(1e13), BW5 = 520, x5 = 232;
  const lb5 = v => Math.max(4, ((Math.log10(v) - LMIN) / (LMAX - LMIN)) * BW5);
  const scopes = [[net.name + ' · 4 cells', 48210000, 23552308, '2.05×'],
                  ['SE-Michigan · 24 cells', 296808270, 207354444, '1.43×'],
                  ['Michigan · 664 cells', 1965123500, 417796491, '4.70×'],
                  ['national · 25,136 cells', 2381769251160, 24387738430, '97.7×']];
  let S5 = svgText(40, 40, 'WHAT SCORING COSTS — AND WHAT THE PRUNING BUYS', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  const y5 = 92;
  [1e5, 1e7, 1e9, 1e11, 1e13].forEach(v => {
    const xx = x5 + lb5(v);
    S5 += `<line x1="${xx.toFixed(1)}" y1="${y5 - 6}" x2="${xx.toFixed(1)}" y2="${y5 + 178}" stroke="#eef2f1" stroke-width="1"/>`;
    S5 += svgText(xx - 9, y5 - 12, v.toExponential(0).replace('e+', 'e'), 'font-size:9px;fill:#8fa3a0');
  });
  scopes.forEach(([name, t, p, ratio], i) => {
    const y = y5 + i * 44;
    S5 += svgText(40, y + 16, name, 'font-size:10.5px;font-weight:700;fill:#0b5d54');
    S5 += `<rect x="${x5}" y="${y}" width="${lb5(t).toFixed(1)}" height="14" rx="3" fill="#b45309"/>`;
    S5 += svgText(x5 + lb5(t) + 6, y + 11, Math.round(t).toLocaleString(), 'font-size:9.5px;fill:#b45309;font-weight:700');
    S5 += `<rect x="${x5}" y="${y + 18}" width="${lb5(p).toFixed(1)}" height="14" rx="3" fill="#0e7a6f"/>`;
    S5 += svgText(x5 + lb5(p) + 6, y + 29, Math.round(p).toLocaleString(), 'font-size:9.5px;fill:#0b5d54;font-weight:700');
    S5 += `<text x="936" y="${y + 24}" text-anchor="end" style="font-size:13px;font-weight:700;fill:#0b5d54">${ratio}</text>`;
  });
  S5 += svgText(x5, y5 + 196, 'amber = today (haversine, trig per pair, distances stored) · teal = planned (squared chord, nothing stored)', T_SUB);
  S5 += svgText(40, y5 + 222, net.name + ' today: 12.31M member×provider scans plus 35.90M haversines spent only on max_distance —', T_BODY);
  S5 += svgText(40, y5 + 240, 'the access clamp deletes that second number outright, before any cleverness is applied.', T_BODY);
  const hot = [[net.name, 0.13e6], ['SE-Michigan', 1.64e6], ['Michigan', 4.73e6], ['national', 187e6]];
  const y6 = y5 + 276;
  S5 += svgText(40, y6 - 12, 'hot state after the build, planned layout (bytes)', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  const bar6 = (y, name, v, col) => {
    let o = svgText(40, y + 12, name, 'font-size:10px;fill:#31423f');
    o += `<rect x="${x5}" y="${y}" width="${lb5(v).toFixed(1)}" height="12" rx="3" fill="${col}"/>`;
    o += svgText(x5 + lb5(v) + 6, y + 11, v >= 1e6 ? (v / 1e6).toFixed(2) + ' MB' : (v / 1e3).toFixed(0) + ' KB', 'font-size:9px;font-weight:700;fill:#0b5d54');
    return o;
  };
  hot.forEach(([n, v], i) => S5 += bar6(y6 + i * 26, n, v, i === 0 ? '#3ba396' : '#0e7a6f'));
  S5 += svgText(x5, y6 + 118, net.name + '’s whole working set is 0.13 MB — it lives in one core’s L2.', 'font-size:11.5px;font-weight:700;fill:#0b5d54');
  S5 += svgText(x5, y6 + 136, 'Michigan needs the shared L3. Today’s Michigan is 4.50 GB and lives in RAM.', 'font-size:11.5px;font-weight:700;fill:#0b5d54');
  const f5 = `<svg viewBox="0 0 960 ${y6 + 152}" role="img" aria-label="cost">${SVG_DEFS}${S5}</svg>`;

  // =============================================================== STEP 6 · hardware
  let S6 = svgText(40, 40, 'HOW THE HARDWARE PAYS FOR IT — CACHE, SIMD, THREADS', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  const lm = Math.log10(1e4), lx = Math.log10(1e10), LW6 = 230, ebx = 190;
  const lbw = v => ((Math.log10(v) - lm) / (lx - lm)) * LW6;
  const rows6 = [['L1d  32 KB / core', 32768, '#cfe6e2'], ['L2  256 KB / core', 262144, '#8cc7bf'],
                 ['L3  9 MB shared', 9437184, '#5fb3a8'], [net.name + ' hot state', 0.13e6, '#0e7a6f'],
                 ['planned: Michigan hot state', 4.73e6, '#0e7a6f'], ['today: Michigan tables', 4.50e9, '#b45309']];
  S6 += svgText(40, 96, 'the hierarchy, to scale (log bytes)', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  [[9437184, 'L3 ceiling', '#0e7a6f'], [262144, 'L2', '#5c6b6a']].forEach(([v, lab, col]) => {
    const xx = ebx + lbw(v);
    S6 += `<line x1="${xx.toFixed(1)}" y1="104" x2="${xx.toFixed(1)}" y2="280" stroke="${col}" stroke-width="1.2" stroke-dasharray="4 4"/>`;
    S6 += svgText(xx - 22, 100, lab, `font-size:9px;font-weight:700;fill:${col}`);
  });
  rows6.forEach(([label, v, col], i) => {
    const y = 118 + i * 28;
    S6 += svgText(40, y + 11, label, 'font-size:9.5px;fill:#31423f');
    S6 += `<rect x="${ebx}" y="${y}" width="${lbw(v).toFixed(1)}" height="13" rx="3" fill="${col}"/>`;
    const txt = v >= 1e9 ? (v / 1e9).toFixed(2) + ' GB' : v >= 1e6 ? (v / 1e6).toFixed(2) + ' MB' : Math.round(v / 1e3) + ' KB';
    const near = Math.abs(ebx + lbw(v) - (ebx + lbw(9437184))) < 44 || Math.abs(ebx + lbw(v) - (ebx + lbw(262144))) < 30;
    S6 += near ? `<text x="${(ebx + lbw(v) - 8).toFixed(1)}" y="${y + 10}" text-anchor="end" style="font-size:9px;font-weight:700;fill:#ffffff">${txt}</text>`
               : svgText(ebx + lbw(v) + 6, y + 11, txt, `font-size:9px;font-weight:700;fill:${col === '#b45309' ? '#8a5a2b' : '#0b5d54'}`);
  });
  S6 += svgText(40, 300, net.name + ' fits in one core’s L2;', 'font-size:10px;font-weight:700;fill:#0b5d54');
  S6 += svgText(40, 315, 'Michigan fits in the shared L3;', 'font-size:10px;font-weight:700;fill:#0b5d54');
  S6 += svgText(40, 330, 'today’s Michigan is 477× past L3 and re-reads RAM per candidate', 'font-size:10px;font-weight:700;fill:#8a5a2b');
  const sx = 480, sy = 118;
  S6 += svgText(sx, sy - 20, 'AVX2 — 8 lanes: one chord² compare per 8 members', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  for (let i = 0; i < 8; i++) {
    S6 += `<rect x="${sx + i * 34}" y="${sy}" width="30" height="26" rx="3" fill="#0e7a6f" opacity="${(0.4 + 0.075 * i).toFixed(2)}"/>`;
    S6 += svgText(sx + i * 34 + 11, sy + 18, String(i + 1), 'font-size:9px;font-weight:700;fill:#ffffff');
  }
  S6 += svgText(sx, sy + 46, 'sin/cos precomputed once per provider and member — the pair test is a dot product', 'font-size:9.5px;fill:#31423f');
  S6 += svgText(sx, sy + 84, 'POPCNT — 64 members per instruction', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  for (let i = 0; i < 32; i++) S6 += `<rect x="${sx + i * 8.4}" y="${sy + 94}" width="7" height="14" rx="1.5" fill="${i % 3 === 0 ? '#0e7a6f' : '#e4ebe9'}" stroke="#c3d2ce" stroke-width="0.5"/>`;
  S6 += svgText(sx, sy + 130, 'union build + candidate gain, one 64-bit word at a time', 'font-size:9.5px;fill:#31423f');
  const gy = sy + 168;
  S6 += svgText(sx, gy, 'rate gates from the measured build', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  ['7.96M trig calcs/s — today, one thread', '6.96M/s clears Michigan ≤ 60 s — the prune alone is enough',
   '13.8M/s clears SE-Michigan ≤ 15 s — needs chord² + AVX2', 'S9 target ≈ 4–6× on 6 cores, SMT +10–30% (not yet measured)']
    .forEach((s, i) => S6 += svgText(sx, gy + 20 + i * 18, s, i === 3 ? 'font-size:10px;fill:#8a5a2b' : 'font-size:10px;fill:#31423f'));
  const tx = 40, ty = 380;
  S6 += svgText(tx, ty - 14, 'thread zones — today one thread; zones 1 and 2 are embarrassingly parallel', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  const zones = [['#0e7a6f', 80, 240], ['#3ba396', 330, 200], ['#8cc7bf', 540, 110]];
  for (let t = 0; t < 12; t++) {
    const y = ty + t * 13;
    S6 += svgText(tx, y + 10, `t${t + 1}`, 'font-size:8px;fill:#8fa3a0');
    zones.forEach(([col, zx, w]) => S6 += `<rect x="${zx}" y="${y}" width="${w - 4}" height="10" rx="2" fill="${col}"/>`);
  }
  zones.forEach(([col, zx], i) => S6 += `<rect x="${zx}" y="${ty + 168}" width="10" height="10" rx="2" fill="${col}"/>`
    + svgText(zx + 16, ty + 177, ['zone 1 · build sweep', 'zone 2 · candidate deltas', 'zone 3 · score reduce'][i], 'font-size:9.5px;font-weight:700;fill:#0b5d54'));
  ['partition providers; per-thread masks', 'merge by OR (adequacy) / min (access)', 'deltas are read-only on the roster',
   'reduce only the winner', '664 cells, one cache line per counter'].forEach((s, i) => S6 += svgText(680, ty + 14 + i * 16, s, 'font-size:9.5px;fill:#5c6b6a'));
  const f6 = `<svg viewBox="0 0 960 ${ty + 200}" role="img" aria-label="hardware">${SVG_DEFS}${S6}</svg>`;

  const note = `<div class="doc-note">Every coordinate, count and score on this page was computed from <code>data/roster_real.db</code> on 2026-12-01: the map panels plot real member and provider positions, the four cells and their radii are this network's own row, and the 70.51 / 99.93 adequacy pair is a numpy replay of the engine's formulas with two real rosters. The only figures that are still arithmetic are the thread multipliers in step 6 — those are S9 targets to be measured in <code>engine/bench/</code>.</div>`;
  return fig('The journey — one network, end to end', f0) + fig('Step 1 · The network being scored → its cells', f1)
       + fig('Step 2 · Inside a cell: members, providers, radius', f2) + fig('Step 3 · What "covered" means', f3)
       + fig('Step 4 · How the score is calculated', f4) + fig('Step 5 · What it costs, and what pruning buys', f5)
       + fig('Step 6 · How the hardware pays for it', f6) + note;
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
    ${svgText(686, 164, 'radius_mode build|network|specialty', T_BODY)}
    ${svgText(686, 181, 'radius_mi · radii JSON (stored values still dataset|global)', T_SUB)}
    ${svgText(686, 204, 'the row the scorer reads to scope a run', T_SUB)}
    ${svgText(686, 224, 'geography: [] = whole state(s)', T_SUB)}
    ${svgCard(340, 260, 270, 110)}
    ${svgText(356, 282, 'members  · 2,166,060', T_TITLE)}
    ${svgText(356, 302, 'id · state · county · lat · lon', T_BODY)}
    ${svgText(356, 324, 'QHP sample · 51 states · 3,142 counties', T_SUB)}
    ${svgCard(670, 300, 260, 120)}
    ${svgText(686, 322, 'cells  · 25,136', T_TITLE)}
    ${svgText(686, 342, 'state+county+specialty PK', T_BODY)}
    ${svgText(686, 359, 'radius_mi = the build radius', T_BODY)}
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

// Topbar status: what the app is doing right now (was a scope badge).
const ACTION_LABELS = {
  '/api/add': 'adding to roster',
  '/api/remove': 'removing from roster',
  '/api/set_aside': 'setting aside',
  '/api/clear': 'clearing roster',
  '/api/reset_aside': 'restoring set-asides',
  '/api/set_weights': 'updating weights',
  '/api/optimize': 'running optimization',
  '/api/save_network': 'saving network',
  '/api/delete_network': 'deleting network',
  '/api/network_membership': 'updating network membership',
  '/api/network_rescore': 'scoring network',
  '/api/add_roster': 'contracting entity',
  '/api/remove_roster': 'un-contracting entity',
  '/api/set_lobs': 'saving LOBs',
  '/api/set_geography': 'switching geography',
  '/api/set_selection': 'applying selection',
};
let pendingAction = null;

async function api(path, body) {
  pendingAction = ACTION_LABELS[path] || null;
  if (pendingAction) paintStatus('');
  try {
    const res = await fetch(path, { method: 'POST', headers: {'Content-Type': 'application/json'}, body: body ? JSON.stringify(body) : '{}' });
    return res.json();
  } finally {
    pendingAction = null;
    paintStatus(state.log || '');
  }
}

function rowMap() {
  const m = {};
  for (const r of state.rows || []) m[r.entity] = r;
  return m;
}

function statusText() {
  const e = state.engine || {};
  const secs = Math.max(0, Math.round(e.seconds || 0));
  if (e.state === 'error') return ['err', 'scoring error', String(e.error || '').slice(0, 90)];
  if (pendingAction && e.state === 'building') return ['busy', pendingAction, `building scoring engine · ${secs}s`];
  if (pendingAction) return ['busy', pendingAction, ''];
  if (e.state === 'building') return ['busy', 'building scoring engine', `${secs}s · scores show — until ready`];
  if (e.state === 'ready') return ['ok', 'ready', `${e.cells || 0} cells scored`];
  if (e.state === 'waiting') return ['ok', 'ready', e.reason || 'no scoring scope yet'];
  return ['ok', 'ready', ''];
}

function paintStatus(log) {
  const el = document.getElementById('app-status');
  if (!el) return;
  const [cls, head, sub] = statusText();
  el.className = 'status ' + cls;
  el.innerHTML = `<span class="dot"></span><b>${esc(head)}</b>`
    + (sub ? `<span class="muted">${esc(sub)}</span>` : '')
    + (log ? `<span class="muted logline" title="${esc(log)}">${esc(log)}</span>` : '');
}

function loadNetworkSummary() {
  return fetch('/api/networks').then(r => r.json()).then(data => {
    state.networks = data.networks || [];
    paintStatus(state.log);
  }).catch(() => {});
}

function paintScopeRail() {
  const host = document.getElementById('scope-rail-lines');
  if (!host) return;
  const sel = state.selection || {};
  const lines = [
    ['geography', (state.scope && state.scope.label) || '—'],
    ['counties', (sel.counties || []).length ? sel.counties.join(', ') : 'all in scope'],
    ['specialties', (sel.specialties || []).length ? sel.specialties.join(', ') : 'all'],
    ['cells · members', `${state.cells || 0} · ${(state.members || 0).toLocaleString()}`],
    ['scoring engine', engineLabel()],
  ];
  host.innerHTML = lines.map(([k, v]) =>
    `<div class="line"><span class="muted">${esc(k)}</span><b>${esc(v)}</b></div>`).join('');
}

function render() {
  const strip = document.getElementById('opt-strip');
  if (strip) {
    const cells = [
      [pct(state.score), 'weighted score — live scope'],
      [pct(state.access), 'adequacy — members within threshold distance'],
      [pct(state.distance), 'access — travel-distance score'],
      [(state.roster || []).length, `entities on roster · ${(state.aside || []).length} set aside`],
      [(state.providers || 0).toLocaleString(), `provider rows · ${(state.members || 0).toLocaleString()} members`],
    ];
    strip.innerHTML = cells.map(([v, k]) =>
      `<div class="s"><div class="v">${v}</div><div class="k">${esc(k)}</div></div>`).join('');
  }
  paintScopeRail();
  renderObjectivePanel();
  renderPayerRoster();
  renderUniverse();

  paintStatus(state.log);
  renderRoster();
  renderAside();
  renderPlan();
  if (poolRendered) renderPool();
  fetchUniverse(false);
}

function renderPayerRoster() {
  const rollup = state.payer_rollup || { entities: 0, providers: 0, lob_counts: {}, networks: {} };
  const rows = state.payer_roster || [];

  const count = document.getElementById('payer-count');
  if (count) count.textContent = `(${rows.length})`;

  const strip = document.getElementById('payer-strip');
  if (strip) {
    const nets = rollup.networks || { networks: 0, counties: 0, members: 0, states: [] };
    const inNet = rows.filter(r => (r.networks_here || []).length).length;
    const cells = [
      [rows.length, 'entities contracted'],
      [(rollup.providers || 0).toLocaleString(), 'providers contracted'],
      [inNet, 'of them inside a network'],
      [(nets.members || 0).toLocaleString(), 'members in network geographies'],
      [`${(rollup.networks || {}).counties || 0} <small>${((rollup.networks || {}).states || []).join(', ')}</small>`,
       'counties · states in scope'],
    ];
    strip.innerHTML = cells.map(([v, k]) =>
      `<div class="s"><div class="v">${v}</div><div class="k">${esc(k)}</div></div>`).join('');
  }

  const rail = document.getElementById('roster-rail');
  if (rail) {
    const byNet = {};
    for (const r of rows) {
      for (const h of (r.networks_here || [])) {
        const b = byNet[h.name] || { entities: 0, serv: 0, served: 0, tot: 0, scored: true };
        b.entities += 1;
        b.serv += (h.servicing || 0); b.served += (h.served || 0);
        b.tot = Math.max(b.tot, h.members_total || 0);
        if (!h.scored) b.scored = false;
        byNet[h.name] = b;
      }
    }
    const names = Object.keys(byNet).sort();
    const lines = names.map(nm => `<div class="line"><span class="muted">${esc(nm)}</span>` +
      `<b>${byNet[nm].serv.toLocaleString()} <span class="muted">servicing · ` +
      `${byNet[nm].served.toLocaleString()} of ${byNet[nm].tot.toLocaleString()} members` +
      `${byNet[nm].scored ? '' : ' · not scored'}</span></b></div>`).join('');
    rail.innerHTML = `<div class="panel"><h3>Servicing by network</h3>` +
      (lines || '<p class="hint">No contracted entity belongs to a network yet.</p>') +
      `<p class="hint"><strong>Servicing</strong> = records inside that network's geography and specialties ` +
      `within its radius of at least one member. <strong>Members</strong> = distinct members reached, the ` +
      `number that exposes a gap. <button class="small ghost" id="rail-open-networks">Open Networks</button></p></div>` +
      `<div class="panel"><h3>LOB mix</h3><div class="lines">` +
      (Object.entries(rollup.lob_counts || {}).map(([k, v]) =>
        `<div class="line"><span class="muted">${esc(k)}</span><b>${v}</b></div>`).join('') ||
        '<p class="hint">no LOB tags</p>') + '</div></div>';
    const openNet = document.getElementById('rail-open-networks');
    if (openNet) openNet.addEventListener('click', () => {
      const nav = document.querySelector('.nav-item[data-view="networks"]');
      if (nav) nav.click();
    });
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
    const rosterLower = (state.roster || []).map(x => String(x).toLowerCase());
    const inView = rosterLower.includes(String(r.entity).toLowerCase());
    const tr = document.createElement('tr');
    const shortName = String(r.entity).split(' (Organization-')[0];
    const netsHere = r.networks_here || [];
    const scopeNets = (r.scope_networks || []).filter(s => !netsHere.some(h => h.id === s.id));
    const badges = netsHere.map(h =>
      `<span class="lob-badge" title="${esc(h.name)}: this entity is a member">${esc(h.name)}</span>`);
    badges.push(...scopeNets.map(s =>
      `<span class="lob-badge reach" title="${esc(s.name)}: its geography and specialties reach ${s.rows} of this entity's records, but the entity is not in this network">${esc(s.name)}?</span>`));
    const netCell = badges.length ? badges.join(' ') : '<span class="muted">no network</span>';
    const servTip = netsHere.map(h => `${h.name}: ` + (h.scored
      ? `${h.servicing} servicing providers` : 'in this network but not scored yet')).join(' · ')
      || 'not a member of any network';
    const servCell = netsHere.length
      ? `${(r.servicing_providers || 0).toLocaleString()}<span class="muted"> of ${r.providers.toLocaleString()}</span>`
      : '<span class="muted">—</span>';
    const memCell = netsHere.length
      ? `${(r.members_served || 0).toLocaleString()}${r.union_exact ? '' : '<span class="muted"> ~</span>'}`
      : '<span class="muted">—</span>';
    const memTip = (netsHere.length
      ? `${(r.members_served || 0).toLocaleString()} of ${(r.members_total || 0).toLocaleString()} network members — `
        + netsHere.map(h => `${h.name}: ` + (Object.entries(h.cells || {})
      .map(([k, v]) => `${k.replace('|', ' ')} ${v[0]}/${v[1]}`).join(' · ') || 'no cells scored')).join(' | ')
      : 'not a member of any network');
    tr.innerHTML = `
      <td class="nm" title="${esc(r.entity)}"><strong>${esc(shortName)}</strong>${inView ? ' <span class="muted">· in live roster</span>' : ''}</td>
      <td>${lobCell}</td>
      <td class="num" title="${esc(servTip)}">${servCell}</td>
      <td class="num" title="${esc(memTip)}">${memCell}</td>
      <td><span class="cnt" title="${esc((r.specialties || []).join(' · '))}">${(r.specialties || []).length}</span></td>
      <td><span class="cnt" title="${esc((r.counties || []).map(c => c.charAt(0).toUpperCase() + c.slice(1)).join(' · '))}">${(r.counties || []).length}</span></td>
      <td>${netCell}</td>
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

  const strip = document.getElementById('universe-strip');
  if (strip) {
    const off = state.universe_offset || 0;
    const cells = [
      [(rollup.entities || 0).toLocaleString(), 'entities available nationwide'],
      [(rollup.providers || 0).toLocaleString(), 'provider records nationwide'],
      [`<span class="cnt" title="${esc((rollup.specialties || []).join(' · '))}">${(rollup.specialties || []).length}</span>`, 'specialties in the data'],
      [total ? `${(off + 1).toLocaleString()}–${(off + rows.length).toLocaleString()}` : '—',
       `of ${total.toLocaleString()} · any geography`],
    ];
    strip.innerHTML = cells.map(([v, k]) =>
      `<div class="s"><div class="v">${v}</div><div class="k">${esc(k)}</div></div>`).join('');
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
    const shortName = String(r.entity).split(' (Organization-')[0];
    const coList = (r.counties || []).map(c => c.charAt(0).toUpperCase() + c.slice(1));
    const more = (r.county_total || 0) > coList.length ? ` (+${r.county_total - coList.length} more)` : '';
    tr.innerHTML = `
      <td class="nm" title="${esc(r.entity)}"><strong>${esc(shortName)}</strong>${r.out_of_scope ? ' <span class="muted">· outside scored geography</span>' : ''}</td>
      <td class="num">${r.providers.toLocaleString()}</td>
      <td><span class="cnt" title="${esc((r.specialties || []).join(' · '))}">${(r.specialties || []).length}</span></td>
      <td><span class="cnt" title="${esc(coList.join(' · '))}${more}">${(r.county_total || coList.length)}</span></td>
      <td><span class="cnt" title="${esc((r.states || []).join(' · '))}">${(r.states || []).length}</span></td>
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
  p.set('sort', state.universe_sort || 'providers');
  if (state.universe_in_scope) p.set('in_scope', '1');
  return fetch('/api/universe?' + p.toString()).then(r => r.json()).then(data => {
    state.universe_rows = data.rows || [];
    state.universe_total = data.total || 0;
    state.universe_rollup = data.rollup || state.universe_rollup;
    renderUniverse();
  }).catch(() => {});
}

function renderRoster() {
  const tbody = document.getElementById('roster-rows');
  if (!tbody) return;                       // Optimization section is under construction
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
  if (!tbody) return;                       // Optimization section is under construction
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
      <td class="row-actions">
        <button class="small" data-e="${esc(e)}">Add back</button>
      </td>`;
    tr.querySelectorAll('button').forEach(b => b.addEventListener('click', () => addBack(b.dataset.e)));
    tbody.appendChild(tr);
  }
}

function renderPlan() {
  const hint = document.getElementById('plan-hint');
  if (!hint) return;                        // Optimization section is under construction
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


let poolRendered = false;

function renderPool() {
  poolRendered = true;
  const tbody = document.getElementById('pool-rows');
  if (!tbody) return;                       // Optimization section is under construction
  const count = document.getElementById('pool-count');
  const roster = state.roster || [];
  const aside = state.aside || [];
  const rows = (state.rows || []).filter(r => !roster.includes(r.entity));
  const totalEnt = (state.universe_rollup && state.universe_rollup.entities) || 0;
  count.textContent = rows.length < totalEnt
    ? `(top ${rows.length} by provider count · ${totalEnt.toLocaleString()} entities total — search on the Healthcare Universe page)`
    : `(${rows.length})`;
  tbody.innerHTML = '';
  for (const row of rows) {
    const isAside = aside.includes(row.entity);
    const badge = isAside ? '<span class="aside-tag">set aside</span>' : '';
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td>${badge}<strong>${esc(row.entity)}</strong></td>
      <td>${row.providers}</td>
      <td>${esc(row.specialties.join(' · '))}</td>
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

// ── scoring engine readiness ──
// The engine is built in a server-side worker thread, so the page renders from
// the database immediately and score-dependent fields show "—" until it reports
// ready. This poller re-fetches state exactly once when that happens.
let engineTimer = null;
function engineLabel() {
  const e = state.engine;
  if (!e) return 'unknown';
  if (e.state === 'ready') return `ready · ${e.seconds}s build · ${e.cells || 0} cells`;
  if (e.state === 'error') return `FAILED: ${e.error || 'see server log'}`;
  if (e.state === 'waiting') return `waiting — ${e.reason || 'no scope yet'}`;
  if (e.state === 'idle') return 'idle — starts on the first score/optimize action';
  return `building… ${Math.round(e.seconds || 0)}s`;
}
async function replayPending() {
  // Re-run the scoring action that the 503 deferred, exactly once.
  const r = state.pendingRetry;
  if (!r) return;
  state.pendingRetry = null;
  const data = await api(r.path, r.body);
  if (data && data.error) { applyState(data); return; }
  applyState(data);
  schedulePlan();
}
function watchEngine() {
  const e = state.engine;
  if (!e || e.state === 'error' || e.state === 'idle' || e.state === 'waiting') {
    if (engineTimer) { clearTimeout(engineTimer); engineTimer = null; }
    return;
  }
  if (e.state === 'ready') {
    if (engineTimer) { clearTimeout(engineTimer); engineTimer = null; }
    replayPending();
    return;
  }
  if (engineTimer) return;
  engineTimer = setTimeout(() => { engineTimer = null; refresh(); }, 3000);
}

function applyState(data) {
  // Error payloads (notably 503 engine_not_ready from scoring actions) carry no
  // state fields — merging them would blank every column, so surface the
  // message and keep the current view.
  if (data && data.error) {
    state.log = data.message || data.error;
    state.engine = data.engine || state.engine || null;
    if (data.retry) state.pendingRetry = data.retry;
    watchEngine();
    render();
    return;
  }
  state.scope = data.scope || null;
  state.scopes = data.scopes || state.scopes || [];
  state.selection = data.selection || null;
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
  state.members = data.members;
  state.cells = data.cells;
  state.rows = data.rows;
  state.engine = data.engine || state.engine || null;
  watchEngine();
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
  if (!host) return;                        // Optimization section is under construction
  const columns = Object.keys(state.weights || {});
  const maxFor = key => Math.max(0, Math.min(0.95, 0.95 - othersSum(key)));

  let html = '';
  // distance row
  const d = state.distance_weight || 0;
  const dOn = d > 0;
  html += `<div class="obj-row ${dOn ? '' : 'off'}" data-key="distance">
    <span class="obj-label" title="Nearest-provider travel distance — graded, not a pass/fail radius test"><input type="checkbox" id="obj-dist-toggle" ${dOn ? 'checked' : ''}> Access</span>
    <input type="range" id="obj-dist-slider" min="0" max="${maxFor('distance').toFixed(2)}" step="0.05" value="${d}">
    <span class="obj-val" id="obj-dist-val">${Math.round(d * 100)}%</span>
  </div>`;
  const active = columns.filter(c => (state.weights[c] || 0) > 0);
  const inactive = columns.filter(c => (state.weights[c] || 0) <= 0);
  for (const col of active) {
    const w = state.weights[col];
    const label = col.charAt(0).toUpperCase() + col.slice(1);
    html += `<div class="obj-row" data-key="${esc(col)}">
      <span class="obj-label"><input type="checkbox" id="obj-col-${esc(col)}-toggle" checked> ${esc(label)}</span>
      <input type="range" id="obj-col-${esc(col)}-slider" min="0" max="${maxFor(col).toFixed(2)}" step="0.05" value="${w}">
      <span class="obj-val" id="obj-col-${esc(col)}-val">${Math.round(w * 100)}%</span>
    </div>`;
  }
  if (inactive.length) {
    html += `<div class="obj-off-line">not weighted: ` + inactive.map(c =>
      `<button class="small ghost" data-enable="${esc(c)}" title="Add this to the objective at 10%">${esc(c)}</button>`).join('') + `</div>`;
  }
  html += `<div class="obj-row readonly" data-key="adequacy-remainder">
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

  host.querySelectorAll('button[data-enable]').forEach(b =>
    b.addEventListener('click', () => applyObjective(b.dataset.enable, 0.1)));

  for (const col of active) {
    const toggle = document.getElementById(`obj-col-${col}-toggle`);
    const slider = document.getElementById(`obj-col-${col}-slider`);
    toggle.addEventListener('change', () => {
      if (toggle.checked) applyObjective(col, Math.max(0.05, parseFloat(slider.value) || 0.15));
      else applyObjective(col, 0);
    });
    slider.addEventListener('change', () => applyObjective(col, parseFloat(slider.value) || 0));
  }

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

// Auto-preview hook: kept as a no-op while optimization is disabled.
function schedulePlan(delay = 700) {
  // Optimization is not enabled yet, so no add / remove / set-aside may start an
  // optimizer run behind the scenes (the server also answers 409
  // optimization_disabled for /api/optimize). To bring the live preview back:
  //   if (planTimer) clearTimeout(planTimer);
  //   planTimer = setTimeout(() => { planTimer = null; refreshPlan(); }, delay);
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
  if (!document.getElementById('optimize-btn')) return;   // section under construction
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

document.getElementById('optimize-btn')?.addEventListener('click', optimize);
// The Optimization section is under construction: its buttons are not in the page,
// so their wiring is removed rather than left to throw on a missing element.
// It lives at commit dab823e — git show dab823e:src/roster_optimizer/web_app.py
// Clear roster / Undo all set-asides were here.

document.getElementById('uni-apply').addEventListener('click', () => {
  state.universe_q = (document.getElementById('uni-q').value || '').trim();
  state.universe_state = document.getElementById('uni-state').value;
  state.universe_specialty = document.getElementById('uni-specialty').value;
  state.universe_sort = document.getElementById('uni-sort').value;
  // The "in scored geography" toggle belongs to the Optimization section; it is
  // absent while that section is under construction (guarded so it works again
  // the moment the markup is restored).
  const inscopeEl = document.getElementById('uni-inscope');
  state.universe_in_scope = inscopeEl ? inscopeEl.checked : false;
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
let uniDebounce = null;
(function wireOptTabs() {
  const tabs = document.getElementById('opt-tabs');
  if (!tabs) return;
  tabs.querySelectorAll('button').forEach(btn => btn.addEventListener('click', () => {
    tabs.querySelectorAll('button').forEach(b => b.classList.toggle('on', b === btn));
    for (const id of ['plan', 'roster', 'aside', 'pool']) {
      const pane = document.getElementById('tab-' + id);
      if (pane) pane.style.display = (id === btn.dataset.tab) ? '' : 'none';
    }
    if (btn.dataset.tab === 'pool' && !poolRendered) renderPool();
  }));
})();

document.getElementById('uni-q').addEventListener('input', () => {
  clearTimeout(uniDebounce);
  uniDebounce = setTimeout(() => {
    state.universe_q = (document.getElementById('uni-q').value || '').trim();
    fetchUniverse(true);
  }, 350);
});
document.getElementById('uni-q').addEventListener('keydown', e => { if (e.key === 'Enter') document.getElementById('uni-apply').click(); });
document.getElementById('uni-sort').addEventListener('change', () => {
  state.universe_sort = document.getElementById('uni-sort').value;
  fetchUniverse(true);
});
const inscopeToggle = document.getElementById('uni-inscope');
if (inscopeToggle) inscopeToggle.addEventListener('change', () => {
  state.universe_in_scope = inscopeToggle.checked;
  fetchUniverse(true);
});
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
    if (!nets.length) { summary.innerHTML = ''; }
    else {
      const states = [...new Set(nets.flatMap(x => (x.states && x.states.length) ? x.states : [x.state]))].sort();
      const scored = nets.filter(x => x.score).length;
      const specs = [...new Set(nets.flatMap(x => x.specialties || []))].sort();
      const anyOpenSpec = nets.some(x => !(x.specialties && x.specialties.length));
      const reach = nets.reduce((t, x) => t + Number((x.overlap || {}).providers_here || 0), 0);
      const cells = [
        [nets.length, 'networks defined'],
        [scored, `scored · ${nets.length - scored} waiting for entities`],
        [`<span class="cnt" title="${esc(states.join(' · '))}">${states.length}</span>`, 'states in the suite'],
        [anyOpenSpec ? 'all' : `<span class="cnt" title="${esc(specs.join(' · '))}">${specs.length}</span>`,
         'specialties across the suite'],
        [reach.toLocaleString(), 'roster providers within their geographies'],
      ];
      summary.innerHTML = `<div class="strip">` + cells.map(([v, k]) =>
        `<div class="s"><div class="v">${v}</div><div class="k">${esc(k)}</div></div>`).join('') +
        `</div><p class="hint">Each card below is the whole definition — geography, specialties, LOBs, the radius rule in force, the objective, and the score stored for it.</p>`;
    }
  }
  paintStatus(state.log);
  for (const n of nets) {
    const card = document.createElement('div');
    card.className = 'net-card';
    card.classList.toggle('unscored', !n.score);
    const geoBits = Object.entries(n.geo || {}).map(([st, cos]) =>
      cos && cos.length ? `${st} · ${cos.length} counties (${cos.map(c => c).join(', ')})` : `${st} · all counties`);
    const r = n.radius || {};
    const w = n.weights || {};
    const adeq = w.adequacy != null ? w.adequacy : '—';
    const acc = w.access != null ? w.access : (w.distance != null ? w.distance : '—');
    const defBits = [
      geoBits.join(' · ') || 'no geography yet',
      (n.specialties && n.specialties.length) ? `${n.specialties.length} specialties` : 'all specialties',
      (n.lobs && n.lobs.length) ? n.lobs.join(', ') : 'all LOBs',
      r.short ? `${r.short} — ${r.text}` : 'radius rule not set',
    ];
    const ov = n.overlap || {};
    card.innerHTML = `
      <div class="net-card-head"><strong>${esc(n.name)}</strong>
        <span class="muted" style="font-size:11px" title="Suite weight — how much this network counts when its score is combined with the other networks. Not the adequacy / access objective.">suite weight ×${n.suite_weight}</span>
        <span class="row-actions">
          <button class="small ghost" data-edit="${n.id}">Edit</button>
          <button class="small ghost" data-del="${n.id}">Delete</button>
        </span></div>
      <div class="defline">${esc(defBits.join(' · '))} · <span class="cnt" title="This network's own objective weights. There is no suite-wide objective: each network carries its own adequacy / access balance.">objective: adequacy ${adeq} / access ${acc}</span></div>
      <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:4px">
        <button class="small" data-detail="${n.id}" title="Entities contracted into this network. The people they cover are members, counted separately.">Entities in network (${n.entity_count || 0})</button>
        <span class="muted" style="font-size:11.5px">${Number(ov.providers_here || 0).toLocaleString()} providers within scope of the payer roster here · ${ov.entities || 0} ${(ov.entities || 0) === 1 ? 'entity reaches' : 'entities reach'} it (of ${Number(ov.providers_total || 0).toLocaleString()} contracted)</span>
      </div>
      ${n.score
        ? `<div class="scoreline"><span>adequacy <b>${n.score.adequacy}</b></span>` +
          `<span>access <b>${n.score.access}</b></span>` +
          `<span>weighted <b>${n.score.weighted}</b></span>` +
          `<span class="muted">scored ${esc(n.score.scored_at)} · ${esc(n.radius_text || '')}</span>` +
          (n.score && n.score.stale ? '<span class="lob-badge" style="background:#b45309;color:#fff">stored score is out of date — ' + esc((n.score.stale_reasons || ['something scored has since changed']).join(' · ')) + '</span>' : '') +
          `</div>`
        : '<div class="scoreline"><span class="muted">not scored — add entities, then score this network</span></div>'}
      <div class="net-detail" id="net-detail-${n.id}" style="display:none"></div>`;
    const eb = card.querySelector('[data-edit]');
    eb.addEventListener('click', () => openNetEditor(n));
    const dt = card.querySelector('[data-detail]');
    dt.addEventListener('click', () => toggleNetDetail(n.id));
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

// ---- network membership: entities contracted INTO one network + its stored score ----
function paintNetDetail(id, box, data) {
  const net = data.network, r = data.radius, sc = data.scope_counts || {};
  const lobText = (net.lobs && net.lobs.length) ? ' (LOB: ' + net.lobs.join(', ') + ')' : ' (any LOB)';
  const zero = '<span class="lob-badge" style="background:#b45309;color:#fff">0 providers within scope</span>';
  const inScope = n2 => n2 === 1 ? '1 specialty' : n2 + ' specialties';
  const mine = data.entities.map(e => `<tr>
      <td>${esc(e.name)}</td>
      <td>${(e.lobs && e.lobs.length) ? esc(e.lobs.join(', ')) : '—'}</td>
      <td>${e.rows_in_scope ? '<strong>' + e.rows_in_scope + '</strong> providers within scope · ' + inScope(e.specialties_in_scope) : zero}</td>
      <td><button class="small ghost" data-netrm="${id}|${e.entity_id}">Remove</button></td></tr>`).join('');
  const cand = data.candidates.map(c => `<tr>
      <td>${esc(c.name)}</td>
      <td>${c.rows_in_scope ? '<strong>' + c.rows_in_scope + '</strong> providers within scope' : zero}</td>
      <td><button class="small" data-netadd="${id}|${c.entity_id}">+ Add</button></td></tr>`).join('');
  const score = data.score;
  const scoreHtml = score
    ? `<table class="payer-table" style="font-size:12px;margin-top:10px">
        <thead><tr><th title="stored score: recomputed only when you ask or when membership changes">Scored (stored)</th>
          <th>Adequacy</th><th>Access</th><th>Weighted</th><th>Cells</th>
          <th title="people living in the cells this network covers — the population adequacy and access are computed over">Members (people)</th>
          <th title="provider records inside the geography and specialties this network covers">Providers within scope</th>
          <th title="entities contracted into this network">Entities in network</th></tr></thead>
        <tbody><tr><td>${esc(score.scored_at)}${score.stale ? ' · ' + esc((score.stale_reasons || ['changed since scoring']).join(' · ')) : ''}</td>
          <td><strong>${score.adequacy}</strong></td><td><strong>${score.access}</strong></td>
          <td><strong>${score.weighted}</strong></td><td>${score.cells}</td>
          <td>${Number(score.members).toLocaleString()}</td><td>${Number(score.provider_rows).toLocaleString()}</td>
          <td>${score.entities}</td></tr></tbody></table>`
    : '<div class="muted" style="font-size:11.5px;margin-top:8px">No stored score yet — score this network to compute adequacy / access for exactly these entities.</div>';
  box.innerHTML = `
    <div style="display:flex;gap:18px;flex-wrap:wrap;margin-top:8px">
      <div style="flex:1.25;min-width:330px">
        <div class="panel-title" style="font-size:12px">Contracted into this network
          <span class="muted">(${data.entities.length})</span></div>
        <table class="payer-table" style="font-size:12px"><thead><tr><th>Entity</th><th>LOB</th>
          <th title="provider records this entity has inside the geography and specialties this network covers">Providers within scope <span class="muted">(geography and specialty)</span></th><th></th></tr></thead>
          <tbody>${mine || '<tr><td colspan="4" class="muted">Nothing contracted into this network yet.</td></tr>'}</tbody></table>
      </div>
      <div style="flex:1;min-width:300px">
        <div class="panel-title" style="font-size:12px">Add from the contracted roster${esc(lobText)}</div>
        <table class="payer-table" style="font-size:12px"><thead><tr><th>Roster entity</th><th>Providers within scope</th><th></th></tr></thead>
          <tbody>${cand || '<tr><td colspan="3" class="muted">No roster entity matches these LOBs.</td></tr>'}</tbody></table>
      </div>
    </div>
    <div class="muted" style="font-size:11.5px;margin-top:8px">Radius in force: <strong>${esc(r.short)}</strong> — ${esc(r.text)}
      · scope: ${sc.cells || 0} cells · ${Number(sc.members || 0).toLocaleString()} members (people)</div>
    ${scoreHtml}
    <div style="margin-top:8px"><button class="btn" data-netrescore="${id}">Score this network now</button>
      <span class="muted" id="net-score-state-${id}" style="font-size:11.5px"></span></div>`;
  box.querySelectorAll('[data-netadd]').forEach(b => b.addEventListener(
    'click', () => netMembership(id, b.dataset.netadd.split('|')[1], true)));
  box.querySelectorAll('[data-netrm]').forEach(b => b.addEventListener(
    'click', () => netMembership(id, b.dataset.netrm.split('|')[1], false)));
  const rb = box.querySelector('[data-netrescore]');
  if (rb) rb.addEventListener('click', () => netRescore(id));
}

function openNetDetailPanel(id, detail) {
  const box = document.getElementById('net-detail-' + id);
  if (!box || !detail) return;
  box.style.display = 'block';
  paintNetDetail(id, box, detail);
}

async function renderNetDetail(id) {
  const box = document.getElementById('net-detail-' + id);
  if (!box) return;
  box.innerHTML = '<div class="muted" style="font-size:11.5px">loading network membership…</div>';
  const res = await fetch('/api/network_detail?id=' + encodeURIComponent(id));
  const data = await res.json();
  if (data.error) { box.innerHTML = `<div class="muted">${esc(data.error)}</div>`; return; }
  paintNetDetail(id, box, data);
}

async function toggleNetDetail(id) {
  const box = document.getElementById('net-detail-' + id);
  if (!box) return;
  if (box.style.display === 'none') { box.style.display = 'block'; await renderNetDetail(id); }
  else { box.style.display = 'none'; }
}

async function refreshNetworkList() {
  const res = await fetch('/api/networks');
  const list = await res.json();
  state.networks = list.networks || state.networks;
  renderNetworks();
}

async function netMembership(id, entityId, add) {
  const data = await api('/api/network_membership', { id: id, entity: entityId, add: add });
  if (data.error) { alert(data.error); return; }
  state.log = data.message || state.log;
  await refreshNetworkList();
  openNetDetailPanel(id, data.detail);
}

async function netRescore(id) {
  const st = document.getElementById('net-score-state-' + id);
  if (st) st.textContent = 'scoring this network…';
  const data = await api('/api/network_rescore', { id: id });
  const r = data.result || {};
  if (data.error || r.error) {
    if (st) st.textContent = 'failed: ' + (data.error || r.error);
    return;
  }
  if (st) st.textContent = `scored in ${r.elapsed}s — adequacy ${r.adequacy} · access ${r.access} · weighted ${r.weighted}`;
  await refreshNetworkList();
  openNetDetailPanel(id, data.detail);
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


# The Optimization section — live-roster scoring, candidate lists, set-asides and
# the plan — is under construction (owner decision). Its markup and wiring live at
# commit dab823e (git show dab823e:src/roster_optimizer/web_app.py); restore that
# view and flip this flag to bring the section back in one move.
OPTIMIZATION_SECTION = False

# Scoring actions that mutate the in-process engine: they wait for it (503 with the
# request echoed back for one automatic replay). While the section is under
# construction every one of these is refused, so the gate stays dormant.
ENGINE_ACTIONS = frozenset({
    "/api/add", "/api/remove", "/api/set_aside", "/api/clear",
    "/api/reset_aside", "/api/set_weights",
})

# Endpoints refused while the section is under construction, so an old cached page
# or a scripted client cannot drive it. Contracting (Roster page) and network
# scoring (Networks page) are separate paths and stay open. /api/optimize has its
# own guard inside its handler.
CONSTRUCTION_PATHS = ENGINE_ACTIONS if not OPTIMIZATION_SECTION else frozenset()

# Element ids that only exist when the Optimization section is in the page: its
# score strip, tabs, objectives rail, working roster, set-asides, candidate pool
# and plan table, plus the Universe "in scored geography" checkbox, which scores
# nothing without the section. The client guards every lookup of these, so their
# absence is safe; tests/test_markup_structure.py asserts this is *exactly* the set
# the page lacks while the flag is False, so restoring markup has to update this
# list (or flip the flag) instead of silently widening what JS may reach for.
SHELVED_IDS = frozenset({
    "opt-strip", "opt-tabs", "optimize-btn", "optimizing", "objective-rows",
    "scope-rail-lines", "roster-table", "roster-rows", "roster-empty",
    "roster-count", "aside-table", "aside-rows", "aside-empty", "aside-count",
    "pool-count", "pool-rows", "plan-table", "plan-rows", "plan-count",
    "plan-hint", "plan-final", "plan-updating", "uni-inscope",
})

# Id prefixes built at runtime (getElementById('tab-' + name)) that only resolve
# inside the Optimization view: its Plan / On roster / Set asides / Candidates panes.
SHELVED_PREFIXES = frozenset({"tab-"})


class _State:
    """In-process app state (single-threaded via a lock)."""

    def __init__(self, pool, members, thresholds, weights=None, initial_roster=None, distance_weight=0.0, scope=None, selection=None, options=None, payer_roster=None, db_path=None,
                 initial_entities=None, initial_asides=None):
        self.scope = scope
        self.db_path = db_path
        self._nat_rollup = None
        self._waiting_reason: str | None = None
        self._member_census: dict[tuple[str, str], int] | None = None
        self._payer_roster = payer_roster if payer_roster is not None else pd.DataFrame()
        self.scope_info = None
        if scope:
            self.scope_info = {"id": scope["id"], "label": scope["label"], "description": scope["description"], "enabled": scope["enabled"]}
        self.selection = selection
        if options is not None:
            self._county_options, self._specialty_options = options
        elif pool is not None:
            self._county_options, self._specialty_options = selection_options(thresholds, pool, members)
        else:
            # No frames at boot: the dropdowns fall back to the SQL roll-up
            # (see state_json's selection_* fields).
            self._county_options, self._specialty_options = [], []
        # The engine's data window (pool/members/thresholds) is NOT loaded at
        # startup — it is built for a scope when scoring is first triggered.
        # Nothing the UI lists depends on it, so it stays None until then.
        self.pool = pool.copy() if pool is not None else None
        if self.pool is not None:
            self.pool["entity"] = self.pool["entity"].astype(str).str.lower()
        self.members = members
        self.thresholds = thresholds or {}
        self.weights = dict(weights or {})
        self.distance_weight = float(distance_weight)

        # The engine is a scoring accelerator, not a data store: booting the app
        # must not wait for it (its build is 7-50 s and it used to block
        # serve_forever, so the UI was unreachable while it ran). It is not built
        # at all until a scoring action asks for it (see ensure_engine()); every
        # score-dependent field reports null until it is ready.
        self.engine = None
        self.engine_error: str | None = None
        self._engine_lock = threading.Lock()
        self._engine_started: float | None = None      # set when a build is asked for
        self._engine_ready_at: float | None = None
        self._engine_thread: threading.Thread | None = None
        self._initial_entities = (list(dict.fromkeys(initial_entities)) if initial_entities is not None
                                  else (list(dict.fromkeys(initial_roster["entity"].astype(str).str.lower()))
                                        if initial_roster is not None and len(initial_roster) > 0 else []))
        self._initial_asides = list(dict.fromkeys(initial_asides)) if initial_asides is not None else []
        if not self._initial_entities and pool is None and db_path is not None:
            # Contracted roster rows are durable data. With no frames loaded at boot
            # the working roster is seeded straight from the roster table, so what
            # you contracted in an earlier session is still on the roster now.
            conn = sqlite3.connect(str(db_path))
            try:
                self._initial_entities = [str(r[0]) for r in conn.execute(
                    "SELECT lower(e.name) FROM roster r JOIN entities e ON e.id = r.entity_id "
                    "WHERE r.session = 'default' AND r.role = 'member' ORDER BY 1")]
            except sqlite3.Error:
                pass
            finally:
                conn.close()

    @property
    def payer_roster(self) -> pd.DataFrame:
        """The payer's contracted set, read from the roster table on every use.

        The roster is durable data, so the table answers each request. Keeping a
        frame on the state instead let it fall behind a contract action until
        restart — the working-roster list showed 3 entities while the table held
        5. The frame passed at construction is only a fallback for a session with
        no database to read."""
        if self.db_path is None:
            return self._payer_roster
        return _load_payer_roster(self.db_path)

    def ensure_engine(self) -> None:
        """Start the engine build only when a scoring action asks for it.

        Every listing the page shows comes from SQLite, so a session that only
        browses networks never pays for a build. One build at a time per scope.
        """
        with self._engine_lock:
            if self.engine is not None or self._engine_thread is not None or self.engine_error:
                return
            if not self.scope or self.scope.get("empty"):
                # Nothing to score yet. A fresh app with no saved networks is a
                # normal state, not a failure: no build starts and no error is
                # remembered, so saving a network is all that is needed.
                self._waiting_reason = ("no networks saved — save a network to define "
                                        "the scoring scope")
                return
            self._engine_started = time.time()
            self._engine_thread = threading.Thread(target=self._build_engine,
                                                   name="engine-build", daemon=True)
            self._engine_thread.start()

    def _build_engine(self) -> None:
        """Worker thread: build the scoring window for the current scope, then
        the engine, then re-apply the stored roster.

        The window (providers/members/cells for the geography the saved networks
        define) is the expensive part — it is only paid when something actually
        asks for a score.
        """
        try:
            if self.pool is None:
                if self.db_path is None:
                    raise RuntimeError("no database to build the scoring window from")
                if not self.scope or self.scope.get("empty"):
                    raise RuntimeError("no networks saved — the scoring scope comes from your networks")
                t0 = time.time()
                self.pool, self.members, self.thresholds, _ = _load_all(self.db_path, scope=self.scope)
                print(f"  Scoring window: {self.scope['label']} · {len(self.pool)} providers · "
                      f"{len(self.members)} members ({time.time() - t0:.1f}s)")
            eng = NativeEngine(self.members, self.pool, self.thresholds)
            eng.set_objective(self.weights, self.distance_weight)
            for entity in self._initial_entities:
                eng.add(entity)
            for entity in self._initial_asides:
                eng.set_aside(entity, True)
            with self._engine_lock:
                self.engine = eng
                self._engine_ready_at = time.time()
                started = self._engine_started or self._engine_ready_at
            print(f"  Engine ready in {self._engine_ready_at - started:.1f}s")
        except Exception as exc:                       # surfaced via engine_status()
            self.engine_error = f"{type(exc).__name__}: {exc}"
            print(f"  Engine build FAILED: {self.engine_error}")

    def engine_status(self) -> dict:
        """UI-facing readiness for scoring. Also the gate for scoring endpoints."""
        with self._engine_lock:
            eng = self.engine
            started = self._engine_started
        if eng is not None:
            secs = round((self._engine_ready_at or time.time()) - (started or time.time()), 1)
            return {"state": "ready", "seconds": secs, "error": None,
                    "cells": eng.cell_count, "scope": self.scope_info}
        if started is None:
            # No scoring action yet: the engine does not exist and nothing is
            # running on its behalf. `waiting` means an action asked but the
            # app has no scope yet (no saved networks) — retryable, not an error.
            if self._waiting_reason:
                return {"state": "waiting", "seconds": 0.0, "error": None,
                        "reason": self._waiting_reason,
                        "cells": None, "scope": self.scope_info}
            return {"state": "idle", "seconds": 0.0, "error": None,
                    "cells": None, "scope": self.scope_info}
        return {"state": "error" if self.engine_error else "building",
                "seconds": round(time.time() - started, 1),
                "error": self.engine_error, "cells": None, "scope": self.scope_info}

    def engine_ready(self) -> bool:
        with self._engine_lock:
            return self.engine is not None

    def live_roster_entities(self) -> list[str]:
        """Roster entities whether or not the engine exists yet (boot / rebuild)."""
        eng = self.engine
        return list(eng.roster_entities()) if eng is not None else list(self._initial_entities)

    def live_aside_entities(self) -> list[str]:
        eng = self.engine
        return list(eng.aside_entities()) if eng is not None else list(self._initial_asides)

    def rebuild_optimizer(self, max_rounds=60, patience=5, enable_swaps=False):
        """Create a fresh optimizer over the current engine roster + set-asides."""
        if self.pool is None or self.engine is None:
            raise RuntimeError("the optimizer needs the scoring window, which is built "
                               "by the first scoring action")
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
        return {**self._nat_rollup, "members": self._member_count()}

    UNIVERSE_SORTS = {
        "providers": "n DESC, e.name",
        "providers_asc": "n ASC, e.name",
        "name": "e.name",
    }

    def universe_query(self, q: str = "", specialty: str = "", county: str = "",
                       state: str = "", offset: int = 0, limit: int = 50,
                       sort: str = "providers", in_scope: bool = False) -> dict:
        """Server-side search/pagination over the full national universe.

        The universe is deliberately NOT geography-scoped: every entity in the
        database is searchable/contractable from any scope. The current scope only
        decides which entities the live engine covers — rows outside it carry
        out_of_scope=True and no delta (they score once a geography covers them).
        While the Optimization section is under construction there is no scoring
        window at all, so that distinction has no referent: the tag is not emitted
        and in_scope is ignored rather than matching nothing.
        Sorted by national provider count, descending.
        """
        if not OPTIMIZATION_SECTION:
            in_scope = False
        offset = max(0, int(offset or 0))
        limit = max(1, min(int(limit or 50), 200))
        roster_lower = {str(n).lower() for n in self.payer_roster["name"]} \
            if len(self.payer_roster) else set()
        eng = self.engine
        # No engine and no scoring window means nothing is being scored yet, so
        # no entity is in scope rather than every entity being out of one.
        pool_names = (set() if not OPTIMIZATION_SECTION else
                      (set(eng.entity_stats()) if eng is not None
                       else (set(self.pool["entity"]) if self.pool is not None else set())))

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
                states=("state", lambda s: sorted(set(str(x) for x in s))),
            )
            reverse = sort != "providers_asc"
            key = (lambda e: str(e)) if sort == "name" else (lambda e: -int(agg.loc[e]["providers"])
                                                             if reverse else int(agg.loc[e]["providers"]))
            ordered = sorted(agg.index.tolist(), key=key)
            total = len(ordered)
            page = []
            for entity in ordered[offset:offset + limit]:
                r = agg.loc[entity]
                in_roster = str(entity).lower() in roster_lower
                page.append({"entity": entity, "providers": int(r["providers"]),
                             "specialties": list(r["specialties"]), "counties": list(r["counties"]),
                             "county_total": len(set(r["counties"])), "states": list(r["states"]),
                             "in_roster": in_roster, "out_of_scope": False})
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
        # "in scored geography" means here exactly what it means on every other
        # screen: the entity has a provider record in a (state, county) cell the
        # engine is scoring. County names alone are not enough — Wayne counties
        # exist in 18 states, and matching on county alone pulls in 407 entities
        # (NC, OH, NY, IN, MS...) that the engine will never see.
        scope_pairs = (sorted({(str(st).lower(), str(co).lower())
                               for st, co in zip(self.pool["state"], self.pool["county"])
                               if st and co})
                       if (in_scope and self.pool is not None) else [])
        if in_scope:
            if scope_pairs:
                where.append("EXISTS (SELECT 1 FROM providers q JOIN _scope_pairs sp "
                             "ON lower(q.state) = sp.state AND lower(q.county) = sp.county "
                             "WHERE q.entity_id = e.id)")
            else:
                where.append("1 = 0")
        w = " AND ".join(where)
        order = self.UNIVERSE_SORTS.get(str(sort), self.UNIVERSE_SORTS["providers"])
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
            if in_scope:
                # a temp table rather than a VALUES list: a wide geography has more
                # county cells than SQLite allows in a compound select
                conn.execute("CREATE TEMP TABLE _scope_pairs (state TEXT, county TEXT)")
                conn.executemany("INSERT INTO _scope_pairs VALUES (?, ?)", scope_pairs)
                conn.execute("CREATE INDEX _scope_pairs_idx ON _scope_pairs (state, county)")
            total = conn.execute(
                f"SELECT COUNT(DISTINCT e.id) FROM entities e "
                f"JOIN providers p ON p.entity_id = e.id WHERE {w}", params).fetchone()[0]
            head = conn.execute(
                f"SELECT e.id, e.name, COUNT(*) AS n FROM entities e "
                f"JOIN providers p ON p.entity_id = e.id WHERE {w} "
                f"GROUP BY e.id, e.name ORDER BY {order} LIMIT ? OFFSET ?",
                (*params, limit, offset)).fetchall()
            details: dict = {}
            if head:
                marks = ",".join("?" * len(head))
                for eid, sp, co, st in conn.execute(
                        f"SELECT entity_id, specialty, county, state FROM providers "
                        f"WHERE entity_id IN ({marks}) AND {pw}",
                        [r[0] for r in head] + pparams):
                    d = details.setdefault(eid, {"sp": set(), "co": set(), "st": set()})
                    d["sp"].add(str(sp))
                    if co:
                        d["co"].add(str(co))
                    if st:
                        d["st"].add(str(st))
        finally:
            conn.close()

        page = []
        for eid, name, n in head:
            d = details.get(eid, {"sp": set(), "co": set(), "st": set()})
            all_counties = sorted(d["co"])
            name_l = str(name).lower()
            in_roster = name_l in roster_lower
            out_of_scope = OPTIMIZATION_SECTION and name_l not in pool_names
            page.append({
                "entity": str(name),
                "providers": int(n),
                "specialties": sorted(d["sp"]),
                "counties": all_counties[:10],
                "county_total": len(all_counties),
                "states": sorted(d["st"]),
                "in_roster": in_roster,
                "out_of_scope": out_of_scope,
            })
        return {"rows": page, "total": total, "offset": offset, "limit": limit,
                "rollup": self._universe_rollup()}

    def _scope_where(self):
        """(where, params) for the current scope's geography, over a `state`/
        `county` column pair. The SQL listing fallbacks use it so the candidate
        list never offers entities the engine could not score."""
        return _scope_where(self.scope)

    def _pool_stats(self) -> dict[str, dict]:
        """entity -> {providers, specialties}.

        From the loaded scoring window when one exists; otherwise straight from
        SQL, filtered by the scope the networks define — the point of deferring
        the window is to skip the memory, not to list the whole country as a
        candidate. With no networks there is no scope, so there are no candidates
        yet (the UI says so); the Healthcare Universe page stays national.
        """
        if self.pool is not None:
            agg = self.pool.groupby("entity").agg(
                providers=("id", "count"),
                specialties=("specialty", lambda s: sorted(set(str(x) for x in s))))
            return {str(e): {"providers": int(r["providers"]), "specialties": list(r["specialties"])}
                    for e, r in agg.iterrows()}
        if self.db_path is None:
            return {}
        if self.scope and self.scope.get("empty"):
            return {}
        where, params = self._scope_where()
        conn = sqlite3.connect(str(self.db_path))
        try:
            rows = conn.execute(
                "SELECT lower(e.name), COUNT(*), GROUP_CONCAT(DISTINCT p.specialty) "
                "FROM entities e JOIN providers p ON p.entity_id = e.id "
                f"{where} GROUP BY 1 ORDER BY 2 DESC LIMIT 2001", params).fetchall()
        finally:
            conn.close()
        return {str(r[0]): {"providers": int(r[1]),
                            "specialties": sorted(x for x in (r[2] or "").split(",") if x)}
                for r in rows if r[0]}

    def _provider_count(self) -> int:
        """Providers in the scoring window, or in the scope's geography if no
        window is built yet (never the whole database: this number is labelled
        'within scope' in the UI)."""
        if self.pool is not None:
            return int(len(self.pool))
        if self.db_path is None:
            return 0
        if self.scope and self.scope.get("empty"):
            return 0
        where, params = self._scope_where()
        conn = sqlite3.connect(str(self.db_path))
        try:
            return int(conn.execute(f"SELECT COUNT(*) FROM providers {where}", params).fetchone()[0])
        finally:
            conn.close()

    def _member_count(self) -> int:
        if self.members is not None:
            return int(len(self.members))
        if self.db_path is None:
            return 0
        if self.scope and self.scope.get("empty"):
            return 0
        where, params = self._scope_where()
        conn = sqlite3.connect(str(self.db_path))
        try:
            return int(conn.execute(f"SELECT COUNT(*) FROM members {where}", params).fetchone()[0])
        finally:
            conn.close()

    def state_json(self, log=""):
        eng = self.engine
        ready = eng is not None
        current = eng.score() if ready else None
        cur_distance = eng.distance_score() if ready else None
        current_weighted = eng.weighted_score() if ready else None
        rows: list[dict] = []
        if OPTIMIZATION_SECTION:
            # Rows for the candidate list: top 2000 entities by provider count plus
            # everything in the live roster / set-asides. No per-row scoring — the
            # candidate Δ column was removed because it cost one full engine
            # evaluation per row (2,000 x 8.2 ms at mi+in ≈ 16 s inside /api/state).
            stats = eng.entity_stats() if ready else self._pool_stats()
            roster_set = set(eng.roster_entities()) if ready else set(self._initial_entities)
            aside_set = set(eng.aside_entities()) if ready else set(self._initial_asides)
            top = sorted(stats, key=lambda e: -stats[e]["providers"])[:2000]
            wanted = list(dict.fromkeys([*top, *roster_set, *aside_set]))
            for entity in wanted:
                st = stats.get(entity, {"providers": 0, "specialties": []})
                rows.append({
                    "entity": entity,
                    "providers": st["providers"],
                    "specialties": st["specialties"],
                })
            rows.sort(key=lambda r: (-r["providers"], str(r["entity"]).lower()))
        non_access_w = self.distance_weight + sum(self.weights.values())
        payer_roster = []
        in_scope = 0
        _lob_counts: dict[str, int] = {}
        scope_pool_counts = ({str(e).lower(): int(n) for e, n in
                              self.pool["entity"].astype(str).str.lower().value_counts().items()}
                             if self.pool is not None else {})
        roster_ids = [int(float(r["entity_id"])) for _, r in self.payer_roster.iterrows()
                      if r.get("entity_id") is not None]
        net_counts = _roster_network_counts(self.db_path, roster_ids)
        for _, r in self.payer_roster.iterrows():
            providers_here = int(scope_pool_counts.get(str(r["name"]).lower(), 0))
            try:
                rec = net_counts.get(int(float(r["entity_id"])), {})
            except (TypeError, ValueError, KeyError):
                rec = {}
            here = rec.get("in_networks", [])
            payer_roster.append({
                "networks_here": here,
                "scope_networks": rec.get("scope_networks", []),
                # union across the networks this entity belongs to: a record or a
                # member shared by two networks is counted once, never summed.
                "servicing_providers": rec.get("servicing_providers", 0),
                "members_served": rec.get("members_served", 0),
                "members_total": rec.get("members_total", 0),
                "union_exact": rec.get("union_exact", True),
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
            "score": round(current_weighted, 2) if current_weighted is not None else None,
            "access": round(current, 2) if current is not None else None,
            "distance": round(cur_distance, 2) if cur_distance is not None else None,
            "access_weight": round(max(0.0, 1.0 - non_access_w), 3),
            "distance_weight": self.distance_weight,
            "weights": dict(self.weights),
            "urban_radii": URBAN_RADII,
            "roster": eng.roster_entities() if ready else list(self._initial_entities),
            "aside": eng.aside_entities() if ready else list(self._initial_asides),
            "providers": self._provider_count(),
            "members": self._member_count(),
            "cells": eng.cell_count if ready else None,
            "engine": self.engine_status(),
            "rows": rows,
            "log": log,
        }


def _scope_signature(scope: dict | None) -> tuple:
    """(states, counties) as stored: two scopes mean the same data load iff
    these match. `None` counties means every county in those states."""
    if not scope:
        return ((), ())
    counties = scope.get("counties")
    return (tuple(sorted(scope.get("states") or [])),
            None if not counties else tuple(sorted(counties)))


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

    def _rescope_to_networks(self, reason: str) -> str:
        """Re-derive the scope from the networks table and swap in a new state.

        The app takes no geography at startup, so saving or deleting a network
        is the event that gives the running process a scoring universe — without
        it, a clean slate would stay empty until the next restart. The live
        roster and set-asides carry over where they still exist in the new
        scope; the engine stays lazy and rebuilds on the next scoring action.
        Returns a log line, or "" when the scope did not change.
        """
        db_path = self.server.app_db_path  # type: ignore[attr-defined]
        with contextlib.closing(sqlite3.connect(str(db_path))) as con:
            con.row_factory = sqlite3.Row
            new_scope = derive_scope_from_networks(con) or empty_scope()
        old = self.app_state
        if _scope_signature(old.scope) == _scope_signature(new_scope):
            return ""
        # No data load here. The new scope takes effect when the next scoring
        # action builds its window; the previous window and engine are dropped
        # with the old state and rebuilt lazily.
        self.server.app_state = _State(  # type: ignore[attr-defined]
            None, None, {},
            weights=old.weights,
            initial_roster=None,
            distance_weight=old.distance_weight,
            scope=new_scope,
            payer_roster=_load_payer_roster(db_path),
            db_path=db_path,
            initial_entities=old.live_roster_entities(),
            initial_asides=old.live_aside_entities())
        return f"{reason}: {new_scope['label']}"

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
        if path == "/api/engine_status":
            self._send_json(200, self.app_state.engine_status())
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
                    sort=(qs.get("sort") or ["providers"])[0],
                    in_scope=(qs.get("in_scope") or [""])[0] in ("1", "true", "yes"),
                ))
            return
        if path == "/api/networks":
            with self.lock:
                self._send_json(200, _networks_list(
                    self.server.app_db_path, self.app_state.payer_roster))  # type: ignore[attr-defined]
            return
        if path == "/api/network_detail":
            qs = parse_qs(urlparse(self.path).query)
            try:
                nid = int((qs.get("id") or ["0"])[0])
            except ValueError:
                self._send_json(400, {"error": "bad id"})
                return
            with self.lock:
                try:
                    self._send_json(200, _network_detail(
                        self.server.app_db_path, nid, self.app_state.payer_roster))  # type: ignore[attr-defined]
                except Exception as e:  # surface it as JSON instead of killing the request
                    self._send_json(500, {"error": f"network_detail failed: {e}"})
            return
        self._send_json(404, {"error": "not found", "path": path})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        body = self._read_body()
        entity = body.get("entity")

        with self.lock:
            state = self.app_state

            # The Optimization section is under construction (owner decision), so its
            # endpoints refuse here — before any of them can ask for an engine build.
            # Contracting entities (Roster page) and scoring a network (Networks page)
            # are separate paths and stay open.
            if path in CONSTRUCTION_PATHS:
                self._send_json(409, {
                    "error": "section_under_construction",
                    "message": "the optimization section is under construction — contract "
                               "entities from the Roster page, score networks from the "
                               "Networks page",
                    "engine": state.engine_status()})
                return

            # Scoring actions wait for the engine rather than crashing on it: the
            # UI shows "engine building" and retries (see /api/engine_status).
            if path in ENGINE_ACTIONS:
                # Scoring actions are the only reason the engine exists. The
                # first one starts the build; the payload carries the request
                # back so the browser replays it once the engine is ready.
                state.ensure_engine()
                if state.engine is None:
                    status = state.engine_status()
                    if status["state"] == "waiting":
                        # No scope yet: this is not something a retry can fix, so
                        # no retry is echoed — the UI says why instead of looping.
                        self._send_json(409, {
                            "error": "no_scope",
                            "message": status.get("reason") or "no scope defined yet",
                            "engine": status})
                        return
                    if status["state"] == "error":
                        self._send_json(503, {
                            "error": "engine_failed",
                            "message": status.get("error") or "scoring engine failed",
                            "engine": status})
                        return
                    self._send_json(503, {
                        "error": "engine_not_ready",
                        "message": (f"scoring engine is starting "
                                    f"(building, {status['seconds']:.0f}s so far) — "
                                    "this action replays automatically when it is ready"),
                        "engine": status,
                        "retry": {"path": path, "body": body}})
                    return

            if path == "/api/network_membership":
                nid, ent = body.get("id"), body.get("entity")
                if not nid or not ent:
                    self._send_json(400, {"error": "missing id or entity"})
                    return
                add = bool(body.get("add"))
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                try:
                    ok, msg = _network_membership_edit(db_path, int(nid), str(ent), add=add)
                except Exception as e:
                    self._send_json(500, {"error": f"membership edit failed: {e}"})
                    return
                self._send_json(200 if ok else 404,
                                {"ok": ok, "message": msg,
                                 "detail": _network_detail_safe(db_path, int(nid), state.payer_roster)})
                return
            if path == "/api/network_rescore":
                nid = body.get("id")
                if not nid:
                    self._send_json(400, {"error": "missing id"})
                    return
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                result = _score_network(db_path, int(nid))
                self._send_json(200 if "error" not in result else 500,
                                {"result": result,
                                 "detail": _network_detail_safe(db_path, int(nid), state.payer_roster)})
                return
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
                # Contracting is a database write and nothing else: `payer_roster`
                # re-reads the roster table, so the contract is visible on the next
                # request with no in-process copy to keep in step.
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
                # Un-contracting is the same: one DELETE, and the table answers.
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
                # A saved network is what defines the app's scope, so the load
                # follows the save rather than waiting for a restart.
                changed = self._rescope_to_networks("Scope now")
                state = self.app_state
                payload = _networks_list(db_path, state.payer_roster)
                payload["scope"] = state.scope_info
                payload["engine"] = state.engine_status()
                payload["log"] = (f"Saved network '{str(body.get('name')).strip()}'"
                                  + (f" · {changed}" if changed else ""))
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
                    # membership, the stored score and the per-entity service rows all
                    # describe this network: leave them behind and they accumulate
                    # against an id that no longer exists (nothing ever reads them).
                    for tbl in ("network_entities", "network_scores",
                                "network_entity_service"):
                        conn.execute(f"DELETE FROM {tbl} WHERE network_id = ?", (int(net_id),))
                    conn.commit()
                finally:
                    conn.close()
                changed = self._rescope_to_networks("Scope now")
                state = self.app_state
                payload = _networks_list(db_path, state.payer_roster)
                payload["scope"] = state.scope_info
                payload["engine"] = state.engine_status()
                payload["log"] = ("Network deleted"
                                  + (f" · {changed}" if changed else ""))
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
                # Carry over the current roster + set-asides that exist in the new scope.
                # Seeded through the constructor so the worker thread applies them —
                # touching new_state.engine here would race with its build.
                old_roster = self.app_state.live_roster_entities()
                old_aside = self.app_state.live_aside_entities()
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                try:
                    new_pool, new_members, new_thresholds, _ = _load_all(db_path, scope=new_scope)
                except Exception as e:
                    self._send_json(500, {"error": f"Failed to load geography: {e}"})
                    return
                new_entities = set(new_pool["entity"].astype(str).str.lower().unique())
                carried_roster = [e for e in old_roster if e.lower() in new_entities]
                carried_aside = [e for e in old_aside if e.lower() in new_entities]
                new_state = _State(new_pool, new_members, new_thresholds,
                                   weights=self.app_state.weights,
                                   initial_roster=None,
                                   distance_weight=self.app_state.distance_weight,
                                   scope=new_scope,
                                   payer_roster=self.app_state.payer_roster,
                                   db_path=db_path,
                                   initial_entities=carried_roster,
                                   initial_asides=carried_aside)
                added = len(carried_roster)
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
                old_roster = state.live_roster_entities()
                old_aside = state.live_aside_entities()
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
                new_entities = set(new_pool["entity"].astype(str).str.lower().unique())
                carried_roster = [e for e in old_roster if e.lower() in new_entities]
                carried_aside = [e for e in old_aside if e.lower() in new_entities]
                new_state = _State(new_pool, new_members, new_thresholds,
                                   weights=state.weights,
                                   initial_roster=None,
                                   distance_weight=state.distance_weight,
                                   scope=state.scope,
                                   selection=sel,
                                   options=options,
                                   payer_roster=state.payer_roster,
                                   db_path=db_path,
                                   initial_entities=carried_roster,
                                   initial_asides=carried_aside)
                carried = len(carried_roster)
                self.server.app_state = new_state  # type: ignore[attr-defined]
                carried_note = f" · roster carried over ({carried})" if carried else ""
                self._send_json(200, new_state.state_json(log=f"Selection applied → {sel.describe()} ({len(new_pool)} providers, {new_pool['entity'].nunique()} entities, {len(new_members)} members; scoring engine rebuilding){carried_note}"))
                return
            if path == "/api/optimize":
                # Not enabled yet. A plan is a greedy preview over one scope, and
                # what makes it meaningful is the collective all-networks
                # objective — a later phase. Guarded here (and not in
                # ENGINE_ACTIONS) so nothing can start an optimizer run, or an
                # engine build for one, behind the UI's back.
                self._send_json(409, {
                    "error": "optimization_disabled",
                    "message": "optimization is not enabled yet — the roster changes only "
                               "through add / remove / set-aside",
                    "engine": state.engine_status()})
                return
                # --- optimizer run, kept intact for when optimization is enabled ---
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
    if pool is None:
        print("  Nothing loaded at startup — listings are read from SQLite on demand; "
              "the scoring window (providers/members/cells for the networks' geography) "
              "is built with the first score/optimize action")
    else:
        print(f"  {len(pool)} providers · {pool['entity'].nunique()} entities · "
              f"{len(members)} members")
    print("  Scoring engine: idle — the UI is live from the database; the first "
          "score/optimize action starts the build (scores show as — until ready)")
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
        if state.engine is not None:
            state.engine.__del__()


def serve_from_files(pool: pd.DataFrame, members: pd.DataFrame, thresholds: dict, weights: dict[str, float] | None = None, host: str = "127.0.0.1", port: int = 8765):
    """Load data and serve the web app (entry point used by main.py --web)."""
    run_web_app(pool, members, thresholds, weights, host, port)
