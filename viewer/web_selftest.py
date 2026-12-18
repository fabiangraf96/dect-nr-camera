#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Hardware-free self-test of the browser viewer.

Starts the real HTTP server twice, against synthetic packets:

* a fake receiver whose ``write`` decodes CTRL packets and answers with an ACK
  in the stream (exercises /api/control end to end);
* ``FileSource`` replay of a generated capture (controls must be inert).

Run:  ./.venv/bin/python web_selftest.py
"""

from __future__ import annotations

import collections
import http.client
import json
import os
import struct
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dectcam_viewer import control, proto  # noqa: E402
from dectcam_viewer.source import FileSource  # noqa: E402
from dectcam_viewer.webserver import BOUNDARY, Hub, make_server  # noqa: E402

W, H, Q, FPS = 320, 240, 12, 10
RSSI_DBM, SNR_DB = -61.5, 17.25


def make_jpeg() -> bytes:
    """A real JPEG if an encoder is around, else marker-only bytes."""
    try:
        import io

        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (W, H), (30, 120, 200)).save(buf, "JPEG")
        return buf.getvalue()
    except Exception:
        pass
    try:
        import cv2
        import numpy as np
        ok, enc = cv2.imencode(".jpg", np.full((H, W, 3), (200, 120, 30), np.uint8))
        if ok:
            return enc.tobytes()
    except Exception:
        pass
    return b"\xff\xd8" + b"\x00" * 3000 + b"\xff\xd9"


def frame_packets(frame_id: int, jpeg: bytes, w=W, h=H, q=Q, fps=FPS,
                  carrier=1665, mcs=2, power=9) -> bytes:
    out = proto.encode(proto.TYPE_FRAME_META, frame_id, payload=proto.Meta(w, h, q, fps, 1024).pack())
    out += proto.encode(proto.TYPE_RADIO_CFG, payload=proto.RadioCfg(carrier, mcs, power, 4, 1024).pack())
    out += proto.encode(proto.TYPE_STATS, payload=proto.Stats(
        int(RSSI_DBM * 2), int(SNR_DB * 4), 100, 3, 200, 0, 0).pack())
    chunks = [jpeg[i:i + 1024] for i in range(0, len(jpeg), 1024)]
    for i, c in enumerate(chunks):
        out += proto.encode(proto.TYPE_JPEG_FRAG, frame_id, i, len(chunks), c)
    return out


class FakeReceiver:
    """Source that emits a paced synthetic stream and ACKs CTRL writes."""

    port = "fake"
    baud = 0

    def __init__(self, jpeg: bytes) -> None:
        self.jpeg = jpeg
        self.w, self.h, self.q, self.fps = W, H, Q, FPS
        self.carrier, self.mcs, self.power = 1665, 2, 9
        self.fid = 0
        self.last = 0.0
        self.q_out: "collections.deque[bytes]" = collections.deque()
        self.writes: list = []
        self.lock = threading.Lock()
        self.ack_pending: list = []

    def read(self, timeout: float = 0.1) -> bytes:
        time.sleep(0.02)
        with self.lock:
            if self.q_out:
                return self.q_out.popleft()
        now = time.monotonic()
        if now - self.last >= 1.0 / 25:
            self.last = now
            self.fid += 1
            return frame_packets(self.fid, self.jpeg, self.w, self.h, self.q, self.fps,
                                 self.carrier, self.mcs, self.power)
        return b""

    def write(self, data: bytes) -> None:
        dec = proto.Decoder()
        for pkt in dec.feed(data):
            assert pkt.type == proto.TYPE_CTRL
            c = proto.Ctrl.unpack(pkt.payload)
            self.writes.append(c)
            if c.opcode == proto.CTRL_SET_RES:
                _n, self.w, self.h = proto.RESOLUTIONS[c.arg32]
            elif c.opcode == proto.CTRL_SET_QUALITY:
                self.q = c.arg32
            elif c.opcode == proto.CTRL_SET_FPS:
                self.fps = c.arg32
            elif c.opcode == proto.CTRL_SET_MCS:
                self.mcs = c.arg32
            elif c.opcode == proto.CTRL_SET_TX_POWER:
                self.power = c.arg32
            elif c.opcode == proto.CTRL_SET_CARRIER:
                self.carrier = c.arg32  # applied; the real link answers on the new one
                continue                # a carrier change is never ACKed
            ack = proto.encode_ctrl(proto.CTRL_ACK, c.seq, proto.ACK_OK)
            with self.lock:
                self.q_out.append(ack)

    def close(self) -> None:
        pass


def get(base: str, path: str, timeout: float = 5.0):
    with urllib.request.urlopen(base + path, timeout=timeout) as r:
        return r.status, r.headers, r.read()


def post(base: str, path: str, obj):
    req = urllib.request.Request(base + path, json.dumps(obj).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def wait_for(pred, secs=5.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < secs:
        v = pred()
        if v:
            return v
        time.sleep(0.05)
    return None


def check_jpeg(b: bytes) -> None:
    assert b[:2] == b"\xff\xd8" and b[-2:] == b"\xff\xd9", "not a JPEG (markers)"
    try:
        import cv2
        import numpy as np
        img = cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_COLOR)
        assert img is not None, "cv2 failed to decode the JPEG"
    except ImportError:
        pass


def read_stream_part(host: str, port: int) -> bytes:
    c = http.client.HTTPConnection(host, port, timeout=5)
    c.request("GET", "/stream")
    r = c.getresponse()
    ctype = r.getheader("Content-Type")
    assert ctype == f"multipart/x-mixed-replace; boundary={BOUNDARY}", ctype
    assert r.fp.readline().strip() == f"--{BOUNDARY}".encode()
    hdr = {}
    while True:
        line = r.fp.readline().strip()
        if not line:
            break
        k, v = line.split(b":", 1)
        hdr[k.strip().lower()] = v.strip()
    assert hdr[b"content-type"] == b"image/jpeg"
    body = r.fp.read(int(hdr[b"content-length"]))
    c.close()
    return body


def serve(hub: Hub):
    hub.start()
    srv = make_server(hub, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    return srv, srv.server_address[1], f"http://127.0.0.1:{srv.server_address[1]}"


def test_fake_receiver(jpeg: bytes) -> None:
    src = FakeReceiver(jpeg)
    hub = Hub(src, write=src.write)
    srv, port, base = serve(hub)
    try:
        st, hdrs, html = get(base, "/")
        assert st == 200 and b'id="stream"' in html and b'id="apply"' in html
        for name in ("app.js", "style.css"):
            assert get(base, "/static/" + name)[0] == 200

        assert wait_for(lambda: json.loads(get(base, "/api/status")[2])["frames_ok"] >= 5), "no frames"
        s = json.loads(get(base, "/api/status")[2])
        assert (s["width"], s["height"], s["res"]) == (W, H, "qvga"), s
        assert s["jpeg_quality"] == Q and s["target_fps"] == FPS, s
        assert s["mcs"] == 2 and s["rssi_dbm"] == RSSI_DBM and s["snr_db"] == SNR_DB, s
        assert s["pdc_crc_err"] == 3 and s["loss_pct"] == 0.0, s
        assert s["jpeg_size"] == len(jpeg), s
        assert 0 <= s["last_frame_age_ms"] < 1000, s
        assert s["fps"] > 3 and s["kbps"] > 0, s
        for k in ("crc_errors", "resyncs", "can_control"):
            assert k in s

        st, hdrs, body = get(base, "/snapshot.jpg")
        assert st == 200 and hdrs["Content-Type"] == "image/jpeg"
        assert body == jpeg, "snapshot must be the camera's bytes, untouched"
        check_jpeg(body)

        part = read_stream_part("127.0.0.1", port)
        assert part == jpeg
        check_jpeg(part)

        # Control: valid, acked, reflected in status.
        st, r = post(base, "/api/control", {"res": "vga", "quality": 6})
        assert st == 200 and r["ok"], r
        assert [x["control"] for x in r["results"]] == ["res", "quality"], r
        assert all(x["acked"] for x in r["results"]), r
        ops = [(c.opcode, c.arg32) for c in src.writes]
        assert ops == [(proto.CTRL_SET_RES, 6), (proto.CTRL_SET_QUALITY, 6)], ops
        ok = wait_for(lambda: (lambda s: s["width"] == 640 and s["jpeg_quality"] == 6)(
            json.loads(get(base, "/api/status")[2])))
        assert ok, "status did not reflect the change"
        st, r = post(base, "/api/control", {"fps": 4})
        assert st == 200 and r["ok"], r
        st, r = post(base, "/api/control", {"mcs": 3})
        assert st == 200 and r["ok"], r
        assert (proto.CTRL_SET_MCS, 3) == (src.writes[-1].opcode, src.writes[-1].arg32)

        # Radio group: power and MCS are ACKed and show up as RADIO_CFG in status.
        assert s["tx_power"] == 9 and s["carrier"] == 1665 and s["carrier_mhz"] == 1888.704, s
        st, r = post(base, "/api/control", {"power": 12, "mcs": 4})
        assert st == 200 and r["ok"], r
        assert [x["control"] for x in r["results"]] == ["mcs", "power"], r
        assert [(c.opcode, c.arg32) for c in src.writes[-2:]] == \
            [(proto.CTRL_SET_MCS, 4), (proto.CTRL_SET_TX_POWER, 12)], src.writes[-2:]
        ok = wait_for(lambda: (lambda s: s["mcs"] == 4 and s["tx_power"] == 12)(
            json.loads(get(base, "/api/status")[2])))
        assert ok, "status did not reflect mcs/power"
        # Carrier: never ACKed; success = the link ends up on it after the settle time.
        control.CARRIER_SETTLE_S = 0.6
        st, r = post(base, "/api/control", {"carrier": 1667})
        assert st == 200 and r["ok"], r
        assert r["results"][0]["result"] == "carrier 1667: link moved", r
        assert (src.writes[-1].opcode, src.writes[-1].arg32) == (proto.CTRL_SET_CARRIER, 1667)
        s = json.loads(get(base, "/api/status")[2])
        assert s["carrier"] == 1667 and s["tx_power"] == 12 and s["mcs"] == 4, s

        # Control: invalid input is rejected without touching the link.
        n = len(src.writes)
        for bad in ({"quality": 3}, {"quality": 64}, {"res": "huge"}, {"fps": "x"},
                    {"mcs": 5}, {"power": 14}, {"power": -1}, {"carrier": 1666}, {"carrier": 1655},
                    {"carrier": 1679}, {"carrier": "x"}, {"bogus": 1}, {}):
            st, r = post(base, "/api/control", bad)
            assert st == 400 and not r["ok"], (bad, st, r)
        assert len(src.writes) == n
        assert get_status(base, "/nothing") == 404
    finally:
        srv.shutdown()
        hub.stop()


def get_status(base: str, path: str) -> int:
    try:
        return get(base, path)[0]
    except urllib.error.HTTPError as e:
        return e.code


def test_replay(jpeg: bytes) -> None:
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
        for fid in range(1, 21):
            f.write(frame_packets(fid, jpeg))
        path = f.name
    try:
        hub = Hub(FileSource(path, rate_kBps=400), write=None, loop_replay=True)
        srv, port, base = serve(hub)
        try:
            assert wait_for(lambda: json.loads(get(base, "/api/status")[2])["frames_ok"] > 20), \
                "replay did not loop"
            s = json.loads(get(base, "/api/status")[2])
            assert s["can_control"] is False and s["width"] == W
            body = get(base, "/snapshot.jpg")[2]
            assert body == jpeg
            check_jpeg(body)
            assert read_stream_part("127.0.0.1", port) == jpeg
            st, r = post(base, "/api/control", {"quality": 8})
            assert st == 409 and not r["ok"], (st, r)
        finally:
            srv.shutdown()
            hub.stop()
    finally:
        os.unlink(path)


def main() -> int:
    jpeg = make_jpeg()
    for t in (test_fake_receiver, test_replay):
        t(jpeg)
        print(f"ok  {t.__name__}")
    print("web selftest passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
