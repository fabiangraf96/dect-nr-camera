/*
 * spi_testgen.c - synthetic packet source for measuring the SPI path.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 *
 * CONFIG_DECTCAM_RX_SPI_TESTGEN. Emits frames the way the transmitter's
 * test pattern does -- one FRAME_META, then JPEG_FRAG packets of the real
 * fragment size -- but straight into uart_out_send(), i.e. the same ring and
 * block path the radio uses. Pacing is by byte credit against uptime, so the
 * long-term stream rate is CONFIG_DECTCAM_RX_SPI_TESTGEN_KBPS regardless of
 * thread jitter; if the ring is full the packet is dropped (counted, and
 * visible as q_drops in STATS) but the credit is still spent, like an
 * overloaded radio would.
 *
 * Payload bytes count up with (frame_id + frag_idx + offset), so any
 * corruption or loss shows in a hex dump; the first fragment starts with
 * FF D8 and the last ends with FF D9 so JPEG-aware sinks see a plausible
 * frame (it will not decode to a picture).
 */

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>

#include "uart_out.h"
#include "dectcam_cfg.h"
#include "dectcam_proto.h"

LOG_MODULE_DECLARE(dectcam_rx, CONFIG_DECTCAM_LOG_LEVEL);

#define KBPS         CONFIG_DECTCAM_RX_SPI_TESTGEN_KBPS
#define FRAME_BYTES  CONFIG_DECTCAM_RX_SPI_TESTGEN_FRAME_BYTES
#define FRAG_PAYLOAD DECTCAM_FRAG_PAYLOAD
#define NFRAG        ((FRAME_BYTES + FRAG_PAYLOAD - 1) / FRAG_PAYLOAD)
/* Largest backlog of credit that is replayed after a stall, in bytes. */
#define MAX_BURST    16000

BUILD_ASSERT(NFRAG < 65535, "frame needs too many fragments");

K_THREAD_STACK_DEFINE(tg_stack, 2048);
static struct k_thread tg_thread;

static uint8_t body[DECTCAM_MAX_PAYLOAD];
static uint8_t pkt[DECTCAM_MAX_PACKET];

static uint32_t tg_pkts, tg_drops, tg_frames;
static uint64_t tg_bytes;

static size_t make_packet(uint16_t frame_id, int idx)
{
	if (idx < 0) {
		struct dectcam_meta m = {
			.width = 640,
			.height = 480,
			.jpeg_quality = 6,
			.target_fps = (uint8_t)MIN(30, MAX(1, (KBPS * 1000) / FRAME_BYTES)),
			.max_payload = FRAG_PAYLOAD,
		};

		dectcam_meta_pack(body, &m);
		return dectcam_encode(pkt, sizeof(pkt), DECTCAM_TYPE_FRAME_META, frame_id, 0,
				      NFRAG, body, DECTCAM_META_LEN);
	}

	const uint16_t off = (uint16_t)(idx * FRAG_PAYLOAD);
	const uint16_t chunk = MIN((uint16_t)FRAG_PAYLOAD, (uint16_t)(FRAME_BYTES - off));

	for (uint16_t k = 0; k < chunk; k++) {
		body[k] = (uint8_t)(frame_id + idx + k);
	}
	if (idx == 0 && chunk >= 2) {
		body[0] = 0xFF;
		body[1] = 0xD8;
	}
	if (idx == NFRAG - 1 && chunk >= 2) {
		body[chunk - 2] = 0xFF;
		body[chunk - 1] = 0xD9;
	}
	return dectcam_encode(pkt, sizeof(pkt), DECTCAM_TYPE_JPEG_FRAG, frame_id, (uint16_t)idx,
			      NFRAG, body, chunk);
}

static void tg_main(void *a, void *b, void *c)
{
	ARG_UNUSED(a);
	ARG_UNUSED(b);
	ARG_UNUSED(c);

	const int64_t t0 = k_uptime_get();
	int64_t last_log = t0;
	uint64_t credit_sent = 0;
	uint16_t frame_id = 0;
	int idx = -1; /* -1 = FRAME_META next */

	for (;;) {
		/* kB/s * ms = bytes */
		const uint64_t target = (uint64_t)KBPS * (uint64_t)(k_uptime_get() - t0);

		if (target > credit_sent + MAX_BURST) {
			credit_sent = target - MAX_BURST;
		}

		while (credit_sent < target) {
			const size_t n = make_packet(frame_id, idx);

			if (n == 0) {
				break;
			}
			if (uart_out_send(pkt, n) == 0) {
				tg_pkts++;
				tg_bytes += n;
			} else {
				tg_drops++;
			}
			credit_sent += n;

			if (++idx >= (int)NFRAG) {
				idx = -1;
				frame_id++;
				tg_frames++;
			}
		}

		k_msleep(2);

		const int64_t now = k_uptime_get();

		if (now - last_log >= 5000) {
			LOG_INF("testgen: %u frames, %u pkts, %llu kB queued, %u dropped (ring full)",
				tg_frames, tg_pkts, (unsigned long long)(tg_bytes / 1000),
				tg_drops);
			last_log = now;
		}
	}
}

void spi_testgen_start(void)
{
	k_thread_create(&tg_thread, tg_stack, K_THREAD_STACK_SIZEOF(tg_stack), tg_main, NULL, NULL,
			NULL, K_PRIO_PREEMPT(5), 0, K_NO_WAIT);
	k_thread_name_set(&tg_thread, "testgen");
	LOG_WRN("SPI TEST GENERATOR on: %d kB/s, %d B frames (%d fragments of %d B)", KBPS,
		FRAME_BYTES, NFRAG, FRAG_PAYLOAD);
}
