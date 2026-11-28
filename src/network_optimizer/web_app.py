"""Local single-page web UI for the network optimizer.

Stdlib http.server + vanilla JS. The optimizer engine is held in-process and
guarded by a lock; every mutating endpoint is serialized through the lock so
the interactive "set aside" flow is race-free.

State sources:
  - native engine          (authoritative for coverage / score)
  - Python entity registry (names, provider counts, specialties)
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import pandas as pd

from .data import load_all
from .fast_engine import NativeEngine
from .search import NetworkOptimizer
from .config import OptimizerConfig

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Network Optimizer</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         margin: 0; padding: 24px; background: #fafaf8; color: #1a1a1a; }
  h1 { font-size: 20px; margin: 0 0 4px; letter-spacing: -0.2px; }
  .sub { color: #666; font-size: 13px; margin-bottom: 20px; }
  .cards { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 20px; }
  .card { background: #fff; border: 1px solid #e5e5e0; border-radius: 10px; padding: 14px; }
  .card .n { font-size: 26px; font-weight: 700; letter-spacing: -0.5px; }
  .card .l { font-size: 11px; color: #777; text-transform: uppercase; letter-spacing: 0.8px; }
  .panel { background: #fff; border: 1px solid #e5e5e0; border-radius: 10px; padding: 16px; margin-bottom: 16px; }
  .panel h2 { font-size: 13px; text-transform: uppercase; letter-spacing: 0.8px; color: #555; margin: 0 0 12px; }
  button { background: #1e2a4a; color: #fff; border: none; border-radius: 6px; padding: 8px 14px;
           font-size: 12.5px; font-weight: 600; cursor: pointer; }
  button:hover { background: #2a3760; }
  button.small { padding: 4px 9px; font-size: 11.5px; border-radius: 5px; }
  button.aside-btn { background: #d97706; }
  button.aside-btn:hover { background: #b45309; }
  button.ghost { background: #fff; color: #333; border: 1px solid #ddd; box-shadow: none; }
  button.ghost:hover { background: #f4f4f1; }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th { text-align: left; font-size: 11px; text-transform: uppercase; color: #777; letter-spacing: 0.6px;
       padding: 0 8px 8px 0; border-bottom: 1px solid #e5e5e0; }
  td { padding: 7px 8px 7px 0; border-bottom: 1px solid #f0f0ec; }
  tr:last-child td { border-bottom: none; }
  .badge { display: inline-block; padding: 2px 8px; background: #eef7f6; color: #0e7a6f; border-radius: 999px;
           font-size: 11px; font-weight: 600; margin-right: 4px; }
  .aside-tag { display: inline-block; padding: 2px 8px; background: #fff6ea; color: #d97706; border-radius: 999px;
               font-size: 11px; font-weight: 600; margin-right: 4px; }
  .delta.pos { color: #0e7a6f; font-weight: 600; }
  .delta.zero { color: #999; }
  .muted { color: #777; font-size: 11.5px; }
  .row-actions button { margin-right: 6px; }
  #log { background: #0f1c2e; color: #b8c3d8; border-radius: 8px; padding: 12px 16px; font-size: 11.5px;
         font-family: ui-monospace, SFMono-Regular, Menlo, monospace; white-space: pre-wrap;
         max-height: 180px; overflow: auto; }
  .stat-row { display: flex; gap: 18px; flex-wrap: wrap; }
</style>
</head>
<body>
  <h1>Network Optimizer</h1>
  <div class="sub">Native C++ engine · synthetic SE-Michigan market · interactive set-aside</div>

  <div class="cards" id="cards"></div>

  <div class="panel">
    <h2>Network — add, remove, set aside</h2>
    <div style="display:flex; gap:10px; align-items:center; margin-bottom:14px;">
      <button id="optimize-btn">Optimize (Phase 1)</button>
      <button id="clear-btn" class="ghost">Clear network</button>
      <button id="unaside-btn" class="ghost">Undo all set-asides</button>
      <span class="muted" id="optimizing"></span>
    </div>
    <table>
      <thead>
        <tr><th>Entity</th><th>Providers</th><th>Specialties</th><th>Δ vs current</th><th></th></tr>
      </thead>
      <tbody id="entity-rows"></tbody>
    </table>
  </div>

  <div class="panel">
    <h2>Status log</h2>
    <div id="log">— nothing yet —</div>
  </div>

<script>
const state = { score: 0 };
function pct(x) { return Number(x).toFixed(2) + '%'; }

async function api(path, body) {
  const res = await fetch(path, { method: 'POST', headers: {'Content-Type': 'application/json'}, body: body ? JSON.stringify(body) : '{}' });
  return res.json();
}

function render() {
  const cards = document.getElementById('cards');
  cards.innerHTML = '';
  const entries = [['Coverage', pct(state.score), 'mean coverage across 33 cells'],
                   ['Network', state.network ? state.network.length : 0, 'entities in network'],
                   ['Set aside', state.aside ? state.aside.length : 0, 'entities excluded for now'],
                   ['Providers', state.providers || 0, 'total providers in engine']];
  for (const [n, v, l] of entries) {
    const c = document.createElement('div');
    c.className = 'card';
    c.innerHTML = `<div class="n">${v}</div><div class="l">${n} — ${l}</div>`;
    cards.appendChild(c);
  }

  const tbody = document.getElementById('entity-rows');
  tbody.innerHTML = '';
  for (const row of state.rows || []) {
    const tr = document.createElement('tr');
    const inNet = state.network && state.network.includes(row.entity);
    const aside = state.aside && state.aside.includes(row.entity);
    const badge = aside ? '<span class="aside-tag">set aside</span>' : (inNet ? '<span class="badge">in network</span>' : '');
    const delta = row.delta;
    const deltaHtml = aside ? '<span class="muted">—</span>' :
      (delta == null ? '<span class="muted">—</span>' :
        (delta > 0 ? `<span class="delta pos">+${delta.toFixed(1)}</span>` : `<span class="delta zero">0.0</span>`));
    tr.innerHTML = `
      <td>${badge}<strong>${row.entity}</strong></td>
      <td>${row.providers}</td>
      <td>${row.specialties.join(' · ')}</td>
      <td>${deltaHtml}</td>
      <td class="row-actions">
        <button class="small" data-act="add" data-e="${row.entity}">Add</button>
        <button class="small ghost" data-act="remove" data-e="${row.entity}">Remove</button>
        <button class="small aside-btn" data-act="aside" data-e="${row.entity}">${aside ? 'Restore' : 'Set aside'}</button>
      </td>`;
    tr.querySelectorAll('button').forEach(b => b.addEventListener('click', () => act(b.dataset.act, b.dataset.e)));
    tbody.appendChild(tr);
  }

  const log = document.getElementById('log');
  if (state.log) log.textContent = state.log;
}

async function refresh() {
  const res = await fetch('/api/state');
  const data = await res.json();
  state.score = data.score;
  state.network = data.network;
  state.aside = data.aside;
  state.providers = data.providers;
  state.rows = data.rows;
  render();
}

async function act(action, entity) {
  const body = { entity };
  if (action === 'aside') body.aside = state.aside.includes(entity) ? false : true;
  const path = action === 'add' ? '/api/add' : action === 'remove' ? '/api/remove' : action === 'aside' ? '/api/set_aside' : null;
  if (!path) return;
  const data = await api(path, body);
  state.log = data.log || (data.message || '');
  await refresh();
  if (state.log === '') state.log = data.log || 'Done';
}

async function optimize() {
  document.getElementById('optimizing').textContent = 'Running…';
  document.getElementById('optimize-btn').disabled = true;
  const data = await api('/api/optimize', { max_rounds: 60, patience: 5 });
  state.log = data.log || JSON.stringify(data);
  document.getElementById('optimizing').textContent = '';
  document.getElementById('optimize-btn').disabled = false;
  await refresh();
}

document.getElementById('optimize-btn').addEventListener('click', optimize);
document.getElementById('clear-btn').addEventListener('click', async () => { state.log = (await api('/api/clear')).log || ''; await refresh(); });
document.getElementById('unaside-btn').addEventListener('click', async () => { state.log = (await api('/api/reset_aside')).log || ''; await refresh(); });

refresh();
</script>
</body>
</html>
"""


class _State:
    """In-process app state (single-threaded via a lock)."""

    def __init__(self, pool, members, thresholds, weights=None):
        self.pool = pool.copy()
        self.pool["entity"] = self.pool["entity"].astype(str).str.lower()
        self.members = members
        self.thresholds = thresholds
        self.weights = weights or {}
        self.engine = NativeEngine(members, self.pool, thresholds)

    def rebuild_optimizer(self, max_rounds=60, patience=5, enable_swaps=False):
        """Create a fresh optimizer over the current engine network + set-asides."""
        network_entities = self.engine.network_entities()
        net_df = self.pool[self.pool["entity"].isin(network_entities)].copy()
        aside = self.engine.aside_entities()
        config = OptimizerConfig(
            max_rounds=max_rounds,
            patience=patience,
            enable_swaps=enable_swaps,
            metric_weights=self.weights,
            verbosity=0,
        )
        optimizer = NetworkOptimizer(
            self.pool, self.members, self.thresholds, net_df, config,
            native=self.engine,
        )
        return optimizer

    def state_json(self, log=""):
        stats = self.engine.entity_stats()
        current = self.engine.score()
        rows = []
        for entity in self.engine.entity_list:
            st = stats.get(entity, {"providers": 0, "specialties": []})
            delta = None
            if not self.engine.is_aside(entity) and not self.engine.is_in_network(entity):
                delta = self.engine.delta_candidate(entity)
            rows.append({
                "entity": entity,
                "providers": st["providers"],
                "specialties": st["specialties"],
                "delta": round(delta, 2) if delta is not None else None,
            })
        rows.sort(key=lambda r: (-(r["delta"] or 0)))
        return {
            "score": round(current, 2),
            "network": self.engine.network_entities(),
            "aside": self.engine.aside_entities(),
            "providers": int(len(self.pool)),
            "members": int(len(self.members)),
            "cells": self.engine.cell_count,
            "rows": rows,
            "log": log,
        }


class OptimizerHandler(BaseHTTPRequestHandler):
    server_version = "NetworkOptimizer/1.0"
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
        if path == "/api/state":
            with self.lock:
                self._send_json(200, self.app_state.state_json())
            return
        self._send_json(404, {"error": "not found", "path": path})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        body = self._read_body()
        entity = body.get("entity")

        with self.lock:
            state = self.app_state

            if path == "/api/add":
                ok = entity and state.engine.add(entity)
                self._send_json(200, state.state_json(log=f"Added '{entity}' to network" if ok else f"Could not add '{entity}'"))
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
                self._send_json(200, state.state_json(log="Network cleared"))
                return
            if path == "/api/reset_aside":
                for ent in state.engine.aside_entities():
                    state.engine.set_aside(ent, False)
                self._send_json(200, state.state_json(log="Set-asides cleared"))
                return
            if path == "/api/optimize":
                start = time.time()
                optimizer = state.rebuild_optimizer(
                    max_rounds=int(body.get("max_rounds", 60)),
                    patience=int(body.get("patience", 5)),
                    enable_swaps=bool(body.get("enable_swaps", False)),
                )
                result = optimizer.optimize()
                elapsed = time.time() - start
                summary = (
                    f"Phase 1: +{len(result.entities_added)} entities | "
                    f"Final score {result.score:.2f}% (access {result.access_score:.2f}%) | "
                    f"{elapsed:.1f}s"
                )
                payload = state.state_json(log=summary)
                payload["result"] = {
                    "score": round(result.score, 2),
                    "access_score": round(result.access_score, 2),
                    "entities_added": len(result.entities_added),
                    "network_entities": sorted(result.network_entities),
                    "elapsed": round(result.elapsed, 1),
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
):
    state = _State(pool, members, thresholds, weights)
    server = ThreadingHTTPServer((host, port), OptimizerHandler)
    server.app_state = state  # type: ignore[attr-defined]
    server.app_lock = threading.Lock()  # type: ignore[attr-defined]
    print(f"Network Optimizer UI → http://{host}:{port}/")
    print(f"  {len(pool)} providers · {pool['entity'].nunique()} entities · "
          f"{len(members)} members · {state.engine.cell_count} cells")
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
