/*
 * spi_block.h - header of one SPI transport block (both directions).
 *
 * SPDX-License-Identifier: GPL-3.0-only
 *
 * Defined in docs/spi-transport.md section 3. Mirrored by
 * esp32/main/spi_block.h and viewer/dectcam_viewer/spiblock.py: all three
 * must agree on every byte.
 *
 *   off size field
 *    0   1   magic  0xA5
 *    1   1   flags  bit0 IDLE, bit1 DROPPED, bit2 FIRST, bit3 BUSY
 *    2   2   seq    u16 LE, +1 per block the sender emitted
 *    4   2   len    u16 LE, valid payload bytes (0 .. block - 8)
 *    6   1   ack    low 8 bits of the last seq accepted from the peer
 *    7   1   hcrc   CRC-8 (poly 0x07, init 0, no reflection) over bytes 0..6
 *    8  len  payload (a slice of a byte stream, may split packets anywhere)
 *   ..       zero padding up to the fixed block size
 */

#ifndef DECTCAM_SPI_BLOCK_H
#define DECTCAM_SPI_BLOCK_H

#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>

#define SPI_BLK_MAGIC 0xA5u
#define SPI_BLK_HDR   8u

#define SPI_BLK_F_IDLE    0x01u
#define SPI_BLK_F_DROPPED 0x02u
#define SPI_BLK_F_FIRST   0x04u
#define SPI_BLK_F_BUSY    0x08u
#define SPI_BLK_F_RSVD    0xF0u

struct spi_blk_hdr {
	uint8_t flags;
	uint16_t seq;
	uint16_t len;
	uint8_t ack;
};

static inline uint8_t spi_blk_crc8(const uint8_t *data, size_t len)
{
	uint8_t crc = 0;

	for (size_t i = 0; i < len; i++) {
		crc ^= data[i];
		for (int b = 0; b < 8; b++) {
			crc = (crc & 0x80u) ? (uint8_t)((crc << 1) ^ 0x07u) : (uint8_t)(crc << 1);
		}
	}
	return crc;
}

static inline void spi_blk_pack_hdr(uint8_t *b, const struct spi_blk_hdr *h)
{
	b[0] = SPI_BLK_MAGIC;
	b[1] = h->flags;
	b[2] = (uint8_t)(h->seq & 0xffu);
	b[3] = (uint8_t)(h->seq >> 8);
	b[4] = (uint8_t)(h->len & 0xffu);
	b[5] = (uint8_t)(h->len >> 8);
	b[6] = h->ack;
	b[7] = spi_blk_crc8(b, 7);
}

/*
 * Validate and decode a header. `avail` is how many bytes the transfer really
 * carried and `block` the fixed block size. Returns false for anything that
 * must be discarded whole: short transfer, wrong magic, bad hcrc, reserved
 * flag bits set, or len beyond the block / beyond what arrived.
 */
static inline bool spi_blk_parse_hdr(const uint8_t *b, size_t avail, size_t block,
				     struct spi_blk_hdr *h)
{
	if (avail < SPI_BLK_HDR || b[0] != SPI_BLK_MAGIC) {
		return false;
	}
	if (spi_blk_crc8(b, 7) != b[7]) {
		return false;
	}
	h->flags = b[1];
	h->seq = (uint16_t)(b[2] | ((uint16_t)b[3] << 8));
	h->len = (uint16_t)(b[4] | ((uint16_t)b[5] << 8));
	h->ack = b[6];
	if ((h->flags & SPI_BLK_F_RSVD) != 0u) {
		return false;
	}
	if ((size_t)h->len > block - SPI_BLK_HDR || (size_t)h->len + SPI_BLK_HDR > avail) {
		return false;
	}
	return true;
}

#endif /* DECTCAM_SPI_BLOCK_H */
