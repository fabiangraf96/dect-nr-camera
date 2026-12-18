/*
 * pkt_stream.c - see pkt_stream.h. Same behaviour as the parser that used to
 * live in tx/src/uart_in.c.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

#include "pkt_stream.h"
#include "dectcam_proto.h"

/* Discard bytes up to, but not including, the next plausible magic. */
static void resync(struct ring_buf *rb, struct pkt_stream_stats *st)
{
	uint8_t b;

	/* Drop one byte, then scan for 0xD2. */
	ring_buf_get(rb, &b, 1);
	st->resyncs++;

	while (ring_buf_size_get(rb) > 0) {
		if (ring_buf_peek(rb, &b, 1) != 1) {
			return;
		}
		if (b == DECTCAM_MAGIC0) {
			return;
		}
		ring_buf_get(rb, &b, 1);
	}
}

int pkt_stream_get(struct ring_buf *rb, struct pkt_stream_stats *st, uint8_t *out, size_t cap)
{
	for (;;) {
		const uint32_t avail = ring_buf_size_get(rb);

		if (avail < DECTCAM_HDR_LEN) {
			return 0;
		}

		uint8_t hdr[DECTCAM_HDR_LEN];

		ring_buf_peek(rb, hdr, sizeof(hdr));

		if (hdr[0] != DECTCAM_MAGIC0 || hdr[1] != DECTCAM_MAGIC1) {
			resync(rb, st);
			continue;
		}

		const uint8_t version = hdr[DECTCAM_OFF_VERTYPE] >> 4;
		const uint16_t plen = dectcam_get_u16(&hdr[DECTCAM_OFF_PAYLOAD_LEN]);

		/*
		 * Reject an implausible length before it is used to size
		 * anything: a corrupted header must never be trusted to skip
		 * the stream forward.
		 */
		if (version != DECTCAM_VERSION || plen > DECTCAM_MAX_PAYLOAD ||
		    (size_t)plen + DECTCAM_OVERHEAD > cap) {
			resync(rb, st);
			continue;
		}

		const size_t total = (size_t)plen + DECTCAM_OVERHEAD;

		if (avail < total) {
			return 0;
		}

		ring_buf_peek(rb, out, total);

		struct dectcam_pkt pkt;
		size_t consumed;

		if (dectcam_decode(out, total, &pkt, &consumed) == DECTCAM_OK) {
			/* NULL discards without copying again. */
			ring_buf_get(rb, NULL, total);
			st->packets++;
			return (int)total;
		}
		st->crc_err++;
		resync(rb, st);
	}
}
