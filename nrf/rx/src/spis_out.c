/*
 * spis_out.c - the host link over SPI (SPIS), replacing uart_out.c.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 *
 * Implements the uart_out.h interface on top of common/spis_link.c so main.c
 * and ctrl.c do not change:
 *
 *   uart_out_send()        radio packets (and STATS) -> MISO stream. Same
 *                          contract as before: any context, whole packet or
 *                          nothing (-ENOSPC, counted as dropped).
 *   uart_out_set_rx_cb()   MOSI stream bytes (CTRL packets from the Pi) are
 *                          handed to the callback, now from the SPIS thread
 *                          instead of the UART interrupt.
 *
 * Statistics keep their field names for the STATS packet; the SPI meaning is
 *   uart_bytes  payload bytes clocked out
 *   tx_slow     blocks with payload that waited > 10 ms for the master
 *   tx_max_us   longest arm -> END wait since the last take
 *   err         bad inbound blocks + arm failures
 */

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>

#include "uart_out.h"
#include "spis_link.h"

LOG_MODULE_DECLARE(dectcam_rx, CONFIG_DECTCAM_LOG_LEVEL);

#if CONFIG_DECTCAM_RX_SPI_TESTGEN
void spi_testgen_start(void);
#endif

static uart_out_rx_cb_t s_rx_cb;

static void out_data(const uint8_t *data, size_t len)
{
	if (s_rx_cb) {
		s_rx_cb(data, len);
	}
}

static const struct spis_link_ops ops = {
	.rx_space = NULL, /* the control parser always keeps up */
	.rx_data = out_data,
	.rx_reset = NULL, /* ctrl_feed_host() resyncs on CRC by itself */
};

int uart_out_init(void)
{
	const int err = spis_link_init(&ops);

	if (err) {
		return err;
	}
	LOG_INF("host link: SPIS, %d B blocks, %d B ring, control accepted from the host",
		CONFIG_DECTCAM_SPI_BLOCK, CONFIG_DECTCAM_SPI_TX_RING_SIZE);

#if CONFIG_DECTCAM_RX_SPI_TESTGEN
	spi_testgen_start();
#endif
	return 0;
}

void uart_out_set_rx_cb(uart_out_rx_cb_t cb)
{
	s_rx_cb = cb;
}

int uart_out_send(const uint8_t *data, size_t len)
{
	return spis_link_put(data, len);
}

void uart_out_get_stats(struct uart_out_stats *out)
{
	struct spis_link_stats ls;

	if (!out) {
		return;
	}
	spis_link_get_stats(&ls);

	out->queued = ls.put_ok;
	out->dropped = ls.put_drop;
	out->bytes = ls.put_bytes;
	out->peak = ls.ring_peak;
	out->uart_bytes = (uint32_t)ls.tx_bytes;
	out->tx_slow = ls.wait_slow;
	out->tx_max_us = ls.wait_max_us;
	out->err = ls.blk_bad + ls.arm_err;
}

uint32_t uart_out_take_peak(void)
{
	return spis_link_take_peak();
}

uint32_t uart_out_take_tx_max_us(void)
{
	return spis_link_take_wait_max_us();
}
