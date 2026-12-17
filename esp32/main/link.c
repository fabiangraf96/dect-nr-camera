/*
 * link.c - framed UART link to the nRF9151 transmitter.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 *
 * Encodes JPEG frames as dectcam packets (see dectcam_proto.h) and pushes
 * them out of UART2. One packet is sized to fit exactly one DECT PDC, so the
 * nRF9151 never has to re-fragment: it reads a packet and transmits it.
 */

#include <string.h>

#include "link.h"
#include "dectcam_proto.h"
#include "cam.h"

#include "driver/uart.h"
#include "driver/gpio.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "sdkconfig.h"

static const char *TAG = "link";

#if CONFIG_DECTCAM_BENCH_UART0
/*
 * Bench mode: send the stream out of UART0 (the USB console port) so the whole
 * camera -> JPEG -> fragment -> protocol path can be validated with no jumper
 * wires at all. The console REPL and logging are disabled in this mode,
 * otherwise log text would be interleaved with the binary stream.
 */
#define UART_PORT (UART_NUM_0)
#define UART_BAUD (CONFIG_DECTCAM_BENCH_UART0_BAUD)
#define UART_USE_FLOWCTRL 0
#else
#define UART_PORT (CONFIG_DECTCAM_UART_NUM)
#define UART_BAUD (CONFIG_DECTCAM_UART_BAUD)
#define UART_USE_FLOWCTRL CONFIG_DECTCAM_UART_FLOWCTRL
#endif

#define FRAG_PAYLOAD (CONFIG_DECTCAM_FRAG_PAYLOAD)

/*
 * How long to wait for room in the TX ring before giving up on a fragment.
 *
 * This must be bounded. With CTS flow control enabled and the nRF9151 absent
 * or unpowered, CTS floats deasserted and a blocking write never returns --
 * the capture loop stops dead with no diagnostic. Dropping is also simply the
 * right policy for live video: a frame delayed behind a stalled link is worth
 * less than the next fresh one.
 */
#define TX_SPACE_TIMEOUT_MS 50

/*
 * The driver's ring buffer. Sized to a few fragments so a burst does not
 * block the capture task, but small enough that we never build a deep queue
 * of stale video: latency matters more than smoothness here.
 */
#define TX_RING_SZ (4 * (FRAG_PAYLOAD + DECTCAM_OVERHEAD) + 256)

/* Refuse to build a configuration whose fragments cannot fit a DECT PDC. */
_Static_assert(FRAG_PAYLOAD + DECTCAM_OVERHEAD <= 700,
	       "fragment does not fit the largest DECT transport block (700 B "
	       "at MCS 4 / 8 subslots); reduce CONFIG_DECTCAM_FRAG_PAYLOAD");
_Static_assert(FRAG_PAYLOAD <= DECTCAM_MAX_PAYLOAD,
	       "CONFIG_DECTCAM_FRAG_PAYLOAD exceeds DECTCAM_MAX_PAYLOAD");

static uint8_t s_pkt[FRAG_PAYLOAD + DECTCAM_OVERHEAD];
static struct link_stats s_stats;

/* One queued packet; see the comment above write_pkt(). */
struct tx_item {
	uint16_t len;
	uint8_t data[FRAG_PAYLOAD + DECTCAM_OVERHEAD];
};

#define TX_QUEUE_DEPTH 4

static QueueHandle_t s_txq;
static void link_tx_task(void *arg);

esp_err_t link_init(void)
{
	uart_config_t cfg = {
		.baud_rate = UART_BAUD,
		.data_bits = UART_DATA_8_BITS,
		.parity = UART_PARITY_DISABLE,
		.stop_bits = UART_STOP_BITS_1,
#if UART_USE_FLOWCTRL
		/*
		 * Both directions. CTS is the one that matters for video: it
		 * lets the nRF stop us before its receive buffer overflows.
		 * RTS only ever throttles the tiny back-channel, but it has to
		 * be wired regardless -- the nRF9151 UARTE has a single
		 * hardware-flow-control bit covering RTS and CTS together and
		 * offers no RTS-only mode.
		 */
		.flow_ctrl = UART_HW_FLOWCTRL_CTS_RTS,
		/*
		 * Assert RTS once the 128-byte hardware FIFO is nearly full.
		 * 122 leaves room for the bytes already in flight when the
		 * sender sees the signal.
		 */
		.rx_flow_ctrl_thresh = 122,
#else
		.flow_ctrl = UART_HW_FLOWCTRL_DISABLE,
#endif
		.source_clk = UART_SCLK_APB,
	};

	ESP_ERROR_CHECK(uart_param_config(UART_PORT, &cfg));

#if !CONFIG_DECTCAM_BENCH_UART0
	ESP_ERROR_CHECK(uart_set_pin(UART_PORT,
				     CONFIG_DECTCAM_UART_TX_GPIO,
				     CONFIG_DECTCAM_UART_RX_GPIO,
#if CONFIG_DECTCAM_UART_FLOWCTRL
				     CONFIG_DECTCAM_UART_RTS_GPIO,
				     CONFIG_DECTCAM_UART_CTS_GPIO
#else
				     UART_PIN_NO_CHANGE,
				     UART_PIN_NO_CHANGE
#endif
				     ));
#endif

#if CONFIG_DECTCAM_UART_FLOWCTRL && CONFIG_DECTCAM_UART_CTS_INVERT
	/*
	 * Do not enable this. See the Kconfig help: it does not fix a polarity
	 * problem, it defeats flow control by turning a floating pull-up into a
	 * permanent "clear to send", and in doing so hides a CTS wire that is
	 * not making contact.
	 */
	ESP_ERROR_CHECK(uart_set_line_inverse(UART_PORT, UART_SIGNAL_CTS_INV));
#endif

	/* TX-buffered so uart_write_bytes() returns as soon as it is queued. */
	if (!uart_is_driver_installed(UART_PORT)) {
		ESP_ERROR_CHECK(uart_driver_install(UART_PORT, 256, TX_RING_SZ, 0, NULL, 0));
	}

	s_txq = xQueueCreate(TX_QUEUE_DEPTH, sizeof(struct tx_item));
	if (s_txq == NULL ||
	    xTaskCreate(link_tx_task, "link_tx", 3072, NULL, 6, NULL) != pdPASS) {
		return ESP_ERR_NO_MEM;
	}

#if CONFIG_DECTCAM_BENCH_UART0
	ESP_LOGW(TAG, "BENCH MODE: stream on uart0 @%d baud, console/log disabled",
		 UART_BAUD);
#else
#if CONFIG_DECTCAM_UART_FLOWCTRL
	const int cts_gpio = CONFIG_DECTCAM_UART_CTS_GPIO;
	const int rts_gpio = CONFIG_DECTCAM_UART_RTS_GPIO;
#else
	const int cts_gpio = -1;
	const int rts_gpio = -1;
#endif
	ESP_LOGI(TAG, "uart%d up: tx=gpio%d rx=gpio%d rts=%d cts=%d %d baud, %d B fragments",
		 UART_PORT, CONFIG_DECTCAM_UART_TX_GPIO, CONFIG_DECTCAM_UART_RX_GPIO, rts_gpio,
		 cts_gpio, UART_BAUD, FRAG_PAYLOAD);
#endif

	return ESP_OK;
}

#include "esp_timer.h"
#if CONFIG_DECTCAM_PROFILE
/* Accumulated since the last link_prof_take(): time inside write_pkt(), the
 * part of it spent blocked on a full packet queue, and how often that happened. */
static uint32_t s_prof_pkt_us, s_prof_wait_us, s_prof_waits, s_prof_pkts;

void link_prof_take(uint32_t *pkt_us, uint32_t *wait_us, uint32_t *waits, uint32_t *pkts)
{
	*pkt_us = s_prof_pkt_us;
	*wait_us = s_prof_wait_us;
	*waits = s_prof_waits;
	*pkts = s_prof_pkts;
	s_prof_pkt_us = s_prof_wait_us = s_prof_waits = s_prof_pkts = 0;
}
#endif

/*
 * Packets are handed to a dedicated sender task through a small queue, and the
 * sender pushes them into the driver with uart_write_bytes(), which is
 * ISR-driven and keeps the hardware FIFO full.
 *
 * This replaces a loop around uart_tx_chars(). That function does NOT use the
 * driver's TX ring: it only fills the 128-byte hardware FIFO and returns what
 * fitted, so the old loop could move at most 128 bytes per 2 ms sleep -- about
 * 64 kB/s -- on a wire that carries 100 kB/s at 1 Mbaud. The FIFO then sat
 * empty for a third of the time, regardless of the camera or of flow control.
 *
 * uart_write_bytes() blocks while the ring is full, which with CTS stuck
 * deasserted is forever. That is why it runs in the sender task and not in the
 * capture task: the capture side only ever waits TX_SPACE_TIMEOUT_MS on the
 * queue, then abandons the frame as before.
 */
/*
 * Wire-rate cap, bytes per second (0 = none). The UART can carry 100 kB/s at
 * 1 Mbaud, but the receiver's own link to the PC tops out at about the same
 * figure and starts dropping packets -- and with them whole frames -- once the
 * stream approaches it, so the sender holds back a little. Adjustable at run
 * time with `cam rate`.
 */
static volatile uint32_t s_rate_bps = CONFIG_DECTCAM_LINK_RATE_BPS;

void link_set_rate(uint32_t bytes_per_s)
{
	s_rate_bps = bytes_per_s;
}

uint32_t link_get_rate(void)
{
	return s_rate_bps;
}

static void link_tx_task(void *arg)
{
	static struct tx_item it;
	int64_t next_us = 0;

	(void)arg;
	for (;;) {
		if (xQueueReceive(s_txq, &it, portMAX_DELAY) != pdTRUE) {
			continue;
		}

		const uint32_t rate = s_rate_bps;

		if (rate > 0) {
			const int64_t now = esp_timer_get_time();

			/* No credit for idle time: pace from now if we fell behind. */
			if (next_us < now - 5000) {
				next_us = now;
			}
			if (next_us - now >= 1000) {
				vTaskDelay(pdMS_TO_TICKS((next_us - now) / 1000));
			}
			next_us += (int64_t)it.len * 1000000 / rate;
		}
		uart_write_bytes(UART_PORT, (const char *)it.data, it.len);
	}
}

/*
 * Queue one packet, giving up after a bounded wait.
 * Returns the byte count, or -1 if the link is stalled.
 *
 * A packet is queued whole or not at all, so the only thing a timeout
 * abandons is the rest of the frame.
 */
static int write_pkt(const uint8_t *buf, size_t len)
{
	static struct tx_item it;

	if (len > sizeof(it.data)) {
		return -1;
	}
	it.len = (uint16_t)len;
	memcpy(it.data, buf, len);

#if CONFIG_DECTCAM_PROFILE
	const int64_t prof_t0 = esp_timer_get_time();
	const bool prof_full = uxQueueSpacesAvailable(s_txq) == 0;
#endif
	const BaseType_t ok = xQueueSend(s_txq, &it, pdMS_TO_TICKS(TX_SPACE_TIMEOUT_MS));
#if CONFIG_DECTCAM_PROFILE
	const uint32_t prof_dt = (uint32_t)(esp_timer_get_time() - prof_t0);

	s_prof_pkt_us += prof_dt;
	if (prof_full) {
		s_prof_wait_us += prof_dt;
		s_prof_waits++;
	}
	s_prof_pkts++;
#endif
	if (ok != pdTRUE) {
		return -1;
	}

	s_stats.bytes += (uint64_t)len;
	return (int)len;
}

int link_send_frame(uint16_t frame_id, const uint8_t *jpeg, size_t len)
{
	if (jpeg == NULL || len == 0) {
		return -1;
	}

	const uint16_t frag_payload = FRAG_PAYLOAD;
	const size_t nfrag_sz = (len + frag_payload - 1) / frag_payload;

	if (nfrag_sz == 0 || nfrag_sz > UINT16_MAX) {
		ESP_LOGW(TAG, "frame of %u bytes needs %u fragments; dropping", (unsigned)len,
			 (unsigned)nfrag_sz);
		return -1;
	}
	const uint16_t nfrag = (uint16_t)nfrag_sz;

	size_t off = 0;

	for (uint16_t i = 0; i < nfrag; i++) {
		const uint16_t chunk =
			(uint16_t)((len - off) > frag_payload ? frag_payload : (len - off));

		const size_t plen = dectcam_encode(s_pkt, sizeof(s_pkt), DECTCAM_TYPE_JPEG_FRAG,
						   frame_id, i, nfrag, &jpeg[off], chunk);

		if (plen == 0) {
			ESP_LOGE(TAG, "encode failed (chunk %u)", chunk);
			return -1;
		}
		if (write_pkt(s_pkt, plen) < 0) {
			/*
			 * Abandon the rest of the frame: a partial frame is
			 * useless to the receiver, which needs every fragment.
			 * Warn sparsely so a long stall does not flood the log.
			 */
			s_stats.tx_timeouts++;
			s_stats.frames_dropped++;
			if ((s_stats.tx_timeouts % 32) == 1) {
				ESP_LOGW(TAG,
					 "link stalled at fragment %u/%u (%lu drops); "
					 "is the nRF9151 powered and CTS wired?",
					 i, nfrag, (unsigned long)s_stats.frames_dropped);
			}
			return -1;
		}
		off += chunk;
	}

	s_stats.frames++;
	s_stats.frags += nfrag;
	return nfrag;
}

static volatile uint16_t s_last_age_ms;

void link_note_age(uint32_t ms)
{
	s_last_age_ms = ms > 65535 ? 65535 : (uint16_t)ms;
}

esp_err_t link_send_meta(uint16_t width, uint16_t height, uint8_t quality, uint8_t fps)
{
	struct dectcam_meta m = {
		.width = width,
		.height = height,
		.jpeg_quality = quality,
		.target_fps = fps,
		.max_payload = FRAG_PAYLOAD,
	};
	uint8_t body[DECTCAM_META_EXT_LEN];

	dectcam_meta_ext_pack(body, &m, (uint32_t)(esp_timer_get_time() / 1000), s_last_age_ms,
			      dcam_stale_ms() ? 1u : 0u);

	const size_t plen = dectcam_encode(s_pkt, sizeof(s_pkt), DECTCAM_TYPE_FRAME_META, 0, 0, 0,
					   body, sizeof(body));

	if (plen == 0) {
		return ESP_FAIL;
	}
	return write_pkt(s_pkt, plen) < 0 ? ESP_FAIL : ESP_OK;
}

int link_poll_command(char *buf, size_t cap)
{
	static char line[96];
	static size_t len;

	uint8_t c;

	/*
	 * Drain whatever is waiting, one byte at a time with a zero timeout.
	 * Commands are rare and tiny, so this costs nothing, and it keeps the
	 * caller free of a second buffer.
	 */
	while (uart_read_bytes(UART_PORT, &c, 1, 0) == 1) {
		if (c == '\r') {
			continue;
		}
		if (c == '\n') {
			if (len == 0) {
				continue;
			}
			line[len] = '\0';
			const size_t n = len < cap - 1 ? len : cap - 1;

			memcpy(buf, line, n);
			buf[n] = '\0';
			len = 0;
			return (int)n;
		}
		/*
		 * Drop anything that is not printable ASCII.
		 *
		 * When the nRF9151 first configures its TX pin the line moves
		 * from floating to driven, and the receiver latches that edge
		 * as a spurious byte. It arrives once, at start-up, ahead of
		 * the first real command -- which was enough to turn
		 * "cam quality 6" into the unknown command "\xef cam" and have
		 * it rejected, while the transmitter reported it as sent.
		 */
		if (c < 0x20 || c > 0x7E) {
			s_stats.rx_junk++;
			continue;
		}
		if (len < sizeof(line) - 1) {
			line[len++] = (char)c;
		} else {
			/* Overlong garbage: drop it rather than truncating into
			 * a command that was never sent. */
			len = 0;
		}
	}
	return 0;
}

void link_get_stats(struct link_stats *out)
{
	if (out != NULL) {
		*out = s_stats;
	}
}

uint16_t link_frag_payload(void)
{
	return FRAG_PAYLOAD;
}
