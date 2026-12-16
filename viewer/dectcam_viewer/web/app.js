// SPDX-License-Identifier: GPL-3.0-only
"use strict";
const $ = (id) => document.getElementById(id);
const dirty = new Set();   // controls the user touched and has not applied yet
let busy = false;

function fmt(v, digits) {
  if (v === null || v === undefined) return "–";
  return digits === undefined ? String(v) : Number(v).toFixed(digits);
}

async function pollStatus() {
  try {
    const r = await fetch("/api/status", { cache: "no-store" });
    const s = await r.json();
    $("fps").textContent = fmt(s.fps, 1);
    $("tfps").textContent = fmt(s.target_fps);
    $("kbps").textContent = fmt(s.kbps, 1);
    $("loss").textContent = fmt(s.loss_pct, 1);
    $("frames").textContent = fmt(s.frames_ok);
    $("resolution").textContent = s.width ? `${s.width}×${s.height}` + (s.res ? ` (${s.res})` : "") : "–";
    $("jq").textContent = fmt(s.jpeg_quality);
    $("jsize").textContent = s.jpeg_size === null ? "–" : (s.jpeg_size / 1000).toFixed(1);
    $("mcs").textContent = fmt(s.mcs);
    $("rssi").textContent = fmt(s.rssi_dbm, 1);
    $("snr").textContent = fmt(s.snr_db, 1);
    $("crc").textContent = fmt(s.crc_errors);
    $("pdccrc").textContent = fmt(s.pdc_crc_err);
    $("resync").textContent = fmt(s.resyncs);
    $("age").textContent = fmt(s.last_frame_age_ms);
    $("source").textContent = s.source || "";

    const live = s.last_frame_age_ms !== null && s.last_frame_age_ms < 2000;
    $("conn").textContent = live ? "live" : "no video";
    $("conn").className = "pill " + (live ? "ok" : "bad");
    $("nosignal").classList.toggle("hidden", live);

    for (const id of ["apply", "preset_quality", "preset_smooth"]) $(id).disabled = busy || !s.can_control;
    if (!s.can_control && !busy) $("ctrl_result").textContent = "replay mode: controls are inert";

    // Mirror the camera's actual settings into the controls, unless the user
    // is in the middle of changing them.
    if (!dirty.has("quality") && s.jpeg_quality) setSlider("quality", s.jpeg_quality);
    if (!dirty.has("res") && s.res) $("res").value = s.res;
    if (!dirty.has("fps") && s.target_fps) setSlider("fpsset", s.target_fps);
  } catch (e) {
    $("conn").textContent = "server unreachable";
    $("conn").className = "pill bad";
  }
}

function setSlider(id, v) {
  const el = $(id);
  if (Number(el.max) < v) el.max = v;   // camera may be set beyond the UI range
  el.value = v;
  $(id + "_v").textContent = v;
}

async function applyControls(body) {
  busy = true;
  for (const id of ["apply", "preset_quality", "preset_smooth"]) $(id).disabled = true;
  const out = $("ctrl_result");
  out.className = "result muted";
  out.textContent = "sending… (waiting for the camera's acknowledgement)";
  try {
    const r = await fetch("/api/control", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const j = await r.json();
    if (j.results) {
      out.textContent = j.results.map((x) => `${x.control}=${x.value}: ${x.result}`).join("; ");
    } else {
      out.textContent = j.error || "error";
    }
    out.className = "result " + (j.ok ? "ok" : "bad");
    if (j.ok) dirty.clear();
  } catch (e) {
    out.textContent = "request failed: " + e;
    out.className = "result bad";
  }
  busy = false;
  pollStatus();
}

function collect() {
  const b = {};
  if (dirty.has("res")) b.res = $("res").value;
  if (dirty.has("quality")) b.quality = Number($("quality").value);
  if (dirty.has("fps")) b.fps = Number($("fpsset").value);
  if ($("mcs_set").value !== "") b.mcs = Number($("mcs_set").value);
  return b;
}

$("quality").addEventListener("input", () => { $("quality_v").textContent = $("quality").value; dirty.add("quality"); });
$("fpsset").addEventListener("input", () => { $("fpsset_v").textContent = $("fpsset").value; dirty.add("fps"); });
$("res").addEventListener("change", () => dirty.add("res"));

$("apply").addEventListener("click", () => {
  const b = collect();
  if (Object.keys(b).length === 0) { $("ctrl_result").textContent = "nothing changed"; return; }
  applyControls(b).then(() => { $("mcs_set").value = ""; });
});

function preset(res, quality, fps) {
  $("res").value = res; setSlider("quality", quality); setSlider("fpsset", fps);
  applyControls({ res: res, quality: quality, fps: fps });
}
$("preset_quality").addEventListener("click", () => preset("vga", 6, 5));
$("preset_smooth").addEventListener("click", () => preset("qvga", 12, 15));

$("snapshot").addEventListener("click", () => {
  const a = document.createElement("a");
  a.href = "/snapshot.jpg?t=" + Date.now();
  a.download = "dectcam-" + new Date().toISOString().replace(/[:.]/g, "-") + ".jpg";
  document.body.appendChild(a); a.click(); a.remove();
});

// The MJPEG connection can drop (server restart, browser sleep); reconnect.
$("stream").addEventListener("error", () => {
  setTimeout(() => { $("stream").src = "/stream?t=" + Date.now(); }, 1000);
});

pollStatus();
setInterval(pollStatus, 500);
