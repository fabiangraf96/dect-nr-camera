/*
 * spis_in.c - the camera link over SPI (SPIS), replacing uart_in.c.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 *
 * Same interface as uart_in.h, so main.c and camctl.c do not change:
 *
 *   ESP32 -> here (MOSI)   dectcam packets, as an opaque byte stream inside
 *                          2 kB blocks. Block payloads are appended to a ring,
 *                          pkt_stream_get() finds the packets again exactly as
 *                          it does for the UART.
 *   here -> ESP32 (MISO)   the camera command lines uart_in_send_line() used to
 *                          put on the UART back-channel.
 *
 * The block engine (RDY, re-arm, seq/CRC checks) is common/spis_link.c.
 */

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/ring_buffer.h>

#include "uart_in.h"
#include "dectcam_proto.h"
#include "pkt_stream.h"
#include "spis_link.h"

LOG_MODULE_DECLARE(dectcam_tx, CONFIG_DECTCAM_LOG_LEVEL);

RING_BUF_DECLARE(rx_ring, CONFIG_DECTCAM_TX_RING_SIZE);

static K_SEM_DEFINE(data_sem, 0, 1);
static struct uart_in_stats s_stats;
static struct pkt_stream_stats s_pst;

static size_t in_space(void)
{
	return ring_buf_space_get(&rx_ring);
}

/* Engine thread. */
static void in_data(const uint8_t *data, size_t len)
{
	const uint32_t put = ring_buf_put(&rx_ring, data, len);

	s_stats.bytes += len;
	if (put < len) {
		/* rx_space() should have prevented this; count it if it did not. */
		s_stats.overruns++;
	}
	k_sem_give(&data_sem);
}

/*
 * Blocks were lost (seq gap) or the master restarted (FIRST): the ring may end
 * in a torn packet followed by data from after the gap. Nothing is flushed
 * here -- the consumer owns the read side -- the torn packet simply fails its
 * CRC-16 in pkt_stream_get() and the parser resyncs on the next magic, exactly
 * as after a UART overrun. The engine counts the event (blk_gap/blk_first).
 */

static const struct spis_link_ops ops = {
	.rx_space = in_space,
	.rx_data = in_data,
	.rx_reset = NULL,
};

int uart_in_init(void)
{
	const int err = spis_link_init(&ops);

	if (err) {
		return err;
	}
	LOG_INF("SPIS camera link up, %d B input ring", CONFIG_DECTCAM_TX_RING_SIZE);
	return 0;
}

int uart_in_get_packet(uint8_t *out, size_t cap, int timeout_ms)
{
	const int64_t deadline = k_uptime_get() + timeout_ms;

	for (;;) {
		const int n = pkt_stream_get(&rx_ring, &s_pst, out, cap);

		if (n > 0) {
			return n;
		}

		const int64_t left = deadline - k_uptime_get();

		if (left <= 0) {
			return 0;
		}
		k_sem_take(&data_sem, K_MSEC(MIN(left, 20)));
	}
}

int uart_in_send_line(const char *line)
{
	uint8_t out[96];
	size_t n = 0;

	while (line[n] != '\0' && n < sizeof(out) - 1) {
		out[n] = (uint8_t)line[n];
		n++;
	}
	out[n++] = '\n';

	/* Queued for the next block; nothing to wait for on a wire. */
	return spis_link_put(out, n);
}

void uart_in_get_stats(struct uart_in_stats *out)
{
	if (out) {
		*out = s_stats;
		out->packets = s_pst.packets;
		out->crc_err = s_pst.crc_err;
		out->resyncs = s_pst.resyncs;
	}
}
