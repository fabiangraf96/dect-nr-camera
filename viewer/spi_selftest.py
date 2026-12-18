#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Hardware-free self-test of the SPI block layer and ``SpiSource``.

A fake SPI slave implements the block format of ``docs/spi-transport.md``
(2048 B blocks, 8-byte header with CRC-8, FIRST/DROPPED/IDLE flags, ack, an
"unarmed" mode that answers 0x00) behind the same ``wait_rdy``/``transfer``
interface that ``SpidevGpiodLink`` provides on the Pi. ``SpiSource`` runs
unchanged on top of it, feeding the real ``proto.Decoder`` and, in the last
test, the real ``Hub`` + HTTP server.

Covers: header CRC-8 and validation, block parsing (payload split mid-packet),
seq gaps (lost and corrupted blocks) with parser reset, idle blocks, unarmed
slave (MOSI retry, exactly-once control delivery), slave restart (FIRST), RDY
timeout, queue overrun, and the viewer end to end (frames + CTRL ack).

Run:  ./.venv/bin/python viewer/spi_selftest.py
"""

from __future__ import annotations

import json
import os
import random
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dectcam_viewer import proto, spiblock as sb  # noqa: E402
from dectcam_viewer.source import SpiSource  # noqa: E402
from dectcam_viewer.webserver import Hub  # noqa: E402

import web_selftest as ws  # noqa: E402  (frame_packets, serve, get, post, ...)


# --------------------------------------------------------------------------
# Fake slave
# --------------------------------------------------------------------------
class FakeSpiSlave:
    """Implements the slave side of one SPI link (the ``link`` of SpiSource)."""

    hz = 4_000_000

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.out = bytearray()  # stream waiting to go out on MISO
        self.tx_seq = 0
        self.first = True
        self.sent_off = 0  # stream offset of the next byte to go out
        self.rx = sb.BlockRx()  # MOSI direction bookkeeping
        self.mosi = bytearray()  # payload received on MOSI, in order
        self.on_mosi = None  # callback(bytes) per delivered payload
        self.gate = threading.Event()  # RDY is asserted only while set
        self.gate.set()
        self.backlog_fn = None  # backpressure: no RDY while this returns > limit
        self.backlog_limit = 24000
        # Fault injection.
        self.unarmed = 0  # answer this many transfers with 0x00 and take nothing
        self.lose_data_blocks: set = set()  # data-block numbers never delivered
        self.corrupt_data_blocks: set = set()  # data-block numbers delivered with bad hcrc
        self.dropped_flag_once = False
        self.lost_ranges: list = []  # (start, end) stream offsets that never arrived
        self.data_blocks = 0
        self.transfers = 0
        self.closed = False

    # -- link interface ----------------------------------------------------
    def wait_rdy(self, timeout: float, level: bool = True) -> bool:
        if not level:
            return True
        deadline = time.monotonic() + timeout
        while True:
            ok = self.gate.is_set() and not (
                self.backlog_fn is not None and self.backlog_fn() > self.backlog_limit)
            if ok:
                time.sleep(0.0003)  # a block is ~2 ms on the wire; do not spin
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.002)

    def transfer(self, tx: bytes) -> bytes:
        assert len(tx) == sb.BLOCK, len(tx)
        with self.lock:
            self.transfers += 1
            if self.unarmed > 0:
                self.unarmed -= 1
                return bytes(sb.BLOCK)  # nothing armed: MISO idles at def-char 0x00

            # Like the real SPIS, the MISO block was armed BEFORE the master
            # clocked, so its `ack` reflects the MOSI blocks up to the previous
            # transfer; the block clocked in now is acked by the next one.
            blk, rng, n_data = self._build()
            payload, _reset = self.rx.feed(tx)
            if payload:
                self.mosi += payload
                if self.on_mosi:
                    self.on_mosi(payload)

            if n_data in self.corrupt_data_blocks:
                self.lost_ranges.append(rng)
                bad = bytearray(blk)
                bad[4] ^= 0x10  # len field: header CRC-8 must catch it
                return bytes(bad)
            if n_data in self.lose_data_blocks:
                # Never reaches the master; it sees the next block instead.
                self.lost_ranges.append(rng)
                blk, _rng, _n = self._build()
            return blk

    def close(self) -> None:
        self.closed = True

    # -- helpers -------------------------------------------------------------
    def _build(self):
        n = min(len(self.out), sb.MAX_PAYLOAD)
        payload = bytes(self.out[:n])
        del self.out[:n]
        start = self.sent_off
        self.sent_off += n
        flags = 0
        if self.first:
            flags |= sb.F_FIRST
            self.first = False
        if self.dropped_flag_once:
            flags |= sb.F_DROPPED
            self.dropped_flag_once = False
        n_data = -1
        if n:
            self.data_blocks += 1
            n_data = self.data_blocks
        blk = sb.encode_block(payload, self.tx_seq, self.rx.ack, flags)
        self.tx_seq = (self.tx_seq + 1) & 0xFFFF
        return blk, (start, start + n), n_data

    def feed(self, data: bytes) -> None:
        with self.lock:
            self.out += data

    def restart(self) -> None:
        with self.lock:
            self.out.clear()
            self.tx_seq = 0
            self.first = True
            self.rx = sb.BlockRx()

    @property
    def drained(self) -> bool:
        with self.lock:
            return not self.out


# --------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------
def make_packets(n: int, seed: int = 1, lo: int = 20, hi: int = 1000):
    """n JPEG_FRAG packets with distinct frag_idx, random sizes; -> [(bytes, idx)]."""
    rng = random.Random(seed)
    pkts = []
    for i in range(n):
        body = bytes(rng.randrange(256) for _ in range(rng.randint(lo, hi)))
        pkts.append((proto.encode(proto.TYPE_JPEG_FRAG, 7, i, n, body), i, body))
    return pkts


class Rig:
    """Source + fake slave + a decoder fed exactly like Hub does."""

    def __init__(self, slave: FakeSpiSlave) -> None:
        self.slave = slave
        self.src = SpiSource("/dev/spidev-fake", 25, link=slave)
        slave.backlog_fn = lambda: self.src.backlog
        self.dec = proto.Decoder()
        self.got: list = []  # (frag_idx, payload)
        self.resets = 0

    def pump(self, until, timeout: float = 20.0) -> None:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            data = self.src.read(0.05)
            if data:
                if self.src.take_reset():
                    self.dec.reset()
                    self.resets += 1
                for p in self.dec.feed(data):
                    self.got.append((p.frag_idx, bytes(p.payload)))
            elif until():
                return
        raise AssertionError("timeout waiting for the stream to drain")

    def drain(self, timeout: float = 20.0) -> None:
        self.pump(lambda: self.slave.drained and self.src.backlog == 0, timeout)

    def close(self) -> None:
        self.src.close()


def stream_of(pkts, pad: int = 2048) -> bytes:
    # Trailing zeros: lets a false magic inside the last packet resolve.
    return b"".join(p[0] for p in pkts) + bytes(pad)


def overlapping(pkts, ranges):
    """Indices of packets whose byte range intersects any lost range."""
    bad, off = set(), 0
    for raw, idx, _b in pkts:
        a, b = off, off + len(raw)
        off = b
        if any(a < e and s < b for s, e in ranges):
            bad.add(idx)
    return bad


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------
def test_header() -> None:
    assert sb.crc8(b"123456789") == 0xF4, hex(sb.crc8(b"123456789"))  # CRC-8/SMBUS check value
    assert sb.crc8(b"") == 0

    pay = bytes(range(200))
    blk = sb.encode_block(pay, 0xFFFE, 0x1FF, sb.F_FIRST)
    assert len(blk) == sb.BLOCK and blk[0] == sb.MAGIC
    assert blk[8 + len(pay):] == bytes(sb.BLOCK - 8 - len(pay)), "padding must be zero"
    assert blk[7] == sb.crc8(blk[:7])
    st, h, p = sb.parse_block(blk)
    assert st == sb.OK and p == pay
    assert (h.seq, h.length, h.ack, h.flags) == (0xFFFE, 200, 0xFF, sb.F_FIRST), h

    # Idle flag follows len == 0; empty and full payloads round-trip.
    st, h, p = sb.parse_block(sb.encode_block(b"", 5, 0))
    assert st == sb.OK and h.flags & sb.F_IDLE and p == b""
    full = bytes(random.Random(3).randrange(256) for _ in range(sb.MAX_PAYLOAD))
    st, h, p = sb.parse_block(sb.encode_block(full, 6, 0))
    assert st == sb.OK and p == full and not h.flags & sb.F_IDLE

    # Every single-bit error in the 8 header bytes is rejected (CRC-8 has
    # Hamming distance >= 2 over 56 bits). Magic flips look like "no block".
    for byte in range(8):
        for bit in range(8):
            bad = bytearray(blk)
            bad[byte] ^= 1 << bit
            st, _h, _p = sb.parse_block(bytes(bad))
            assert st in (sb.BAD, sb.NONE), (byte, bit)
            assert st == (sb.NONE if byte == 0 else sb.BAD), (byte, bit, st)

    # Valid CRC but impossible len / reserved flags -> BAD.
    hdr = sb.pack_header(0, 1, sb.MAX_PAYLOAD + 1, 0)
    assert sb.parse_block(hdr + bytes(sb.BLOCK - 8))[0] == sb.BAD
    hdr = sb.pack_header(0x10, 1, 0, 0)
    assert sb.parse_block(hdr + bytes(sb.BLOCK - 8))[0] == sb.BAD
    # Unarmed slave (0x00) and undriven line (0xFF): "no block", not an error.
    assert sb.parse_block(bytes(sb.BLOCK))[0] == sb.NONE
    assert sb.parse_block(b"\xff" * sb.BLOCK)[0] == sb.NONE
    # Truncated transfer with a good header: discarded.
    assert sb.parse_block(blk[:1000])[0] == sb.BAD
    try:
        sb.encode_block(bytes(sb.MAX_PAYLOAD + 1), 0, 0)
        raise AssertionError("oversize payload accepted")
    except ValueError:
        pass


def test_blockrx() -> None:
    rx = sb.BlockRx()
    b = lambda seq, pay=b"x", flags=0: sb.encode_block(pay, seq, 0, flags)  # noqa: E731
    assert rx.feed(b(10, b"a")) == (b"a", True), "first valid block is adopted as a (re)start"
    assert rx.feed(b(11, b"b")) == (b"b", False)
    assert rx.feed(b(12, b"")) == (b"", False) and rx.blk_idle == 1
    assert rx.feed(b(14, b"d")) == (b"d", True) and rx.blk_gap == 1, "gap of one block"
    assert rx.ack == 14
    assert rx.feed(bytes(sb.BLOCK)) == (b"", False) and rx.blk_none == 1
    bad = bytearray(b(15)); bad[5] ^= 1  # noqa: E702
    assert rx.feed(bytes(bad)) == (b"", False) and rx.blk_bad == 1
    assert rx.feed(b(16, b"f")) == (b"f", True) and rx.blk_gap == 2, "bad block shows up as a gap"
    # Wrap 65535 -> 0 is NOT a gap.
    rx = sb.BlockRx()
    rx.feed(b(65534)); assert rx.feed(b(65535))[1] is False  # noqa: E702
    assert rx.feed(b(0))[1] is False and rx.blk_gap == 0 and rx.ack == 0
    # FIRST resets without counting a gap; a second FIRST is a slave restart.
    rx = sb.BlockRx()
    assert rx.feed(b(0, b"a", sb.F_FIRST)) == (b"a", True) and rx.slave_restarts == 0
    rx.feed(b(1))
    assert rx.feed(b(0, b"z", sb.F_FIRST)) == (b"z", True)
    assert rx.slave_restarts == 1 and rx.blk_gap == 0
    # DROPPED: sender discarded stream bytes -> discontinuity.
    assert rx.feed(b(1, b"q", sb.F_DROPPED)) == (b"q", True) and rx.dropped_flags == 1


def test_clean_stream() -> None:
    pkts = make_packets(400)
    slave = FakeSpiSlave()
    slave.gate.clear()
    rig = Rig(slave)
    try:
        slave.feed(stream_of(pkts))
        slave.gate.set()
        rig.drain()
        time.sleep(0.05)  # let a few idle blocks go by
        rig.pump(lambda: True, 1.0)
    finally:
        rig.close()
    assert [g[0] for g in rig.got] == [p[1] for p in pkts], "every packet, in order"
    assert all(g[1] == p[2] for g, p in zip(rig.got, pkts)), "payload bytes intact"
    s = rig.src.spi_stats()
    total = sum(len(p[0]) for p in pkts) + 2048
    assert s["blk_gap"] == 0 and s["blk_bad"] == 0 and s["blk_none"] == 0, s
    assert s["rx_bytes"] == total, (s["rx_bytes"], total)
    assert s["blk_ok"] >= -(-total // sb.MAX_PAYLOAD), s
    assert s["blk_idle"] >= 1, "idle blocks (len 0) must be accepted, not counted bad"
    assert rig.src.spi_stats()["slave_restarts"] == 0
    # The payload really was split mid-packet: at least one block boundary
    # fell inside a packet.
    ends, off = set(), 0
    for raw, _i, _b in pkts:
        off += len(raw)
        ends.add(off)
    assert any(k * sb.MAX_PAYLOAD not in ends for k in range(1, total // sb.MAX_PAYLOAD))


def _loss_case(name: str, **fault) -> None:
    pkts = make_packets(300, seed=5)
    slave = FakeSpiSlave()
    slave.gate.clear()
    for k, v in fault.items():
        setattr(slave, k, v)
    rig = Rig(slave)
    try:
        slave.feed(stream_of(pkts))
        slave.gate.set()
        rig.drain()
        rig.pump(lambda: True, 0.5)
    finally:
        rig.close()
    lost = overlapping(pkts, slave.lost_ranges)
    assert lost, f"{name}: the fault did not hit any packet; test is vacuous"
    got = [g[0] for g in rig.got]
    want = [p[1] for p in pkts if p[1] not in lost]
    assert got == want, f"{name}: got {len(got)} packets, want {len(want)}; " \
                        f"missing {sorted(set(want) - set(got))[:10]}, extra {sorted(set(got) - set(want))[:10]}"
    by_idx = {p[1]: p[2] for p in pkts}
    assert all(by_idx[i] == b for i, b in rig.got), f"{name}: corrupted packet accepted"
    s = rig.src.spi_stats()
    assert s["blk_gap"] == len(slave.lost_ranges), (name, s)
    assert rig.resets >= len(slave.lost_ranges), (name, rig.resets)
    return s


def test_lost_blocks() -> None:
    s = _loss_case("lost", lose_data_blocks={4, 9})
    assert s["blk_bad"] == 0, s


def test_corrupt_header() -> None:
    s = _loss_case("hcrc", corrupt_data_blocks={3, 11})
    assert s["blk_bad"] == 2, s


def test_unarmed_and_control() -> None:
    slave = FakeSpiSlave()
    slave.gate.clear()
    slave.unarmed = 3  # the first three clocks find nothing armed
    rig = Rig(slave)
    try:
        ctrl = b"".join(proto.encode_ctrl(proto.CTRL_SET_QUALITY, i, 10 + i) for i in range(50))
        big = bytes(random.Random(9).randrange(256) for _ in range(5000))  # > 2 blocks
        rig.src.write(ctrl)
        rig.src.write(big)
        slave.gate.set()
        t0 = time.monotonic()
        want = ctrl + big
        while len(slave.mosi) < len(want) and time.monotonic() - t0 < 10:
            time.sleep(0.01)
        time.sleep(0.2)  # any duplicate would show up now
    finally:
        rig.close()
    assert bytes(slave.mosi) == want, f"MOSI stream: got {len(slave.mosi)} B, want {len(want)} B"
    s = rig.src.spi_stats()
    assert s["tx_retries"] >= 1, s
    assert s["tx_bytes"] == len(want), s
    assert s["tx_ack_mismatch"] == 0, s
    assert slave.rx.blk_gap == 0 and slave.rx.blk_bad == 0, slave.rx.stats()
    # The CTRL packets survive as packets (block splits are invisible to the parser).
    dec = proto.Decoder()
    pk = list(dec.feed(bytes(slave.mosi[:len(ctrl)])))
    assert [proto.Ctrl.unpack(p.payload).arg32 for p in pk] == [10 + i for i in range(50)]
    # Slave saw FIRST on our first accepted block, no restart miscount.
    assert slave.rx.slave_restarts == 0


def test_slave_restart() -> None:
    pkts = make_packets(120, seed=2)
    slave = FakeSpiSlave()
    slave.gate.clear()
    rig = Rig(slave)
    try:
        slave.feed(stream_of(pkts[:60], pad=0))
        slave.gate.set()
        rig.drain()
        n_before = len(rig.got)
        slave.restart()  # sender reboots: seq -> 0, FIRST set
        slave.feed(stream_of(pkts[60:]))
        rig.drain()
        rig.pump(lambda: True, 0.5)
    finally:
        rig.close()
    s = rig.src.spi_stats()
    assert s["slave_restarts"] == 1 and s["blk_gap"] == 0, s
    first_part = [g[0] for g in rig.got[:n_before]]
    assert 55 <= len(first_part) <= 60, len(first_part)  # tail packet may sit in the parser
    second = [g[0] for g in rig.got[n_before:]]
    assert second == [p[1] for p in pkts[60:]], "all packets after the restart arrive"


def test_dropped_flag() -> None:
    pkts = make_packets(60, seed=4)
    slave = FakeSpiSlave()
    slave.gate.clear()
    slave.dropped_flag_once = False
    rig = Rig(slave)
    try:
        slave.feed(stream_of(pkts[:30], pad=0))
        slave.gate.set()
        rig.drain()
        slave.dropped_flag_once = True
        slave.feed(stream_of(pkts[30:]))
        rig.drain()
        rig.pump(lambda: True, 0.5)
    finally:
        rig.close()
    assert rig.src.spi_stats()["dropped_flags"] == 1
    assert [g[0] for g in rig.got][-20:] == [p[1] for p in pkts[-20:]]


def test_rdy_timeout() -> None:
    slave = FakeSpiSlave()
    slave.gate.clear()  # RDY never rises
    rig = Rig(slave)
    rig.src.RDY_TIMEOUT_S = 0.15
    try:
        t0 = time.monotonic()
        while rig.src.spi_stats()["rdy_timeouts"] < 2 and time.monotonic() - t0 < 5:
            time.sleep(0.02)
    finally:
        rig.close()
    s = rig.src.spi_stats()
    assert s["rdy_timeouts"] >= 2 and s["blocks"] == 0, s
    assert rig.src.read(0.01) == b""


def test_queue_overrun() -> None:
    pkts = make_packets(400, seed=8)
    slave = FakeSpiSlave()
    slave.gate.clear()
    rig = Rig(slave)
    slave.backlog_fn = None  # consumer deliberately not reading
    try:
        slave.feed(stream_of(pkts))
        slave.gate.set()
        t0 = time.monotonic()
        while not slave.drained and time.monotonic() - t0 < 10:
            time.sleep(0.01)
        time.sleep(0.1)
        assert rig.src.overruns > 0 and rig.src.backlog <= 65536 + sb.MAX_PAYLOAD
        assert rig.src.read(0.1) != b""
        assert rig.src.take_reset() is True, "oldest bytes were dropped: stream is discontinuous"
        assert rig.src.take_reset() is False, "flag is consumed once"
    finally:
        rig.close()


def test_hub_end_to_end() -> None:
    """Real Hub + HTTP server over SpiSource + fake slave: frames and CTRL ack."""
    jpeg = ws.make_jpeg()
    slave = FakeSpiSlave()
    state = {"w": ws.W, "h": ws.H, "q": ws.Q, "fps": ws.FPS, "fid": 0}
    writes: list = []
    dec = proto.Decoder()

    def on_mosi(payload: bytes) -> None:  # called under slave.lock
        for pkt in dec.feed(payload):
            assert pkt.type == proto.TYPE_CTRL
            c = proto.Ctrl.unpack(pkt.payload)
            writes.append((c.opcode, c.arg32))
            if c.opcode == proto.CTRL_SET_RES:
                _n, state["w"], state["h"] = proto.RESOLUTIONS[c.arg32]
            elif c.opcode == proto.CTRL_SET_QUALITY:
                state["q"] = c.arg32
            elif c.opcode == proto.CTRL_SET_FPS:
                state["fps"] = c.arg32
            slave.out += proto.encode_ctrl(proto.CTRL_ACK, c.seq, proto.ACK_OK)

    slave.on_mosi = on_mosi
    src = SpiSource("/dev/spidev-fake", 25, link=slave)
    slave.backlog_fn = lambda: src.backlog
    hub = Hub(src, write=src.write)
    stop = threading.Event()

    def gen() -> None:
        while not stop.is_set():
            state["fid"] += 1
            slave.feed(ws.frame_packets(state["fid"], jpeg, state["w"], state["h"], state["q"],
                                        state["fps"]))
            time.sleep(1.0 / 25)

    threading.Thread(target=gen, daemon=True).start()
    srv, port, base = ws.serve(hub)
    try:
        assert ws.wait_for(lambda: json.loads(ws.get(base, "/api/status")[2])["frames_ok"] >= 5), \
            "no frames through SPI"
        s = json.loads(ws.get(base, "/api/status")[2])
        assert (s["width"], s["height"]) == (ws.W, ws.H) and s["jpeg_quality"] == ws.Q, s
        assert s["mcs"] == 2 and s["pdc_crc_err"] == 3 and s["loss_pct"] == 0.0, s
        assert s["spi"] is not None and s["spi"]["blk_gap"] == 0 and s["spi"]["blk_bad"] == 0, s
        assert s["source"].startswith("spi:"), s["source"]
        assert ws.get(base, "/snapshot.jpg")[2] == jpeg
        assert ws.read_stream_part("127.0.0.1", port) == jpeg

        st, r = ws.post(base, "/api/control", {"res": "vga", "quality": 6})
        assert st == 200 and r["ok"] and all(x["acked"] for x in r["results"]), r
        assert writes == [(proto.CTRL_SET_RES, 6), (proto.CTRL_SET_QUALITY, 6)], writes
        assert ws.wait_for(lambda: (lambda s: s["width"] == 640 and s["jpeg_quality"] == 6)(
            json.loads(ws.get(base, "/api/status")[2]))), "status did not reflect the change"

        # A lost block mid-stream: viewer keeps going, counts the gap, resets the parser.
        with slave.lock:
            slave.lose_data_blocks.add(slave.data_blocks + 2)
        n0 = json.loads(ws.get(base, "/api/status")[2])["frames_ok"]
        assert ws.wait_for(lambda: json.loads(ws.get(base, "/api/status")[2])["spi"]["blk_gap"] >= 1)
        assert ws.wait_for(lambda: json.loads(ws.get(base, "/api/status")[2])["frames_ok"] >= n0 + 5), \
            "stream did not recover after a lost block"
    finally:
        stop.set()
        srv.shutdown()
        hub.stop()


def main() -> int:
    tests = (test_header, test_blockrx, test_clean_stream, test_lost_blocks, test_corrupt_header,
             test_unarmed_and_control, test_slave_restart, test_dropped_flag, test_rdy_timeout,
             test_queue_overrun, test_hub_end_to_end)
    for t in tests:
        t0 = time.monotonic()
        t()
        print(f"ok  {t.__name__}  ({time.monotonic() - t0:.2f}s)")
    print("spi selftest passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
