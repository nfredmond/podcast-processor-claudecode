"""Local episode-processor GUI.

A single-file HTTP server plus an embedded web app. Drop one or more WAVs,
pick settings, hit Process, and watch live progress over Server-Sent Events.
Everything runs locally: FFmpeg (NVENC), faster-whisper on the GPU, and your
local Claude / Codex CLIs for summaries.

    python app.py            # http://127.0.0.1:8190
    GVP_PORT=9000 python app.py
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import config as config_mod
import pipeline
from pipeline import LOGS, Episode, Settings, slugify

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = int(os.environ.get("GVP_PORT", "8190"))
UPLOADS = ROOT / "uploads"
UPLOADS.mkdir(exist_ok=True)
LOGS.mkdir(exist_ok=True)

CFG = config_mod.load()
config_mod.save(CFG)  # ensure config.json exists
CFG.output_root_path().mkdir(parents=True, exist_ok=True)

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")


# ============================ embedded web app ============================

INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__PODCAST__ · Episode Studio</title>
<style>
  :root {
    --bg: #0e1512; --panel: #14201b; --panel2: #1b2c24; --border: #2b4436;
    --text: #eaf2ec; --muted: #8fae9c; --accent: #6fcf7f; --accent-ink: #06210f;
    --gold: #e6b95c; --sky: #7fc4ff; --ok: #57d98a; --err: #ff7a7a; --pending: #4a6154;
    --shadow: 0 10px 30px rgba(0,0,0,.35);
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; background: radial-gradient(1200px 600px at 70% -10%, #16261e 0%, var(--bg) 60%); color: var(--text);
    font-family: ui-sans-serif, system-ui, "Segoe UI", Roboto, sans-serif; -webkit-font-smoothing: antialiased; }
  body { max-width: 1120px; margin: 0 auto; padding: 22px 22px 60px; }
  a { color: var(--sky); }
  header { display: flex; align-items: center; gap: 14px; margin-bottom: 14px; flex-wrap: wrap; }
  .logo-dot { width: 40px; height: 40px; border-radius: 12px; background: linear-gradient(140deg, var(--accent), #2f8f52);
    display: grid; place-items: center; font-size: 22px; box-shadow: var(--shadow); }
  h1 { font-size: 20px; margin: 0; letter-spacing: .2px; }
  h1 .sub { color: var(--muted); font-weight: 400; margin-left: 8px; font-size: 12px; }
  .badges { display: flex; gap: 7px; flex-wrap: wrap; margin-left: auto; }
  .badge { background: var(--panel2); border: 1px solid var(--border); padding: 4px 10px; border-radius: 999px;
    font-size: 11px; color: var(--muted); display: inline-flex; align-items: center; gap: 5px; cursor: default; }
  .badge .d { width: 7px; height: 7px; border-radius: 50%; background: var(--pending); }
  .badge.ok .d { background: var(--ok); } .badge.err .d { background: var(--err); }
  .badge.ok { color: #cde9d6; } .badge.err { color: #ffd2d2; border-color: rgba(255,122,122,.35); }
  .panel { background: var(--panel); border: 1px solid var(--border); border-radius: 16px; padding: 18px; margin-bottom: 16px; box-shadow: var(--shadow); }
  .panel h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .5px; color: var(--muted); margin: 0 0 12px; font-weight: 600; }
  .dropzone { border: 2px dashed var(--border); border-radius: 14px; padding: 40px 18px; text-align: center; cursor: pointer;
    transition: border-color .12s, background .12s, transform .12s; }
  .dropzone:hover { border-color: var(--accent); }
  .dropzone.hover { border-color: var(--accent); background: rgba(111,207,127,.07); transform: translateY(-1px); }
  .dropzone .big { font-size: 18px; font-weight: 600; margin-bottom: 6px; }
  .dropzone .muted { color: var(--muted); font-size: 13px; }
  #queueList { display: flex; flex-direction: column; gap: 6px; margin-top: 14px; }
  #queueList:empty { display: none; }
  .qitem { display: flex; align-items: center; gap: 10px; background: var(--panel2); border: 1px solid var(--border); border-radius: 10px; padding: 9px 12px; font-size: 13px; }
  .qitem .qdot { width: 9px; height: 9px; border-radius: 50%; background: var(--pending); flex-shrink: 0; }
  .qitem.running .qdot { background: var(--gold); box-shadow: 0 0 0 4px rgba(230,185,92,.2); animation: pulse 1s infinite; }
  .qitem.done .qdot { background: var(--ok); } .qitem.failed .qdot { background: var(--err); } .qitem.cancelled .qdot { background: var(--muted); }
  .qitem .qname { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .qitem .qsize, .qitem .qstatus { color: var(--muted); font-size: 11px; flex-shrink: 0; }
  .qitem button.qrm { background: transparent; color: var(--muted); border: 0; cursor: pointer; font-size: 15px; padding: 0 4px; }
  .qitem button.qrm:hover { color: var(--err); }
  .grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; }
  @media (max-width: 760px) { .grid { grid-template-columns: 1fr 1fr; } }
  label.row { display: flex; flex-direction: column; gap: 6px; }
  label.row > span { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: .4px; }
  select, input[type=text] { background: var(--panel2); border: 1px solid var(--border); color: var(--text); padding: 9px 11px; border-radius: 9px; font-size: 14px; width: 100%; }
  select:focus, input[type=text]:focus { outline: none; border-color: var(--accent); }
  .checks { display: flex; flex-wrap: wrap; gap: 10px; }
  .check { display: flex; align-items: center; gap: 7px; background: var(--panel2); border: 1px solid var(--border); padding: 8px 12px; border-radius: 10px; font-size: 13px; cursor: pointer; }
  .check input { accent-color: var(--accent); }
  .check.disabled { opacity: .45; cursor: not-allowed; }
  button.primary { background: linear-gradient(140deg, var(--accent), #43a95f); color: var(--accent-ink); border: none; padding: 13px 22px; border-radius: 11px; font-weight: 700; font-size: 15px; cursor: pointer; box-shadow: 0 6px 16px rgba(67,169,95,.3); }
  button.primary:disabled { opacity: .45; cursor: not-allowed; box-shadow: none; }
  button.ghost { background: transparent; color: var(--text); border: 1px solid var(--border); padding: 10px 15px; border-radius: 9px; cursor: pointer; font-size: 13px; }
  button.ghost:hover { border-color: var(--accent); }
  button.btn-sm { padding: 5px 11px; font-size: 12px; }
  .actions { display: flex; gap: 12px; align-items: center; margin-top: 18px; flex-wrap: wrap; }
  #queueSummary { color: var(--muted); font-size: 13px; margin-left: auto; }
  .subrow { display: flex; gap: 10px; align-items: center; margin-top: 6px; font-size: 12px; }
  .subrow .muted { color: var(--muted); flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .subrow .ok { color: var(--ok); } .subrow .err { color: var(--err); }
  .inline { display: flex; gap: 8px; align-items: center; }
  .inline input { flex: 1; min-width: 0; }
  details.identity summary { cursor: pointer; color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .5px; list-style: none; }
  details.identity summary::-webkit-details-marker { display: none; }
  details.identity summary::before { content: "▸ "; color: var(--accent); }
  details.identity[open] summary::before { content: "▾ "; }
  details.identity .body { margin-top: 14px; }
  .steps { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 8px; }
  .step { background: var(--panel2); border: 1px solid var(--border); border-radius: 10px; padding: 11px 13px; font-size: 13px; display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .step .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--pending); flex-shrink: 0; }
  .step.running .dot { background: var(--gold); box-shadow: 0 0 0 4px rgba(230,185,92,.18); animation: pulse 1s infinite; }
  .step.done .dot { background: var(--ok); } .step.failed .dot { background: var(--err); }
  .step .pct { color: var(--muted); font-size: 11px; }
  @keyframes pulse { 50% { opacity: .5; } }
  .log { background: #08100c; border: 1px solid var(--border); border-radius: 10px; padding: 11px 13px; font-family: ui-monospace, Menlo, monospace; font-size: 12px; color: #a9c6b6; max-height: 260px; overflow: auto; white-space: pre-wrap; }
  .log .err { color: var(--err); } .log .ok { color: var(--ok); }
  .summaries { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 12px; }
  .summary { background: var(--panel2); border: 1px solid var(--border); border-radius: 12px; padding: 14px; }
  .summary h3 { margin: 0 0 8px; font-size: 14px; display: flex; justify-content: space-between; align-items: center; gap: 8px; text-transform: capitalize; }
  .summary p { margin: 0; font-size: 13px; line-height: 1.6; color: #d6e3da; }
  .summary .meta { color: var(--muted); font-size: 11px; font-weight: 400; text-transform: none; }
  .summary .cp { background: transparent; border: 1px solid var(--border); color: var(--muted); border-radius: 7px; font-size: 11px; padding: 3px 8px; cursor: pointer; }
  .summary .cp:hover { color: var(--accent); border-color: var(--accent); }
  .summary.primary { border-color: var(--accent); box-shadow: 0 0 0 1px rgba(111,207,127,.25); }
  .files { display: flex; flex-wrap: wrap; gap: 8px; font-size: 13px; }
  .files .pill { background: var(--panel2); border: 1px solid var(--border); border-radius: 999px; padding: 7px 12px; }
  .hidden { display: none !important; }
  footer { color: var(--muted); font-size: 11px; text-align: center; margin-top: 26px; }
  .result-title { font-size: 17px; font-weight: 700; }
  .toast { position: fixed; bottom: 20px; left: 50%; transform: translateX(-50%); background: var(--panel2); border: 1px solid var(--accent); color: var(--text); padding: 10px 16px; border-radius: 10px; box-shadow: var(--shadow); font-size: 13px; opacity: 0; transition: opacity .2s; pointer-events: none; }
  .toast.show { opacity: 1; }
</style>
</head>
<body>
<header>
  <div class="logo-dot">🎙️</div>
  <h1 id="titleHeading">__PODCAST__ <span class="sub">episode studio</span></h1>
  <div class="badges" id="healthBadges"></div>
</header>

<div class="panel">
  <div class="dropzone" id="drop">
    <div class="big">Drop episode WAV(s) here</div>
    <div class="muted">or click to choose one or more <b>.wav</b> files · drop several for a batch</div>
    <input type="file" id="file" accept=".wav,.WAV" multiple style="display:none">
  </div>
  <div id="queueList"></div>
</div>

<div class="panel">
  <h2>Settings</h2>
  <div class="grid">
    <label class="row"><span>Video quality</span>
      <select id="quality">
        <option value="fastest">Fastest</option>
        <option value="balanced" selected>Balanced</option>
        <option value="high">High quality</option>
      </select>
    </label>
    <label class="row"><span>Resolution</span>
      <select id="resolution">
        <option value="720">720p</option>
        <option value="1080" selected>1080p</option>
        <option value="2160">4K</option>
      </select>
    </label>
    <label class="row"><span>Encoder</span>
      <select id="encoder">
        <option value="auto" selected>Auto (prefer GPU)</option>
        <option value="nvenc">Force GPU (NVENC)</option>
        <option value="cpu">CPU (libx264)</option>
      </select>
    </label>
    <label class="row"><span>Transcription model</span>
      <select id="whisperModel">
        <option value="tiny">tiny (fastest)</option>
        <option value="base">base</option>
        <option value="small">small</option>
        <option value="medium">medium</option>
        <option value="large-v3" selected>large-v3 (best)</option>
      </select>
    </label>
    <label class="row"><span>Include intro</span>
      <select id="includeIntro"><option value="true" selected>Yes</option><option value="false">No</option></select>
      <div class="subrow">
        <span id="introInfo" class="muted">loading intro…</span>
        <button type="button" class="ghost btn-sm" id="replaceIntroBtn">Replace…</button>
        <input type="file" id="introFile" accept=".wav,.WAV" style="display:none">
      </div>
    </label>
    <label class="row"><span>Episode number</span>
      <input type="text" id="episodeNumber" placeholder="auto from filename (#NN)">
    </label>
  </div>

  <div style="margin-top:16px" class="grid">
    <div style="grid-column:1 / -1">
      <div style="font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.4px;margin-bottom:8px">Summarizers (run in parallel, compared side by side)</div>
      <div class="checks" id="backendChecks">
        <label class="check" id="chkClaudeWrap"><input type="checkbox" id="runClaude" checked> Claude</label>
        <label class="check disabled" id="chkCodexWrap" title="codex CLI not detected"><input type="checkbox" id="runCodex"> Codex</label>
      </div>
    </div>
    <div style="grid-column:1 / -1">
      <div style="font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.4px;margin:4px 0 8px">Primary — writes the title &amp; the copied summary</div>
      <div class="checks" id="primaryPicker">
        <label class="check"><input type="radio" name="primary" value="claude" checked> Claude</label>
        <label class="check disabled"><input type="radio" name="primary" value="codex" disabled> Codex</label>
      </div>
    </div>
  </div>

  <div class="actions">
    <button class="primary" id="runBtn" disabled>Process episode</button>
    <button class="ghost hidden" id="cancelBtn">Cancel</button>
    <button class="ghost hidden" id="clearQueueBtn">Clear queue</button>
    <div id="queueSummary">No files selected</div>
  </div>
</div>

<div class="panel">
  <details class="identity" id="identityDetails">
    <summary>Show identity &amp; output folder</summary>
    <div class="body grid">
      <label class="row"><span>Podcast name</span><input type="text" id="podcastName"></label>
      <label class="row"><span>Hosts (comma-separated)</span><input type="text" id="hostsInput" placeholder="Maxx, Lindsay"></label>
      <label class="row" style="grid-column:1 / -1"><span>Output folder</span>
        <div class="inline">
          <input type="text" id="outputRootInput" placeholder="/absolute/path/to/episodes">
          <button type="button" class="ghost btn-sm" id="saveIdentityBtn">Save</button>
          <button type="button" class="ghost btn-sm" id="resetOutputRootBtn">Default</button>
        </div>
        <div class="subrow"><span class="muted" id="identityInfo">loading…</span></div>
      </label>
    </div>
  </details>
</div>

<div class="panel hidden" id="batchPanel">
  <h2>Batch progress</h2>
  <div class="log" id="batchLog"></div>
</div>

<div class="panel hidden" id="progressPanel">
  <h2>Progress</h2>
  <div class="steps" id="steps"></div>
  <h2 style="margin-top:16px">Log</h2>
  <div class="log" id="log"></div>
</div>

<div class="panel hidden" id="resultPanel">
  <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:12px;flex-wrap:wrap">
    <div>
      <h2 style="margin:0">Result</h2>
      <div id="finalTitle" class="result-title"></div>
    </div>
    <div class="actions" style="margin:0">
      <button class="ghost" id="openFolderBtn">Open folder</button>
      <button class="ghost" id="copyPrimaryBtn">Copy primary summary</button>
    </div>
  </div>
  <div class="files" id="fileList"></div>
  <h2 style="margin:16px 0 8px">Summaries</h2>
  <div class="summaries" id="summaryList"></div>
</div>

<footer id="footer"></footer>
<div class="toast" id="toast"></div>

<script>
const $ = (id) => document.getElementById(id);
const state = { queue: [], currentIdx: -1, running: false, aborted: false, eventSource: null, primarySummary: "", folder: "" };
let nextQid = 1;
let health = {};

const STEPS = [
  ["stage","Stage"],["concat","Concat intro"],["mp4","MP4 (YouTube)"],["wav","WAV (Spotify)"],
  ["tiny_mp3","Tiny MP3"],["transcribe","Transcribe (GPU)"],
  ["summary_claude","Summary · Claude"],["summary_codex","Summary · Codex"],
  ["title","Title"],["finalize","Finalize"],
];

function toast(msg) { const t = $("toast"); t.textContent = msg; t.classList.add("show"); setTimeout(()=>t.classList.remove("show"), 1600); }

function renderSteps() {
  const el = $("steps"); el.innerHTML = "";
  const active = new Set(["stage","concat","mp4","wav","tiny_mp3","transcribe","title","finalize"]);
  if ($("runClaude").checked) active.add("summary_claude");
  if ($("runCodex").checked) active.add("summary_codex");
  for (const [key,label] of STEPS) {
    if (!active.has(key)) continue;
    const d = document.createElement("div");
    d.className = "step"; d.id = `step-${key}`;
    d.innerHTML = `<span>${label}</span><span style="display:flex;gap:8px;align-items:center"><span class="pct" id="pct-${key}"></span><span class="dot"></span></span>`;
    el.appendChild(d);
  }
}
function setStep(key,status){ const el=$(`step-${key}`); if(!el) return; el.classList.remove("running","done","failed"); if(status)el.classList.add(status); }
function setPct(key,pct){ const el=$(`pct-${key}`); if(el) el.textContent = (pct||pct===0)?`${pct}%`:""; }
function appendLog(text,isErr){ const l=$("log"); const d=document.createElement("div"); if(isErr)d.className="err"; d.textContent=text; l.appendChild(d); l.scrollTop=l.scrollHeight; }

$("drop").addEventListener("click", ()=>$("file").click());
$("drop").addEventListener("dragover", e=>{e.preventDefault();$("drop").classList.add("hover");});
$("drop").addEventListener("dragleave", ()=>$("drop").classList.remove("hover"));
$("drop").addEventListener("drop", e=>{e.preventDefault();$("drop").classList.remove("hover");acceptFiles(e.dataTransfer.files);});
$("file").addEventListener("change", e=>{acceptFiles(e.target.files);e.target.value="";});

function acceptFiles(files){
  if(state.running){toast("Batch running — cancel first to add files");return;}
  const wavs=[],rej=[];
  for(const f of files){ if(/\.wav$/i.test(f.name))wavs.push(f); else rej.push(f.name); }
  if(rej.length)toast("Skipped non-WAV: "+rej.join(", "));
  for(const f of wavs)state.queue.push({id:nextQid++,file:f,status:"pending",jobId:null,result:null,error:null,slug:null});
  renderQueue();
}
function removeFromQueue(id){ if(state.running)return; state.queue=state.queue.filter(it=>it.id!==id); renderQueue(); }
function clearQueue(){ if(state.running)return; state.queue=[]; renderQueue(); }

function renderQueue(){
  const list=$("queueList"); list.innerHTML="";
  for(const item of state.queue){
    const row=document.createElement("div"); row.className=`qitem ${item.status}`;
    const sizeMb=(item.file.size/1024/1024).toFixed(0);
    row.innerHTML=`<span class="qdot"></span><span class="qname"></span><span class="qsize">${sizeMb} MB</span><span class="qstatus">${item.status==="pending"?"":item.status}</span><button class="qrm" title="Remove">&times;</button>`;
    row.querySelector(".qname").textContent=item.file.name;
    const rm=row.querySelector(".qrm"); rm.addEventListener("click",()=>removeFromQueue(item.id)); if(state.running)rm.disabled=true;
    list.appendChild(row);
  }
  updateRunBtn();
}
function updateRunBtn(){
  const btn=$("runBtn"), clearBtn=$("clearQueueBtn"), epInput=$("episodeNumber");
  const n=state.queue.length, pending=state.queue.filter(it=>it.status==="pending").length, batchy=n>1;
  $("queueSummary").textContent = n===0?"No files selected":`${n} in queue · ${pending} pending`;
  epInput.disabled=batchy; epInput.placeholder=batchy?"batch: #NN taken per filename":"auto from filename (#NN)";
  if(state.running){ btn.disabled=true; btn.textContent=`Processing ${state.currentIdx+1} of ${n}…`; clearBtn.classList.add("hidden"); }
  else{ btn.disabled=pending===0; btn.textContent=batchy?`Process batch (${n})`:"Process episode"; clearBtn.classList.toggle("hidden",n===0); }
}
function setQueueItemStatus(item,status){ item.status=status; renderQueue(); }
function addBatchLog(text,cls){ const l=$("batchLog"); const d=document.createElement("div"); if(cls)d.className=cls; d.textContent=text; l.appendChild(d); l.scrollTop=l.scrollHeight; }

function settings(batchMode){
  const primaryEl=document.querySelector('input[name="primary"]:checked');
  return {
    include_intro:$("includeIntro").value==="true", encoder:$("encoder").value, quality:$("quality").value,
    resolution:$("resolution").value, whisper_model:$("whisperModel").value,
    run_claude:$("runClaude").checked, run_codex:$("runCodex").checked,
    primary_summarizer: primaryEl?primaryEl.value:"claude",
    episode_number: batchMode?"":$("episodeNumber").value,
  };
}

$("runBtn").addEventListener("click", ()=>{ if(state.running)return; if(!state.queue.some(it=>it.status==="pending"))return; startBatch(); });
$("clearQueueBtn").addEventListener("click", clearQueue);
["runClaude","runCodex"].forEach(id=>$(id).addEventListener("change",renderSteps));

async function startBatch(){
  state.running=true; state.aborted=false;
  $("cancelBtn").classList.remove("hidden"); $("resultPanel").classList.add("hidden");
  const batchMode=state.queue.filter(it=>it.status==="pending").length>1;
  if(batchMode){ $("batchPanel").classList.remove("hidden"); $("batchLog").innerHTML=""; addBatchLog(`starting batch of ${state.queue.length} episode(s)`); }
  else $("batchPanel").classList.add("hidden");
  updateRunBtn();
  for(let i=0;i<state.queue.length;i++){
    if(state.aborted)break;
    const item=state.queue[i]; if(item.status!=="pending")continue;
    state.currentIdx=i; updateRunBtn();
    if(batchMode)addBatchLog(`[${i+1}/${state.queue.length}] ${item.file.name}`);
    try{ await processOne(item,batchMode); if(batchMode)addBatchLog(`[${i+1}/${state.queue.length}] ✓ ${item.slug||"done"}`,"ok"); }
    catch(e){ item.error=String(e&&e.message||e); item.status=state.aborted?"cancelled":"failed"; if(batchMode)addBatchLog(`[${i+1}/${state.queue.length}] ✗ ${item.error}`,"err"); renderQueue(); }
  }
  state.running=false; state.currentIdx=-1; $("cancelBtn").classList.add("hidden");
  if(batchMode){ const done=state.queue.filter(it=>it.status==="done").length, failed=state.queue.filter(it=>it.status==="failed").length; addBatchLog(`batch finished · ${done} ok · ${failed} failed`, failed?"err":"ok"); }
  updateRunBtn();
}

async function processOne(item,batchMode){
  $("progressPanel").classList.remove("hidden"); $("log").innerHTML=""; renderSteps(); setQueueItemStatus(item,"running");
  appendLog(`uploading ${item.file.name}…`);
  const form=new FormData(); form.append("file",item.file);
  const up=await fetch("/api/upload",{method:"POST",body:form});
  if(!up.ok)throw new Error(`upload failed: ${await up.text()}`);
  const {job_id,slug}=await up.json(); item.jobId=job_id; item.slug=slug; appendLog(`queued as ${slug}`);
  const run=await fetch("/api/run",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({job_id,settings:settings(batchMode)})});
  if(!run.ok)throw new Error(`run failed: ${await run.text()}`);
  return await new Promise((resolve,reject)=>{
    const es=new EventSource(`/api/events?job=${job_id}`); state.eventSource=es;
    es.onmessage=ev=>{ try{
      const d=JSON.parse(ev.data);
      if(d.kind==="step"){
        setStep(d.step,d.status);
        if(d.detail&&typeof d.detail.percent==="number"){ setPct(d.step,d.detail.percent); }
        else{ setPct(d.step,null); const det=d.detail&&Object.keys(d.detail).length?`  ${JSON.stringify(d.detail)}`:""; appendLog(`[${d.step}] ${d.status}${det}`, d.status==="failed"); }
      } else if(d.kind==="done"){ appendLog("done"); es.close(); state.eventSource=null; item.result=d.result; item.status="done"; renderQueue(); showResult(d.result); resolve(); }
      else if(d.kind==="error"){ appendLog(`ERROR: ${d.error}`,true); es.close(); state.eventSource=null; reject(new Error(d.error)); }
    }catch(e){ appendLog(`bad event: ${ev.data}`,true); } };
    es.onerror=()=>{ es.close(); state.eventSource=null; reject(new Error("event stream closed")); };
  });
}

$("cancelBtn").addEventListener("click", async ()=>{
  state.aborted=true; const cur=state.queue[state.currentIdx];
  if(cur&&cur.jobId){ await fetch(`/api/cancel/${cur.jobId}`,{method:"POST"}); appendLog("cancel requested"); addBatchLog("cancel requested — remaining episodes skipped","err"); }
});

function showResult(r){
  $("resultPanel").classList.remove("hidden");
  const base=r.mp4?r.mp4.split("/").pop().replace(/\.mp4$/,""):(r.wav?r.wav.split("/").pop().replace(/\.wav$/,""):"Episode");
  $("finalTitle").textContent=base;
  const files=$("fileList"); files.innerHTML="";
  for(const [label,path] of [["MP4",r.mp4],["WAV",r.wav],["Transcript",r.transcript_path],["Folder",r.folder]]){
    if(!path)continue; const pill=document.createElement("span"); pill.className="pill"; pill.textContent=`${label}: ${path.split("/").pop()}`; pill.title=path; files.appendChild(pill);
  }
  const primary=(document.querySelector('input[name="primary"]:checked')||{}).value;
  const sum=$("summaryList"); sum.innerHTML="";
  for(const [name,info] of Object.entries(r.summaries||{})){
    const d=document.createElement("div"); d.className="summary"+(name===primary?" primary":"");
    const meta=info.error?`<span class="meta" style="color:var(--err)">failed</span>`:`<span class="meta">${info.words} words · ${info.seconds}s</span>`;
    const body=(info.text||info.error||"").replace(/</g,"&lt;");
    d.innerHTML=`<h3><span>${name}${name===primary?" ★":""}</span>${meta}</h3><p>${body}</p>`;
    if(!info.error){ const cp=document.createElement("button"); cp.className="cp"; cp.textContent="Copy"; cp.style.marginTop="10px"; cp.addEventListener("click",()=>{navigator.clipboard.writeText(info.text);toast("Copied "+name);}); d.appendChild(cp); }
    sum.appendChild(d);
  }
  state.primarySummary=r.primary_summary||""; state.folder=r.folder;
}

$("openFolderBtn").addEventListener("click", async ()=>{ if(!state.folder)return; await fetch(`/api/open?path=${encodeURIComponent(state.folder)}`); });
$("copyPrimaryBtn").addEventListener("click", async ()=>{ if(!state.primarySummary){toast("No summary to copy");return;} await navigator.clipboard.writeText(state.primarySummary); toast("Primary summary copied"); });

async function loadHealth(){
  const r=await fetch("/api/health"); health=await r.json();
  const badges=$("healthBadges"); badges.innerHTML="";
  const items=[["ffmpeg",health.ffmpeg],[health.nvenc?"GPU encode":"CPU encode",health.nvenc],["whisper "+(health.gpu?"GPU":"CPU"),health.whisper],["claude",health.claude]];
  if(health.codex)items.push(["codex",true]);
  for(const [name,ok] of items){ const b=document.createElement("span"); b.className="badge "+(ok?"ok":"err"); b.innerHTML=`<span class="d"></span>${name}`; badges.appendChild(b); }
  $("footer").textContent=`runs locally at ${health.host_port} · ffmpeg ${health.ffmpeg_path||""}`;
  // Codex availability toggles its controls
  const codexOk=!!health.codex;
  $("chkCodexWrap").classList.toggle("disabled",!codexOk); $("runCodex").disabled=!codexOk;
  document.querySelector('#primaryPicker input[value="codex"]').disabled=!codexOk;
  $("primaryPicker").querySelectorAll(".check")[2].classList.toggle("disabled",!codexOk);
}

async function loadIntroInfo(){
  const el=$("introInfo");
  try{ const r=await fetch("/api/intro"); const d=await r.json();
    if(!r.ok||!d.exists){ el.textContent="intro.wav missing in assets/"; el.className="err"; return; }
    el.textContent=`${d.name} · ${(d.size/1024/1024).toFixed(1)} MB`; el.className="muted";
  }catch(e){ el.textContent="failed to read intro"; el.className="err"; }
}
$("replaceIntroBtn").addEventListener("click", ()=>$("introFile").click());
$("introFile").addEventListener("change", async e=>{
  const f=e.target.files[0]; e.target.value=""; if(!f)return;
  if(!/\.wav$/i.test(f.name)){toast("Intro must be .wav");return;}
  const btn=$("replaceIntroBtn"); btn.disabled=true; const prev=btn.textContent; btn.textContent="Uploading…";
  try{ const form=new FormData(); form.append("file",f); const r=await fetch("/api/intro",{method:"POST",body:form}); if(!r.ok)throw new Error(await r.text()); await loadIntroInfo(); toast("Intro replaced"); }
  catch(err){ toast("Replace failed"); } finally{ btn.disabled=false; btn.textContent=prev; }
});

async function loadIdentity(){
  const r=await fetch("/api/config"); const d=await r.json();
  $("podcastName").value=d.podcast_name||""; $("hostsInput").value=(d.hosts||[]).join(", ");
  $("outputRootInput").value=d.output_root||"";
  $("identityInfo").textContent=d.is_default_output?`output: default · ${d.output_root_resolved}`:`output: ${d.output_root_resolved}`;
  document.title=`${d.podcast_name} · Episode Studio`; $("titleHeading").innerHTML=`${d.podcast_name} <span class="sub">episode studio</span>`;
}
async function saveIdentity(){
  const body={ podcast_name:$("podcastName").value.trim(), hosts:$("hostsInput").value.split(",").map(s=>s.trim()).filter(Boolean), output_root:$("outputRootInput").value.trim() };
  const r=await fetch("/api/config",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  if(!r.ok){ toast("Save failed: "+await r.text()); return; }
  await loadIdentity(); toast("Saved");
}
$("saveIdentityBtn").addEventListener("click", saveIdentity);
$("resetOutputRootBtn").addEventListener("click", async ()=>{ $("outputRootInput").value=""; await saveIdentity(); });

renderSteps(); loadHealth(); loadIntroInfo(); loadIdentity();
setInterval(loadHealth, 15000);
</script>
</body>
</html>
"""


# ============================ server plumbing ============================

def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def json_response(h: BaseHTTPRequestHandler, payload: dict, status: int = 200) -> None:
    body = json.dumps(payload).encode("utf-8")
    h.send_response(status)
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    h.wfile.write(body)


def text_response(h: BaseHTTPRequestHandler, text: str, status: int = 200, content_type: str = "text/plain; charset=utf-8") -> None:
    body = text.encode("utf-8")
    h.send_response(status)
    h.send_header("Content-Type", content_type)
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    h.wfile.write(body)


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
        job["error"] = f"{e}\n{traceback.format_exc()[:800]}"
        q.put({"kind": "error", "error": str(e)})
    finally:
        q.put({"kind": "__eof__"})


def _gpu_present() -> bool:
    smi = shutil.which("nvidia-smi")
    if not smi:
        return False
    try:
        r = subprocess.run([smi, "-L"], capture_output=True, text=True, timeout=4)
        return r.returncode == 0 and "GPU" in r.stdout
    except Exception:
        return False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        line = f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}\n"
        try:
            with (LOGS / "processor.log").open("a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception:
            pass

    # ---------- routing ----------
    def do_GET(self):
        url = urlparse(self.path)
        p = url.path
        if p == "/":
            html = INDEX_HTML.replace("__PODCAST__", CFG.podcast_name)
            return text_response(self, html, content_type="text/html; charset=utf-8")
        if p == "/api/health":
            return self._health()
        if p == "/api/config":
            return self._config_get()
        if p == "/api/intro":
            return self._intro_get()
        if p == "/api/events":
            job_id = (parse_qs(url.query).get("job") or [""])[0]
            return self._sse_events(job_id)
        if p == "/api/open":
            return self._open_path((parse_qs(url.query).get("path") or [""])[0])
        return text_response(self, "not found", 404)

    def do_POST(self):
        p = urlparse(self.path).path
        if p == "/api/upload":
            return self._upload()
        if p == "/api/run":
            return self._run()
        if p == "/api/config":
            return self._config_post()
        if p == "/api/intro":
            return self._intro_post()
        if p.startswith("/api/cancel/"):
            return self._cancel(p.split("/")[-1])
        return text_response(self, "not found", 404)

    # ---------- endpoints ----------
    def _health(self):
        json_response(self, {
            "ffmpeg": Path(pipeline.FFMPEG).exists(),
            "ffmpeg_path": pipeline.FFMPEG,
            "nvenc": pipeline.HAS_NVENC,
            "gpu": _gpu_present(),
            "whisper": pipeline.VENV_PYTHON.exists() and (ROOT / "transcribe.py").exists(),
            "claude": pipeline.has_claude(),
            "codex": pipeline.has_codex(),
            "host_port": f"{HOST}:{PORT}",
        })

    def _config_get(self):
        json_response(self, {
            **CFG.to_dict(),
            "output_root_resolved": str(CFG.output_root_path()),
            "is_default_output": CFG.is_default_output(),
        })

    def _config_post(self):
        with JOBS_LOCK:
            for jid, info in JOBS.items():
                t = info.get("thread")
                if t is not None and t.is_alive():
                    return text_response(self, f"cannot change settings while job {jid} is running", 409)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or "{}")
        except Exception:
            return text_response(self, "invalid json", 400)
        global CFG
        if "podcast_name" in body and body["podcast_name"].strip():
            CFG.podcast_name = body["podcast_name"].strip()
        if "hosts" in body:
            hosts = body["hosts"]
            if isinstance(hosts, str):
                hosts = [h.strip() for h in hosts.split(",") if h.strip()]
            CFG.hosts = [h for h in hosts if h] or CFG.hosts
        if "output_root" in body:
            new_root = body["output_root"].strip()
            if new_root:
                try:
                    Path(new_root).expanduser().resolve().mkdir(parents=True, exist_ok=True)
                except (OSError, PermissionError) as e:
                    return text_response(self, f"cannot use that path: {e}", 400)
            CFG.output_root = new_root
            CFG.output_root_path().mkdir(parents=True, exist_ok=True)
        config_mod.save(CFG)
        json_response(self, {"ok": True})

    def _intro_get(self):
        intro = pipeline.ASSETS / "intro.wav"
        if not intro.exists():
            return json_response(self, {"exists": False, "path": str(intro)})
        st = intro.stat()
        json_response(self, {"exists": True, "name": intro.name, "path": str(intro), "size": st.st_size, "mtime": st.st_mtime})

    def _intro_post(self):
        tmp = pipeline.ASSETS / "intro.wav.upload.tmp"
        filename = self._recv_file(tmp)
        if not filename or not filename.lower().endswith(".wav"):
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            return text_response(self, "intro must be a .wav file", 400)
        pipeline.ASSETS.mkdir(exist_ok=True)
        tmp.replace(pipeline.ASSETS / "intro.wav")
        json_response(self, {"ok": True})

    def _upload(self):
        job_id = uuid.uuid4().hex[:12]
        tmp = UPLOADS / f"{job_id}.upload.tmp"
        filename = self._recv_file(tmp)
        if not filename:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            return text_response(self, "no file field found", 400)
        safe = Path(filename).name
        dest = UPLOADS / f"{job_id}-{safe}"
        tmp.rename(dest)
        ep = Episode(source_path=dest, slug=slugify(safe), settings=Settings(), cfg=CFG)
        with JOBS_LOCK:
            JOBS[job_id] = {"episode": ep, "events": queue.Queue(), "result": None, "error": None, "thread": None}
        json_response(self, {"job_id": job_id, "slug": ep.slug})

    def _recv_file(self, dest: Path) -> str | None:
        """Stream one multipart file field straight to disk; return its filename."""
        ctype = self.headers.get("Content-Type", "")
        if not ctype.startswith("multipart/form-data"):
            return None
        m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', ctype)
        if not m:
            return None
        boundary = (m.group(1) or m.group(2)).strip()
        total = int(self.headers.get("Content-Length") or 0)
        if total <= 0:
            return None
        dash = b"--" + boundary.encode("latin-1")
        read = 0

        def fill(n: int) -> bytes:
            nonlocal read
            take = min(n, total - read)
            data = self.rfile.read(take) if take > 0 else b""
            read += len(data)
            return data

        buf = b""
        while dash not in buf:
            chunk = fill(65536)
            if not chunk:
                return None
            buf += chunk
        _, _, buf = buf.partition(dash)
        if buf.startswith(b"--"):
            return None
        if buf.startswith(b"\r\n"):
            buf = buf[2:]

        while True:
            while b"\r\n\r\n" not in buf:
                chunk = fill(65536)
                if not chunk:
                    return None
                buf += chunk
            header_bytes, _, buf = buf.partition(b"\r\n\r\n")
            disposition = ""
            for line in header_bytes.decode("latin-1", "replace").split("\r\n"):
                if line.lower().startswith("content-disposition:"):
                    disposition = line
                    break
            dm = re.search(r'filename="([^"]*)"', disposition)
            is_file = bool(dm)
            filename = dm.group(1) if dm else ""
            sep = b"\r\n" + dash
            out = dest.open("wb") if is_file else None
            try:
                while True:
                    idx = buf.find(sep)
                    if idx != -1:
                        if out is not None:
                            out.write(buf[:idx])
                        buf = buf[idx + len(sep):]
                        break
                    keep = len(sep)
                    if len(buf) > keep:
                        if out is not None:
                            out.write(buf[:-keep])
                        buf = buf[-keep:]
                    chunk = fill(1024 * 1024)
                    if not chunk:
                        if out is not None:
                            out.write(buf)
                        return filename if (is_file and filename) else None
                    buf += chunk
            finally:
                if out is not None:
                    out.close()
            if is_file and filename:
                return filename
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
                    return text_response(self, f"another job is running ({jid}); wait or cancel it", 409)
            job = JOBS.get(job_id)
        if not job:
            return text_response(self, "unknown job", 404)
        s = body.get("settings") or {}
        job["episode"].settings = Settings(
            include_intro=bool(s.get("include_intro", True)),
            encoder=s.get("encoder", "auto"),
            quality=s.get("quality", "balanced"),
            resolution=s.get("resolution", "1080"),
            whisper_model=s.get("whisper_model", "large-v3"),
            run_claude=bool(s.get("run_claude", True)),
            run_codex=bool(s.get("run_codex", False)) and pipeline.has_codex(),
            primary_summarizer=s.get("primary_summarizer", "claude"),
            episode_number=s.get("episode_number", ""),
        )
        job["episode"].cfg = CFG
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
        roots = [ROOT.resolve(), CFG.output_root_path().resolve(), config_mod.DEFAULT_EPISODES.resolve()]
        if not any(_is_within(p, r) for r in roots):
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
            try:
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode("utf-8"))
                self.wfile.flush()
            except Exception:
                break


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"{CFG.podcast_name} · Episode Studio  →  http://{HOST}:{PORT}")
    print(f"  ffmpeg: {pipeline.FFMPEG}  nvenc: {pipeline.HAS_NVENC}  gpu: {_gpu_present()}")
    print(f"  output: {CFG.output_root_path()}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
        server.shutdown()


if __name__ == "__main__":
    main()
