/*
 * pkt_stream.h - pull whole CRC-checked dectcam packets out of a byte ring.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 *
 * The byte transport (UART DMA chunks, SPI block payloads) only appends to a
 * ring; this is the part that finds packet boundaries again, resynchronising
 * on the magic whenever framing is lost. Shared by uart_in.c and spis_in.c.
 */

#ifndef DECTCAM_PKT_STREAM_H
#define DECTCAM_PKT_STREAM_H

#include <stdint.h>
#include <stddef.h>
#include <zephyr/sys/ring_buffer.h>

struct pkt_stream_stats {
	uint32_t packets;
	uint32_t crc_err;
	uint32_t resyncs;
};

/*
 * Try to extract one packet into `out` (capacity `cap`).
 *
 * Non-blocking. Returns the packet length, or 0 when the ring does not (yet)
 * hold a complete packet. Garbage in front of a packet is discarded and
 * counted in `st->resyncs`.
 */
int pkt_stream_get(struct ring_buf *rb, struct pkt_stream_stats *st, uint8_t *out, size_t cap);

#endif /* DECTCAM_PKT_STREAM_H */
