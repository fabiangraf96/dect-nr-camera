/*
 * spis_link.h - SPI slave block engine shared by the TX and RX applications.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 *
 * Implements the slave half of docs/spi-transport.md sections 3, 4 and 6 on
 * top of Zephyr's SPIS driver (one spi_transceive_cb() per block) and a plain
 * GPIO for RDY:
 *
 *   slave -> master stream   spis_link_put()      (any context, whole or nothing)
 *   master -> slave stream   ops->rx_data()       (engine thread)
 *
 * The application-specific half (packet parser on TX, statistics mapping on
 * RX) lives in spis_in.c / spis_out.c.
 */

#ifndef DECTCAM_SPIS_LINK_H
#define DECTCAM_SPIS_LINK_H

#include <stdint.h>
#include <stddef.h>

struct spis_link_ops {
	/*
	 * Free room, in bytes, of the consumer of the master->slave stream.
	 * The engine does not arm a block (RDY stays low) until this is at
	 * least one full payload: that is the flow control. May be NULL when
	 * the consumer can always take a block.
	 */
	size_t (*rx_space)(void);
	/* Payload bytes of one valid block, in order. */
	void (*rx_data)(const uint8_t *data, size_t len);
	/* Stream continuity lost (FIRST seen, seq gap): drop partial state. May be NULL. */
	void (*rx_reset)(void);
};

struct spis_link_stats {
	uint32_t blk_ok;        /* valid blocks received from the master */
	uint32_t blk_bad;       /* header/CRC/length failures, discarded whole */
	uint32_t blk_gap;       /* seq jumped: whole blocks were lost */
	uint32_t blk_first;     /* FIRST flag seen from the master (master restarts) */
	uint32_t blk_tx;        /* blocks armed and clocked out */
	uint32_t idle_blocks;   /* ... of which empty */
	uint32_t arm_err;       /* spi_transceive_cb() failures */
	uint32_t busy_waits;    /* times arming was held back by rx_space() */
	uint32_t put_ok;        /* spis_link_put() accepted */
	uint32_t put_drop;      /* spis_link_put() refused (ring full) */
	uint32_t wait_slow;     /* blocks with payload that waited > 10 ms for the master */
	uint32_t wait_max_us;   /* longest arm -> END time since last take */
	uint32_t ring_peak;     /* high water mark of the slave->master ring since last take */
	uint64_t tx_bytes;      /* payload bytes clocked out */
	uint64_t rx_bytes;      /* payload bytes received */
	uint64_t put_bytes;
};

int spis_link_init(const struct spis_link_ops *ops);

/*
 * Append bytes to the slave->master stream. Safe from ISR / modem callback
 * context. All or nothing: returns 0, or -ENOSPC when the whole blob does not
 * fit (the next block then carries the DROPPED flag).
 */
int spis_link_put(const uint8_t *data, size_t len);

void spis_link_get_stats(struct spis_link_stats *out);

/* Read-and-clear helpers, one caller each (STATS packet). */
uint32_t spis_link_take_peak(void);
uint32_t spis_link_take_wait_max_us(void);

#endif /* DECTCAM_SPIS_LINK_H */
