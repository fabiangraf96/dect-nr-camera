# SPDX-License-Identifier: GPL-3.0-only
"""Browser viewer for the dectcam stream.

Stdlib-only HTTP server. One background thread reads the byte source, decodes
packets, reassembles frames and keeps the *latest* complete JPEG; HTTP handler
threads only ever look at that latest frame, so a slow browser can never build
up a backlog -- it just skips frames.

Endpoints::

    GET  /              single-page UI (dectcam_viewer/web/)
    GET  /stream        multipart/x-mixed-replace MJPEG, latest frame only
    GET  /snapshot.jpg  the most recent frame, untouched JPEG bytes
    GET  /api/status    JSON with live numbers
    POST /api/control   {"quality":N} {"res":"vga"} {"fps":N} {"mcs":N}
                        {"power":N} {"carrier":N}; several keys may be combined

JPEG bytes are passed through exactly as the camera produced them.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, Optional, Tuple
from urllib.parse import urlparse

from . import proto
from .control import Controller
from .reassembly import Reassembler
from .source import FileSource, SerialSource, SpiSource

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
STATIC_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
}

BOUNDARY = "dectcamframe"

#: Seed for the "expected size" table (key "WxH/quality", bytes), measured on
#: the OV3660; replaced by live averages as frames of that kind arrive.
SIZE_SEED: Dict[str, float] = {}

#: Averaging window for the fps and kB/s figures.
RATE_WINDOW_S = 2.0

#: How long POST /api/control waits for the transmitter's acknowledgement.
#: Slightly longer than control.ACK_TIMEOUT_S so the controller's own timeout
#: ("no answer") is what gets reported.
CTRL_WAIT_S = 10.0

# name -> (opcode, lo, hi)
_NUMERIC_CONTROLS: Dict[str, Tuple[int, int, int]] = {
    "quality": (proto.CTRL_SET_QUALITY, 4, 63),
    "fps": (proto.CTRL_SET_FPS, 1, 30),
    "mcs": (proto.CTRL_SET_MCS, 0, 4),
    "power": (proto.CTRL_SET_TX_POWER, 0, 13),
    # Band 1; odd numbers only (the 0.864 MHz raster carries 1.728 MHz channels).
    "carrier": (proto.CTRL_SET_CARRIER, 1657, 1677),
}

#: Order commands are issued in when several arrive together: resolution first
#: because the camera restarts its pipeline on it; the carrier last because it
#: moves the whole link (and is never ACKed on the old channel).
_CONTROL_ORDER = ("res", "quality", "fps", "mcs", "power", "carrier")


class ControlError(ValueError):
    pass


def parse_control(body: dict) -> list:
    """Validate a control request into [(key, opcode, arg, label)]."""
    if not isinstance(body, dict) or not body:
        raise ControlError("expected a JSON object with at least one control")
    unknown = set(body) - set(_CONTROL_ORDER)
    if unknown:
        raise ControlError(f"unknown control(s): {', '.join(sorted(unknown))}")

    cmds = []
    for key in _CONTROL_ORDER:
        if key not in body:
            continue
        val = body[key]
        if key == "res":
            names = [r[0] for r in proto.RESOLUTIONS]
            if isinstance(val, str) and val.lower() in names:
                idx = names.index(val.lower())
            elif isinstance(val, int) and not isinstance(val, bool) and 0 <= val < len(names):
                idx = val
            else:
                raise ControlError(f"res must be one of {names}")
            cmds.append((key, proto.CTRL_SET_RES, idx, f"resolution {names[idx]}"))
            continue
        op, lo, hi = _NUMERIC_CONTROLS[key]
        if isinstance(val, bool) or not isinstance(val, int):
            raise ControlError(f"{key} must be an integer")
        if not lo <= val <= hi:
            raise ControlError(f"{key} must be {lo}..{hi}")
        if key == "carrier" and val % 2 == 0:
            raise ControlError("carrier must be odd (1657, 1659 ... 1677)")
        cmds.append((key, op, val, f"{key} {val}"))
    return cmds


class Hub:
    """Owns the source and all stream state; thread-safe accessors."""

    def __init__(
        self,
        source,
        write: Optional[Callable[[bytes], None]] = None,
        loop_replay: bool = False,
    ) -> None:
        self.source = source
        self._loop_replay = loop_replay
        self.can_write = write is not None

        def _no_write(_b: bytes) -> None:
            raise RuntimeError("replay mode: nothing to send to")

        self.ctrl = Controller(write or _no_write)
        self.decoder = proto.Decoder()
        self.reasm = Reassembler()

        self.lock = threading.RLock()  # protects ctrl/decoder/reasm/rate state
        self.cond = threading.Condition()  # frame publication
        self.frame: Optional[bytes] = None
        self.frame_seq = 0
        self.frame_ts = 0.0
        self.frame_id = 0

        # Link backlog: FRAME_META carries the ESP32's ms clock at the moment
        # it was queued. (PC arrival - ESP stamp) is an unknown constant plus
        # the queueing delay, so its excess over the smallest value seen in
        # the last 10 minutes is the delay standing in the link right now.
        self._last_byte_t = time.monotonic()
        self.n_loop_errors = 0
        self.last_loop_error = ""
        self._off: "collections.deque[Tuple[float, float]]" = collections.deque()
        self._last_tx_ms: Optional[int] = None
        self._backlog_hist: "collections.deque[Tuple[float, float]]" = collections.deque()
        self.backlog_ms: Optional[float] = None
        self.esp_age_ms: Optional[int] = None
        self.esp_flags: Optional[int] = None
        self._gaps: "collections.deque[float]" = collections.deque(maxlen=8)
        self._in_freeze = False
        self.n_freezes = 0
        self._peak_kbps: "collections.deque[Tuple[float, float]]" = collections.deque()
        self._sizes: Dict[str, float] = dict(SIZE_SEED)

        self._frame_times: "collections.deque[float]" = collections.deque()
        self._byte_marks: "collections.deque[Tuple[float, int]]" = collections.deque()
        self._started = time.monotonic()
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, name="hub", daemon=True)

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        self._t.start()

    def stop(self) -> None:
        self._stop.set()
        with self.cond:
            self.cond.notify_all()
        self._t.join(timeout=2.0)
        try:
            self.source.close()
        except Exception:
            pass

    # -- reader thread ---------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._step()
            except Exception as e:  # noqa: BLE001 - the reader must never die
                self.n_loop_errors += 1
                self.last_loop_error = repr(e)
                time.sleep(0.05)

    def _step(self) -> None:
        if True:
            data = self.source.read(0.1)
            if not data:
                if self._loop_replay and getattr(self.source, "exhausted", False):
                    self.source._pos = 0  # noqa: SLF001 - restart the capture
                with self.lock:
                    self.ctrl.tick()
                    self.reasm.tick()
                    self._watch(time.monotonic())
                return
            self._last_byte_t = time.monotonic()
            take_reset = getattr(self.source, "take_reset", None)
            with self.lock:
                if take_reset is not None and take_reset():
                    self.decoder.reset()  # discontinuity (SPI seq gap / FIRST)
                now = time.monotonic()
                if not self._byte_marks or now - self._byte_marks[-1][0] >= 0.1:
                    self._byte_marks.append((now, self.decoder.n_bytes))
                for pkt in self.decoder.feed(data):
                    self.ctrl.on_packet(pkt)
                    if pkt.type == proto.TYPE_FRAME_META:
                        self._on_meta(now, pkt)
                    for fr in self.reasm.push(pkt):
                        self._publish(fr.frame_id, fr.jpeg)
                self.ctrl.tick()
                self._watch(now)

    def _on_meta(self, now: float, pkt) -> None:
        if len(pkt.payload) < proto.META_EXT_LEN:
            return
        m = proto.Meta.unpack(pkt.payload)
        self.esp_age_ms, self.esp_flags = m.age_ms, m.flags
        if self._last_tx_ms is not None and m.tx_ms + 5000 < self._last_tx_ms:
            self._off.clear()  # the ESP32 rebooted; its clock restarted
            self._backlog_hist.clear()
        self._last_tx_ms = m.tx_ms
        self._off.append((now, now * 1000.0 - m.tx_ms))
        while self._off and now - self._off[0][0] > 600.0:
            self._off.popleft()
        base = min(o for _, o in self._off)
        self.backlog_ms = self._off[-1][1] - base
        self._backlog_hist.append((now, self.backlog_ms))
        while self._backlog_hist and now - self._backlog_hist[0][0] > 10.0:
            self._backlog_hist.popleft()

    def _watch(self, now: float) -> None:
        """Count a freeze once per stall: no frame for >1 s and >2.5x the usual gap."""
        if self._in_freeze or not self.frame_ts:
            return
        typ = sorted(self._gaps)[len(self._gaps) // 2] if self._gaps else 0.4
        if now - self.frame_ts > max(1.0, 2.5 * typ):
            self._in_freeze = True
            self.n_freezes += 1

    def _publish(self, frame_id: int, jpeg: bytes) -> None:
        now = time.monotonic()
        if self.frame_ts:
            self._gaps.append(now - self.frame_ts)
        self._in_freeze = False
        meta = self.ctrl.meta or self.reasm.meta
        if meta:
            key = f"{meta.width}x{meta.height}/{meta.jpeg_quality}"
            old = self._sizes.get(key)
            self._sizes[key] = len(jpeg) if old is None else 0.7 * old + 0.3 * len(jpeg)
        self._frame_times.append(now)
        with self.cond:
            self.frame = jpeg
            self.frame_id = frame_id
            self.frame_ts = now
            self.frame_seq += 1
            self.cond.notify_all()

    # -- consumers -------------------------------------------------------
    def wait_frame(self, last_seq: int, timeout: float) -> Tuple[int, Optional[bytes]]:
        """Block until a frame newer than last_seq exists; return the latest."""
        deadline = time.monotonic() + timeout
        with self.cond:
            while self.frame_seq <= last_seq and not self._stop.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(left)
            return self.frame_seq, self.frame

    def status(self) -> dict:
        now = time.monotonic()
        with self.lock:
            ft = self._frame_times
            while ft and now - ft[0] > RATE_WINDOW_S:
                ft.popleft()
            span = min(RATE_WINDOW_S, max(now - self._started, 1e-3))
            fps = len(ft) / span

            bm = self._byte_marks
            bm.append((now, self.decoder.n_bytes))
            while len(bm) > 2 and now - bm[1][0] > RATE_WINDOW_S:
                bm.popleft()
            dt = bm[-1][0] - bm[0][0]
            kbps = (bm[-1][1] - bm[0][1]) / dt / 1000.0 if dt > 0.05 else 0.0

            meta = self.ctrl.meta or self.reasm.meta
            stats = self.reasm.stats
            radio = self.ctrl.radio
            res_name = None
            if meta:
                for name, w, h in proto.RESOLUTIONS:
                    if (w, h) == (meta.width, meta.height):
                        res_name = name

            with self.cond:
                jpeg_size = len(self.frame) if self.frame else None
                age = int((now - self.frame_ts) * 1000) if self.frame else None
                nframes = self.frame_seq

            # Link capacity estimate: best rate seen over the last 2 minutes,
            # so the "expected frame time" does not collapse at light load.
            pk = self._peak_kbps
            pk.append((now, kbps))
            while pk and now - pk[0][0] > 120.0:
                pk.popleft()
            peak = max(k for _, k in pk)
            link_kbps = peak if peak >= 50.0 else 80.0
            prog = self.reasm.progress()
            if prog:
                prog["pct"] = round(100.0 * prog["got"] / max(prog["total"], 1), 1)
            bl_max = max((b for _, b in self._backlog_hist), default=None)
            since = int((now - self.frame_ts) * 1000) if self.frame_ts else None
            est_ms = int(jpeg_size / link_kbps) if jpeg_size else None  # B / (kB/s) = ms
            total = self.reasm.n_frames_ok + self.reasm.n_frames_dropped
            stalled_s = now - self._last_byte_t
            return {
                "serial_stalled": stalled_s > 2.0,
                "serial_silent_s": round(stalled_s, 1),
                "serial_errors": getattr(self.source, "_errors", 0),
                "serial_last_error": getattr(self.source, "last_error", "") or self.last_loop_error,
                "reader_errors": self.n_loop_errors,
                "backlog_ms": None if self.backlog_ms is None else int(self.backlog_ms),
                "backlog_max_ms": None if bl_max is None else int(bl_max),
                "esp_age_ms": self.esp_age_ms,
                "stale_drop": None if self.esp_flags is None else bool(self.esp_flags & 1),
                "latency_est_ms": (None if self.backlog_ms is None or self.esp_age_ms is None
                                   else int(self.backlog_ms + self.esp_age_ms)),
                "since_frame_ms": since,
                "freezes": self.n_freezes,
                "xfer_ms": int(self.reasm.last_xfer_s * 1000),
                "progress": prog,
                "link_kBps": round(link_kbps, 1),
                "est_frame_ms": est_ms,
                "size_table": {k: int(v) for k, v in self._sizes.items()},
                "fps": round(fps, 2),
                "kbps": round(kbps, 1),
                "frames_ok": self.reasm.n_frames_ok,
                "frames_lost": self.reasm.n_frames_dropped,
                "frames_total": total,
                "loss_pct": round(self.reasm.loss_pct, 2),
                "bad_jpeg": self.reasm.n_bad_jpeg,
                "width": meta.width if meta else None,
                "height": meta.height if meta else None,
                "res": res_name,
                "jpeg_quality": meta.jpeg_quality if meta else None,
                "target_fps": meta.target_fps if meta else None,
                "mcs": radio.mcs if radio else None,
                "tx_power": radio.tx_power if radio else None,
                "carrier": radio.carrier if radio else None,
                "carrier_mhz": round(radio.mhz, 3) if radio else None,
                "rssi_dbm": stats.rssi_dbm if stats else None,
                "snr_db": stats.snr_db if stats else None,
                "pdc_ok": stats.pdc_ok if stats else None,
                "pdc_crc_err": stats.pdc_crc_err if stats else None,
                "rx_crc_bad": stats.rx_crc_bad if stats else None,
                # Receiver diagnostics; None when the receiver is too old to send them.
                "rx_frags_out": stats.frags_out if stats else None,
                "rx_ring_peak": stats.ring_peak if stats else None,
                "rx_q_drops": stats.q_drops if stats and stats.has_ext else None,
                "rx_uart_bytes": stats.uart_bytes if stats and stats.has_ext else None,
                "rx_tx_slow": stats.tx_slow if stats and stats.has_ext else None,
                "rx_tx_max_ms": stats.tx_max_ms if stats and stats.has_ext else None,
                "rx_restarts": stats.rx_restarts if stats and stats.has_ext else None,
                "rx_pcc_crc_err": stats.pcc_crc_err if stats and stats.has_ext else None,
                "rx_malformed": stats.malformed if stats and stats.has_ext else None,
                "rx_uart_err": stats.uart_err if stats and stats.has_ext else None,
                "crc_errors": self.decoder.n_crc_err,
                "resyncs": self.decoder.n_resync,
                "packets": self.decoder.n_packets,
                "last_frame_age_ms": age,
                "jpeg_size": jpeg_size,
                "frames_seen": nframes,
                "ctrl_pending": self.ctrl.pending.label if self.ctrl.pending else None,
                "ctrl_result": self.ctrl.last_result,
                "can_control": self.can_write,
                "source": getattr(self.source, "port", ""),
                "spi": (self.source.spi_stats() if hasattr(self.source, "spi_stats") else None),
                "uptime_s": round(now - self._started, 1),
            }

    def control(self, body: dict) -> Tuple[int, dict]:
        """Run a control request; returns (http status, JSON body)."""
        try:
            cmds = parse_control(body)
        except ControlError as e:
            return 400, {"ok": False, "error": str(e)}
        if not self.can_write:
            return 409, {"ok": False, "error": "replay mode: controls are inert"}

        results = []
        all_ok = True
        for key, op, arg, label in cmds:
            r = self._send_and_wait(op, arg, label)
            r["control"] = key
            r["value"] = body[key]
            results.append(r)
            if not r["acked"]:
                all_ok = False
                break  # the rest would only pile onto an unreachable link
        return 200, {"ok": all_ok, "results": results}

    def _send_and_wait(self, op: int, arg: int, label: str) -> dict:
        deadline = time.monotonic() + CTRL_WAIT_S + 2.0
        # A command already in flight (e.g. from another browser tab) must
        # finish first -- the controller only tracks one at a time.
        sent = False
        while time.monotonic() < deadline:
            with self.lock:
                if not self.ctrl.busy:
                    sent = self.ctrl.send(op, arg, label)
                    if not sent:
                        return {"sent": False, "acked": False, "result": self.ctrl.last_result}
                    break
            time.sleep(0.05)
        if not sent:
            return {"sent": False, "acked": False, "result": "busy: previous command never finished"}

        t0 = time.monotonic()
        while time.monotonic() - t0 < CTRL_WAIT_S:
            with self.lock:
                if not self.ctrl.busy:
                    res = self.ctrl.last_result
                    return {
                        "sent": True,
                        # A carrier change is judged by where the link ends up
                        # (see control.CARRIER_SETTLE_S), not by an ACK.
                        "acked": res.endswith((": applied", ": link moved")),
                        "result": res,
                        "rtt_ms": int((time.monotonic() - t0) * 1000),
                    }
            time.sleep(0.05)
        with self.lock:
            return {"sent": True, "acked": False, "result": self.ctrl.last_result or "no answer"}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "dectcam-web/1"
    protocol_version = "HTTP/1.1"
    hub: Hub  # set on the server class

    def setup(self) -> None:
        super().setup()
        # Bounded socket I/O for every client: a dead or stalled browser can
        # block one handler thread for seconds, never indefinitely.
        self.request.settimeout(10.0)

    def log_message(self, fmt, *args):  # noqa: A003 - keep the console quiet
        if getattr(self.server, "verbose", False):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    @property
    def _hub(self) -> Hub:
        return self.server.hub  # type: ignore[attr-defined]

    def _send(self, code: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                self._static("index.html")
            elif path.startswith("/static/"):
                self._static(path[len("/static/"):])
            elif path == "/api/status":
                self._json(200, self._hub.status())
            elif path == "/snapshot.jpg":
                self._snapshot()
            elif path == "/stream":
                self._stream()
            else:
                self._json(404, {"error": "not found"})
        except (OSError, ValueError):  # client went away / timed out; never fatal
            self.close_connection = True

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path != "/api/control":
            self._json(404, {"error": "not found"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"null")
        except (ValueError, UnicodeDecodeError):
            self._json(400, {"ok": False, "error": "body must be JSON"})
            return
        try:
            code, obj = self._hub.control(body)
            self._json(code, obj)
        except OSError:
            self.close_connection = True
        except Exception as e:  # noqa: BLE001 - e.g. serial write failure
            try:
                self._json(500, {"ok": False, "error": repr(e)})
            except OSError:
                self.close_connection = True

    def _static(self, name: str) -> None:
        ctype = STATIC_TYPES.get(name)
        if ctype is None:
            self._json(404, {"error": "not found"})
            return
        with open(os.path.join(WEB_DIR, name), "rb") as f:
            self._send(200, f.read(), ctype)

    def _snapshot(self) -> None:
        seq, jpeg = self._hub.wait_frame(0, 3.0)
        if jpeg is None:
            self._json(503, {"error": "no frame yet"})
            return
        self._send(200, jpeg, "image/jpeg")

    def _stream(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={BOUNDARY}")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        # Never let a stuck client pin the thread or a growing send buffer
        # (that would be hidden latency): bounded write time, no Nagle.
        try:
            import socket
            self.connection.settimeout(5.0)
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        seq = 0
        while not self._hub._stop.is_set():  # noqa: SLF001
            seq, jpeg = self._hub.wait_frame(seq, 1.0)
            if jpeg is None:
                continue
            # Only the newest frame is ever sent; a slow client skips ahead
            # rather than falling behind (the next wait_frame returns the
            # latest, whatever was published in between).
            self.wfile.write(
                (f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n"
                 f"Content-Length: {len(jpeg)}\r\n\r\n").encode()
                + jpeg + b"\r\n"
            )
            self.wfile.flush()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address) -> None:  # noqa: D401
        # Client disconnects (reset, aborted, broken pipe, timeout) are routine
        # for an MJPEG server; anything else is logged but still not fatal.
        exc = sys.exc_info()[1]
        if isinstance(exc, (OSError, ValueError)):
            return
        super().handle_error(request, client_address)

    def __init__(self, addr, hub: Hub, verbose: bool = False) -> None:
        super().__init__(addr, Handler)
        self.hub = hub
        self.verbose = verbose


def make_server(hub: Hub, host: str = "127.0.0.1", port: int = 8080, verbose: bool = False) -> Server:
    return Server((host, port), hub, verbose)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="dectcam browser viewer")
    ap.add_argument("--port", default=None, help="receiver video serial port (default: auto-detect)")
    ap.add_argument("--baud", type=int, default=1_000_000)
    ap.add_argument("--spi", metavar="DEV", default=None,
                    help="read the receiver over SPI (Raspberry Pi), e.g. /dev/spidev0.0; "
                         "instead of --port")
    ap.add_argument("--rdy-gpio", type=int, default=25, metavar="BCM",
                    help="BCM GPIO of the RDY line (default 25; -1 = no RDY wire, blind polling)")
    ap.add_argument("--spi-hz", type=int, default=4_000_000, help="SCK in Hz (default 4000000)")
    ap.add_argument("--gpiochip", default="/dev/gpiochip0")
    ap.add_argument("--http-port", type=int, default=8080)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--replay", metavar="FILE", help="replay a capture in a loop; controls are inert")
    ap.add_argument("--replay-rate", type=float, default=60.0, metavar="kBps",
                    help="pacing of --replay (default 60 kB/s)")
    ap.add_argument("--verbose", action="store_true", help="log HTTP requests")
    args = ap.parse_args(argv)

    if args.replay:
        source = FileSource(args.replay, rate_kBps=args.replay_rate)
        hub = Hub(source, write=None, loop_replay=True)
    elif args.spi:
        if args.port:
            print("--spi and --port are mutually exclusive", file=sys.stderr)
            return 2
        try:
            source = SpiSource(args.spi, args.rdy_gpio, args.spi_hz, args.gpiochip)
        except (ImportError, OSError, ValueError) as e:
            print(f"cannot open SPI source {args.spi}: {e!r}\n"
                  "(needs: pip install -r viewer/requirements-pi.txt, SPI enabled, "
                  "access to /dev/spidev* and /dev/gpiochip*)", file=sys.stderr)
            return 2
        hub = Hub(source, write=source.write)
    else:
        port = args.port
        if not port:
            from . import portfind
            port = portfind.find_rx_port(args.baud)
        if not port:
            print("no receiver video port found; name one with --port", file=sys.stderr)
            return 2
        source = SerialSource(port, args.baud, rtscts=True)
        hub = Hub(source, write=source.write)

    hub.start()
    srv = make_server(hub, args.host, args.http_port, args.verbose)
    print(f"dectcam web viewer: http://{args.host}:{srv.server_address[1]}/  "
          f"(source: {source.port})", flush=True)
    try:
        while True:
            try:
                srv.serve_forever(poll_interval=0.25)
                break
            except Exception as e:  # noqa: BLE001 - keep serving
                print(f"server loop error, continuing: {e!r}", file=sys.stderr, flush=True)
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        hub.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
