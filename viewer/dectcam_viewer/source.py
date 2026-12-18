"""Byte sources for the viewer: a serial port, or a file for replay."""

from __future__ import annotations

import collections
import threading
import time
from typing import Optional

#: Largest single read, in bytes. The port timeout usually ends the read long
#: before this, so it is an upper bound rather than a target.
READ_CAP = 4096

#: How much may sit between the wire and the decoder, in bytes.
#:
#: Buffered bytes are buffered time: at 40 kB/s every 40 kB standing here is a
#: second of delay between something happening and it reaching the screen. The
#: bound has to be in bytes -- a bound on the number of chunks says nothing,
#: because chunk size varies with how the reads happen to land.
#:
#: This is a safety valve, not a working buffer. In normal operation the queue
#: is empty about two thirds of the time and never exceeds a handful of chunks.
QUEUE_BYTES_MAX = 65536


class SerialSource:
    """Reads a serial port on a background thread.

    The read loop is kept separate from the display loop so that a slow
    frame decode or a stalled window redraw can never back up the OS serial
    buffer, which would show up as (apparent) link loss.

    RTS/CTS is on by default and should stay on: measured on this hardware,
    1 Mbaud without flow control loses 13 % of bytes, with it 0 %.
    """

    def __init__(self, port: str, baud: int = 1_000_000, rtscts: bool = True) -> None:
        import serial  # imported here so replay works without pyserial

        self._ser = serial.Serial()
        self._ser.port = port
        self._ser.baudrate = baud
        self._ser.rtscts = rtscts
        self._ser.timeout = 0.05
        self._ser.open()
        self._ser.reset_input_buffer()

        self.port = port
        self.baud = baud
        self.rtscts = rtscts

        self._q: "collections.deque[bytes]" = collections.deque()
        self._qbytes = 0
        self._qlock = threading.Lock()
        self._data_ready = threading.Event()
        self._stop = threading.Event()
        self._overruns = 0
        self._errors = 0
        self.last_error = ""
        self._t = threading.Thread(target=self._run, name="serial-rx", daemon=True)
        self._t.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                # A fixed-size read, with the port timeout doing the batching:
                # pyserial returns early with whatever arrived, so at 40 kB/s
                # and a 50 ms timeout this yields chunks of roughly 2 kB.
                #
                # Sizing the read from in_waiting instead was a bad idea. This
                # loop is much faster than the link, so in_waiting is nearly
                # always 0 and the read degenerates to one byte at a time --
                # which then makes a queue bounded by chunk count meaningless,
                # a few dozen bytes of buffer, and the overflow policy starts
                # discarding live data. Batching is what makes the rest work.
                data = self._ser.read(READ_CAP)
            except Exception as e:  # noqa: BLE001
                # Do NOT give up here. This used to break out of the loop, so
                # a single transient read error -- entirely possible on USB
                # serial, and more so when the port is forwarded into WSL --
                # ended the thread and the stream stopped for good, with no
                # message and a window still showing the last frame.
                self._errors += 1
                self.last_error = repr(e)
                time.sleep(0.05)
                continue
            if not data:
                continue
            with self._qlock:
                self._q.append(data)
                self._qbytes += len(data)

                # Over the byte limit: make room by throwing away the OLDEST
                # bytes, not the ones that just arrived.
                #
                # It used to drop the newest, which is exactly backwards for
                # live video: it preserved stale bytes and pushed fresh ones
                # away, so the queue stayed full of old data and every frame
                # after that carried the backlog as delay. The old limit was
                # 256 chunks -- up to a megabyte, twenty-five seconds at this
                # bit rate -- and it never drained, because the reader consumes
                # at exactly the rate the link delivers.
                #
                # Dropping the oldest costs the frame those bytes belonged to
                # and nothing else, and the queue empties again.
                while self._qbytes > QUEUE_BYTES_MAX and len(self._q) > 1:
                    self._qbytes -= len(self._q.popleft())
                    self._overruns += 1

            self._data_ready.set()

    def read(self, timeout: float = 0.1) -> bytes:
        deadline = time.monotonic() + timeout
        while True:
            with self._qlock:
                if self._q:
                    data = self._q.popleft()
                    self._qbytes -= len(data)
                    if not self._q:
                        self._data_ready.clear()
                    return data
                self._data_ready.clear()

            if not self._data_ready.wait(max(0.0, deadline - time.monotonic())):
                return b""

    def write(self, data: bytes) -> None:
        """Send bytes back to the receiver.

        The port is full duplex and mostly unused in this direction, so control
        telegrams travel here rather than over a second connection. Writes are
        tiny and infrequent; the read thread is unaffected.
        """
        self._ser.write(data)
        self._ser.flush()

    @property
    def overruns(self) -> int:
        return self._overruns

    @property
    def backlog(self) -> int:
        """Bytes waiting to be decoded.

        Anything standing here is pure latency: bytes that arrived, were
        buffered, and have not reached the screen yet. It should hover at zero.
        """
        return self._qbytes

    @property
    def errors(self) -> int:
        return self._errors

    @property
    def alive(self) -> bool:
        return self._t.is_alive()

    def close(self) -> None:
        self._stop.set()
        self._t.join(timeout=1.0)
        try:
            self._ser.close()
        except Exception:
            pass


class SpidevGpiodLink:
    """Raspberry Pi SPI master: ``spidev`` for the block transfer, ``gpiod`` for RDY.

    Interface used by :class:`SpiSource` (a test double implements the same):

    * ``wait_rdy(timeout, level=True) -> bool`` -- wait until RDY is at
      ``level``; False on timeout. Level first, edge events only to sleep, so
      an edge that happened before the call is never missed.
    * ``transfer(tx) -> bytes`` -- one full-duplex block, CS low throughout.
    * ``close()``.

    libgpiod 1.6 (Debian Bookworm: ``gpiod.Chip``/``line.request``/``event_wait``)
    and 2.x (Trixie: ``gpiod.request_lines``/``wait_edge_events``) are both
    handled here. ``rdy_gpio`` None or negative means "no RDY wire":
    ``wait_rdy`` then just sleeps ``poll_s`` and reports ready (blind polling;
    an unarmed slave answers with 0x00 and the block layer retries).
    """

    def __init__(self, dev: str = "/dev/spidev0.0", rdy_gpio: Optional[int] = 25,
                 hz: int = 4_000_000, gpiochip: str = "/dev/gpiochip0",
                 poll_s: float = 0.002) -> None:
        import re

        m = re.search(r"spidev(\d+)\.(\d+)$", dev)
        if not m:
            raise ValueError(f"cannot parse bus/device from {dev!r} (expected /dev/spidevB.D)")
        import spidev  # imported here so the viewer runs without it

        self._poll_s = poll_s
        self._spi = spidev.SpiDev()
        self._spi.open(int(m.group(1)), int(m.group(2)))
        self._spi.mode = 0
        self._spi.bits_per_word = 8
        self._spi.max_speed_hz = int(hz)
        self.hz = int(self._spi.max_speed_hz)

        self._rdy = rdy_gpio if rdy_gpio is not None and rdy_gpio >= 0 else None
        self._v1 = None  # libgpiod 1.x line
        self._v2 = None  # libgpiod 2.x request
        self._gpiod = None
        self._fell = False  # falling RDY edge seen since the last transfer began
        if self._rdy is not None:
            import gpiod

            self._gpiod = gpiod
            if hasattr(gpiod, "request_lines"):
                self._open_v2(gpiod, gpiochip)
            else:
                self._open_v1(gpiod, gpiochip)

    def _open_v1(self, gpiod, gpiochip: str) -> None:
        import os

        chip = gpiod.Chip(os.path.basename(gpiochip))
        line = chip.get_line(self._rdy)
        flags = getattr(gpiod, "LINE_REQ_FLAG_BIAS_PULL_DOWN", 0)
        try:
            line.request(consumer="dectcam-rdy", type=gpiod.LINE_REQ_EV_BOTH_EDGES, flags=flags)
        except TypeError:
            line.request(consumer="dectcam-rdy", type=gpiod.LINE_REQ_EV_BOTH_EDGES)
        self._chip = chip
        self._v1 = line

    def _open_v2(self, gpiod, gpiochip: str) -> None:
        from gpiod.line import Bias, Direction, Edge

        self._v2 = gpiod.request_lines(
            gpiochip,
            consumer="dectcam-rdy",
            config={self._rdy: gpiod.LineSettings(
                direction=Direction.INPUT, edge_detection=Edge.BOTH, bias=Bias.PULL_DOWN)},
        )

    def _level(self) -> bool:
        if self._v1 is not None:
            return bool(self._v1.get_value())
        from gpiod.line import Value

        return self._v2.get_value(self._rdy) == Value.ACTIVE

    def _poll_events(self, timeout: float) -> None:
        """Wait up to ``timeout`` s for edge events, consume all pending ones and
        remember whether one of them was a falling edge (``_fell``)."""
        g = self._gpiod
        wait = timeout
        if self._v1 is not None:
            from datetime import timedelta

            while self._v1.event_wait(timedelta(seconds=wait)):
                ev = self._v1.event_read()
                if ev.type == g.LineEvent.FALLING_EDGE:
                    self._fell = True
                wait = 0.0
        else:
            while self._v2.wait_edge_events(wait):
                for ev in self._v2.read_edge_events():
                    if ev.event_type == g.EdgeEvent.Type.FALLING_EDGE:
                        self._fell = True
                wait = 0.0

    def wait_rdy(self, timeout: float, level: bool = True) -> bool:
        if self._rdy is None:
            time.sleep(self._poll_s if level else 0.0)
            return True
        deadline = time.monotonic() + timeout
        while True:
            if level:
                if self._level():
                    return True
            else:
                # The slave re-arms within tens of microseconds of END, much
                # faster than a Python thread gets back from the ioctl, so the
                # low phase is usually over before anyone can look at the
                # level. The falling edge is queued in the kernel though, and
                # it proves that END of the block just clocked was processed.
                # (Waiting for the *level* to be low cost a 5 ms timeout per
                # block and capped the link near 200 kB/s.)
                self._poll_events(0.0)
                if self._fell or not self._level():
                    return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            self._poll_events(left)

    def transfer(self, tx: bytes) -> bytes:
        # Forget edges of earlier blocks; the falling edge that matters (END of
        # this block) comes after the transfer has started.
        if self._rdy is not None:
            self._poll_events(0.0)
            self._fell = False
        # xfer3 splits at spidev.bufsiz (default 4096) on its own; a 2048 B
        # block is a single message with CS low for its whole length.
        return bytes(self._spi.xfer3(list(tx)))

    def close(self) -> None:
        try:
            self._spi.close()
        except Exception:
            pass
        for r in (self._v1, self._v2):
            try:
                if r is not None:
                    r.release()
            except Exception:
                pass


class SpiSource:
    """Block-framed SPI byte source (Raspberry Pi master <- RX nRF slave).

    Same interface as :class:`SerialSource` (``port``, ``read``, ``write``,
    ``overruns``, ``backlog``, ``errors``, ``_errors``, ``last_error``,
    ``alive``, ``close``), so the Hub and the packet parser are unchanged.
    The payload of every valid block is appended to the stream the parser sees;
    ``write()`` bytes (CTRL packets) go out as the MOSI payload of the next
    block. Block format and RDY handshake: ``docs/spi-transport.md`` 3 and 4.

    Beyond the SerialSource interface: ``take_reset()`` tells the reader that
    the stream was discontinuous right before the chunk it just got from
    ``read()`` (FIRST flag, seq gap, DROPPED, queue overrun) so it can reset the
    packet parser, and ``spi_stats()`` returns the block counters.
    """

    #: Idle blocks arrive every few ms; this is how long RDY may stay low
    #: before it counts as a timeout.
    RDY_TIMEOUT_S = 1.0

    def __init__(self, dev: str = "/dev/spidev0.0", rdy_gpio: Optional[int] = 25,
                 hz: int = 4_000_000, gpiochip: str = "/dev/gpiochip0",
                 link=None) -> None:
        from . import spiblock

        self._sb = spiblock
        self._link = link if link is not None else SpidevGpiodLink(dev, rdy_gpio, hz, gpiochip)
        hz_real = getattr(self._link, "hz", hz)
        rdy = f"gpio{rdy_gpio}" if rdy_gpio is not None and rdy_gpio >= 0 else "none"
        self.port = f"spi:{dev} rdy={rdy} {hz_real} Hz"
        self.baud = 0
        self.rtscts = False

        self._rx = spiblock.BlockRx()
        self._q: "collections.deque[tuple]" = collections.deque()  # (bytes, reset_before)
        self._qbytes = 0
        self._qlock = threading.Lock()
        self._data_ready = threading.Event()
        self._tx = bytearray()
        self._txlock = threading.Lock()
        self._stop = threading.Event()
        self._overruns = 0
        self._errors = 0
        self.last_error = ""
        self._reset_next = False  # carried to the next payload chunk
        self._reset_taken = False

        # Counters (spi_stats).
        self.blocks = 0
        self.rdy_timeouts = 0
        self.rdy_stuck = 0
        self.tx_blocks = 0
        self.tx_bytes = 0
        self.tx_retries = 0
        self.tx_ack_mismatch = 0
        self.rx_bytes = 0

        self._t = threading.Thread(target=self._run, name="spi-rx", daemon=True)
        self._t.start()

    # -- worker --------------------------------------------------------
    def _take_tx(self) -> bytes:
        with self._txlock:
            n = min(len(self._tx), self._sb.MAX_PAYLOAD)
            out = bytes(self._tx[:n])
            del self._tx[:n]
            return out

    def _push(self, data: bytes, reset: bool) -> None:
        with self._qlock:
            self._reset_next = self._reset_next or reset
            if not data:
                return
            self._q.append((data, self._reset_next))
            self._reset_next = False
            self._qbytes += len(data)
            # Over the limit: discard the OLDEST bytes (see SerialSource); the
            # stream is then discontinuous at the new head.
            while self._qbytes > QUEUE_BYTES_MAX and len(self._q) > 1:
                old, _ = self._q.popleft()
                self._qbytes -= len(old)
                self._overruns += 1
                head, _r = self._q[0]
                self._q[0] = (head, True)
        self._data_ready.set()

    def _run(self) -> None:
        sb = self._sb
        link = self._link
        tx_seq = 0
        first = True
        pending: Optional[bytes] = None  # MOSI payload not yet known to be delivered
        sent_len = 0  # payload length of the block whose ack we still expect
        sent_seq: Optional[int] = None
        last_rdy = time.monotonic()
        while not self._stop.is_set():
            try:
                if not link.wait_rdy(0.1, True):
                    if time.monotonic() - last_rdy >= self.RDY_TIMEOUT_S:
                        self.rdy_timeouts += 1
                        last_rdy = time.monotonic()
                    continue
                last_rdy = time.monotonic()

                payload = pending if pending is not None else self._take_tx()
                pending = None
                tx = sb.encode_block(payload, tx_seq, self._rx.ack, sb.F_FIRST if first else 0)
                rx = link.transfer(tx)
                self.blocks += 1

                status, hdr, _p = sb.parse_block(rx)
                if status == sb.NONE:
                    # Slave was not armed: it did not take our block. Resend
                    # the same bytes under the same seq.
                    if payload:
                        pending = payload
                        self.tx_retries += 1
                else:
                    first = False
                    if payload:
                        self.tx_blocks += 1
                        self.tx_bytes += len(payload)
                    if status == sb.OK and sent_seq is not None and sent_len and \
                            hdr.ack != (sent_seq & 0xFF):
                        self.tx_ack_mismatch += 1
                    sent_seq, sent_len = tx_seq, len(payload)
                    tx_seq = (tx_seq + 1) & 0xFFFF

                data, reset = self._rx.feed(rx)
                if data:
                    self.rx_bytes += len(data)
                self._push(data, reset)

                # RDY must fall (slave processed END) before the next rise is
                # meaningful; if it does not, the next wait would see the stale
                # high level and clock an unarmed slave.
                if not link.wait_rdy(0.005, False):
                    self.rdy_stuck += 1
            except Exception as e:  # noqa: BLE001 - keep the reader alive
                self._errors += 1
                self.last_error = repr(e)
                time.sleep(0.05)

    # -- SerialSource interface -------------------------------------------
    def read(self, timeout: float = 0.1) -> bytes:
        deadline = time.monotonic() + timeout
        while True:
            with self._qlock:
                if self._q:
                    data, reset = self._q.popleft()
                    self._qbytes -= len(data)
                    if reset:
                        self._reset_taken = True
                    if not self._q:
                        self._data_ready.clear()
                    return data
                self._data_ready.clear()
            if not self._data_ready.wait(max(0.0, deadline - time.monotonic())):
                return b""

    def take_reset(self) -> bool:
        """True once if the chunk last returned by read() follows a discontinuity."""
        with self._qlock:
            r, self._reset_taken = self._reset_taken, False
            return r

    def write(self, data: bytes) -> None:
        """Queue bytes (CTRL packets) for the MOSI side of the next block(s)."""
        if not self._t.is_alive():
            raise RuntimeError("spi worker is not running")
        with self._txlock:
            if len(self._tx) + len(data) > 65536:
                raise RuntimeError("spi transmit queue full")
            self._tx += data

    @property
    def overruns(self) -> int:
        return self._overruns

    @property
    def backlog(self) -> int:
        return self._qbytes

    @property
    def errors(self) -> int:
        return self._errors

    @property
    def alive(self) -> bool:
        return self._t.is_alive()

    def spi_stats(self) -> dict:
        d = self._rx.stats()
        d.update({
            "blocks": self.blocks,
            "rx_bytes": self.rx_bytes,
            "tx_blocks": self.tx_blocks,
            "tx_bytes": self.tx_bytes,
            "tx_retries": self.tx_retries,
            "tx_ack_mismatch": self.tx_ack_mismatch,
            "rdy_timeouts": self.rdy_timeouts,
            "rdy_stuck": self.rdy_stuck,
            "overruns": self._overruns,
        })
        return d

    def close(self) -> None:
        self._stop.set()
        self._t.join(timeout=1.0)
        try:
            self._link.close()
        except Exception:
            pass


class FileSource:
    """Replays a capture file, optionally paced to imitate a real link.

    Useful for working on the viewer without any hardware attached.
    """

    def __init__(self, path: str, chunk: int = 4096, rate_kBps: Optional[float] = None) -> None:
        self._data = open(path, "rb").read()
        self._pos = 0
        self._chunk = chunk
        self._rate = rate_kBps
        self._last = time.monotonic()
        self.port = path
        self.baud = 0
        self.rtscts = False
        self.overruns = 0

    def read(self, timeout: float = 0.1) -> bytes:
        if self._pos >= len(self._data):
            return b""
        if self._rate:
            # Sleep just long enough to hold the requested byte rate.
            want = self._chunk / (self._rate * 1000.0)
            elapsed = time.monotonic() - self._last
            if elapsed < want:
                time.sleep(want - elapsed)
            self._last = time.monotonic()
        out = self._data[self._pos:self._pos + self._chunk]
        self._pos += len(out)
        return out

    @property
    def exhausted(self) -> bool:
        return self._pos >= len(self._data)

    def close(self) -> None:
        pass
