/*
 * uart_out.c - buffered UART transmission to the PC over the video VCOM.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 *
 * The modem callback must return quickly, so it only appends to a ring buffer.
 * The UART then drains that ring with the async API, so EasyDMA does the work.
 *
 * Packets are queued atomically: if a whole packet does not fit, it is dropped
 * entirely rather than truncated. A torn packet would cost the PC decoder a
 * resynchronisation and would very likely corrupt the frame either way, so
 * dropping is strictly better.
 *
 * Transmission is zero-copy and chained from the UART's own completion
 * interrupt.
 *
 * The first version woke a thread on every completed DMA chunk, which then
 * copied the next 512 B out of the ring and restarted the UART. At 1 Mbaud
 * (100 kB/s on the wire, so 5 ms per chunk) any scheduling latency or copy
 * time is dead time on the line, and the stream we want to carry is 90 % of
 * the line rate -- there is no slack for it. Now the DMA reads straight out of
 * the ring (ring_buf_get_claim), and TX_DONE claims and starts the next chunk
 * from within the interrupt, so the line idles for microseconds between
 * chunks instead of a scheduler round trip.
 */

#include <zephyr/kernel.h>
#include <zephyr/device.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/ring_buffer.h>
#include <zephyr/sys/atomic.h>

#include "uart_out.h"
#include "dectcam_proto.h"

LOG_MODULE_DECLARE(dectcam_rx, CONFIG_DECTCAM_LOG_LEVEL);

/* Named by the board overlay, not here: the DK uses uart2 and the EK uart3,
 * because on the EK instance 2 belongs to the PMIC's i2c. */
static const struct device *const uart_dev = DEVICE_DT_GET(DT_CHOSEN(dectcam_link_uart));

RING_BUF_DECLARE(tx_ring, CONFIG_DECTCAM_RX_RING_SIZE);

/*
 * Guards the producer side of tx_ring and the statistics. See uart_out_send()
 * for why: the ring buffer tolerates one producer, and this application has
 * two.
 *
 * The consumer needs no lock, since single-producer / single-consumer is
 * exactly the case the ring buffer is designed for once the producers are
 * serialised among themselves.
 */
static struct k_spinlock tx_lock;

#define CHUNK_MAX CONFIG_DECTCAM_RX_CHUNK_SIZE

/*
 * Ownership token for the consumer side of the ring: whoever flips it 0 -> 1
 * (a producer, when the UART was idle, or the TX_DONE handler) is the sole
 * consumer until that chunk completes.
 */
static atomic_t tx_busy;
static uint32_t tx_claimed;
static uint32_t tx_start_cyc;
static struct uart_out_stats s_stats;

/* Wire time of one byte at the configured baud, in microseconds * 16. */
#define BYTE_US_X16 ((16u * 10u * 1000000u) / CONFIG_DECTCAM_RX_UART_BAUD)

/*
 * Reception from the host.
 *
 * This port was write-only for most of the project's life -- it exists to push
 * video at the PC -- but it is an ordinary full-duplex UART, so control from
 * the operator can come back along it without another cable. The traffic is a
 * few bytes at a time and rare, so two small DMA buffers are plenty.
 */
#define RX_BUF_SZ 64
static uint8_t rx_buf[2][RX_BUF_SZ];
static int rx_next;
static uart_out_rx_cb_t s_rx_cb;

static void try_start_tx(void);

/* Runs in the UART interrupt. */
static void tx_finished(size_t sent, bool aborted)
{
	const uint32_t us = k_cyc_to_us_floor32(k_cycle_get_32() - tx_start_cyc);
	const uint32_t wire_us = (tx_claimed * BYTE_US_X16) / 16u;

	k_spinlock_key_t key = k_spin_lock(&tx_lock);

	s_stats.uart_bytes += (uint32_t)sent;
	if (aborted) {
		s_stats.err++;
	}
	if (us > s_stats.tx_max_us) {
		s_stats.tx_max_us = us;
	}
	/* More than twice the wire time (plus 1 ms) means the host held CTS. */
	if (us > 2u * wire_us + 1000u) {
		s_stats.tx_slow++;
	}
	k_spin_unlock(&tx_lock, key);

	ring_buf_get_finish(&tx_ring, MIN((uint32_t)sent, tx_claimed));
	tx_claimed = 0;
	atomic_set(&tx_busy, 0);
	try_start_tx();
}

static void uart_cb(const struct device *dev, struct uart_event *evt, void *user_data)
{
	ARG_UNUSED(user_data);

	switch (evt->type) {
	case UART_TX_DONE:
		tx_finished(evt->data.tx.len, false);
		break;
	case UART_TX_ABORTED:
		tx_finished(evt->data.tx.len, true);
		break;

	case UART_RX_RDY:
		if (s_rx_cb) {
			s_rx_cb(&evt->data.rx.buf[evt->data.rx.offset], evt->data.rx.len);
		}
		break;
	case UART_RX_BUF_REQUEST:
		uart_rx_buf_rsp(dev, rx_buf[rx_next], RX_BUF_SZ);
		rx_next ^= 1;
		break;
	case UART_RX_STOPPED:
		s_stats.err++;
		break;
	case UART_RX_DISABLED:
		/* Should not happen while running; restart so a transient
		 * error does not quietly remove the control path. */
		LOG_WRN("host RX disabled, restarting");
		uart_rx_enable(dev, rx_buf[0], RX_BUF_SZ, 2000);
		break;

	default:
		break;
	}
}

int uart_out_init(void)
{
	if (!device_is_ready(uart_dev)) {
		LOG_ERR("link uart not ready");
		return -ENODEV;
	}

	int err = uart_callback_set(uart_dev, uart_cb, NULL);

	if (err) {
		LOG_ERR("uart_callback_set failed: %d", err);
		return err;
	}

	/*
	 * A 2 ms idle timeout flushes a partially filled buffer, so a short
	 * command does not sit waiting for 64 bytes that will never come.
	 */
	err = uart_rx_enable(uart_dev, rx_buf[0], RX_BUF_SZ, 2000);
	if (err) {
		LOG_ERR("uart_rx_enable failed: %d", err);
		return err;
	}
	rx_next = 1;

	LOG_INF("link uart up @ %d baud, %d B ring, %d B chunks, control accepted from the host",
		CONFIG_DECTCAM_RX_UART_BAUD, CONFIG_DECTCAM_RX_RING_SIZE, CHUNK_MAX);
	return 0;
}

void uart_out_set_rx_cb(uart_out_rx_cb_t cb)
{
	s_rx_cb = cb;
}

/*
 * Start the next DMA chunk if the UART is idle. Callable from any context;
 * the tx_busy token guarantees a single consumer of the ring.
 */
static void try_start_tx(void)
{
	for (;;) {
		if (!atomic_cas(&tx_busy, 0, 1)) {
			return;
		}

		uint8_t *p;
		const uint32_t n = ring_buf_get_claim(&tx_ring, &p, CHUNK_MAX);

		if (n > 0) {
			tx_claimed = n;
			tx_start_cyc = k_cycle_get_32();
			if (uart_tx(uart_dev, p, n, SYS_FOREVER_US) == 0) {
				return;
			}
			/* Could not start; leave the bytes queued. */
			ring_buf_get_finish(&tx_ring, 0);
			tx_claimed = 0;
			s_stats.err++;
			atomic_set(&tx_busy, 0);
			return;
		}

		ring_buf_get_finish(&tx_ring, 0);
		atomic_set(&tx_busy, 0);

		/* A producer may have queued between the claim and the release. */
		if (ring_buf_is_empty(&tx_ring)) {
			return;
		}
	}
}

int uart_out_send(const uint8_t *data, size_t len)
{
	if (len == 0) {
		return 0;
	}

	/*
	 * Serialise the producers.
	 *
	 * Zephyr's ring buffer is lock-free for ONE producer and ONE consumer.
	 * There are two producers here: the modem callback forwarding video,
	 * and the main loop emitting a statistics packet once a second. When
	 * the two interleave, both compute an allocation against the same head
	 * index, the second ring_buf_put_finish() reports a size that no longer
	 * fits, and its __ASSERT_NO_MSG fires:
	 *
	 *   ASSERTION FAIL [err == 0] @ zephyr/lib/utils/ring_buffer.c:72
	 *   ZEPHYR FATAL ERROR 4: Kernel panic
	 *
	 * The window is a few instructions wide and the statistics packet is
	 * sent once a second, so this took a long time to show up: the receiver
	 * had run for hours before it landed. A spinlock is the right size of
	 * fix -- the critical section is a memcpy of at most a few hundred
	 * bytes, and the modem callback must not block.
	 */
	k_spinlock_key_t key = k_spin_lock(&tx_lock);

	/*
	 * All-or-nothing. ring_buf_put() would happily write a prefix and
	 * report a short count, which is exactly the torn packet we must
	 * avoid, so check the space first.
	 */
	if (ring_buf_space_get(&tx_ring) < len) {
		s_stats.dropped++;
		k_spin_unlock(&tx_lock, key);
		/* The UART may have gone idle with data queued; make sure. */
		try_start_tx();
		return -ENOSPC;
	}

	const uint32_t put = ring_buf_put(&tx_ring, data, len);

	if (put != len) {
		/* Should be unreachable given the check above. */
		s_stats.dropped++;
		k_spin_unlock(&tx_lock, key);
		return -ENOSPC;
	}

	s_stats.queued++;
	s_stats.bytes += len;

	/*
	 * How full the ring actually gets, not how much has been through it.
	 *
	 * Whatever is standing here is latency: bytes the radio has already
	 * delivered that the PC has not seen yet. At 40 kB/s a full 16 kB ring
	 * is four tenths of a second of delay on every frame from then on, and
	 * it does not drain on its own -- the PC reads at exactly the rate the
	 * radio delivers, so a backlog once formed is permanent.
	 */
	const uint32_t used = ring_buf_size_get(&tx_ring);

	if (used > s_stats.peak) {
		s_stats.peak = used;
	}

	k_spin_unlock(&tx_lock, key);

	try_start_tx();
	return 0;
}

void uart_out_get_stats(struct uart_out_stats *out)
{
	if (out) {
		*out = s_stats;
	}
}

uint32_t uart_out_take_peak(void)
{
	/*
	 * Read and clear, so the high water mark covers the interval between
	 * calls rather than all of time. A single spike while the host was
	 * still opening the port would otherwise latch it at the ring size for
	 * good and hide what the ring is doing now, which is the part worth
	 * knowing.
	 *
	 * Exactly one caller may use this -- the statistics packet. Clearing
	 * it in uart_out_get_stats() instead would mean the console log and
	 * the packet each stole half the samples from the other.
	 */
	k_spinlock_key_t key = k_spin_lock(&tx_lock);
	const uint32_t v = s_stats.peak;

	s_stats.peak = 0;
	k_spin_unlock(&tx_lock, key);

	return v;
}

uint32_t uart_out_take_tx_max_us(void)
{
	k_spinlock_key_t key = k_spin_lock(&tx_lock);
	const uint32_t v = s_stats.tx_max_us;

	s_stats.tx_max_us = 0;
	k_spin_unlock(&tx_lock, key);

	return v;
}
