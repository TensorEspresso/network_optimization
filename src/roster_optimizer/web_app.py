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
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pandas as pd

from .fast_engine import NativeEngine
from .search import RosterOptimizer
from .config import OptimizerConfig
from .geography import SCOPES, get_scope
from .database import load_all as _load_all, load_payer_roster as _load_payer_roster
from .selection import Selection, apply_selection, selection_options, validate as _validate_selection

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
      <a class="nav-item" data-view="docs" href="/docs"><span class="icon">▤</span>Documentation</a>
    </nav>
    <div class="side-foot">Synthetic nationwide demo · 1M-member scale pending Phase 1</div>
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
    <p class="view-intro">A network is a derived view over the payer roster — geography × specialties × thresholds × objective × target LOB. The demo scope below is the working example until real network definitions land (one network per geography/service-class).</p>
  <div class="geo-bar" id="geo-bar">
    <label for="geo-select">Geography</label>
    <select id="geo-select"></select>
    <span class="muted" id="geo-count"></span>
  </div>

  <div class="sel-bar" id="selection-bar">
    <div class="sel-group sel-counties">
      <label>Counties <span class="muted" id="sel-counties-hint"></span></label>
      <div id="sel-counties" class="sel-checkgrid"></div>
    </div>
    <div class="sel-group sel-specialties">
      <label>Specialties <span class="muted" id="sel-specialties-hint"></span></label>
      <div id="sel-specialties" class="sel-pills"></div>
    </div>
    <div class="sel-group sel-radius">
      <label>Thresholds</label>
      <label class="radio-row"><input type="radio" name="sel-radius-mode" value="dataset" checked> Dataset radii</label>
      <label class="radio-row"><input type="radio" name="sel-radius-mode" value="global"> Global <input type="number" id="sel-radius-miles" min="1" max="100" step="1" value="15"> mi</label>
    </div>
    <div class="sel-actions">
      <button id="sel-apply" class="btn">Apply selection</button>
      <button id="sel-reset" class="btn ghost">Reset</button>
    </div>
  </div>

  <div class="muted" id="sel-status" style="margin: 2px 0 10px; font-size: 11.5px; color: #999;"></div>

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

  </main><!-- /main -->

<script>
const state = { score: 0, access: 0, distance: 0, access_weight: 1, distance_weight: 0, weights: {}, plan: null, roster: [], aside: [], rows: [], providers: 0, log: '', scope: null, scopes: [], payer_roster: [], payer_rollup: null, universe_rows: [], universe_total: 0, universe_offset: 0, universe_limit: 50, universe_q: '', universe_state: '', universe_specialty: '', universe_county: '', universe_rollup: null };
let lobEdit = null;  // { entity, lobs } — inline LOB editor on the Roster page
function pct(x) { return Number(x).toFixed(2) + '%'; }
function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }

const VIEW_TITLES = { roster: 'Roster', networks: 'Networks', optimization: 'Optimization', universe: 'Healthcare Universe' };
const VIEW_SUBS = {
  roster: 'Payer-level master roster · contracted entities × LOBs',
  networks: 'Network definitions — geography × specialties × thresholds × objective',
  optimization: 'Objectives + roster + plan',
  universe: 'The full available universe — every entity the payer could contract from',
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
    if (el.dataset.view === 'docs') return;   // real link to /docs
    e.preventDefault();
    showView(el.dataset.view);
  });
});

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
                   ['Access', pct(state.access), 'mean coverage across cells'],
                   ['Distance', pct(state.distance), 'mean county distance'],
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
  const rollup = state.payer_rollup || { entities: 0, providers: 0, counties: [], specialties: [], lobs: [], in_scope: 0 };
  const rows = state.payer_roster || [];

  const count = document.getElementById('payer-count');
  if (count) count.textContent = `(${rows.length})`;

  const rollupEl = document.getElementById('payer-rollup');
  if (rollupEl) {
    rollupEl.innerHTML = '';
    const entries = [['Entities', rows.length, 'contracted'],
                     ['Providers', rollup.providers || 0, 'contracted — all geographies'],
                     ['Counties', (rollup.counties || []).length, (rollup.counties || []).map(c => c.charAt(0).toUpperCase() + c.slice(1)).join(' · ')],
                     ['Specialties', (rollup.specialties || []).length, (rollup.specialties || []).join(' · ')]];
    for (const [n, v, l] of entries) {
      const c = document.createElement('div');
      c.className = 'card';
      c.innerHTML = `<div class="n">${v}</div><div class="l">${n} — ${esc(l)}</div>`;
      rollupEl.appendChild(c);
    }
    const lobs = (rollup.lobs || []);
    if (lobs.length) {
      const c = document.createElement('div');
      c.className = 'card';
      c.innerHTML = `<div class="n">${lobs.length}</div><div class="l">LOB${lobs.length > 1 ? 's' : ''} — ${lobs.map(esc).join(' · ')}</div>`;
      rollupEl.appendChild(c);
    }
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
      <td>${esc((r.specialties || []).join(' · '))}</td>
      <td>${esc((r.counties || []).map(c => c.charAt(0).toUpperCase() + c.slice(1)).join(' · '))}</td>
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
                     ['Members', (rollup.members || 0).toLocaleString(), 'in current scope'],
                     ['Counties', (rollup.counties || []).length, (rollup.counties || []).slice(0, 6).map(c => c.charAt(0).toUpperCase() + c.slice(1)).join(' · ') + ((rollup.counties || []).length > 6 ? ' · …' : '')],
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

function renderSelection() {
  const sel = state.selection || {counties: null, specialties: null, radius_miles: null};
  const counties = state.selection_counties || [];
  const specialties = state.selection_specialties || [];
  const checkedCounties = sel.counties ? new Set(sel.counties) : new Set(counties.map(c => c.county));
  const checkedSpecialties = sel.specialties ? new Set(sel.specialties) : new Set(specialties);

  const countiesHost = document.getElementById('sel-counties');
  countiesHost.innerHTML = counties.map(c => `
    <label class="sel-check">
      <input type="checkbox" name="sel-county" value="${esc(c.county)}" ${checkedCounties.has(c.county) ? 'checked' : ''}>
      <span>${esc(c.county)}</span><span class="muted">${c.members.toLocaleString()}</span>
    </label>`).join('');
  document.getElementById('sel-counties-hint').textContent =
    `${checkedCounties.size}/${counties.length}`;

  const specHost = document.getElementById('sel-specialties');
  specHost.innerHTML = specialties.map(s => `
    <label class="sel-pill ${checkedSpecialties.has(s) ? 'on' : ''}">
      <input type="checkbox" name="sel-specialty" value="${esc(s)}" ${checkedSpecialties.has(s) ? 'checked' : ''}>
      ${esc(s)}
    </label>`).join('');
  document.getElementById('sel-specialties-hint').textContent =
    `${checkedSpecialties.size}/${specialties.length}`;

  const globalOn = sel.radius_miles != null;
  const mode = globalOn ? 'global' : 'dataset';
  document.querySelectorAll('input[name="sel-radius-mode"]').forEach(r => { r.checked = r.value === mode; });
  const radiusInput = document.getElementById('sel-radius-miles');
  radiusInput.value = globalOn ? sel.radius_miles : 15;
  radiusInput.disabled = !globalOn;

  // keep pill styling in sync on change
  specHost.querySelectorAll('input[type=checkbox]').forEach(cb => {
    cb.addEventListener('change', () => {
      cb.closest('.sel-pill').classList.toggle('on', cb.checked);
      const n = [...specHost.querySelectorAll('input[type=checkbox]:checked')].length;
      document.getElementById('sel-specialties-hint').textContent = `${n}/${specialties.length}`;
    });
  });
  countiesHost.querySelectorAll('input[type=checkbox]').forEach(cb => {
    cb.addEventListener('change', () => {
      const n = [...countiesHost.querySelectorAll('input[type=checkbox]:checked')].length;
      document.getElementById('sel-counties-hint').textContent = `${n}/${counties.length}`;
    });
  });
}

async function applySelection() {
  const btn = document.getElementById('sel-apply');
  btn.disabled = true;
  const logLine = document.getElementById('sel-status');
  if (logLine) logLine.textContent = 'rebuilding engine…';
  const counties = [...document.querySelectorAll('#sel-counties input[type=checkbox]:checked')].map(i => i.value);
  const specialties = [...document.querySelectorAll('#sel-specialties input[type=checkbox]:checked')].map(i => i.value);
  const radiusRadio = document.querySelector('input[name="sel-radius-mode"]:checked').value;
  const radius = radiusRadio === 'global'
    ? parseFloat(document.getElementById('sel-radius-miles').value)
    : null;
  const allCounties = (state.selection_counties || []).length;
  const allSpecialties = (state.selection_specialties || []).length;
  const body = {
    counties: counties.length === allCounties ? null : counties,
    specialties: specialties.length === allSpecialties ? null : specialties,
    radius: radius,
  };
  try {
    const data = await api('/api/set_selection', body);
    if (data.error) {
      state.log = data.error;
      btn.disabled = false;
      if (logLine) logLine.textContent = data.error;
      return;
    }
    state.selection = data.selection || state.selection;
    state.selection_counties = data.selection_counties || state.selection_counties;
    state.selection_specialties = data.selection_specialties || state.selection_specialties;
    state.score = data.score; state.access = data.access; state.distance = data.distance;
    state.access_weight = data.access_weight; state.distance_weight = data.distance_weight;
    state.weights = data.weights || {}; state.roster = data.roster || []; state.aside = data.aside || [];
    state.providers = data.providers || 0; state.rows = data.rows || [];
    state.payer_roster = data.payer_roster || []; state.payer_rollup = data.payer_rollup || null;
    state.universe_rollup = data.universe_rollup || state.universe_rollup;
    state.universe_offset = 0; state.universe_q = ''; state.universe_state = ''; state.universe_specialty = ''; state.universe_county = '';
    state.plan = null;
    state.log = data.log || state.log;
    render();
  } catch (err) {
    state.log = String(err);
  } finally {
    btn.disabled = false;
    if (logLine) logLine.textContent = '';
  }
}

document.getElementById('sel-apply').addEventListener('click', applySelection);
document.getElementById('sel-reset').addEventListener('click', async () => {
  const btn = document.getElementById('sel-apply');
  btn.disabled = true;
  try {
    const data = await api('/api/set_selection', { counties: null, specialties: null, radius: null });
    if (data.error) { state.log = data.error; return; }
    state.selection = data.selection || null;
    state.selection_counties = data.selection_counties || state.selection_counties;
    state.selection_specialties = data.selection_specialties || state.selection_specialties;
    state.score = data.score; state.access = data.access; state.distance = data.distance;
    state.access_weight = data.access_weight; state.distance_weight = data.distance_weight;
    state.weights = data.weights || {}; state.roster = data.roster || []; state.aside = data.aside || [];
    state.providers = data.providers || 0; state.rows = data.rows || [];
    state.payer_roster = data.payer_roster || []; state.payer_rollup = data.payer_rollup || null;
    state.universe_rollup = data.universe_rollup || state.universe_rollup;
    state.universe_offset = 0; state.universe_q = ''; state.universe_state = ''; state.universe_specialty = ''; state.universe_county = '';
    state.plan = null;
    state.log = data.log || state.log;
    render();
  } catch (err) {
    state.log = String(err);
  } finally {
    btn.disabled = false;
  }
});
document.querySelectorAll('input[name="sel-radius-mode"]').forEach(r => {
  r.addEventListener('change', () => {
    const globalOn = document.querySelector('input[name="sel-radius-mode"]:checked').value === 'global';
    document.getElementById('sel-radius-miles').disabled = !globalOn;
  });
});
document.getElementById('sel-radius-miles').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') applySelection();
});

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
  renderGeography();
  renderSelection();
  state.score = data.score;
  state.access = data.access;
  state.distance = data.distance;
  state.access_weight = data.access_weight;
  state.distance_weight = data.distance_weight;
  state.weights = data.weights || {};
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
    <span class="obj-label"><input type="checkbox" id="obj-dist-toggle" ${dOn ? 'checked' : ''}> Distance</span>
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
    <span class="obj-label">Access <span class="muted">— remainder</span></span>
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

  total.innerHTML = `non-access weights <b>${Math.round(objTotal() * 100)}%</b> · access remainder <b>${Math.round(objRemainder() * 100)}%</b> · instant re-score · re-optimize stays explicit above`;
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

function renderGeography() {
  const sel = document.getElementById('geo-select');
  const count = document.getElementById('geo-count');
  const scopes = state.scopes || [];
  sel.innerHTML = '';
  for (const sc of scopes) {
    const opt = document.createElement('option');
    opt.value = sc.id;
    opt.textContent = sc.id === (state.scope && state.scope.id) ? `${sc.label} · current` : sc.label;
    opt.disabled = !sc.enabled;
    opt.title = sc.description;
    sel.appendChild(opt);
  }
  if (state.scope && state.scope.id) sel.value = state.scope.id;
  if (count) count.textContent = state.scope && state.scope.label ? state.scope.label : '';
}

document.getElementById('geo-select').addEventListener('change', async (e) => {
  const sel = e.target;
  const scopeId = sel.value;
  if (!scopeId || scopeId === (state.scope && state.scope.id)) { sel.value = state.scope ? state.scope.id : ''; return; }
  const sc = (state.scopes || []).find(s => s.id === scopeId);
  if (sc && !sc.enabled) { sel.value = state.scope.id; return; }
  sel.disabled = true;
  const logLine = document.getElementById('geo-count');
  if (logLine) logLine.textContent = 'rebuilding engine…';
  try {
    const data = await api('/api/set_geography', { scope: scopeId });
    if (data.error) {
      state.log = data.error;
    }
    state.scope = data.scope;
    state.scopes = data.scopes || state.scopes;
    state.score = data.score; state.access = data.access; state.distance = data.distance;
    state.access_weight = data.access_weight; state.distance_weight = data.distance_weight;
    state.weights = data.weights || {}; state.roster = data.roster || []; state.aside = data.aside || [];
    state.providers = data.providers || 0; state.rows = data.rows || [];
    state.payer_roster = data.payer_roster || []; state.payer_rollup = data.payer_rollup || null;
    state.universe_rollup = data.universe_rollup || state.universe_rollup;
    state.universe_offset = 0; state.universe_q = ''; state.universe_state = ''; state.universe_specialty = ''; state.universe_county = '';
    state.plan = null;
    state.log = data.log || state.log;
    render();
  } finally {
    sel.disabled = false;
    sel.value = state.scope ? state.scope.id : '';
  }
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

refresh();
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
            # How much of this entity is visible in the current (scope/selection) view?
            in_scope += 1 if providers_here else 0
        payer_rollup = {
            "entities": len(payer_roster),
            "providers": sum(r["providers"] for r in payer_roster),
            "specialties": sorted({sp for r in payer_roster for sp in r["specialties"]}),
            "counties": sorted({c for r in payer_roster for c in r["counties"]}),
            "lobs": sorted({lob for r in payer_roster for lob in r["lobs"]}),
            "in_scope": in_scope,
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
            "roster": self.engine.roster_entities(),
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
