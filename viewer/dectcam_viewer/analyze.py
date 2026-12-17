"""Offline analysis of a captured dectcam byte stream.

Decodes a raw capture, reassembles frames, and reports link health. Optionally
writes the recovered JPEGs to a directory so they can be eyeballed.

Usage:
    python3 -m dectcam_viewer.analyze capture.bin [--dump outdir] [--secs 10]
"""

from __future__ import annotations

import argparse
import os
import sys

from . import proto
from .reassembly import Reassembler


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("capture", help="raw byte capture")
    ap.add_argument("--dump", metavar="DIR", help="write recovered JPEGs here")
    ap.add_argument("--secs", type=float, default=0.0,
                    help="capture duration, for rate figures")
    args = ap.parse_args(argv)

    data = open(args.capture, "rb").read()

    dec = proto.Decoder()
    rea = Reassembler()
    frames = []

    ring_peaks = []
    all_stats = []

    for pkt in dec.feed(data):
        if pkt.type == proto.TYPE_STATS:
            try:
                st = proto.Stats.unpack(pkt.payload)
                ring_peaks.append(st.ring_peak)
                all_stats.append(st)
            except Exception:
                pass
        for f in rea.push(pkt):
            frames.append(f)

    print(f"capture      : {args.capture}  ({len(data)} bytes)")
    if args.secs:
        print(f"byte rate    : {len(data)/args.secs/1000:.1f} kB/s")
    print()
    print("--- packet layer ---")
    print(f"packets ok   : {dec.n_packets}")
    print(f"crc errors   : {dec.n_crc_err}")
    print(f"resyncs      : {dec.n_resync}")
    print()
    print("--- frame layer ---")
    print(f"frames ok    : {rea.n_frames_ok}")
    print(f"frames lost  : {rea.n_frames_dropped}  ({rea.loss_pct:.1f} %)")
    print(f"bad jpeg     : {rea.n_bad_jpeg}")
    print(f"fragments    : {rea.n_frags} (dup {rea.n_frags_dup})")
    if args.secs and rea.n_frames_ok:
        print(f"frame rate   : {rea.n_frames_ok/args.secs:.1f} fps")

    if ring_peaks and args.secs:
        # Buffered bytes are buffered time. Whatever stands in the receiver's
        # outbound ring has been pulled off the air but not yet handed to the
        # PC, so it is delay between the world moving and the screen showing
        # it -- and a queue that fills once tends to stay full, because it
        # drains at exactly the rate it fills.
        rate = len(data) / args.secs
        worst = max(ring_peaks)
        typical = sorted(ring_peaks)[len(ring_peaks) // 2]
        print()
        print("--- buffered delay at the receiver ---")
        print(f"ring typical : {typical} B  ({typical/rate*1000:.0f} ms)")
        print(f"ring worst   : {worst} B  ({worst/rate*1000:.0f} ms)")

    if len(all_stats) >= 2 and all_stats[-1].has_ext:
        # Counters are cumulative since the receiver booted, so report the
        # change across the capture. Where a loss happened:
        #   radio      -> pdc_crc_err / pcc_crc_err / rx_restarts / malformed
        #   RX ring    -> q_drops (whole packets), ring_peak
        #   RX UART    -> tx_slow, tx_max_ms (host held CTS), uart_err
        #   host reader-> none of the above but frames still missing
        # Skip the first packet: it comes out of the ring backlog that built up
        # before the reader opened the port, so its counters predate the capture.
        a, b = all_stats[1] if len(all_stats) > 2 else all_stats[0], all_stats[-1]
        print()
        print("--- receiver counters (delta over capture, from STATS) ---")
        print(f"radio pdc ok     : {b.pdc_ok - a.pdc_ok}   crc err {b.pdc_crc_err - a.pdc_crc_err}"
              f"   pcc crc err {b.pcc_crc_err - a.pcc_crc_err}")
        print(f"rx restarts      : {b.rx_restarts - a.rx_restarts}   malformed {b.malformed - a.malformed}"
              f"   rx_crc_bad {b.rx_crc_bad - a.rx_crc_bad}")
        print(f"forwarded to uart: {b.frags_out - a.frags_out} pkts   ring drops {b.q_drops - a.q_drops}")
        print(f"uart bytes sent  : {b.uart_bytes - a.uart_bytes}   slow chunks {b.tx_slow - a.tx_slow}"
              f"   worst chunk {max(s.tx_max_ms for s in all_stats)} ms   uart err {b.uart_err - a.uart_err}")
        print(f"ring peak        : {max(s.ring_peak for s in all_stats)} B")

    if rea.meta:
        m = rea.meta
        print()
        print("--- announced stream parameters ---")
        print(f"resolution   : {m.width}x{m.height}")
        print(f"jpeg quality : {m.jpeg_quality}")
        print(f"target fps   : {m.target_fps}")
        print(f"max payload  : {m.max_payload}")
    else:
        print("\n(no FRAME_META seen)")

    if frames:
        sizes = [len(f.jpeg) for f in frames]
        print()
        print("--- recovered jpeg sizes ---")
        print(f"min/avg/max  : {min(sizes)} / {sum(sizes)//len(sizes)} / {max(sizes)} bytes")
        print(f"frag counts  : {sorted(set(f.n_frags for f in frames))}")
        ids = [f.frame_id for f in frames]
        print(f"frame_id     : {ids[0]} .. {ids[-1]}")

        # Verify the JPEGs actually decode, not just that the markers match.
        try:
            import cv2
            import numpy as np

            good = 0
            dims = set()
            for f in frames:
                img = cv2.imdecode(np.frombuffer(f.jpeg, np.uint8), cv2.IMREAD_COLOR)
                if img is not None:
                    good += 1
                    dims.add((img.shape[1], img.shape[0]))
            print(f"cv2 decoded  : {good}/{len(frames)}  dims={sorted(dims)}")
        except ImportError:
            print("cv2 decoded  : (opencv not installed, skipped)")

    if args.dump and frames:
        os.makedirs(args.dump, exist_ok=True)
        for i, f in enumerate(frames):
            with open(os.path.join(args.dump, f"frame_{i:04d}_id{f.frame_id}.jpg"), "wb") as fh:
                fh.write(f.jpeg)
        print(f"\nwrote {len(frames)} jpegs to {args.dump}/")

    return 0


if __name__ == "__main__":
    sys.exit(main())
