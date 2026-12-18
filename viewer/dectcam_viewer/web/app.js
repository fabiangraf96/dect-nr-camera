// SPDX-License-Identifier: GPL-3.0-only
"use strict";
const $ = (id) => document.getElementById(id);
const dirty = new Set();   // controls the user touched and has not applied yet
let busy = false;
let localResult = false;   // a command was issued from this page

// Nominal output power per TX power index (DECT NR+ power table, dBm). The
// modem caps the real output at its power class, so these are upper bounds.
const POWER_DBM = [-40, -30, -20, -16, -12, -8, -4, 0, 4, 7, 10, 14, 16, 19];
// Link capacity relative to MCS 4 (measured for 0/1/2/4, MCS 3 interpolated).
// MCS 0-3: the 687 B payload only fits the MCS 4 TBS at 8 subslots; the TX rejects lower.
const MCS_MIN_SUPPORTED = 4;
const MCS_CAP = ["~18 %", "~35 %", "~53 %", "~70 %", "100 %"];
const CARRIERS = [];
for (let c = 1657; c <= 1677; c += 2) CARRIERS.push(c);
const RES_WH = { qqvga: "160x120", qcif: "176x144", hqvga: "240x176", qvga: "320x240", cif: "400x296",
  hvga: "480x320", vga: "640x480", svga: "800x600", xga: "1024x768", hd: "1280x720",
  sxga: "1280x1024", uxga: "1600x1200", qxga: "2048x1536" };
const BUTTONS = ["apply", "apply_radio", "preset_quality", "preset_smooth", "preset_lowlat",
  "preset_balanced", "preset_max"];

let state = { mcs: null, power: null, carrier: null, res: null, quality: null, fps: null };
let selMcs = null;

function fmt(v, digits) {
  if (v === null || v === undefined) return "–";
  return digits === undefined ? String(v) : Number(v).toFixed(digits);
}
const mhz = (c) => (1881.792 + (c - 1657) * 0.864).toFixed(3);
const powerText = (i) => (i === null || i === undefined) ? "–" :
  (i < POWER_DBM.length ? `idx ${i} · ${POWER_DBM[i] > 0 ? "+" : ""}${POWER_DBM[i]} dBm` : `idx ${i}`);
const carrierText = (c) => (c === null || c === undefined) ? "–" : `${c} · ${mhz(c)} MHz`;

// ---- build the radio controls ---------------------------------------------
(function build() {
  const seg = $("mcs_seg");
  MCS_CAP.forEach((cap, m) => {
    const b = document.createElement("button");
    b.type = "button"; b.dataset.mcs = m;
    b.innerHTML = `MCS ${m}<span>${cap}</span>`;
    if (m < MCS_MIN_SUPPORTED) {
      // Kept visible to document what exists, but the transmitter rejects it.
      b.disabled = true;
      b.title = "needs more subslots, not supported with the current 8-subslot packet";
    } else {
      b.addEventListener("click", () => { selMcs = m; dirty.add("mcs"); renderMcs(); });
    }
    seg.appendChild(b);
  });
  const sel = $("carrier");
  for (const c of CARRIERS) {
    const o = document.createElement("option");
    o.value = c; o.textContent = `${c} — ${mhz(c)} MHz`;
    sel.appendChild(o);
  }
})();

function renderMcs() {
  for (const b of $("mcs_seg").children) {
    const m = Number(b.dataset.mcs);
    b.classList.toggle("active-val", m === state.mcs);
    b.classList.toggle("sel", dirty.has("mcs") && m === selMcs);
  }
}

function setPending(id, isDirty) {
  const el = $(id).closest(".row").querySelector(".active");
  if (el) el.classList.toggle("pending", isDirty);
}

async function pollStatus() {
  try {
    const r = await fetch("/api/status", { cache: "no-store" });
    const s = await r.json();
    state = { mcs: s.mcs, power: s.tx_power, carrier: s.carrier, res: s.res,
              quality: s.jpeg_quality, fps: s.target_fps };
    $("fps").textContent = fmt(s.fps, 1);
    $("tfps").textContent = fmt(s.target_fps);
    $("kbps").textContent = fmt(s.kbps, 1);
    $("loss").textContent = fmt(s.loss_pct, 1);
    $("frames").textContent = fmt(s.frames_ok);
    $("resolution").textContent = s.width ? `${s.width}×${s.height}` + (s.res ? ` (${s.res})` : "") : "–";
    $("jq").textContent = fmt(s.jpeg_quality);
    $("jsize").textContent = s.jpeg_size === null ? "–" : (s.jpeg_size / 1000).toFixed(1);
    $("rssi").textContent = fmt(s.rssi_dbm, 1);
    $("snr").textContent = fmt(s.snr_db, 1);
    $("crc").textContent = fmt(s.crc_errors);
    $("pdccrc").textContent = fmt(s.pdc_crc_err);
    $("resync").textContent = fmt(s.resyncs);
    $("age").textContent = fmt(s.last_frame_age_ms);
    $("source").textContent = s.source || "";
    $("hdr_radio").textContent = s.mcs === null || s.mcs === undefined ? "" :
      `MCS ${s.mcs} · TX ${powerText(s.tx_power)} · carrier ${carrierText(s.carrier)}`;

    $("lat").textContent = fmt(s.latency_est_ms);
    $("backlog").textContent = fmt(s.backlog_ms);
    $("backlog_max").textContent = fmt(s.backlog_max_ms);
    $("espage").textContent = fmt(s.esp_age_ms);
    $("xfer").textContent = fmt(s.xfer_ms);
    $("estframe").textContent = s.est_frame_ms == null ? "–" : (s.est_frame_ms / 1000).toFixed(2) + " s";
    $("since").textContent = fmt(s.since_frame_ms);
    $("freezes").textContent = fmt(s.freezes);
    updateExpect(s);

    // A big frame legitimately takes seconds over this link. Only call it "no
    // frames" when not even fragments are arriving; otherwise keep the last
    // picture visible and show how far the next one is.
    const since = s.since_frame_ms;
    const prog = s.progress;
    const expect = Math.max(1000, 1.5 * (s.est_frame_ms || 0));
    const live = since !== null && since < Math.max(3000, 2 * expect);
    const arriving = prog && prog.idle_ms < 1500;
    const dead = since === null ? !arriving : (since > 5000 && !arriving);
    const stalled = s.serial_stalled === true;
    $("serialwarn").classList.toggle("hidden", !stalled);
    if (stalled) $("serialwarn").textContent =
      `serial stalled: no bytes from the receiver for ${s.serial_silent_s} s (viewer waiting / reconnecting)` +
      (s.serial_last_error ? ` — ${s.serial_last_error}` : "");
    $("conn").textContent = dead ? "no video" : (since !== null && since > expect ? "waiting" : "live");
    $("conn").className = "pill " + (dead ? "bad" : (live ? "ok" : "warn"));
    $("nosignal").classList.toggle("hidden", !dead || since !== null);
    const wait = since !== null && since > expect;
    $("waiting").classList.toggle("hidden", !(wait || (since === null && arriving)));
    if (wait || arriving) {
      const pct = prog ? prog.pct : 0;
      $("waiting_txt").textContent = `waiting for frame ${(since === null ? 0 : since / 1000).toFixed(1)} s` +
        (prog ? ` · ${pct.toFixed(0)} % (${prog.got}/${prog.total})` : " · no data");
      $("waiting_bar").style.width = pct + "%";
    }

    for (const id of BUTTONS) $(id).disabled = busy || !s.can_control;
    if (!busy && !localResult) {
      $("ctrl_result").className = "result muted";
      $("ctrl_result").textContent = !s.can_control ? "replay mode: controls are inert" :
        (s.ctrl_result || "no command sent yet");
    }

    // Show the device's ACTIVE values next to each control, and mirror them
    // into the controls unless the user is in the middle of changing them.
    $("power_active").textContent = powerText(s.tx_power);
    $("mcs_active").textContent = s.mcs === null || s.mcs === undefined ? "–" : `MCS ${s.mcs} (${MCS_CAP[s.mcs] || "?"})`;
    $("carrier_active").textContent = carrierText(s.carrier);
    $("res_active").textContent = s.width ? `${(s.res || "").toUpperCase()} ${s.width}×${s.height}` : "–";
    $("quality_active").textContent = fmt(s.jpeg_quality);
    $("fps_active").textContent = s.target_fps ? `${s.target_fps} fps` : "–";

    if (!dirty.has("power") && s.tx_power !== null && s.tx_power !== undefined) setSlider("power", s.tx_power);
    if (!dirty.has("carrier") && s.carrier) {
      if (!CARRIERS.includes(s.carrier)) {
        const o = document.createElement("option");
        o.value = s.carrier; o.textContent = `${s.carrier} — ${mhz(s.carrier)} MHz`;
        $("carrier").appendChild(o);
      }
      $("carrier").value = s.carrier;
    }
    if (!dirty.has("quality") && s.jpeg_quality) setSlider("quality", s.jpeg_quality);
    if (!dirty.has("res") && s.res) $("res").value = s.res;
    if (!dirty.has("fps") && s.target_fps) setSlider("fpsset", s.target_fps);
    renderMcs();
    for (const [id, key] of [["power", "power"], ["mcs_seg", "mcs"], ["carrier", "carrier"],
                             ["res", "res"], ["quality", "quality"], ["fpsset", "fps"]])
      setPending(id, dirty.has(key));
  } catch (e) {
    $("conn").textContent = "viewer reconnecting…";
    $("serialwarn").classList.remove("hidden");
    $("serialwarn").textContent = "viewer server not answering — reconnecting (it may be restarting)";
    $("conn").className = "pill bad";
  }
}

// What to expect from the controls as they stand, from sizes seen so far.
function updateExpect(s) {
  const q = Number($("quality").value), res = $("res").value;
  const bytes = (s.size_table || {})[`${RES_WH[res]}/${q}`];
  const el = $("expect");
  if (!bytes) { el.textContent = "selected size not seen yet; try it to learn its size"; return; }
  const t = bytes / (s.link_kBps || 80);      // ms per frame at link capacity
  const fps = Math.min(Number($("fpsset").value), 1000 / t);
  el.textContent = `selected: ~${(bytes / 1000).toFixed(0)} kB/frame, ~${(t / 1000).toFixed(2)} s on the link ` +
    `→ about ${fps.toFixed(1)} fps (link ~${(s.link_kBps || 80).toFixed(0)} kB/s)`;
}

function setSlider(id, v) {
  const el = $(id);
  if (Number(el.max) < v) el.max = v;   // device may be set beyond the UI range
  el.value = v;
  showSlider(id);
}

function showSlider(id) {
  const v = Number($(id).value);
  $(id + "_v").textContent = id === "power" ? powerText(v) : (id === "fpsset" ? `${v} fps` : String(v));
}

async function applyControls(body) {
  busy = true; localResult = true;
  for (const id of BUTTONS) $(id).disabled = true;
  const out = $("ctrl_result");
  out.className = "result muted";
  out.textContent = "sending… (waiting for the transmitter's acknowledgement)";
  try {
    const r = await fetch("/api/control", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const j = await r.json();
    if (j.results) {
      out.textContent = (j.ok ? "ACK ✓ " : "FAILED ✗ ") +
        j.results.map((x) => `${x.control}=${x.value}: ${x.result}`).join("; ");
    } else {
      out.textContent = j.error || "error";
    }
    out.className = "result " + (j.ok ? "ok" : "bad");
    if (j.ok) for (const k of Object.keys(body)) dirty.delete(k);
  } catch (e) {
    out.textContent = "request failed: " + e;
    out.className = "result bad";
  }
  busy = false;
  pollStatus();
}

function collect(keys) {
  const b = {};
  if (keys.includes("power") && dirty.has("power")) b.power = Number($("power").value);
  if (keys.includes("mcs") && dirty.has("mcs") && selMcs !== null) b.mcs = selMcs;
  if (keys.includes("carrier") && dirty.has("carrier")) b.carrier = Number($("carrier").value);
  if (keys.includes("res") && dirty.has("res")) b.res = $("res").value;
  if (keys.includes("quality") && dirty.has("quality")) b.quality = Number($("quality").value);
  if (keys.includes("fps") && dirty.has("fps")) b.fps = Number($("fpsset").value);
  return b;
}

$("power").addEventListener("input", () => { showSlider("power"); dirty.add("power"); });
$("carrier").addEventListener("change", () => dirty.add("carrier"));
$("quality").addEventListener("input", () => { showSlider("quality"); dirty.add("quality"); });
$("fpsset").addEventListener("input", () => { showSlider("fpsset"); dirty.add("fps"); });
$("res").addEventListener("change", () => dirty.add("res"));

function applyKeys(keys) {
  const b = collect(keys);
  if (Object.keys(b).length === 0) {
    localResult = true;
    $("ctrl_result").className = "result muted";
    $("ctrl_result").textContent = "nothing changed";
    return;
  }
  applyControls(b);
}
$("apply_radio").addEventListener("click", () => applyKeys(["power", "mcs", "carrier"]));
$("apply").addEventListener("click", () => applyKeys(["res", "quality", "fps"]));

function preset(res, quality, fps) {
  $("res").value = res; setSlider("quality", quality); setSlider("fpsset", fps);
  applyControls({ res: res, quality: quality, fps: fps });
}
$("preset_quality").addEventListener("click", () => preset("vga", 6, 5));
$("preset_smooth").addEventListener("click", () => preset("qvga", 12, 15));
$("preset_lowlat").addEventListener("click", () => preset("hvga", 10, 10));
$("preset_balanced").addEventListener("click", () => preset("vga", 8, 8));
$("preset_max").addEventListener("click", () => preset("qxga", 8, 30));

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

showSlider("power"); showSlider("fpsset");
pollStatus();
setInterval(pollStatus, 500);
