/*
 * link.h - framed link (UART or SPI master) to the nRF9151 transmitter.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

#ifndef DECTCAM_LINK_H
#define DECTCAM_LINK_H

#include <stdint.h>
#include <stddef.h>

#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

esp_err_t link_init(void);

/*
 * Fragment a JPEG image into dectcam packets and write them to the UART.
 * Blocks until everything has been handed to the driver.
 *
 * Returns the number of fragments sent, or a negative errno-style value.
 */
int link_send_frame(uint16_t frame_id, const uint8_t *jpeg, size_t len);

/* Record the sensor-to-queued age of the last frame; sent in the next FRAME_META. */
void link_note_age(uint32_t ms);

/* Announce the current stream parameters (type FRAME_META). */
esp_err_t link_send_meta(uint16_t width, uint16_t height, uint8_t quality, uint8_t fps);

/*
 * Poll the UART for a newline-terminated command from the nRF9151.
 *
 * This is the back-channel that makes runtime control possible without the
 * ESP32's own USB console: the nRF forwards text it receives on its shell.
 *
 * Returns the line length (NUL-terminated in `buf`), or 0 if no complete
 * line is available yet. Non-blocking.
 */
int link_poll_command(char *buf, size_t cap);

/* Counters for the console `stats` command. */
struct link_stats {
	uint32_t frames;
	uint32_t frags;
	uint64_t bytes;
	uint32_t tx_timeouts;   /* fragments abandoned because the link stalled */
	uint32_t frames_dropped;
	uint32_t rx_junk;       /* non-printable bytes dropped from the back-channel */
};

void link_get_stats(struct link_stats *out);

#include "sdkconfig.h"

#if CONFIG_DECTCAM_TRANSPORT_SPI
/* SPI block-layer counters (docs/spi-transport.md section 3/4), for `stats`. */
struct link_spi_stats {
	uint32_t blocks;         /* transfers completed */
	uint32_t blk_ok;         /* valid blocks received */
	uint32_t blk_idle;       /* ... of which len == 0 */
	uint32_t blk_none;       /* slave not armed (0x00 / 0xFF): our block was not taken */
	uint32_t blk_bad;        /* magic present, header CRC-8/len/flags invalid */
	uint32_t blk_gap;        /* seq gaps: whole blocks lost */
	uint32_t slave_restarts; /* FIRST seen again */
	uint32_t busy_flags;
	uint32_t tx_blocks;      /* data blocks taken by the slave */
	uint32_t tx_bytes;
	uint32_t tx_retries;     /* data blocks resent because the slave was not armed */
	uint32_t ack_mismatch;
	uint32_t rdy_timeouts;   /* RDY low for CONFIG_DECTCAM_SPI_RDY_TIMEOUT_MS */
	uint32_t rdy_stuck;      /* RDY did not fall after CS rose */
	uint32_t xfer_errors;
	uint32_t ring_full_waits;
	uint32_t cmd_overflow;   /* back-channel bytes dropped */
};

void link_spi_get_stats(struct link_spi_stats *out);
#endif

/* Cap the UART byte rate (bytes/s, 0 = unlimited). */
void link_set_rate(uint32_t bytes_per_s);
uint32_t link_get_rate(void);

/* Payload bytes per fragment currently in use (runtime, see link_set_frag_payload). */
uint16_t link_frag_payload(void);

/*
 * Set the fragment payload at run time: 32..CONFIG_DECTCAM_FRAG_PAYLOAD (the
 * Kconfig value is the buffer size and the boot default). The nRF transmitter
 * sends `cam frag <n>` over the back-channel whenever the data MCS changes.
 * Takes effect with the next frame. Returns 0, or -1 if out of range.
 */
int link_set_frag_payload(uint16_t bytes);

#ifdef __cplusplus
}
#endif

#endif /* DECTCAM_LINK_H */
