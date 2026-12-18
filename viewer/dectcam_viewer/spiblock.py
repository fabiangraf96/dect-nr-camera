# SPDX-License-Identifier: GPL-3.0-only
"""SPI block layer: header pack/unpack, CRC-8, stream <-> block conversion.

Python mirror of ``esp32/main/spi_block.h`` / the nRF side; the format is
specified in ``docs/spi-transport.md`` section 3 and is identical on both links
and in both directions::

    off size field
     0   1   magic  0xA5
     1   1   flags  bit0 IDLE, bit1 DROPPED, bit2 FIRST, bit3 BUSY
     2   2   seq    u16 LE, +1 per emitted block (wraps)
     4   2   len    u16 LE, valid payload bytes, 0..2040
     6   1   ack    low 8 bits of the last seq accepted from the peer
     7   1   hcrc   CRC-8 (poly 0x07, init 0) over bytes 0..6
     8  len   payload (a slice of the byte stream, split anywhere)
        ...  zero padding up to BLOCK bytes

Payload is an opaque byte stream; whole-packet framing, CRC-16 and resync stay
in ``proto.Decoder``.
"""

from __future__ import annotations

import struct
from typing import Optional, Tuple

BLOCK = 2048
HDR_LEN = 8
MAX_PAYLOAD = BLOCK - HDR_LEN  # 2040
MAGIC = 0xA5

F_IDLE = 0x01
F_DROPPED = 0x02
F_FIRST = 0x04
F_BUSY = 0x08

# Header validation results.
OK = "ok"
NONE = "none"  # no block at all: unarmed slave (0x00s) or an undriven line (0xFF)
BAD = "bad"  # magic present but header CRC / len / flags invalid


def crc8(data: bytes, crc: int = 0) -> int:
    """CRC-8, polynomial 0x07, init 0, no reflection, no final XOR."""
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


class Header:
    __slots__ = ("flags", "seq", "length", "ack")

    def __init__(self, flags: int, seq: int, length: int, ack: int) -> None:
        self.flags = flags
        self.seq = seq
        self.length = length
        self.ack = ack

    def __repr__(self) -> str:
        return f"Header(flags={self.flags:#04x}, seq={self.seq}, len={self.length}, ack={self.ack})"


def pack_header(flags: int, seq: int, length: int, ack: int) -> bytes:
    head = struct.pack("<BBHHB", MAGIC, flags & 0xFF, seq & 0xFFFF, length, ack & 0xFF)
    return head + bytes([crc8(head)])


def encode_block(payload: bytes, seq: int, ack: int, flags: int = 0, block: int = BLOCK) -> bytes:
    """One full block. ``payload`` must be <= block - 8 bytes."""
    if len(payload) > block - HDR_LEN:
        raise ValueError("payload too long for one block")
    if not payload:
        flags |= F_IDLE
    else:
        flags &= ~F_IDLE
    out = bytearray(block)
    out[:HDR_LEN] = pack_header(flags, seq, len(payload), ack)
    out[HDR_LEN:HDR_LEN + len(payload)] = payload
    return bytes(out)


def parse_block(blk: bytes, block: int = BLOCK) -> Tuple[str, Optional[Header], bytes]:
    """Validate a received block -> (status, header, payload).

    ``NONE``: first byte is not the magic (unarmed slave returns 0x00, an
    undriven MISO reads 0xFF) -- not an error, just "no block".
    ``BAD``: magic is there but the header does not check out (hcrc, len,
    reserved flag bits) or the buffer is short; the block is to be discarded.
    """
    if len(blk) < HDR_LEN or blk[0] != MAGIC:
        return NONE, None, b""
    if len(blk) < block or crc8(blk[:7]) != blk[7]:
        return BAD, None, b""
    _m, flags, seq, length, ack, _c = struct.unpack("<BBHHBB", blk[:HDR_LEN])
    if length > block - HDR_LEN or (flags & 0xF0):
        return BAD, None, b""
    return OK, Header(flags, seq, length, ack), bytes(blk[HDR_LEN:HDR_LEN + length])


class BlockRx:
    """Receive side of one direction: header checks, seq tracking, counters.

    ``feed(block)`` returns ``(payload, reset)``:

    * ``payload`` -- bytes to append to the stream parser (b"" if the block was
      none/bad/idle);
    * ``reset``   -- the stream is discontinuous *before* this payload (FIRST
      flag, or a seq gap): the parser must drop any half-assembled packet.
    """

    def __init__(self) -> None:
        self.rx_seq: Optional[int] = None  # last accepted seq
        self.blk_ok = 0
        self.blk_none = 0
        self.blk_bad = 0
        self.blk_gap = 0
        self.blk_idle = 0
        self.slave_restarts = 0
        self.dropped_flags = 0
        self.busy_flags = 0
        self.last_hdr: Optional[Header] = None
        self._seen_first = False

    def feed(self, blk: bytes) -> Tuple[bytes, bool]:
        status, h, payload = parse_block(blk)
        if status == NONE:
            self.blk_none += 1
            return b"", False
        if status == BAD:
            self.blk_bad += 1
            # The bytes of this block are lost; the next valid block's seq will
            # show the gap, which is what resets the parser.
            return b"", False

        assert h is not None
        reset = False
        if h.flags & F_FIRST:
            # Sender (re)started: seq restarts at 0, stream is discontinuous.
            if self._seen_first or self.rx_seq is not None:
                self.slave_restarts += 1
            reset = True
        elif self.rx_seq is not None and h.seq != ((self.rx_seq + 1) & 0xFFFF):
            self.blk_gap += 1
            reset = True
        elif self.rx_seq is None:
            # Adopt the first valid header: whatever came before is unknown.
            reset = True
        if h.flags & F_FIRST:
            self._seen_first = True
        if h.flags & F_DROPPED:
            self.dropped_flags += 1
            reset = True  # sender discarded stream bytes: stream is discontinuous
        if h.flags & F_BUSY:
            self.busy_flags += 1
        self.rx_seq = h.seq
        self.last_hdr = h
        self.blk_ok += 1
        if h.length == 0:
            self.blk_idle += 1
        return payload, reset

    @property
    def ack(self) -> int:
        """Value for the ``ack`` header field of the next block we send."""
        return (self.rx_seq or 0) & 0xFF

    def stats(self) -> dict:
        return {
            "blk_ok": self.blk_ok,
            "blk_none": self.blk_none,
            "blk_bad": self.blk_bad,
            "blk_gap": self.blk_gap,
            "blk_idle": self.blk_idle,
            "slave_restarts": self.slave_restarts,
            "dropped_flags": self.dropped_flags,
            "busy_flags": self.busy_flags,
        }
