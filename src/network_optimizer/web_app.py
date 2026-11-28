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
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd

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
  .docs-link { color: #0e7a6f; font-weight: 700; text-decoration: none; }
  .docs-link:hover { text-decoration: underline; }
  .cards { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 20px; }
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
  <h1>Network Optimizer</h1>
  <div class="sub">Native C++ engine · synthetic SE-Michigan market · interactive set-aside &nbsp;·&nbsp; <a class="docs-link" href="/docs">How it works →</a></div>

  <div class="cards" id="cards"></div>

  <div class="panel" id="network-panel">
    <h2 class="panel-title">Network — roster &amp; recommendations</h2>
    <div class="panel-head">
      <button id="optimize-btn">Optimize (Phase 1)</button>
      <button id="clear-btn" class="ghost">Clear network</button>
      <button id="unaside-btn" class="ghost">Undo all set-asides</button>
      <span class="muted" id="optimizing"></span>
    </div>

    <details class="sec" id="roster-sec" open>
      <summary>
        <span class="sec-h">Current roster <span class="muted" id="roster-count">(0)</span></span>
        <span class="caret">▾</span>
      </summary>
      <div id="roster-empty" class="muted">— empty · hit Optimize or the Add button —</div>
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

  <div class="panel">
    <h2 class="panel-title">Status log</h2>
    <div id="log">— nothing yet —</div>
  </div>

<script>
const state = { score: 0, plan: null, network: [], aside: [], rows: [], providers: 0, log: '' };
function pct(x) { return Number(x).toFixed(2) + '%'; }
function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }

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

  const log = document.getElementById('log');
  if (state.log) log.textContent = state.log;
  renderRoster();
  renderAside();
  renderPlan();
  renderPool();
}

function renderRoster() {
  const tbody = document.getElementById('roster-rows');
  const empty = document.getElementById('roster-empty');
  const table = document.getElementById('roster-table');
  const count = document.getElementById('roster-count');
  const network = state.network || [];
  const m = rowMap();
  count.textContent = `(${network.length})`;
  empty.style.display = network.length ? 'none' : 'block';
  table.style.display = network.length ? 'table' : 'none';
  tbody.innerHTML = '';
  for (const e of network) {
    const r = m[e] || { providers: 0, specialties: [] };
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td><span class="badge">in network</span><strong>${esc(e)}</strong></td>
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
    await refresh();
    await refreshPlan();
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
  const network = state.network || [];
  const aside = state.aside || [];
  const rows = (state.rows || []).filter(r => !network.includes(r.entity));
  count.textContent = `(${rows.length})`;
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
  if (action === 'aside') body.aside = !state.aside.includes(entity);
  const path = action === 'add' ? '/api/add' : action === 'remove' ? '/api/remove' : action === 'aside' ? '/api/set_aside' : null;
  if (!path) return;
  const data = await api(path, body);
  state.log = data.log || '';
  await refresh();
  await refreshPlan();
}

let planRequestId = 0;

async function refreshPlan() {
  const myId = ++planRequestId;
  const updating = document.getElementById('plan-updating');
  if (updating) updating.style.display = 'inline';
  let data = {};
  try {
    data = await api('/api/optimize', { max_rounds: 60, patience: 5 });
  } finally {
    if (myId === planRequestId && updating) updating.style.display = 'none';
  }
  if (myId !== planRequestId) return;
  state.plan = data.plan || null;
  state.log = data.log || state.log;
  await refresh();
}

async function optimize() {
  document.getElementById('optimizing').textContent = 'Running…';
  document.getElementById('optimize-btn').disabled = true;
  try {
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
  await refresh();
  await refreshPlan();
});
document.getElementById('unaside-btn').addEventListener('click', async () => {
  const data = await api('/api/reset_aside');
  state.log = data.log || '';
  await refresh();
  await refreshPlan();
});

refresh();
</script>
</body>
</html>
"""


class _State:
    """In-process app state (single-threaded via a lock)."""

    def __init__(self, pool, members, thresholds, weights=None, initial_network=None):
        self.pool = pool.copy()
        self.pool["entity"] = self.pool["entity"].astype(str).str.lower()
        self.members = members
        self.thresholds = thresholds
        self.weights = weights or {}
        self.engine = NativeEngine(members, self.pool, thresholds)
        # Seed the live roster (from the database) into the engine
        if initial_network is not None and len(initial_network) > 0:
            for entity in initial_network["entity"].astype(str).str.lower().unique():
                self.engine.add(entity)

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


def _load_explainer() -> str | None:
    """Read the generated docs page from the package directory."""
    path = Path(__file__).resolve().parent / "explainer.html"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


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
        if path == "/docs":
            html = _load_explainer()
            if html is None:
                self._send_json(404, {"error": "explainer.html not found", "hint": "regenerate: python tools/build_explainer.py"})
                return
            self._send_html(200, html)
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
                started = sorted(optimizer.network_entities)
                started_score = optimizer.score()
                result = optimizer.optimize()
                elapsed = time.time() - start
                # Revert the engine back to the pre-run network — the plan is a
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
                    "network_entities": sorted(result.network_entities),
                    "elapsed": round(result.elapsed, 1),
                }
                payload["plan"] = {
                    "started": started,
                    "started_score": started_score,
                    "added": [{"entity": e, "delta": d} for e, d in result.additions],
                    "swapped": [{"removed": i, "added": o, "delta": d} for i, o, d in result.swaps],
                    "final": sorted(result.network_entities),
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
    initial_network: pd.DataFrame | None = None,
):
    state = _State(pool, members, thresholds, weights, initial_network)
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
