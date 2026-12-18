# SPI transport (branch `spi-transport`)

Status: RX nRF -> Raspberry Pi link **measured on hardware** (section 11, test
generator, no camera). Sections 1-9 are the original design; section 10 the nRF
implementation notes; section 11 the bench results. TX <- ESP32 SPI and the whole
chain are still untested. Everything marked *verify* above is a fact that could not
be confirmed from the sources on this machine.

## 1. Why, and what changes

The two 1 Mbaud UART hops cap the system at about 98 kB/s (ESP32-S3 → TX nRF)
and about 100 kB/s (RX nRF → PC), while the DECT NR+ radio alone carried
213 kB/s in the TX test-pattern measurement. SPI replaces **only the byte
transport below the packet layer**:

```
 ESP32-S3 (SPI master) ══SPI══▶ nRF9131 EK TX (SPIS) ~~DECT NR+~~ nRF9131 EK RX (SPIS) ══SPI══▶ Raspberry Pi 3B (SPI0 master)
          ◀════ lines of text ═════                                        ◀═══ CTRL packets ═══
                                                                                 viewer (python) on the Pi,
                                                                                 UI: http://<pi>:8089
```

* `docs/protocol.md` and `nrf/common/dectcam_proto.h` are **unchanged**. Packets
  (magic `D2 C7`, CRC-16/CCITT-FALSE) travel inside SPI blocks as an opaque
  byte stream, so the existing parsers, CRC checks and resync rules are reused.
* UART stays as the fallback, chosen at build time (`CONFIG_DECTCAM_TRANSPORT_UART`
  default, `CONFIG_DECTCAM_TRANSPORT_SPI`).
* SPI is full duplex. The reverse direction of every transfer carries the
  back-channel (ESP32 ← TX: camera command lines; Pi → RX: `CTRL` packets).
  This replaces CTS/RTS and the UART back-channel.
* Each slave drives a `RDY` line: *"a block is armed, clock it now"*. That one
  line is also the flow control.

## 2. Hardware facts (researched)

### 2.1 nRF9131 SPIS (NCS v3.3.1, `~/ncs/v3.3.1`)

| Fact | Value / source |
|---|---|
| Binding | `nordic,nrf-spis` (`zephyr/dts/bindings/spi/nordic,nrf-spis.yaml`): required `def-char` (byte clocked out when no buffer was provided), plus common `nordic,nrf-spi-common.yaml` (`wake-gpios`, pinctrl, `overrun-character`...). |
| Instances | `spi0`..`spi3` at `0x8000/0x9000/0xa000/0xb000` in `zephyr/dts/arm/nordic/nrf91_peripherals.dtsi`; each node is *either* SPIM *or* SPIS (comment in the file) and shares its slot with `uarteN`, `i2cN` (TWIM/TWIS). Instance number = serial `N`. |
| EasyDMA length | `easydma-maxcnt-bits = <13>` → **max 8191 bytes** per transfer (driver rejects longer, `max_buf_len`). A 2048 B block is fine. |
| Max SCK | **8 MHz** for the nRF91 SPIS (nRF9160 PS: SPIS 8 Mbps; same peripheral on nRF9131/9151). *Verify against the nRF9131 PS* – the product specification is not in the tree. SPIS also needs `H0H1` drive on MISO/SCK pads at this speed (the board's own `spi3_default` pinctrl sets `NRF_DRIVE_H0H1`). Plan: start at 4 MHz, go to 8 MHz after a clean soak. |
| RAM requirement | `spi_nrfx_spis.c`: `Only buffers located in RAM are supported` → `-ENOTSUP` for `const`/flash TX buffers. Buffers go through DMM (`dmm_buffer_*_prepare`), so statically allocated, ordinary RAM buffers are fine (no copy on nRF91). Scatter lists are not supported (`count > 1` → `-ENOTSUP`): **one tx buf + one rx buf per transfer**. |
| Config | `CONFIG_SPI=y`, `CONFIG_SPI_SLAVE=y` (selected by `CONFIG_SPI_NRFX_SPIS`, which is `def_bool y` once a `nordic,nrf-spis` node is `okay`), `CONFIG_SPI_ASYNC=y` for `spi_transceive_cb()`. `SPI_OP_MODE_SLAVE`, 8-bit words, single line, mode 0..3, no loopback, no half duplex; **CS-by-GPIO is rejected** (`spi_cs_is_gpio()` → `-EINVAL`): CSN is the SPIS hardware pin, configured via pinctrl `SPIS_CSN`. |
| Behaviour of `spi_transceive` in slave mode | Programs the buffers with `nrfx_spis_buffers_set()` **synchronously** (before returning for the async variant), then waits for the master. Completion = SPIS `END` (CSN rising edge); `rx_amount` is returned as the transfer result. Only one transceive can be outstanding (`spi_context_lock`), and there is **no API to cancel / swap the armed buffers**. The completion callback runs in the SPIS ISR context. |
| What if the master clocks with nothing armed? | The SPIS has no semaphore: MISO returns `def-char`, MOSI data is **lost silently**. Hence `RDY` and a block magic that is never `def-char`. |
| Buffer prep latency | After `END` the semaphore is released by hardware; the next `spi_transceive_cb()` must be issued by software (ISR → thread). Budget ~30–200 µs depending on thread latency while the DECT stack is busy. The master's inter-block guard time and `RDY` cover this. |
| CSN | Hardware, active low, **must go high between blocks** (END = CSN↑). Both masters used here (ESP32 SPI driver, Pi `spidev`/BCM2835 CE0) do that per message. |
| `wake-gpios` | The Zephyr SPIS driver has an *open-drain bidirectional WAKE* feature (slave pulls low when ready, master pulls high to request). **Not used**: it needs `nrf_spis_disable/enable` per transfer, and the Pi/ESP32 drivers don't speak it. `RDY` is a plain GPIO instead. |

### 2.2 Instance and pin budget on the EK (verified from the board dts)

Board dts (`zephyr/boards/nordic/nrf9131ek/`):

| Instance | Used by | Notes |
|---|---|---|
| 0 | `uart0` → VCOM0 (P0.09–P0.12) | TX: console/shell. RX: disabled in our overlay (uart3 takes the pads), console on RTT. |
| 1 | `uart1` → VCOM1 (P0.23,24,25,17) | `nrf9131ek_nrf9131_ns.dts`: **disabled, because TF-M uses it** → not available for us. |
| 2 | `i2c2` (TWIM) → nPM1300 PMIC (P0.07/P0.08) | powers the board; untouchable. |
| 3 | `spi3` (SPIM, external flash, P0.20 SCK, P0.21 MOSI, P0.22 MISO, P0.26 CS) | flash is `disabled`; our overlays already reclaim instance 3 for `uart3`. |

So **instance 3 is the only free one**, on both boards, and `uart3` (UART
fallback) and `spi3` (SPIS) are the same slot: they cannot coexist in one
devicetree. Consequently the transport is selected through a **Zephyr file
suffix**, not by Kconfig alone:

```
west build -b nrf9131ek/nrf9131/ns nrf/tx -- -DFILE_SUFFIX=spi
   picks   boards/nrf9131ek_nrf9131_ns_spi.overlay   (instead of ..._ns.overlay)
           boards/nrf9131ek_nrf9131_ns_spi.conf      (instead of ..._ns.conf)
           prj_spi.conf                              (adds CONFIG_DECTCAM_TRANSPORT_SPI=y)
```

(`FILE_SUFFIX` replaces, not extends, the plain board overlay; the `_spi`
overlay therefore repeats the PMIC 3.0 V override and `&spi3` handling from
the current overlay.) `scripts/` build helpers get a `TRANSPORT=spi` variable.
The firmware side is additionally guarded by `CONFIG_DECTCAM_TRANSPORT_SPI` so a
mismatching overlay/Kconfig combination fails at build time
(`#if !DT_HAS_CHOSEN(dectcam_link_spi) #error`).

### 2.3 Pins on the EK left header (both boards use the same ones)

Free left-header pins, from the existing overlay and `docs/pinout.md`:
`P0.13–P0.16, P0.18, P0.19, P0.27`. (P0.17 and P0.23–P0.25 are VCOM1 pads that
TF-M owns, P0.20–P0.22/P0.26 are the old `spi3` flash pads, P0.28 button,
P0.29–P0.31 LEDs.)

The design **reuses the four existing ESP32 wires one-for-one, same direction,
same 1 kΩ resistors**, and adds exactly one wire (chip select):

| Signal | Dir (master→slave) | EK pin | Pinctrl | Header row (docs/pinout.md) |
|---|---|---|---|---|
| MOSI | M→S | `P0.13` | `SPIS_MOSI`, pull-down | 4 |
| GND | | `GND` between P0.13/P0.14 | | 5 |
| MISO | S→M | `P0.14` | `SPIS_MISO`, `nordic,drive-mode = <NRF_DRIVE_H0H1>` | 6 |
| RDY | S→M | `P0.15` | plain GPIO output, init low (`GPIO_OUTPUT_INACTIVE`) | 7 |
| SCK | M→S | `P0.16` | `SPIS_SCK` | 8 |
| CSN | M→S | `P0.18` | `SPIS_CSN`, `bias-pull-up` (idle = deselected) | 10 |
| AUX (reserved, not wired in v1) | S→M | `P0.19` | GPIO output | 11 |

No conflicts: P0.13–P0.16/P0.18/P0.19 are unused by the board dts
(only P0.17 sits between them and it is skipped). `P0.15` is a plain GPIO
(`gpio0`, already `okay` in the common dtsi). Pad levels follow VDD_IO = 3.0 V
(PMIC override already in the overlays); master→slave lines (MOSI, SCK, CSN)
carry the **1 kΩ series resistors**, slave→master lines (MISO, RDY) are direct
(3.0 V ≥ ESP32 VIH 2.475 V and ≥ Pi VIH ≈ 2.0 V).
Breadboard footprint (TX side): rows 4–8 and 10, all inside the 17-row limit.

Draft overlay sketch — **untested, not built** (TX and RX are identical for the SPI link; the RX overlay also
keeps its RTT console and `uart0` disable from today):

```dts
/ { chosen { dectcam,link-spi = &spi3; }; };
&uart3 { status = "disabled"; };        /* not defined in this build anyway */
&spi3 {
	compatible = "nordic,nrf-spis";
	status = "okay";
	def-char = <0x00>;
	pinctrl-0 = <&spi3_spis_default>;
	pinctrl-1 = <&spi3_spis_sleep>;
	pinctrl-names = "default", "sleep";
	/* remove the flash child node: */
	/delete-node/ gd25wb256e3ir@0;
	cs-gpios;   /* none: CSN is the SPIS pin */
};
&pinctrl {
	spi3_spis_default: spi3_spis_default {
		group1 { psels = <NRF_PSEL(SPIS_MOSI, 0, 13)>, <NRF_PSEL(SPIS_SCK, 0, 16)>;
		         bias-pull-down; };
		group2 { psels = <NRF_PSEL(SPIS_CSN, 0, 18)>; bias-pull-up; };
		group3 { psels = <NRF_PSEL(SPIS_MISO, 0, 14)>; nordic,drive-mode = <NRF_DRIVE_H0H1>; };
	};
	spi3_spis_sleep: spi3_spis_sleep { group1 { psels = <NRF_PSEL(SPIS_MOSI,0,13)>, <NRF_PSEL(SPIS_SCK,0,16)>, <NRF_PSEL(SPIS_CSN,0,18)>, <NRF_PSEL(SPIS_MISO,0,14)>; low-power-enable; }; };
};
/ { dectcam_spi_gpios { compatible = "gpio-keys"; ... }; };  /* or chosen/alias: rdy = <&gpio0 15 GPIO_ACTIVE_HIGH> */
```

(Macro names `NRF_PSEL(SPIS_*…)` and the exact `cs-gpios`/child-node handling are
*verify at first build*; the `spi3` node in the board dts has the flash child
node, which must be deleted or left `disabled` and the `cs-gpios` property
overridden, because SPIS rejects CS-by-GPIO.)

### 2.4 ESP32-S3 side (Freenove WROOM CAM)

Taken by the camera/board (from `docs/wiring.md`): 4,5 (SCCB); 6,7,13,15
(VSYNC/HREF/PCLK/XCLK); 8–12,16–18 (data); 19,20 (native USB); 35–37 (octal
PSRAM); 38–40 (microSD); 43,44 (console UART0). Excluded: 0,3,45,46 (strapping),
2,48 (LEDs). Free: **1, 14, 21, 41, 42, 47**. SPI2 (FSPI) on the S3 can be
routed through the GPIO matrix to any pin (the IOMUX pins 10–13 are camera
data lines and are not needed); the matrix is good to 80 MHz output and
~26 MHz MISO input, far above 8 MHz.

| Signal | ESP32-S3 | In-line | → EK pin |
|---|---|---|---|
| MOSI (was UART TX) | `GPIO42` | 1 kΩ | `P0.13` |
| MISO (was UART RX) | `GPIO21` | – | `P0.14` |
| RDY (was CTS) | `GPIO41`, input, internal pull-down, `GPIO_INTR_POSEDGE` | – | `P0.15` |
| SCLK (was RTS) | `GPIO47` | 1 kΩ | `P0.16` |
| CS (new) | `GPIO2` | 1 kΩ | `P0.18` |
| GND | `GND` (right header, last pin) | – | header GND |

Only GPIO2 is new (module row 4 of the right header, same row span as the UART
wiring, see `docs/wiring.md`). GPIO2 also drives the on-board LED, which
flickers with CS; this is harmless. The Kconfig option is
`CONFIG_DECTCAM_SPI_CS_GPIO`.

### 2.5 Raspberry Pi 3 Model B side (RX link)

| Signal | Pi header pin | BCM | In-line | → RX EK pin |
|---|---|---|---|---|
| SCLK | 23 | GPIO11 | 1 kΩ | `P0.16` |
| MOSI | 19 | GPIO10 | 1 kΩ | `P0.13` |
| MISO | 21 | GPIO9 | – | `P0.14` |
| CE0 (CSN) | 24 | GPIO8 | 1 kΩ | `P0.18` |
| RDY | 22 | GPIO25 | – (internal pull-down via gpiod) | `P0.15` |
| GND | 25 (next to CE0) | – | – | header GND |

The Pi is 3.3 V, the EK 3.0 V: series resistors on SCLK/MOSI/CE0 as for the
ESP32. RDY and MISO are 3.0 V outputs into 3.3 V inputs, which read as high.
Only the *RX* EK is connected to the Pi; the Pi is powered separately.

Pi configuration:

* `/boot/firmware/config.txt`: `dtparam=spi=on` (or `dtoverlay=spi0-1cs` to
  claim CE0 only), `core_freq=400` and `core_freq_min=400` (**SPI0's clock is
  derived from `core_clk`**, which scales on the Pi 3; 400 MHz / 50 = exactly
  8 MHz, while a scaled 250 MHz would silently give 7.8125 MHz). Request 8 MHz,
  4 MHz or 2 MHz; the driver rounds down to an even divisor.
* **spidev buffer**: `spidev.bufsiz` defaults to **4096** B per `ioctl`
  message, so a 2048 B block works with no change. If a larger block is
  chosen, add `spidev.bufsiz=65536` at the end of the single line in
  `/boot/firmware/cmdline.txt` (or chunk). The driver uses DMA for transfers
  ≥ 96 bytes, so a 2048 B block is one DMA message with CE0 low for its whole
  length.
* Python: `python3-spidev` and `python3-libgpiod` (`pip` not needed). Note
  Bookworm ships libgpiod **1.6** (`gpiod.Chip`, `line.request`, `event_wait`),
  Trixie ships **2.x** (`gpiod.request_lines`, `wait_edge_events`); the
  `SpiSource` wraps both behind one `wait_rdy(timeout)`. `gpiozero` (lgpio
  backend) is an acceptable alternative.
* RDY latency: a kernel GPIO edge event reaches a Python thread in roughly
  50–300 µs on a Pi 3 (GIL, scheduler). That is *not* in the critical path
  of the data rate because the slave holds the block armed until clocked
  (§4); it only adds to the inter-block gap. If edge events misbehave, fall back to
  level polling with `time.sleep(0.0002)`.
* Use `ioctl(SPI_IOC_MESSAGE)` with pre-allocated `bytearray`s (via `ctypes`/`fcntl`)
  or `spidev.xfer3()`; `xfer3` converts a 2 kB `list` per call (~0.3 ms) — acceptable
  at ~100 transfers/s (3 % of one core) but the ctypes path avoids it.
* Pi UI: `python -m dectcam_viewer.webserver --host 0.0.0.0 --http-port 8089`.

## 3. Block format (identical on both links, both directions)

Fixed block: **2048 bytes** (`SPI_BLOCK`), mode 0 (CPOL 0, CPHA 0), MSB first.

```
 off  size  field
  0    1    magic   0xA5       never equals def-char 0x00 or the 0xFF of an undriven line
  1    1    flags   bit0 IDLE     len == 0 (informational)
                    bit1 DROPPED  sender discarded stream bytes since the last block
                    bit2 FIRST    first block after sender (re)start; seq restarts at 0
                    bit3 BUSY     sender cannot accept a full block next time (slave RX ring low)
                    bit4..7 reserved, 0
  2    2    seq     u16 LE, +1 per block the sender emitted (wraps)
  4    2    len     u16 LE, number of valid payload bytes, 0 .. 2040
  6    1    ack     low 8 bits of the last seq this node accepted from the peer
  7    1    hcrc    CRC-8 (poly 0x07, init 0) over bytes 0..6
  8   len   payload bytes of the stream
 8+len ...  padding 0x00 up to 2048 (sent anyway: the transfer length is fixed)
```

* **Payload = a byte stream**, *not* a list of whole packets: the sender fills
  the block with the next `len` bytes of its stream, split anywhere, including
  mid-packet. This keeps blocks full (the max packet is 1037 B; whole-packet
  packing would waste ~30 % of a 2 kB block). The receiver appends `payload`
  to the *existing* parser (`uart_in` state machine on TX, `proto.py`
  `StreamParser` on the Pi, `ctrl.c` on RX), which keeps its magic search, CRC-16 and
  resync. The stream per direction is:

  | Link | Master → slave (MOSI) | Slave → master (MISO) |
  |---|---|---|
  | ESP32 ↔ TX | DECT-cam packets (as today on UART) | ASCII command lines `cam quality 8\n` (today's `uart_in_send_line`) |
  | Pi ↔ RX | `CTRL` packets (as today on VCOM) | DECT-cam packets received over the air |

* **Why a header CRC and no block CRC**: the payload is protected by the
  per-packet CRC-16 already; a block CRC would only tell us "something in there
  is bad" and we would still have to drop the same packet. The header CRC-8
  guards `len`/`flags` (a corrupted `len` would otherwise inject garbage or
  discard good bytes). If `hcrc` fails or `len > 2040` the whole block is
  discarded and counted (`blk_bad`).
* **Seq gaps**: for each direction the receiver compares `seq` to `last+1`. A
  gap means whole blocks were lost, so the stream parser is *reset* (drop
  half-assembled packet, resume at the next magic) and `blk_gap` is bumped.
  Bytes are never retransmitted (live video, packets already tolerate loss).
  The sender sets `DROPPED` when its own ring overflowed.
* **An unarmed slave** returns `def-char` (0x00) → `magic != 0xA5` → master
  treats it as "no block": discards the MISO side, does not advance `rx_seq`,
  and does **not** consider its own MOSI block delivered (it re-sends the same
  bytes; the slave's `ack` in the next valid block lets the master verify
  delivery for control traffic).
* **Block size 2048 vs alternatives** (`t_blk` = bits/SCK; all numbers
  payload 2040 B; assumed per-block overhead of **~0.3 ms** on the Pi 3 / 0.1 ms
  on the ESP32: spidev ioctl + DMA setup + RDY wake + SPIS re-arm):

  | Block | t_blk @8 MHz | cycle @8 MHz | payload rate @8 MHz | @4 MHz | header+gap overhead @8 MHz |
  |---|---|---|---|---|---|
  | 512 B | 0.51 ms | 0.81 ms | 0.62 MB/s | 0.36 MB/s | 37 % |
  | 1024 B | 1.02 ms | 1.32 ms | 0.77 MB/s | 0.45 MB/s | 23 % |
  | **2048 B** | **2.05 ms** | **2.35 ms** | **0.87 MB/s** | **0.46 MB/s** | **13 %** |
  | 4096 B | 4.10 ms | 4.40 ms | 0.93 MB/s | 0.47 MB/s | 7 % (≈ spidev default max, adds latency and 4 kB RAM ×4) |

  2048 B keeps payload rate within 7 % of 4 kB, doubles tolerance to the Pi's
  scheduling jitter relative to 1 kB, stays inside the SPIS EasyDMA limit
  (8191 B) and `spidev.bufsiz` default (4096), costs 4 kB of RAM per direction
  and adds at most 2 ms of serialization latency per hop. It is a compile-time
  constant (`DECTCAM_SPI_BLOCK`) so it can be retuned; both ends must agree.

## 4. RDY semantics and the race conditions

`RDY` (slave → master, active high) means exactly: **"a transfer buffer is
armed *right now*; if you clock a block it will be accepted."**

Slave procedure (one iteration):

1. Wait until *either* the outgoing stream has ≥ 1 byte (or ≥ 1 full block,
   see below) *or* `IDLE_MS` (5 ms, Kconfig) has passed since the last block.
   Also require ≥ 2048 B of free space in the incoming ring (otherwise skip
   arming and set `BUSY` — this is the flow control replacing CTS/RTS).
2. Build the TX block (header + next `len` ≤ 2040 stream bytes, zero padded;
   `len = 0` + `IDLE` when waking on the idle timer).
3. `spi_transceive_cb(...)` — buffers are programmed before it returns.
4. **Only then** drive `RDY` high.
5. In the completion callback (SPIS `END`, ISR context): drive `RDY` low
   *first*, then post the received block to the worker thread and go to 1.

Master procedure:

1. Wait for `RDY` high (edge event or level). If the master has control
   traffic to send and nothing is armed, it simply waits for the next idle
   re-arm (≤ `IDLE_MS`), so the control-path latency is bounded by 5 ms + one block time.
2. Build the MOSI block, `transfer(2048)` with CS low for the whole block.
3. After CS goes high wait the guard time `T_GAP` (≥ 30 µs; the Pi's syscall
   and the ESP32 driver already give more) and then *require* `RDY` to be low
   before looking for the next high. If `RDY` is still high after `T_GAP` the
   slave has not yet processed `END`; wait for the falling edge first. This is the only
   race window: slave ISR latency from CSN↑ to `RDY`↓ is ~5–10 µs.
4. Validate the MISO header; feed the payload to the stream parser.

Resulting properties:

* Nothing to send either way → one idle block (len 0) per 5 ms → 200 blocks/s,
  2.05 ms × 200 = 41 % bus occupancy at 8 MHz but no CPU of significance;
  `IDLE_MS` can be raised to 20 ms (then control latency ≤ 20 ms and ~10 %
  occupancy). The *master may also stretch* its polling when it has no control
  data and has seen only idle blocks for 1 s (slave side keeps `IDLE_MS` fixed).
* A master that transfers while `RDY` is low (misbehaving or after a reset)
  gets `0x00`s back → ignored by §3. The slave's inbound `rx_amount` may be < 2048 or
  the block magic is wrong → counted as `blk_bad`, no corruption of the stream.
* Data arriving at the slave *just after* it armed an idle block is delivered in the
  next block (+≤ 1 block time of latency); with Zephyr's API the armed buffer cannot be swapped. If this
  latency matters later, move to `nrfx_spis_buffers_set()` directly (it can be
  called again before the transfer starts).
* Master that is too slow: the slave's ring overflows, oldest bytes are
  discarded and `DROPPED` is set on the next block (live video semantic, same as
  the UART ring today).

## 5. Throughput budget

Payload per block 2040 B, cycle = 2048·8/f_SCK + overhead (0.3 ms Pi, 0.15 ms ESP32).

| f_SCK | block time | cycle (Pi) | max payload rate | blocks/s for 213 kB/s | duty at 213 kB/s |
|---|---|---|---|---|---|
| 2 MHz | 8.19 ms | 8.5 ms | 240 kB/s | 104.4 | 89 % (too tight) |
| 4 MHz | 4.10 ms | 4.4 ms | 464 kB/s | 104.4 | 43 % |
| **8 MHz** | **2.05 ms** | **2.35 ms** | **868 kB/s** | **104.4** | **21.4 %** |

Required service rate for 213 kB/s is 104 blocks/s (one every 9.6 ms); the Pi
thread only needs to service `RDY` within ~10 ms on average and within the
ring's slack in the worst case: an 8 kB RX ring holds 38 ms of 213 kB/s, a
16 kB one 77 ms. Each direction also has the reverse payload for free (the same
transfer), so back-channel traffic costs nothing on the bus.

The ESP32 → TX link only needs ~50–100 kB/s for the camera (5–10 fps VGA/XGA),
which at 4 MHz is 10–20 % duty; its limit becomes the DECT radio.

## 6. Startup and resync

* Slave boot: `RDY` low (pad init inactive), ring empty. First block it emits has
  `FIRST` and `seq = 0`; the master resets its parser and `rx_seq` on `FIRST`.
* Master boot (ESP32/Pi): configure `RDY` pull-down, discard any block until it
  sees `FIRST` *or* a valid header (then just adopts `seq`), start transferring.
* Slave reset while the master runs: the master sees `seq` restart together
  with `FIRST` → parser reset, counted as `slave_restarts` (surfaced in the
  viewer status like `rx_restarts`).
* Master reset: the slave sees `FIRST` in MOSI → resets the inbound parser.
* Stuck-line recovery: the master drops CS (idle) and waits for `RDY`; if
  `RDY` stays low for > 1 s it counts `rdy_timeout` (viewer: `serial_stalled`).
  If a transfer was aborted mid-block (master reset mid-CSN) the SPIS completes
  with a short `rx_amount`; the block header CRC/`len` check discards it.
* Boot-time glitches on the idle lines (cf. the `rx_junk` UART issue in `link.c`):
  the first valid magic+hcrc is the only accepted entry point.

## 7. Work items per component

### 7.1 `nrf/common`
* `nrf/common/Kconfig.dectcam`: `choice DECTCAM_TRANSPORT` → `DECTCAM_TRANSPORT_UART` (default) / `DECTCAM_TRANSPORT_SPI`; `DECTCAM_SPI_BLOCK` (2048), `DECTCAM_SPI_IDLE_MS` (5), `DECTCAM_SPI_RING_SIZE`.
* New `nrf/common/spi_block.h` (block header pack/unpack, CRC-8) – shared by TX and RX; mirrored in `esp32/main/spi_block.h` and `viewer/dectcam_viewer/spiblock.py`. `dectcam_proto.h` untouched.
* Factor the CRC-16 stream-parser out of `nrf/tx/src/uart_in.c` into `nrf/common/pkt_stream.[ch]` so UART and SPI share it.

### 7.2 `nrf/tx`
* `nrf/tx/src/spis_in.c` (+ keep API of `uart_in.h`: `uart_in_init`, `uart_in_get_packet`, `uart_in_send_line`, `uart_in_get_stats` – make a transport-neutral `link_in.h` aliasing them so `main.c:180` and `camctl.c:62` do not change).
  Thread: arm/RDY loop of §4; MOSI payload → `pkt_stream` → packet queue; `uart_in_send_line` appends to the MISO stream ring (blocks until copied, no wire wait).
* `nrf/tx/CMakeLists.txt`: `if(CONFIG_DECTCAM_TRANSPORT_SPI) spis_in.c else uart_in.c`.
* `nrf/tx/boards/nrf9131ek_nrf9131_ns_spi.overlay/.conf`, `nrf/tx/prj_spi.conf` (`CONFIG_SPI=y CONFIG_SPI_SLAVE=y CONFIG_SPI_ASYNC=y CONFIG_SPI_NRFX_SPIS=y CONFIG_GPIO=y`, `CONFIG_DECTCAM_TRANSPORT_SPI=y`; **no** `CONFIG_UART_3_*` lines). Same for `nrf9151dk` later if wanted (the DK has `spi3`... check pins).
* Stats: `blk_ok, blk_bad, blk_gap, rdy_idle_blocks, ring_overruns` appended to the existing stats struct (and `shell` `stats`).

### 7.3 `nrf/rx`
* `nrf/rx/src/spis_out.c` implementing `uart_out.h` (`uart_out_init/send/set_rx_cb/get_stats/take_peak/take_tx_max_us`): `uart_out_send` (ISR-safe ring put, whole-or-nothing, as today) feeds the MISO stream; MOSI payload bytes go to the registered `rx_cb` → `ctrl_feed_host` (`nrf/rx/src/main.c:174`), unchanged semantics.
* `nrf/rx/CMakeLists.txt` source select, `boards/nrf9131ek_nrf9131_ns_spi.overlay/.conf` (SPIS on instance 3 as §2.3; keep `uart0` disabled/RTT console as now, or restore VCOM0 console as a bonus, since uart3 no longer takes its pads), `prj_spi.conf`.
* Ring ≥ 16 kB (check RAM next to the DECT modem buffers) because the host is a non-real-time Pi.
* `STATS` extension fields `tx_slow/tx_max_us` map to "block wait for master" times; document in `docs/protocol.md` annex (field semantics only, layout unchanged).

### 7.4 `esp32/main`
* `esp32/main/Kconfig.projbuild`: `DECTCAM_TRANSPORT_SPI` choice; `DECTCAM_SPI_HOST` (SPI2_HOST), `DECTCAM_SPI_SCLK_GPIO=47`, `_MOSI_GPIO=42`, `_MISO_GPIO=21`, `_CS_GPIO=2`, `_RDY_GPIO=41`, `DECTCAM_SPI_HZ=4000000`, `DECTCAM_SPI_BLOCK=2048`.
* `esp32/main/link.c`: `#if CONFIG_DECTCAM_TRANSPORT_SPI` variant of `link_init`/`link_tx_task`/`link_poll_command` (existing `link_send_frame`/`write_pkt` ring is reused unchanged): `spi_bus_initialize(SPI2_HOST, …, SPI_DMA_CH_AUTO)`, device mode 0, `spi_device_polling_transmit` (or queued `spi_device_transmit`) with DMA-capable 2048 B buffers (`heap_caps_malloc(MALLOC_CAP_DMA)`); RDY GPIO ISR → task notification; link-rate cap (`link_set_rate`) applies to bytes per block; MISO payload → existing line parser (`link_poll_command`).
* Keep the UART path; free GPIO42/21/41/47 are reused by SPI (no code removed).

### 7.5 `viewer` (runs on the Pi)
* `viewer/dectcam_viewer/source.py`: `class SpiSource` with the **same interface as `SerialSource`** (`port` attr (string for status), `read(timeout)`, `write(data)`, `overruns`, `backlog`, `errors`, `_errors`, `last_error`, `alive`, `close`), which is all `webserver.py` touches (`Hub` uses `source.read(0.1)`, `source.write`, `getattr(source,"_errors")`, `last_error`, `source.port`). A worker thread: wait RDY edge (libgpiod) → build MOSI block (control bytes queued by `write()`, else idle) → `spidev` transfer → validate header → push payload into the same `_q` deque as `SerialSource` and detect seq gaps (`errors`).
* New `viewer/dectcam_viewer/spiblock.py` (header pack/unpack, CRC-8, unit tested).
* `viewer/dectcam_viewer/webserver.py`: `--transport {serial,spi}`, `--spi-bus 0 --spi-dev 0 --spi-speed 4000000 --rdy-gpio 25 --gpiochip /dev/gpiochip0`; replace the auto-detect branch (`portfind.find_rx_port`) for SPI; `Hub(source, write=source.write)` unchanged. Run for remote access: `--host 0.0.0.0 --http-port 8089` (defaults today are `127.0.0.1`/`8080`).
* `viewer/dectcam_viewer/selftest.py`/`viewer/web_selftest.py`: add a loopback test (fake slave object) so the block layer is testable without hardware; `viewer/README.md` + `requirements.txt` (`spidev`, `gpiod` as optional, imported lazily like `serial`).
* Pi system notes in `docs/wiring.md` (new "SPI variant" section) and a `systemd` unit example (optional).

## 8. Test plan (measurable)

Order matters: each hop is proven before it becomes a variable (as in `docs/wiring.md`).

1. **Block layer, no hardware**: `python -m dectcam_viewer.selftest` extended: random packets → block encoder → decoder → identical packets; gap/corruption injection yields exactly the dropped packets, no false positives.
2. **RX → Pi, no radio** (needs a new RX-side generator of CRC-valid packets, e.g. `CONFIG_DECTCAM_RX_SELFGEN` — **does not exist yet**, add it as part of §7.3 — or skip to step 3): measure payload rate vs `f_SCK`. Pass: ≥ 400 kB/s at 4 MHz and ≥ 700 kB/s at 8 MHz, `blk_bad = blk_gap = 0` over 10 min.
3. **RX → Pi with the TX internal test pattern over DECT** (`CONFIG_DECTCAM_TX_TEST_PATTERN`, `DECTCAM_TX_TEST_PATTERN_SIZE/FPS` raised to the 213 kB/s case): `measure_stream.py` on the Pi must show ≈ 213 kB/s, 0 lost frames, CRC errors 0, `rx` ring peak < 50 %, `rdy_timeout = 0`, Pi CPU < 50 %. Repeat at 4 MHz and 8 MHz; also with 100 % Python busy-loop load on one other core to bound jitter.
4. **Control path Pi → RX → TX**: viewer `set quality/res/fps/tx-power`, ack latency histogram ≤ (5 ms idle + 2 blocks + radio); 100 consecutive ctrl commands with the stream at full rate, 0 timeouts.
5. **ESP32 → TX** (internal synth: `CONFIG_DECTCAM_TEST_PATTERN` + `DECTCAM_SYNTH_BYTES`): measure ESP→TX payload rate (target ≥ 300 kB/s at 4 MHz; the link is then radio-limited), `cam quality 8` from the TX shell must come back to the ESP32 via MISO.
6. **Whole chain with camera** at the configuration that exhausts today's UART (e.g. QXGA q=6): frames/s and latency (`docs/results.md` methodology) vs. the UART baseline (13.7 fps at 44.7 kB/s is the old UART VGA reference).
7. **Fault injection**: pull SCLK mid-stream, reset the slave, reset the master, halve `IDLE_MS`: the stream must re-lock within 1 s with `FIRST` handling and no spurious frames.
8. Signal check: scope SCK/MISO at 8 MHz on the breadboard (series 1 kΩ + wire length ≤ 15 cm); if the eye is bad, stay at 4 MHz.

## 9. Open questions / risks

1. **SPIS max SCK on nRF9131**: 8 MHz assumed from the nRF91 family (not in the tree) – *verify in the nRF9131 PS*; also the PS minimum CSN-to-SCK and CSN-high times.
2. **Instance 3 is the only SPIS option** (instance 1 = TF-M, 2 = PMIC), so UART/SPI choice needs `-DFILE_SUFFIX=spi` rather than a pure Kconfig switch; `NRF_PSEL(SPIS_*)` macros and the `spi3` flash child node/`cs-gpios` handling need a first build to confirm.
3. **Slave re-arm latency under DECT load**: if the SPIS ISR/thread is delayed for hundreds of µs the throughput drops but nothing breaks (RDY protocol). If DECT radio callbacks block longer than the ring slack, bytes are dropped on the RX side exactly as today (visible in `ring_overruns`).
4. **No buffer swap with the Zephyr SPIS API**: one block of latency for data arriving after an idle arm; fallback is calling `nrfx_spis` directly.
5. **Pi 3 timing**: `core_clk` scaling (set `core_freq=400`/`core_freq_min=400`), Python GIL wake latency and `spidev` ioctl cost (~0.1–0.3 ms); libgpiod 1.x vs 2.x API differences between Bookworm/Trixie.
6. **Signal integrity at 8 MHz** with breadboard jumpers and 1 kΩ series resistors: RC ≈ 10 ns, fine for a 62 ns half-cycle, but MISO is clocked back through the ESP32 GPIO matrix and the Pi's wiring; start at 4 MHz.
7. **ESP32 GPIO2** is used for CS (confirmed pinout); it also drives the on-board LED, which flickers harmlessly (see §2.4).
8. **RDY glitches at nRF boot / DECT modem init**: pad must be configured low early (devicetree `output-low` hog) and masters keep a pull-down.
9. **Shared ground only, no common supply** between Pi/ESP32/EKs: keep ground wires short; the Pi's 3.3 V I/O vs EK 3.0 V is protected by the 1 kΩ series resistors, never power the EK from the Pi header.
10. **Block magic** `0xA5` could appear in an undriven line pattern; hcrc (CRC-8) makes false accepts ~1/256 per bad block, then seq/len checks catch it; acceptable because packet CRC-16 still protects the payload.

## 10. nRF implementation notes (as built)

Status: TX and RX build for SPI and UART (nRF9131 EK). The RX side has since been
run on hardware (section 11); the TX side has not.

Deviations from the plan above:

* **Overlay.** The draft sketch in 2.3 is superseded by
  `nrf/{tx,rx}/boards/nrf9131ek_nrf9131_ns_spi.overlay`. The external-flash child node is
  removed with `/delete-node/ &gd25wb256;` (the label from the board dts, not the
  unit-address form of the sketch). `&spi3` gets `compatible = "nordic,nrf-spis"` and
  `/delete-property/ cs-gpios;` (the SPIS driver rejects GPIO chip select; CSN is the hardware
  pin) plus the pinctrl groups of 2.3. RDY (P0.15) is a plain GPIO read from
  `zephyr,user { rdy-gpios }`, with a `gpio-hog` output-low so the pad is low from reset.
  The RX overlay also sets both bucks to 3.0 V (the Pi needs VIH about 2.0 V on MISO/RDY);
  the UART RX build never needed that.
  `boards/..._ns_spi.conf` exists but is deliberately empty: it replaces the UART one, which
  sets `CONFIG_UART_3_*` symbols that do not exist without uart3.
* **RX console** stays on `uart0`/VCOM0 in the SPI build (not RTT), since uart3 no longer takes
  its pads.
* **Shared code:** `nrf/common/spis_link.[ch]` (block engine, RDY, flow control via `rx_space()`,
  stats) and `nrf/common/pkt_stream.[ch]` (CRC-16 stream parser factored out of `uart_in.c`).
  `nrf/tx/src/spis_in.c` and `nrf/rx/src/spis_out.c` are thin adapters that keep the
  `uart_in.h` / `uart_out.h` APIs (so there is no separate `link_in.h`).
* **Build helper:** `SPI=1 scripts/build_nrf.sh <tx|rx>` (not `TRANSPORT=spi`; `scripts/` is
  gitignored) builds into `nrf/build/<app>-9131ek-spi`. The UART build is unchanged and the
  default. `BOARD=9151` with `SPI=1` is rejected.
* **RX test generator** is `CONFIG_DECTCAM_RX_SPI_TESTGEN` (not `..._SELFGEN`), SPI builds only. It
  pushes synthetic FRAME_META + JPEG_FRAG packets (valid CRC-16, counting payload, FF D8 / FF D9
  markers) into the same ring as the radio output. `CONFIG_DECTCAM_RX_SPI_TESTGEN_KBPS` (default
  200, range 1..900 kB/s of stream bytes) and `..._FRAME_BYTES` (default 24000) set rate and frame
  size. Build: `SPI=1 TESTGEN=1 TESTGEN_KBPS=213 scripts/build_nrf.sh rx`, output in
  `nrf/build/rx-9131ek-spi-testgen`. There is **no runtime shell/CTRL knob**; the rate is
  compile-time. Real radio packets are still forwarded as well.

## 11. Bench results: RX EK -> Raspberry Pi 3B (first hardware run)

Setup: RX nRF9131 EK (SPI + testgen build, `SPI=1 TESTGEN=1`) wired to a Pi 3B
(Debian 13 trixie, kernel 6.12, Python 3.13, libgpiod 2.x, `core_freq=400`,
`core_freq_min=400`), `python viewer/web.py --spi /dev/spidev0.0 --rdy-gpio 25`.
All counters are deltas over the measurement window (20 s, the 213 kB/s rows 120 s).

**Caveat:** the TX board was still powered and transmitting its normal stream
(about 55-65 kB/s, rssi -56 dBm). The RX forwards real radio packets too, so
*payload rate = testgen rate + ~60 kB/s*. The frame counters (`frames_lost`) are
meaningless in this mixed stream (two sources interleave fragments of different
frames and the synthetic JPEGs do not decode); the loss judgement below rests on
the block and packet layer, where any lost byte shows: `blk_gap`, `blk_bad`,
`dropped_flags` (set by the nRF when its ring overflowed), `crc_errors`, `resyncs`.

| testgen | SPI clock | payload on the wire | blocks/s | blk_gap / blk_bad / crc | DROPPED flags / resyncs | Pi CPU (python) | verdict |
|---|---|---|---|---|---|---|---|
| 100 kB/s | 4 MHz | 159 kB/s | 172 | 0 / 0 / 0 | 0 / 0 | 26 % of one core | clean |
| 100 kB/s | 8 MHz | 159 kB/s | 217 | 0 / 0 / 0 | 0 / 0 | 40 % | clean |
| 213 kB/s | 2 MHz | 199 kB/s (ceiling) | 98 | 0 / 0 / 0 | 1343 / 1339 | 21 % | **loses data**: 2 MHz cannot carry 213 + 60 |
| 213 kB/s | 4 MHz | 267 kB/s | 166 | 0 / 0 / 0 | 0 / 0 (120 s) | 33 % | clean |
| 213 kB/s | 8 MHz | 267 kB/s | 265 | 0 / 0 / 0 | 0 / 0 (120 s) | 47 % | clean |
| 400 kB/s | 4 MHz | 349 kB/s (ceiling) | 171 | 0 / 0 / 0 | 2202 / 2201 | 33 % | ring overflow |
| 400 kB/s | 8 MHz | 455 kB/s | 257 | 0 / 0 / 0 | 0 / 0 | 49 % | clean |
| 800 kB/s | 8 MHz | 523 kB/s (ceiling) | 256 | 0 / 0 / 0 | 991 / 990 | 49 % | ring overflow |

* **No block was ever corrupted or lost on the wire** (`blk_bad = blk_gap = 0`,
  zero packet CRC errors, `rdy_timeouts = 0`, `slave_restarts = 0` in every run).
  The only losses are the ones the design intends: when the offered load exceeds
  the bus capacity the nRF ring overflows and sets `DROPPED`.
* **Capacity** (payload, Pi 3 + Python master): about 200 kB/s at 2 MHz, 350 kB/s
  at 4 MHz, 520 kB/s at 8 MHz. Cycle time per 2 kB block: 8 MHz about 3.9 ms
  (2.05 ms on the wire), 4 MHz about 5.8 ms (4.1 ms), 2 MHz about 10 ms. So the
  fixed per-block overhead on the Pi is 1.5-1.9 ms, more than the 0.3 ms assumed
  in section 3; the 213 kB/s radio case still fits at 4 MHz with 40 % headroom.
* **Recommended clock: 4 MHz.** It carries 213 kB/s with 40 % headroom, needs fewer
  RDY wakeups than 8 MHz (166 vs 265 blocks/s with the same payload; Pi CPU
  33 % vs 47 % of one core) and has the more forgiving signal integrity on a
  breadboard. 8 MHz also ran clean for 120 s and is the choice if more than
  about 340 kB/s is ever needed.
* **RDY behaviour:** idle blocks are not seen while the generator runs (the ring is
  never empty). `rdy_stuck` is 0 after the fix below. nRF `tx_slow` (a block that
  waited more than 10 ms for the master) stayed at 0-2 per run, longest arm to END
  wait 4-6 ms.
* The first run also showed `STATS` from the TX path arriving (`pdc_ok`, rssi),
  i.e. the packet layer is intact end to end.

Bugs found and fixed on the way (both in the viewer, neither in the firmware):

1. **`wait_rdy(level=False)` cost 5 ms per block** (`rdy_stuck` incremented on
   almost every block, throughput stuck at about 200 kB/s with constant DROPPED).
   The slave re-arms and raises RDY again within tens of microseconds of END,
   far faster than a Python thread returns from the ioctl, so the "RDY went low"
   level was never observable and the wait ran into its 5 ms timeout. Now the
   falling edge event (queued in the kernel) is the proof that END was processed;
   `SpidevGpiodLink.transfer()` clears the flag, `wait_rdy(False)` consumes it.
2. **`proto.crc16` was a pure Python byte loop** (about 3 us per byte on a Pi 3), so the
   reader thread was CPU bound at about 250 kB/s and the slave ring overflowed. It
   now uses `binascii.crc_hqx(data, 0xFFFF)` (identical CRC-16/CCITT-FALSE, in C;
   the Python loop stays as `crc16_py` and the equivalence is checked).

Not measured yet: the Pi -> RX control direction (`tx_blocks` stayed 0, nothing sent),
idle-mode behaviour with no stream, a 10 minute soak, SCK on a scope. Pi setup notes:
the Pi 3 SD card was 98 % full at the start, do not copy `viewer/.venv` to it (it is
312 MB); the Pi logged one undervoltage event right after boot, use a 2.5 A supply.

## 12. End-to-end bench: camera ESP32 == SPI ==> TX EK ~DECT~> RX EK == SPI ==> Pi

Both SPI legs in the chain (ESP32-S3 -> nRF9131 EK TX at 4 MHz, RX EK -> Raspberry Pi 3B
at 4 MHz), MCS4, 8 subslots, camera fps 30 (`fps 30` is acked over the control path),
TX power 4 dBm, boards a few metres apart. Numbers are the Pi viewer's `/api/status`
deltas over 15 s (`rx_uart_bytes`, `frames_ok`, `frames_lost`), after 6 s settling.

| config | kB/s at Pi | fps | lost frames | latency_est (median) | rx_q_drops |
|---|---|---|---|---|---|
| UART baseline (earlier) VGA q6 | 80-95 | ~5 | - | - | - |
| UART baseline (earlier) QXGA q4 | 80-95 | 0.5 | - | - | - |
| SPI VGA q4 | 201 | 20.6 | 0 | 162 ms | 0 |
| SPI VGA q6 | 182-195 | 22.5 | 0 | 159-169 ms | 0 |
| SPI VGA q10 | 194 | 24.4 | 0 | 159 ms | 0 |
| SPI HD 1280x720 q6 | 189 | 8.2 | 0 | 192 ms | 0 |
| SPI SXGA q6 | 157 | 4.9 | 0 | 249 ms | 0 |
| SPI UXGA q6 | 179 | 3.4 | 0 | 347 ms | 0 |
| SPI QXGA q4 | 170-174 | 1.4 | 0 | 731-752 ms | 0 |
| SPI QXGA q6 | 164 | 1.85 | 0 | 538 ms | 0 |
| SPI QXGA q8 | 158 | 2.2 | 0 | 476 ms | 0 |
| SPI QXGA q11 | 158 | 2.2 | 0 | 454 ms | 0 |
| TX internal test pattern (no camera) | 212.9 (TX: 217.6, 311 pkt/s) | - | - | - | 0 |

Zero lost frames, zero CRC errors, zero resyncs in every run; 0 `rx_q_drops`.
That is 2x the UART throughput at VGA and 3.5x at QXGA q4 (0.5 -> 1.4 fps),
VGA q6 goes from ~5 to ~22 fps.

Counters while streaming VGA q4 (TX console): radio 200 kB/s, 290 pkt/s, 0 radio errors;
`spi blk ok 33185 bad 0 gap 0`, `ring peak 0` (the SPI ring never held more than a
block). So the ESP32 -> TX SPI leg is not the limit and never back-pressures.

### Bottleneck

The DECT NR+ radio. With the test pattern (no camera, no SPI in front of the TX) the
link carries 217.6 kB/s at the TX and 212.9 kB/s arrive at the Pi, with 0 drops at RX
and Pi, so the RX EK -> Pi SPI leg and the viewer also keep up with the full radio
rate. With the camera the radio runs at ~200 kB/s (92 % of the pattern rate), the rest
is the TX control listen window (30 ms every 200 ms, now configurable with
`CONFIG_DECTCAM_TX_LISTEN_MS` / `_PERIOD_MS`) and gaps between frames. Large frames
(QXGA, 70-125 kB) reach only 158-174 kB/s: per-frame latency is about frame size /
200 kB/s plus camera capture/encode time; with a single frame in flight the ESP32 has
idle gaps between frames, not investigated further (candidate: more camera frame
buffers / capture overlap).

### Control path

`POST /api/control` (res, quality, fps) from the Pi viewer goes Pi -> RX (SPI) ->
radio -> TX -> ESP32 (SPI MISO) and is acked ("resolution qxga: applied", "fps 30:
applied", rtt about 1.1-1.2 s); the next FRAME_META and the JPEG geometry changed
accordingly (640x480 <-> 2048x1536 in the sweeps above). With the TX pattern build the
ESP32 is not reachable and the acks time out as expected.

Not done: web UI screenshots (skipped on request).

### 12.1 Control "no answer" with the SPI chain: RX control power

Symptom: `POST /api/control` timed out ("no answer", ~9 s) although video flowed. The
Pi delivered the CTRL packet (`tx_blocks` +1, no retries/mismatch) and the RX console
showed `no acknowledgement for opcode 1 after 3 bursts`, so the RX did transmit the
bursts, but the TX never acted on them. Cause: the RX build transmits its control
bursts with `CONFIG_DECTCAM_TX_POWER` = 13 (Kconfig default, maximum), which overloads
the TX receiver with the boards a few metres apart. Fix: `nrf/rx/prj_spi.conf` sets
`CONFIG_DECTCAM_TX_POWER=4` (same bench value as the TX). After flashing, power/fps/
res/mcs commands are ACKed again (RTT 1.1-1.3 s) and visible in `/api/status`.
For real range use raise it again (RX and TX power are independent settings).
