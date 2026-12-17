# SPDX-License-Identifier: GPL-3.0-only
"""Measure stream health through the web viewer's HTTP API (stdlib only).

For each configuration: apply it (retrying, commands often need that), let it
settle, then poll /api/status for a while and report fps, kB/s, frame size,
transfer time, freeze events and (if the camera sends it) the link backlog.

    python measure_stream.py --url http://127.0.0.1:8089 --secs 40 \
        vga:6:5 qvga:12:15 qxga:4:30 qxga:11:30

Each config is res:quality:fps. Use --no-set to only measure what is running.
"""

import argparse
import json
import statistics
import sys
import time
import urllib.request


def get(url):
    with urllib.request.urlopen(url + "/api/status", timeout=5) as r:
        return json.load(r)


def post(url, body):
    req = urllib.request.Request(url + "/api/control", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


def apply(url, res, q, fps):
    for attempt in range(6):
        post(url, {"res": res, "quality": q, "fps": fps})
        time.sleep(1.5)
        s = get(url)
        if s.get("res") == res and s.get("jpeg_quality") == q and s.get("target_fps") == fps:
            return True
        print(f"  (retry {attempt + 1}: have {s.get('res')} q{s.get('jpeg_quality')} "
              f"{s.get('target_fps')}fps)", file=sys.stderr)
    return False


def pct(vals, p):
    vals = sorted(vals)
    return vals[min(len(vals) - 1, int(len(vals) * p))] if vals else float("nan")


def measure(url, secs, settle):
    time.sleep(settle)
    s0 = get(url)
    t0 = time.monotonic()
    last_seen = s0["frames_seen"]
    last_t = t0
    gaps, sizes, backlog, kbps, ages = [], [], [], [], []
    freeze_t = 0
    in_freeze = False
    while time.monotonic() - t0 < secs:
        time.sleep(0.1)
        s = get(url)
        now = time.monotonic()
        if s["frames_seen"] != last_seen:
            gaps.append(now - last_t)
            last_t = now
            last_seen = s["frames_seen"]
            sizes.append(s["jpeg_size"] or 0)
            in_freeze = False
        # A freeze: nothing completed for >1 s and >2.5x the typical gap.
        typ = statistics.median(gaps) if gaps else 0.4
        if now - last_t > max(1.0, 2.5 * typ) and not in_freeze:
            freeze_t += 1
            in_freeze = True
        kbps.append(s["kbps"])
        if s.get("backlog_ms") is not None:
            backlog.append(s["backlog_ms"])
        if s.get("esp_age_ms") is not None:
            ages.append(s["esp_age_ms"])
    s1 = get(url)
    el = time.monotonic() - t0
    nf = s1["frames_seen"] - s0["frames_seen"]
    lost = s1["frames_lost"] - s0["frames_lost"]
    gaps.append(time.monotonic() - last_t)
    out = {
        "fps": nf / el,
        "kBps": statistics.mean(kbps),
        "jpeg_kB": statistics.mean(sizes) / 1000 if sizes else 0,
        "gap_med_ms": statistics.median(gaps) * 1000,
        "gap_max_ms": max(gaps) * 1000,
        "frames": nf,
        "lost": lost,
        "freezes": freeze_t,
        "backlog_med_ms": statistics.median(backlog) if backlog else None,
        "backlog_p95_ms": pct(backlog, 0.95) if backlog else None,
        "esp_age_ms": statistics.mean(ages) if ages else None,
        "q_drops": (s1.get("rx_q_drops") or 0) - (s0.get("rx_q_drops") or 0),
        "ring_peak": s1.get("rx_ring_peak"),
        "restarts": (s1.get("rx_restarts") or 0) - (s0.get("rx_restarts") or 0),
    }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8089")
    ap.add_argument("--secs", type=float, default=40)
    ap.add_argument("--settle", type=float, default=6)
    ap.add_argument("--no-set", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("configs", nargs="*")
    a = ap.parse_args()

    cfgs = [c.split(":") for c in a.configs] if a.configs else [None]
    rows = []
    for c in cfgs:
        if c is None:
            name = "current"
        else:
            res, q, fps = c[0], int(c[1]), int(c[2])
            name = f"{res} q{q} {fps}fps"
            if not a.no_set and not apply(a.url, res, q, fps):
                print(f"{name}: could not apply", file=sys.stderr)
        r = measure(a.url, a.secs, a.settle)
        r["name"] = name
        rows.append(r)
        print(json.dumps(r) if a.json else
              f"{name:16s} fps {r['fps']:.2f}  {r['kBps']:.1f} kB/s  jpeg {r['jpeg_kB']:.1f} kB  "
              f"gap med/max {r['gap_med_ms']:.0f}/{r['gap_max_ms']:.0f} ms  lost {r['lost']}/"
              f"{r['frames'] + r['lost']}  freezes {r['freezes']}  backlog med/p95 "
              f"{r['backlog_med_ms']}/{r['backlog_p95_ms']} ms  esp_age {r['esp_age_ms']}  "
              f"rxq_drops {r['q_drops']} rx_restarts {r['restarts']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
