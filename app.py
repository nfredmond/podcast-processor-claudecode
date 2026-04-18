"""Welcome to Grass Valley — local episode processor.

Single-file HTTP server + HTML GUI. Drop a WAV, pick settings, run pipeline,
watch progress over Server-Sent Events.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pipeline
from pipeline import LOGS, Episode, Settings, slugify

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = int(os.environ.get("GVP_PORT", "8190"))
UPLOADS = ROOT / "uploads"
UPLOADS.mkdir(exist_ok=True)
LOGS.mkdir(exist_ok=True)
pipeline.EPISODES.mkdir(parents=True, exist_ok=True)

# job_id -> dict(episode, events: queue, result, error, thread)
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


# ----- HTML payload -----

INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Welcome to Grass Valley — Episode Processor</title>
<style>
  :root {
    --bg: #0f1115;
    --panel: #171a20;
    --panel2: #1d2129;
    --border: #2b3140;
    --text: #e6e7ea;
    --muted: #8b93a7;
    --accent: #f5a623;
    --accent2: #7ab8ff;
    --ok: #4bd37b;
    --err: #ff6b6b;
    --pending: #555b6d;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text); font-family: ui-sans-serif, system-ui, "Segoe UI", Roboto, sans-serif; }
  body { max-width: 1100px; margin: 0 auto; padding: 24px; }
  header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 16px; }
  h1 { font-size: 22px; margin: 0; letter-spacing: 0.2px; }
  h1 .sub { color: var(--muted); font-weight: 400; margin-left: 8px; font-size: 13px; }
  .badges { display: flex; gap: 8px; flex-wrap: wrap; }
  .badge { background: var(--panel2); border: 1px solid var(--border); padding: 4px 10px; border-radius: 999px; font-size: 11px; color: var(--muted); }
  .badge.ok { color: var(--ok); border-color: rgba(75,211,123,0.4); }
  .badge.err { color: var(--err); border-color: rgba(255,107,107,0.4); }
  .panel { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 18px; margin-bottom: 16px; }
  .dropzone { border: 2px dashed var(--border); border-radius: 12px; padding: 44px 18px; text-align: center; cursor: pointer; transition: border-color 120ms, background 120ms; }
  .dropzone.hover { border-color: var(--accent); background: rgba(245,166,35,0.05); }
  .dropzone .big { font-size: 20px; letter-spacing: 0.5px; margin-bottom: 6px; }
  .dropzone .muted { color: var(--muted); font-size: 13px; }
  .grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 16px; }
  label.row { display: flex; flex-direction: column; gap: 6px; }
  label.row > span { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.4px; }
  select, input[type=text] { background: var(--panel2); border: 1px solid var(--border); color: var(--text); padding: 8px 10px; border-radius: 8px; font-size: 14px; }
  .checks { display: flex; flex-wrap: wrap; gap: 12px; }
  .check { display: flex; align-items: center; gap: 6px; background: var(--panel2); border: 1px solid var(--border); padding: 6px 10px; border-radius: 8px; font-size: 13px; }
  .primary-picker { display: flex; gap: 12px; }
  button.primary { background: var(--accent); color: #1a1300; border: none; padding: 12px 18px; border-radius: 10px; font-weight: 700; font-size: 15px; cursor: pointer; }
  button.primary:disabled { opacity: 0.5; cursor: not-allowed; }
  button.ghost { background: transparent; color: var(--text); border: 1px solid var(--border); padding: 10px 14px; border-radius: 8px; cursor: pointer; }
  .actions { display: flex; gap: 12px; align-items: center; margin-top: 16px; }
  #queueSummary { color: var(--muted); font-size: 13px; margin-left: auto; }
  #queueList { display: flex; flex-direction: column; gap: 6px; margin-top: 12px; }
  #queueList:empty { display: none; }
  .qitem { display: flex; align-items: center; gap: 10px; background: var(--panel2); border: 1px solid var(--border); border-radius: 8px; padding: 8px 12px; font-size: 13px; }
  .qitem .qdot { width: 8px; height: 8px; border-radius: 50%; background: var(--pending); flex-shrink: 0; }
  .qitem.running .qdot { background: var(--accent); box-shadow: 0 0 0 3px rgba(245,166,35,0.25); animation: pulse 1s infinite; }
  .qitem.done .qdot { background: var(--ok); }
  .qitem.failed .qdot { background: var(--err); }
  .qitem.cancelled .qdot { background: var(--muted); }
  .qitem .qname { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .qitem .qsize { color: var(--muted); font-size: 11px; flex-shrink: 0; }
  .qitem .qstatus { color: var(--muted); font-size: 11px; flex-shrink: 0; }
  .qitem button.qrm { background: transparent; color: var(--muted); border: 0; cursor: pointer; font-size: 14px; padding: 0 4px; }
  .qitem button.qrm:hover { color: var(--err); }
  .batch-log { background: #0b0d12; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; font-family: ui-monospace, Menlo, monospace; font-size: 12px; color: #b7bccc; max-height: 200px; overflow: auto; }
  .batch-log .bline { padding: 2px 0; }
  .batch-log .bline .berr { color: var(--err); }
  .batch-log .bline .bok { color: var(--ok); }
  .intro-info { display: flex; align-items: center; gap: 8px; margin-top: 4px; font-size: 12px; }
  .intro-info .muted { color: var(--muted); flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .intro-info .ok { color: var(--ok); }
  .intro-info .err { color: var(--err); }
  button.btn-sm { padding: 4px 10px; font-size: 12px; }
  .out-root { display: flex; gap: 8px; align-items: center; }
  .out-root input { flex: 1; min-width: 0; }
  .out-root-info { font-size: 11px; margin-top: 4px; }
  .out-root-info.ok { color: var(--ok); }
  .out-root-info.err { color: var(--err); }
  .steps { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 8px; }
  .step { background: var(--panel2); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; font-size: 13px; display: flex; justify-content: space-between; align-items: center; }
  .step .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--pending); }
  .step.running .dot { background: var(--accent); box-shadow: 0 0 0 4px rgba(245,166,35,0.2); animation: pulse 1s infinite; }
  .step.done .dot { background: var(--ok); }
  .step.failed .dot { background: var(--err); }
  @keyframes pulse { 50% { opacity: 0.5; } }
  .log { background: #0b0d12; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; font-family: ui-monospace, Menlo, monospace; font-size: 12px; color: #b7bccc; max-height: 280px; overflow: auto; white-space: pre-wrap; }
  .log .err { color: var(--err); }
  .summaries { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 12px; }
  .summary { background: var(--panel2); border: 1px solid var(--border); border-radius: 8px; padding: 12px; }
  .summary h3 { margin: 0 0 6px 0; font-size: 14px; display: flex; justify-content: space-between; align-items: center; }
  .summary p { margin: 0; font-size: 13px; line-height: 1.55; color: #d6d9e2; }
  .summary .meta { color: var(--muted); font-size: 11px; font-weight: 400; }
  .files { display: flex; flex-wrap: wrap; gap: 8px; font-size: 13px; }
  .files .pill { background: var(--panel2); border: 1px solid var(--border); border-radius: 999px; padding: 6px 10px; }
  .hidden { display: none !important; }
  footer { color: var(--muted); font-size: 11px; text-align: center; margin-top: 24px; }
</style>
</head>
<body>
<header>
  <h1>Welcome to Grass Valley <span class="sub">episode processor · linux</span></h1>
  <div class="badges" id="healthBadges"></div>
</header>

<div class="panel">
  <div class="dropzone" id="drop">
    <div class="big">DROP EPISODE WAV(S) HERE</div>
    <div class="muted">or click to select one or more .wav files</div>
    <input type="file" id="file" accept=".wav,.WAV" multiple style="display:none">
  </div>
  <div id="queueList"></div>
</div>

<div class="panel">
  <div class="grid">
    <label class="row">
      <span>Quality</span>
      <select id="quality">
        <option value="fastest">Fastest</option>
        <option value="balanced" selected>Balanced</option>
        <option value="high">High</option>
      </select>
    </label>
    <label class="row">
      <span>Resolution</span>
      <select id="resolution">
        <option value="720">720p</option>
        <option value="1080" selected>1080p</option>
        <option value="2160">4K</option>
      </select>
    </label>
    <label class="row">
      <span>Encoder</span>
      <select id="encoder">
        <option value="auto" selected>Auto (prefer NVENC)</option>
        <option value="nvenc">Force NVENC</option>
        <option value="cpu">CPU (libx264)</option>
      </select>
    </label>
    <label class="row">
      <span>Whisper model</span>
      <select id="whisperModel">
        <option value="tiny">tiny (fast, lower quality)</option>
        <option value="base">base</option>
        <option value="small">small</option>
        <option value="medium">medium</option>
        <option value="large-v3" selected>large-v3 (best)</option>
      </select>
    </label>
    <label class="row">
      <span>Include intro.wav</span>
      <select id="includeIntro">
        <option value="true" selected>Yes</option>
        <option value="false">No</option>
      </select>
      <div class="intro-info">
        <span id="introInfo" class="muted">loading intro…</span>
        <button type="button" class="ghost btn-sm" id="replaceIntroBtn">Replace…</button>
        <input type="file" id="introFile" accept=".wav,.WAV" style="display:none">
      </div>
    </label>
    <label class="row">
      <span>Episode number override</span>
      <input type="text" id="episodeNumber" placeholder="auto from filename (#NN)">
    </label>
    <label class="row" style="grid-column: 1 / -1;">
      <span>Output folder</span>
      <div class="out-root">
        <input type="text" id="outputRootInput" placeholder="/absolute/path/to/episodes">
        <button type="button" class="ghost btn-sm" id="saveOutputRootBtn">Save</button>
        <button type="button" class="ghost btn-sm" id="resetOutputRootBtn">Reset</button>
      </div>
      <div class="out-root-info muted" id="outputRootInfo">loading…</div>
    </label>
  </div>

  <div style="margin-top: 16px;">
    <div style="font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.4px; margin-bottom: 8px;">Run summaries</div>
    <div class="checks">
      <label class="check"><input type="checkbox" id="runClaude" checked> Claude Code CLI</label>
      <label class="check"><input type="checkbox" id="runCodex" checked> GPT Codex CLI</label>
      <label class="check"><input type="checkbox" id="runOllama" checked> Ollama (qwen3-coder-emergency)</label>
    </div>
  </div>

  <div style="margin-top: 16px;">
    <div style="font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.4px; margin-bottom: 8px;">Primary for title + clipboard</div>
    <div class="primary-picker">
      <label class="check"><input type="radio" name="primary" value="claude" checked> Claude</label>
      <label class="check"><input type="radio" name="primary" value="codex"> Codex</label>
      <label class="check"><input type="radio" name="primary" value="ollama"> Ollama</label>
    </div>
  </div>

  <div class="actions">
    <button class="primary" id="runBtn" disabled>Process Episode</button>
    <button class="ghost hidden" id="cancelBtn">Cancel</button>
    <button class="ghost hidden" id="clearQueueBtn">Clear queue</button>
    <div id="queueSummary">No files selected</div>
  </div>
</div>

<div class="panel hidden" id="batchPanel">
  <div style="font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.4px; margin-bottom: 8px;">Batch progress</div>
  <div class="batch-log" id="batchLog"></div>
</div>

<div class="panel hidden" id="progressPanel">
  <div style="font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.4px; margin-bottom: 8px;">Progress</div>
  <div class="steps" id="steps"></div>
  <div style="font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.4px; margin: 16px 0 8px;">Log</div>
  <div class="log" id="log"></div>
</div>

<div class="panel hidden" id="resultPanel">
  <div style="display:flex; justify-content: space-between; align-items: center; margin-bottom: 12px;">
    <div>
      <div style="font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:0.4px;">Result</div>
      <div id="finalTitle" style="font-size: 16px; font-weight: 700;"></div>
    </div>
    <div class="actions" style="margin:0;">
      <button class="ghost" id="openFolderBtn">Open folder</button>
      <button class="ghost" id="copyPrimaryBtn">Copy primary summary</button>
    </div>
  </div>
  <div class="files" id="fileList"></div>
  <div style="font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.4px; margin: 16px 0 8px;">Summaries</div>
  <div class="summaries" id="summaryList"></div>
</div>

<footer>Welcome to Grass Valley · hosts Maxx and Lindsay · processor runs locally on <span id="hostPort"></span></footer>

<script>
const $ = (id) => document.getElementById(id);
const state = {
  queue: [],           // [{id, file, status: "pending|running|done|failed|cancelled", jobId, result, error, slug}]
  currentIdx: -1,
  running: false,
  aborted: false,
  eventSource: null,
  primarySummary: "",
  folder: "",
};
let nextQid = 1;

const STEPS = [
  ["stage", "Stage"],
  ["concat", "Concat"],
  ["mp4", "MP4"],
  ["wav", "WAV"],
  ["tiny_mp3", "Tiny MP3"],
  ["transcribe", "Transcribe"],
  ["summary_claude", "Summary · Claude"],
  ["summary_codex", "Summary · Codex"],
  ["summary_ollama", "Summary · Ollama"],
  ["title", "Title"],
  ["finalize", "Finalize"],
];

function renderSteps() {
  const el = $("steps");
  el.innerHTML = "";
  for (const [key, label] of STEPS) {
    const d = document.createElement("div");
    d.className = "step";
    d.id = `step-${key}`;
    d.innerHTML = `<span>${label}</span><span class="dot"></span>`;
    el.appendChild(d);
  }
}

function setStep(key, status) {
  const el = document.getElementById(`step-${key}`);
  if (!el) return;
  el.classList.remove("running", "done", "failed");
  if (status === "running") el.classList.add("running");
  else if (status === "done") el.classList.add("done");
  else if (status === "failed") el.classList.add("failed");
}

function appendLog(text, isErr) {
  const log = $("log");
  const line = document.createElement("div");
  if (isErr) line.className = "err";
  line.textContent = text;
  log.appendChild(line);
  log.scrollTop = log.scrollHeight;
}

$("drop").addEventListener("click", () => $("file").click());
$("drop").addEventListener("dragover", (e) => { e.preventDefault(); $("drop").classList.add("hover"); });
$("drop").addEventListener("dragleave", () => $("drop").classList.remove("hover"));
$("drop").addEventListener("drop", (e) => {
  e.preventDefault();
  $("drop").classList.remove("hover");
  acceptFiles(e.dataTransfer.files);
});
$("file").addEventListener("change", (e) => {
  acceptFiles(e.target.files);
  e.target.value = "";
});

function acceptFiles(files) {
  if (state.running) { alert("Batch is running — cancel it first to add files."); return; }
  const wavs = [];
  const rejected = [];
  for (const f of files) {
    if (/\.wav$/i.test(f.name)) wavs.push(f);
    else rejected.push(f.name);
  }
  if (rejected.length) alert("Skipped non-WAV: " + rejected.join(", "));
  for (const f of wavs) {
    state.queue.push({ id: nextQid++, file: f, status: "pending", jobId: null, result: null, error: null, slug: null });
  }
  renderQueue();
}

function removeFromQueue(id) {
  if (state.running) return;
  state.queue = state.queue.filter((it) => it.id !== id);
  renderQueue();
}

function clearQueue() {
  if (state.running) return;
  state.queue = [];
  renderQueue();
}

function renderQueue() {
  const list = $("queueList");
  list.innerHTML = "";
  for (const item of state.queue) {
    const row = document.createElement("div");
    row.className = `qitem ${item.status}`;
    const sizeMb = (item.file.size / 1024 / 1024).toFixed(1);
    const statusText = item.status === "pending" ? "" : item.status;
    row.innerHTML = `
      <span class="qdot"></span>
      <span class="qname"></span>
      <span class="qsize">${sizeMb} MB</span>
      <span class="qstatus">${statusText}</span>
      <button class="qrm" title="Remove">&times;</button>
    `;
    row.querySelector(".qname").textContent = item.file.name;
    const rm = row.querySelector(".qrm");
    rm.addEventListener("click", () => removeFromQueue(item.id));
    if (state.running) rm.disabled = true;
    list.appendChild(row);
  }
  updateRunBtn();
}

function updateRunBtn() {
  const btn = $("runBtn");
  const clearBtn = $("clearQueueBtn");
  const epInput = $("episodeNumber");
  const n = state.queue.length;
  const pending = state.queue.filter((it) => it.status === "pending").length;
  const batchy = n > 1;
  $("queueSummary").textContent = n === 0 ? "No files selected" : `${n} in queue · ${pending} pending`;
  epInput.disabled = batchy;
  epInput.placeholder = batchy
    ? "ignored in batch mode — per-filename #NN used"
    : "auto from filename (#NN)";
  if (state.running) {
    btn.disabled = true;
    btn.textContent = `Processing ${state.currentIdx + 1} of ${n}…`;
    clearBtn.classList.add("hidden");
  } else {
    btn.disabled = pending === 0;
    btn.textContent = batchy ? `Process Batch (${n})` : "Process Episode";
    clearBtn.classList.toggle("hidden", n === 0);
  }
}

function setQueueItemStatus(item, status) {
  item.status = status;
  renderQueue();
}

function addBatchLog(text, cls) {
  const log = $("batchLog");
  const line = document.createElement("div");
  line.className = "bline";
  const span = document.createElement("span");
  if (cls) span.className = cls;
  span.textContent = text;
  line.appendChild(span);
  log.appendChild(line);
  log.scrollTop = log.scrollHeight;
}

function settings(batchMode) {
  const primary = document.querySelector('input[name="primary"]:checked').value;
  return {
    include_intro: $("includeIntro").value === "true",
    encoder: $("encoder").value,
    quality: $("quality").value,
    resolution: $("resolution").value,
    whisper_model: $("whisperModel").value,
    run_claude: $("runClaude").checked,
    run_codex: $("runCodex").checked,
    run_ollama: $("runOllama").checked,
    primary_summarizer: primary,
    // In batch mode, ignore the manual #NN override — each file gets its own
    // number extracted from the filename (or falls back to the auto default).
    episode_number: batchMode ? "" : $("episodeNumber").value,
  };
}

$("runBtn").addEventListener("click", () => {
  if (state.running) return;
  const pending = state.queue.filter((it) => it.status === "pending");
  if (!pending.length) return;
  startBatch();
});

$("clearQueueBtn").addEventListener("click", clearQueue);

async function startBatch() {
  state.running = true;
  state.aborted = false;
  $("cancelBtn").classList.remove("hidden");
  $("resultPanel").classList.add("hidden");
  const batchMode = state.queue.length > 1;
  if (batchMode) {
    $("batchPanel").classList.remove("hidden");
    $("batchLog").innerHTML = "";
    addBatchLog(`starting batch of ${state.queue.length} episode(s)`);
  } else {
    $("batchPanel").classList.add("hidden");
  }
  updateRunBtn();

  for (let i = 0; i < state.queue.length; i++) {
    if (state.aborted) break;
    const item = state.queue[i];
    if (item.status !== "pending") continue;
    state.currentIdx = i;
    updateRunBtn();
    if (batchMode) addBatchLog(`[${i + 1}/${state.queue.length}] ${item.file.name}`);
    try {
      await processOne(item, batchMode);
      if (batchMode) addBatchLog(`[${i + 1}/${state.queue.length}] ✓ ${item.slug || "done"}`, "bok");
    } catch (e) {
      item.error = String(e && e.message || e);
      item.status = state.aborted ? "cancelled" : "failed";
      if (batchMode) addBatchLog(`[${i + 1}/${state.queue.length}] ✗ ${item.error}`, "berr");
      renderQueue();
    }
  }

  state.running = false;
  state.currentIdx = -1;
  $("cancelBtn").classList.add("hidden");
  if (batchMode) {
    const done = state.queue.filter((it) => it.status === "done").length;
    const failed = state.queue.filter((it) => it.status === "failed").length;
    addBatchLog(`batch finished · ${done} ok · ${failed} failed`, failed ? "berr" : "bok");
  }
  updateRunBtn();
}

async function processOne(item, batchMode) {
  $("progressPanel").classList.remove("hidden");
  $("log").innerHTML = "";
  renderSteps();
  setQueueItemStatus(item, "running");
  appendLog(`uploading ${item.file.name}...`);

  const form = new FormData();
  form.append("file", item.file);
  const up = await fetch("/api/upload", { method: "POST", body: form });
  if (!up.ok) throw new Error(`upload failed: ${await up.text()}`);
  const { job_id, slug } = await up.json();
  item.jobId = job_id;
  item.slug = slug;
  appendLog(`job ${job_id} queued`);

  const run = await fetch("/api/run", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ job_id, settings: settings(batchMode) }),
  });
  if (!run.ok) throw new Error(`run failed: ${await run.text()}`);

  return await new Promise((resolve, reject) => {
    const es = new EventSource(`/api/events?job=${job_id}`);
    state.eventSource = es;
    es.onmessage = (ev) => {
      try {
        const d = JSON.parse(ev.data);
        if (d.kind === "step") {
          setStep(d.step, d.status);
          if (d.detail && typeof d.detail.percent === "number") {
            appendLog(`[${d.step}] ${d.status}  ${d.detail.percent}%`);
          } else {
            const detail = d.detail && Object.keys(d.detail).length ? `  ${JSON.stringify(d.detail)}` : "";
            appendLog(`[${d.step}] ${d.status}${detail}`, d.status === "failed");
          }
        } else if (d.kind === "done") {
          appendLog("done");
          es.close();
          state.eventSource = null;
          item.result = d.result;
          item.status = "done";
          renderQueue();
          showResult(d.result);
          resolve();
        } else if (d.kind === "error") {
          appendLog(`ERROR: ${d.error}`, true);
          es.close();
          state.eventSource = null;
          reject(new Error(d.error));
        }
      } catch (e) { appendLog(`bad event: ${ev.data}`, true); }
    };
    es.onerror = () => {
      es.close();
      state.eventSource = null;
      reject(new Error("event stream closed"));
    };
  });
}

$("cancelBtn").addEventListener("click", async () => {
  state.aborted = true;
  const current = state.queue[state.currentIdx];
  if (current && current.jobId) {
    await fetch(`/api/cancel/${current.jobId}`, { method: "POST" });
    appendLog("cancel requested");
    addBatchLog("cancel requested — remaining episodes will be skipped", "berr");
  }
});

function showResult(r) {
  $("resultPanel").classList.remove("hidden");
  $("finalTitle").textContent = r.mp4 ? r.mp4.split("/").pop().replace(/\.mp4$/, "") : "Episode";
  const files = $("fileList");
  files.innerHTML = "";
  const paths = [
    ["MP4", r.mp4],
    ["WAV", r.wav],
    ["Transcript", r.transcript_path],
    ["Folder", r.folder],
  ];
  for (const [label, path] of paths) {
    if (!path) continue;
    const pill = document.createElement("span");
    pill.className = "pill";
    pill.textContent = `${label}: ${path.split("/").pop()}`;
    pill.title = path;
    files.appendChild(pill);
  }
  const sum = $("summaryList");
  sum.innerHTML = "";
  for (const [name, info] of Object.entries(r.summaries || {})) {
    const d = document.createElement("div");
    d.className = "summary";
    const meta = info.error ? `<span class="meta err">failed</span>` : `<span class="meta">${info.words} words · ${info.seconds}s</span>`;
    d.innerHTML = `<h3>${name}${meta}</h3><p>${(info.text || info.error || "").replace(/</g,"&lt;")}</p>`;
    sum.appendChild(d);
  }
  state.primarySummary = r.primary_summary || "";
  state.folder = r.folder;
}

$("openFolderBtn").addEventListener("click", async () => {
  if (!state.folder) return;
  await fetch(`/api/open?path=${encodeURIComponent(state.folder)}`);
});

$("copyPrimaryBtn").addEventListener("click", async () => {
  if (!state.primarySummary) return;
  try {
    await navigator.clipboard.writeText(state.primarySummary);
    $("copyPrimaryBtn").textContent = "Copied!";
    setTimeout(() => { $("copyPrimaryBtn").textContent = "Copy primary summary"; }, 1500);
  } catch (e) {
    alert("Clipboard write failed: " + e);
  }
});

async function loadHealth() {
  const r = await fetch("/api/health");
  const h = await r.json();
  const badges = $("healthBadges");
  badges.innerHTML = "";
  const items = [
    ["ffmpeg", h.ffmpeg],
    ["nvenc", h.nvenc],
    ["whisper", h.whisper],
    ["claude", h.claude],
    ["codex", h.codex],
    ["ollama", h.ollama],
  ];
  for (const [name, ok] of items) {
    const b = document.createElement("span");
    b.className = "badge " + (ok ? "ok" : "err");
    b.textContent = `${name}${ok ? "" : " ✗"}`;
    badges.appendChild(b);
  }
  $("hostPort").textContent = h.host_port || "";
  if (!h.nvenc) {
    const b = document.createElement("span");
    b.className = "badge";
    b.textContent = "CPU encode";
    badges.appendChild(b);
  }
}

async function loadIntroInfo() {
  const el = $("introInfo");
  try {
    const r = await fetch("/api/intro");
    const d = await r.json();
    if (!r.ok || !d.exists) {
      el.textContent = "intro.wav missing in assets/";
      el.className = "err";
      return;
    }
    const sizeMb = (d.size / 1024 / 1024).toFixed(1);
    const when = new Date(d.mtime * 1000).toLocaleString();
    el.textContent = `${d.name} · ${sizeMb} MB · ${when}`;
    el.className = "muted";
  } catch (e) {
    el.textContent = "failed to read intro info";
    el.className = "err";
  }
}

$("replaceIntroBtn").addEventListener("click", () => $("introFile").click());
$("introFile").addEventListener("change", async (e) => {
  const f = e.target.files[0];
  e.target.value = "";
  if (!f) return;
  if (!/\.wav$/i.test(f.name)) { alert("Intro must be a .wav file"); return; }
  const btn = $("replaceIntroBtn");
  btn.disabled = true;
  const prev = btn.textContent;
  btn.textContent = "Uploading…";
  try {
    const form = new FormData();
    form.append("file", f);
    const r = await fetch("/api/intro", { method: "POST", body: form });
    if (!r.ok) throw new Error(await r.text());
    await loadIntroInfo();
    btn.textContent = "Replaced";
    setTimeout(() => { btn.textContent = prev; }, 1500);
  } catch (err) {
    alert("Replace failed: " + err);
    btn.textContent = prev;
  } finally {
    btn.disabled = false;
  }
});

async function loadOutputRoot() {
  const el = $("outputRootInfo");
  const input = $("outputRootInput");
  try {
    const r = await fetch("/api/output-root");
    const d = await r.json();
    input.value = d.path || "";
    el.textContent = d.is_default
      ? `default (inside app) · ${d.path}`
      : `custom · ${d.path}`;
    el.className = "out-root-info " + (d.is_default ? "muted" : "ok");
  } catch (e) {
    el.textContent = "failed to read output folder";
    el.className = "out-root-info err";
  }
}

async function postOutputRoot(body) {
  const saveBtn = $("saveOutputRootBtn");
  const resetBtn = $("resetOutputRootBtn");
  saveBtn.disabled = true;
  resetBtn.disabled = true;
  try {
    const r = await fetch("/api/output-root", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!r.ok) throw new Error(await r.text());
    await loadOutputRoot();
  } catch (err) {
    alert("Output folder update failed: " + err);
  } finally {
    saveBtn.disabled = false;
    resetBtn.disabled = false;
  }
}

$("saveOutputRootBtn").addEventListener("click", () => {
  const path = $("outputRootInput").value.trim();
  if (!path) { alert("Enter an absolute path, or click Reset to use the default."); return; }
  postOutputRoot({ path });
});
$("resetOutputRootBtn").addEventListener("click", () => postOutputRoot({ reset: true }));

renderSteps();
loadHealth();
loadIntroInfo();
loadOutputRoot();
</script>
</body>
</html>
"""


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def json_response(handler: BaseHTTPRequestHandler, payload: dict, status: int = 200) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def text_response(handler: BaseHTTPRequestHandler, text: str, status: int = 200, content_type: str = "text/plain; charset=utf-8") -> None:
    body = text.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def run_job(job_id: str) -> None:
    job = JOBS[job_id]
    ep: Episode = job["episode"]
    q: "queue.Queue[dict]" = job["events"]

    def progress(step: str, status: str, detail: dict) -> None:
        q.put({"kind": "step", "step": step, "status": status, "detail": detail})

    ep.progress = progress
    try:
        result = pipeline.run_pipeline(ep)
        job["result"] = result
        q.put({"kind": "done", "result": result})
    except Exception as e:
        err = f"{e}\n{traceback.format_exc()[:800]}"
        job["error"] = err
        q.put({"kind": "error", "error": str(e)})
    finally:
        q.put({"kind": "__eof__"})


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        line = f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}\n"
        with (LOGS / "processor.log").open("a", encoding="utf-8") as fh:
            fh.write(line)
        sys.stdout.write(line)
        sys.stdout.flush()

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            return text_response(self, INDEX_HTML, content_type="text/html; charset=utf-8")
        if url.path == "/api/health":
            return self._health()
        if url.path == "/api/events":
            qs = parse_qs(url.query)
            job_id = (qs.get("job") or [""])[0]
            return self._sse_events(job_id)
        if url.path == "/api/open":
            qs = parse_qs(url.query)
            path = (qs.get("path") or [""])[0]
            return self._open_path(path)
        if url.path == "/api/intro":
            return self._intro_get()
        if url.path == "/api/output-root":
            return self._output_root_get()
        if url.path == "/api/jobs":
            with JOBS_LOCK:
                data = [
                    {
                        "job_id": jid,
                        "slug": info["episode"].slug,
                        "has_result": bool(info.get("result")),
                        "has_error": bool(info.get("error")),
                    }
                    for jid, info in JOBS.items()
                ]
            return json_response(self, {"jobs": data})
        return text_response(self, "not found", 404)

    def do_POST(self):
        url = urlparse(self.path)
        if url.path == "/api/upload":
            return self._upload()
        if url.path == "/api/intro":
            return self._intro_post()
        if url.path == "/api/output-root":
            return self._output_root_post()
        if url.path == "/api/run":
            return self._run()
        if url.path.startswith("/api/cancel/"):
            job_id = url.path.split("/")[-1]
            return self._cancel(job_id)
        return text_response(self, "not found", 404)

    # ----- handlers -----

    def _health(self):
        ffmpeg_ok = Path(pipeline.FFMPEG).exists()
        claude_ok = shutil.which("claude") is not None
        codex_ok = shutil.which("codex") is not None
        whisper_ok = shutil.which("whisper") is not None
        ollama_ok = False
        try:
            import requests
            r = requests.get("http://127.0.0.1:11434/api/tags", timeout=2)
            ollama_ok = r.ok
        except Exception:
            ollama_ok = False
        json_response(self, {
            "ffmpeg": ffmpeg_ok,
            "ffmpeg_path": pipeline.FFMPEG,
            "nvenc": pipeline.HAS_NVENC,
            "whisper": whisper_ok,
            "claude": claude_ok,
            "codex": codex_ok,
            "ollama": ollama_ok,
            "host_port": f"{HOST}:{PORT}",
        })

    def _output_root_get(self):
        root = pipeline.EPISODES
        default = pipeline.DEFAULT_EPISODES
        json_response(self, {
            "path": str(root),
            "default": str(default),
            "is_default": root.resolve() == default.resolve(),
            "exists": root.exists(),
        })

    def _output_root_post(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or "{}")
        except Exception:
            return text_response(self, "invalid json", 400)
        with JOBS_LOCK:
            for jid, info in JOBS.items():
                t = info.get("thread")
                if t is not None and t.is_alive():
                    return text_response(self, f"cannot change output root while job {jid} is running", 409)
        reset = bool(body.get("reset"))
        path = None if reset else body.get("path", "")
        try:
            new_root, is_default = pipeline.set_output_root(path)
        except (OSError, PermissionError) as e:
            return text_response(self, f"cannot use that path: {e}", 400)
        except Exception as e:
            return text_response(self, f"invalid path: {e}", 400)
        json_response(self, {
            "ok": True,
            "path": str(new_root),
            "is_default": is_default,
        })

    def _intro_get(self):
        intro = pipeline.ASSETS / "intro.wav"
        if not intro.exists():
            return json_response(self, {"exists": False, "path": str(intro)})
        st = intro.stat()
        json_response(self, {
            "exists": True,
            "name": intro.name,
            "path": str(intro),
            "size": st.st_size,
            "mtime": st.st_mtime,
        })

    def _intro_post(self):
        ctype = self.headers.get("Content-Type", "")
        if not ctype.startswith("multipart/form-data"):
            return text_response(self, "expected multipart", 400)
        m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', ctype)
        if not m:
            return text_response(self, "missing boundary", 400)
        boundary = (m.group(1) or m.group(2)).strip()
        total = int(self.headers.get("Content-Length") or 0)
        if total <= 0:
            return text_response(self, "empty body", 400)
        pipeline.ASSETS.mkdir(exist_ok=True)
        tmp = pipeline.ASSETS / "intro.wav.upload.tmp"
        filename = self._stream_multipart_file(boundary, total, tmp)
        if not filename:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            return text_response(self, "no file field found", 400)
        if not filename.lower().endswith(".wav"):
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            return text_response(self, "intro must be a .wav file", 400)
        dest = pipeline.ASSETS / "intro.wav"
        tmp.replace(dest)
        st = dest.stat()
        json_response(self, {
            "ok": True,
            "name": dest.name,
            "size": st.st_size,
            "mtime": st.st_mtime,
        })

    def _upload(self):
        ctype = self.headers.get("Content-Type", "")
        if not ctype.startswith("multipart/form-data"):
            return text_response(self, "expected multipart", 400)
        m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', ctype)
        if not m:
            return text_response(self, "missing boundary", 400)
        boundary = (m.group(1) or m.group(2)).strip()
        total = int(self.headers.get("Content-Length") or 0)
        if total <= 0:
            return text_response(self, "empty body", 400)

        job_id = uuid.uuid4().hex[:12]
        tmp_dest = UPLOADS / f"{job_id}.upload.tmp"
        filename = self._stream_multipart_file(boundary, total, tmp_dest)
        if not filename:
            try:
                tmp_dest.unlink(missing_ok=True)
            except Exception:
                pass
            return text_response(self, "no file field found", 400)
        safe_name = Path(filename).name
        dest = UPLOADS / f"{job_id}-{safe_name}"
        tmp_dest.rename(dest)
        ep = Episode(source_path=dest, slug=slugify(safe_name), settings=Settings())
        with JOBS_LOCK:
            JOBS[job_id] = {"episode": ep, "events": queue.Queue(), "result": None, "error": None, "thread": None}
        json_response(self, {"job_id": job_id, "slug": ep.slug})

    def _stream_multipart_file(self, boundary: str, total: int, dest: Path) -> str | None:
        """Stream a multipart/form-data body to disk and return the first file field's filename.

        Handles large uploads (gigabyte WAVs) by chunking through the stream and
        writing the file-field payload straight to disk. Only the first file
        part is captured — this endpoint only expects one.
        """
        dash_boundary = b"--" + boundary.encode("latin-1")
        read = 0

        def fill(n: int) -> bytes:
            nonlocal read
            remaining = total - read
            take = min(n, remaining)
            data = self.rfile.read(take) if take > 0 else b""
            read += len(data)
            return data

        buf = b""
        # Skip preamble up to first boundary
        while dash_boundary not in buf:
            chunk = fill(65536)
            if not chunk:
                return None
            buf += chunk
        _, _, buf = buf.partition(dash_boundary)
        # Strip trailing CRLF after boundary
        if buf.startswith(b"--"):
            return None
        if buf.startswith(b"\r\n"):
            buf = buf[2:]

        # Parse each part until we find the file field or run out
        while True:
            while b"\r\n\r\n" not in buf:
                chunk = fill(65536)
                if not chunk:
                    return None
                buf += chunk
            header_bytes, _, buf = buf.partition(b"\r\n\r\n")
            headers_text = header_bytes.decode("latin-1", errors="replace")
            disposition = ""
            for line in headers_text.split("\r\n"):
                if line.lower().startswith("content-disposition:"):
                    disposition = line.split(":", 1)[1].strip()
                    break
            dm = re.search(r'filename="([^"]*)"', disposition)
            is_file = bool(dm)
            filename = dm.group(1) if dm else ""

            sep = b"\r\n" + dash_boundary
            out = dest.open("wb") if is_file else None
            try:
                while True:
                    idx = buf.find(sep)
                    if idx != -1:
                        if out is not None:
                            out.write(buf[:idx])
                        buf = buf[idx + len(sep):]
                        break
                    # Keep a small tail so the boundary split isn't missed across chunks
                    keep = len(sep)
                    if len(buf) > keep:
                        if out is not None:
                            out.write(buf[:-keep])
                        buf = buf[-keep:]
                    chunk = fill(1024 * 1024)
                    if not chunk:
                        if out is not None:
                            out.write(buf)
                        buf = b""
                        return filename if is_file and filename else None
                    buf += chunk
            finally:
                if out is not None:
                    out.close()

            if is_file and filename:
                return filename
            # Part was a non-file field; check for terminator or continue
            while len(buf) < 2:
                chunk = fill(1024)
                if not chunk:
                    break
                buf += chunk
            if buf.startswith(b"--"):
                return None
            if buf.startswith(b"\r\n"):
                buf = buf[2:]

    def _run(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or "{}")
        job_id = body.get("job_id")
        with JOBS_LOCK:
            for jid, info in JOBS.items():
                t = info.get("thread")
                if t is not None and t.is_alive():
                    return text_response(
                        self,
                        f"another job is running ({jid}); wait or cancel it first",
                        409,
                    )
            job = JOBS.get(job_id)
        if not job:
            return text_response(self, "unknown job", 404)
        s = body.get("settings") or {}
        settings = Settings(
            include_intro=bool(s.get("include_intro", True)),
            encoder=s.get("encoder", "auto"),
            quality=s.get("quality", "balanced"),
            resolution=s.get("resolution", "1080"),
            whisper_model=s.get("whisper_model", "large-v3"),
            run_claude=bool(s.get("run_claude", True)),
            run_codex=bool(s.get("run_codex", True)),
            run_ollama=bool(s.get("run_ollama", True)),
            primary_summarizer=s.get("primary_summarizer", "claude"),
            episode_number=s.get("episode_number", ""),
        )
        job["episode"].settings = settings
        t = threading.Thread(target=run_job, args=(job_id,), daemon=True)
        job["thread"] = t
        t.start()
        json_response(self, {"ok": True, "slug": job["episode"].slug})

    def _cancel(self, job_id: str):
        with JOBS_LOCK:
            job = JOBS.get(job_id)
        if not job:
            return text_response(self, "unknown job", 404)
        job["episode"].cancel()
        json_response(self, {"ok": True})

    def _open_path(self, path: str):
        p = Path(path).resolve()
        allowed_roots = [ROOT.resolve(), pipeline.EPISODES.resolve(), pipeline.DEFAULT_EPISODES.resolve()]
        if not any(_is_within(p, root) for root in allowed_roots):
            return text_response(self, "path outside project", 400)
        if not p.exists():
            return text_response(self, "no such path", 404)
        try:
            subprocess.Popen(["xdg-open", str(p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            json_response(self, {"ok": True})
        except Exception as e:
            json_response(self, {"ok": False, "error": str(e)}, 500)

    def _sse_events(self, job_id: str):
        with JOBS_LOCK:
            job = JOBS.get(job_id)
        if not job:
            return text_response(self, "unknown job", 404)
        q: "queue.Queue[dict]" = job["events"]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        # Single-writer loop: use queue timeout to emit heartbeats. Avoids the
        # thread-safety trap of writing self.wfile from two threads.
        while True:
            try:
                event = q.get(timeout=15)
            except queue.Empty:
                try:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                except Exception:
                    break
                continue
            if event.get("kind") == "__eof__":
                break
            data = json.dumps(event)
            try:
                self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
            except Exception:
                break


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Welcome to Grass Valley · processor running at http://{HOST}:{PORT}")
    print(f"  ffmpeg: {pipeline.FFMPEG}  nvenc: {pipeline.HAS_NVENC}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
        server.shutdown()


if __name__ == "__main__":
    main()
