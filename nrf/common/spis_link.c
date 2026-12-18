/*
 * spis_link.c - SPI slave block engine (see spis_link.h).
 *
 * SPDX-License-Identifier: GPL-3.0-only
 *
 * One iteration of the engine thread is the slave procedure of
 * docs/spi-transport.md section 4:
 *
 *   1. wait for stream bytes, or IDLE_MS (then an empty block is sent)
 *   2. hold back while the consumer of the inbound stream is full (BUSY)
 *   3. build the block, spi_transceive_cb()  -- buffers are programmed when
 *      this returns
 *   4. only then raise RDY
 *   5. SPIS END (CSN rising edge): the callback drops RDY *first*, the thread
 *      validates the inbound block and feeds its payload on
 *
 * Zephyr's SPIS API cannot swap or cancel an armed buffer, so bytes that
 * arrive just after an idle block was armed leave in the next block.
 */

#include <zephyr/kernel.h>
#include <zephyr/device.h>
#include <zephyr/drivers/spi.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/ring_buffer.h>
#include <zephyr/sys/atomic.h>
#include <string.h>

#include "spis_link.h"
#include "spi_block.h"

LOG_MODULE_REGISTER(dectcam_spis, CONFIG_DECTCAM_LOG_LEVEL);

#if !DT_HAS_CHOSEN(dectcam_link_spi)
#error "CONFIG_DECTCAM_TRANSPORT_SPI needs the SPIS overlay: build with -DFILE_SUFFIX=spi"
#endif

#define BLK         CONFIG_DECTCAM_SPI_BLOCK
#define MAX_PAYLOAD (BLK - SPI_BLK_HDR)

static const struct device *const spi_dev = DEVICE_DT_GET(DT_CHOSEN(dectcam_link_spi));
static const struct gpio_dt_spec rdy = GPIO_DT_SPEC_GET(DT_PATH(zephyr_user), rdy_gpios);

/* Static so spi_context_configured() sees the same pointer every time. */
static const struct spi_config spi_cfg = {
	.operation = SPI_OP_MODE_SLAVE | SPI_WORD_SET(8) | SPI_TRANSFER_MSB,
};

static uint8_t tx_blk[BLK] __aligned(4);
static uint8_t rx_blk[BLK] __aligned(4);

RING_BUF_DECLARE(tx_ring, CONFIG_DECTCAM_SPI_TX_RING_SIZE);

static struct k_spinlock lock; /* producer side of tx_ring + stats */
static K_SEM_DEFINE(kick, 0, K_SEM_MAX_LIMIT);
static K_SEM_DEFINE(done, 0, 1);

static const struct spis_link_ops *ops;
static struct spis_link_stats st;

static atomic_t dropped_flag;
static uint16_t tx_seq;
static bool tx_first = true;
static bool rx_seq_valid;
static uint16_t rx_seq;
static uint8_t rx_ack;
static volatile int xfer_result;

K_THREAD_STACK_DEFINE(spis_stack, CONFIG_DECTCAM_SPI_STACK_SIZE);
static struct k_thread spis_thread;

/* SPIS END, ISR context. RDY must fall before anything else happens. */
static void xfer_done(const struct device *dev, int result, void *data)
{
	ARG_UNUSED(dev);
	ARG_UNUSED(data);

	gpio_pin_set_dt(&rdy, 0);
	xfer_result = result;
	k_sem_give(&done);
}

int spis_link_put(const uint8_t *data, size_t len)
{
	if (len == 0) {
		return 0;
	}

	k_spinlock_key_t key = k_spin_lock(&lock);

	if (ring_buf_space_get(&tx_ring) < len) {
		st.put_drop++;
		k_spin_unlock(&lock, key);
		atomic_set(&dropped_flag, 1);
		k_sem_give(&kick);
		return -ENOSPC;
	}

	(void)ring_buf_put(&tx_ring, data, len);
	st.put_ok++;
	st.put_bytes += len;

	const uint32_t used = ring_buf_size_get(&tx_ring);

	if (used > st.ring_peak) {
		st.ring_peak = used;
	}
	k_spin_unlock(&lock, key);

	k_sem_give(&kick);
	return 0;
}

static uint8_t build_block(uint32_t *payload_len)
{
	const uint32_t n = ring_buf_get(&tx_ring, &tx_blk[SPI_BLK_HDR], MAX_PAYLOAD);
	struct spi_blk_hdr h = {
		.flags = 0,
		.seq = tx_seq,
		.len = (uint16_t)n,
		.ack = rx_ack,
	};

	if (n < MAX_PAYLOAD) {
		memset(&tx_blk[SPI_BLK_HDR + n], 0, MAX_PAYLOAD - n);
	}
	if (n == 0) {
		h.flags |= SPI_BLK_F_IDLE;
	}
	if (atomic_set(&dropped_flag, 0)) {
		h.flags |= SPI_BLK_F_DROPPED;
	}
	if (tx_first) {
		h.flags |= SPI_BLK_F_FIRST;
	}
	if (ops && ops->rx_space && ops->rx_space() < 2u * MAX_PAYLOAD) {
		h.flags |= SPI_BLK_F_BUSY;
	}

	spi_blk_pack_hdr(tx_blk, &h);
	*payload_len = n;
	return h.flags;
}

static void handle_rx_block(int result)
{
	struct spi_blk_hdr h;

	if (result <= 0) {
		/* Nothing clocked in: not an error worth counting. */
		return;
	}
	if (!spi_blk_parse_hdr(rx_blk, (size_t)result, BLK, &h)) {
		st.blk_bad++;
		return;
	}

	if (h.flags & SPI_BLK_F_FIRST) {
		st.blk_first++;
		rx_seq_valid = false;
		if (ops && ops->rx_reset) {
			ops->rx_reset();
		}
	} else if (rx_seq_valid && h.seq != (uint16_t)(rx_seq + 1u)) {
		st.blk_gap++;
		if (ops && ops->rx_reset) {
			ops->rx_reset();
		}
	}
	rx_seq = h.seq;
	rx_seq_valid = true;
	rx_ack = (uint8_t)h.seq;
	st.blk_ok++;

	if (h.len > 0) {
		st.rx_bytes += h.len;
		if (ops && ops->rx_data) {
			ops->rx_data(&rx_blk[SPI_BLK_HDR], h.len);
		}
	}
}

static void spis_main(void *a, void *b, void *c)
{
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(c);

	const struct spi_buf txb = { .buf = tx_blk, .len = BLK };
	const struct spi_buf rxb = { .buf = rx_blk, .len = BLK };
	const struct spi_buf_set txs = { .buffers = &txb, .count = 1 };
	const struct spi_buf_set rxs = { .buffers = &rxb, .count = 1 };

	for (;;) {
		/* 1. bytes to send, or the idle timer */
		if (ring_buf_is_empty(&tx_ring)) {
			k_sem_reset(&kick);
			if (ring_buf_is_empty(&tx_ring)) {
				(void)k_sem_take(&kick, K_MSEC(CONFIG_DECTCAM_SPI_IDLE_MS));
			}
		}

		/* 2. flow control: do not arm while the consumer is full */
		if (ops && ops->rx_space) {
			while (ops->rx_space() < MAX_PAYLOAD) {
				st.busy_waits++;
				k_msleep(1);
			}
		}

		/* 3. build and arm */
		uint32_t n;

		build_block(&n);
		rx_blk[0] = 0; /* a transfer that delivers nothing must not look valid */

		int err = spi_transceive_cb(spi_dev, &spi_cfg, &txs, &rxs, xfer_done, NULL);

		if (err) {
			st.arm_err++;
			LOG_ERR("spi_transceive_cb failed: %d", err);
			k_msleep(10);
			continue;
		}
		tx_seq++;
		tx_first = false;

		/* 4. only now tell the master */
		const uint32_t armed_cyc = k_cycle_get_32();

		gpio_pin_set_dt(&rdy, 1);

		/* 5. END. The callback has already dropped RDY. */
		k_sem_take(&done, K_FOREVER);

		const uint32_t wait_us = k_cyc_to_us_floor32(k_cycle_get_32() - armed_cyc);

		if (wait_us > st.wait_max_us) {
			st.wait_max_us = wait_us;
		}
		st.blk_tx++;
		if (n == 0) {
			st.idle_blocks++;
		} else {
			st.tx_bytes += n;
			if (wait_us > 10000u) {
				st.wait_slow++;
			}
		}

		handle_rx_block(xfer_result);
	}
}

int spis_link_init(const struct spis_link_ops *o)
{
	ops = o;

	if (!device_is_ready(spi_dev)) {
		LOG_ERR("SPIS device not ready");
		return -ENODEV;
	}
	if (!gpio_is_ready_dt(&rdy)) {
		LOG_ERR("RDY gpio not ready");
		return -ENODEV;
	}
	/* Output low from here on: nothing is armed yet. */
	int err = gpio_pin_configure_dt(&rdy, GPIO_OUTPUT_INACTIVE);

	if (err) {
		LOG_ERR("RDY gpio configure failed: %d", err);
		return err;
	}

	k_thread_create(&spis_thread, spis_stack, K_THREAD_STACK_SIZEOF(spis_stack), spis_main,
			NULL, NULL, NULL, CONFIG_DECTCAM_SPI_THREAD_PRIO, 0, K_NO_WAIT);
	k_thread_name_set(&spis_thread, "spis");

	LOG_INF("SPIS up: %d B blocks, %d B tx ring, idle %d ms", BLK,
		CONFIG_DECTCAM_SPI_TX_RING_SIZE, CONFIG_DECTCAM_SPI_IDLE_MS);
	return 0;
}

void spis_link_get_stats(struct spis_link_stats *out)
{
	if (out) {
		k_spinlock_key_t key = k_spin_lock(&lock);

		*out = st;
		k_spin_unlock(&lock, key);
	}
}

uint32_t spis_link_take_peak(void)
{
	k_spinlock_key_t key = k_spin_lock(&lock);
	const uint32_t v = st.ring_peak;

	st.ring_peak = 0;
	k_spin_unlock(&lock, key);
	return v;
}

uint32_t spis_link_take_wait_max_us(void)
{
	const uint32_t v = st.wait_max_us;

	st.wait_max_us = 0;
	return v;
}
