# Viewer

Live display for the DECT NR+ camera link. Reads the framed packet stream from
the receiver DK's VCOM1 port, reassembles JPEG frames, and shows them with a
link-quality overlay.

## Setup

```bash
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
```

> Use `opencv-python`, **not** `opencv-python-headless`. The headless wheel
> reports `GUI: NONE` and cannot open a window.

## Running

Two front ends over the same machinery.

**With the control panel** — picture on the left, dropdowns on the right for
carrier, MCS, transmit power, resolution, frame rate and JPEG quality:

```bash
./run_panel.sh                               # autodetects the port
./run_panel.sh --port /dev/ttyACM2 --scale 3
./run_panel.sh --replay capture.bin          # controls are inert
```

Tk is used here rather than OpenCV's own window, because OpenCV has no
dropdowns — only trackbars — and a row of sliders labelled 0..7 is a poor way
to choose a resolution. On Debian and Ubuntu `tkinter` needs the `python3-tk`
package, even though it is part of the standard library.

**Picture only**, no panel:

```bash
./run_viewer.sh                              # autodetects the port
./run_viewer.sh --port /dev/ttyACM2 --scale 3
./run_viewer.sh --no-gui                     # statistics only, no window
./run_viewer.sh --replay capture.bin --replay-rate 60
./run_viewer.sh --record session.bin         # also save the raw stream
```

The video is on **VCOM1**, the *second* serial port the receiver DK enumerates;
VCOM0 is the console and carries no video. The port is found automatically
under `/dev/serial/by-id/` by looking for a J-Link `-if02` interface.

With both DKs attached that is ambiguous — the transmitter also exposes a
VCOM1, and it looks identical from the host — so the viewer refuses to guess
and lists what it found:

```
Several DK data ports are attached; name one with --port:
  /dev/serial/by-id/usb-SEGGER_J-Link_00<serial-a>-if02
  /dev/serial/by-id/usb-SEGGER_J-Link_00<serial-b>-if02
```

Pick the receiver's. `nrfutil device list` maps serial numbers to boards if you
are unsure which is which.

Address ports by their `by-id` path rather than `/dev/ttyACMx`: the numbering
changes whenever devices are re-enumerated, and two identical DKs then swap
places.

The viewer opens the port **exclusively**. Stop it before running anything else
that reads the same stream.

Hardware flow control is on by default and should stay on: measured on this
hardware, 1 Mbaud without RTS/CTS loses 13 % of bytes, with it none.

### Keys

| Key | Action |
|---|---|
| `q` / `Esc` | quit |
| `h` | toggle the overlay |
| `s` | save the current frame as PNG |
| `r` | reset the rate statistics |

### What the overlay shows

```
14.8 fps    39.9 kB/s
640x480  q6  target 5 fps
frames 177  lost 0 (0.0%)
rssi -18.5 dBm  snr 23.75 dB
```

The metadata packet the camera sends once a second carries resolution, quality
and target frame rate, so the overlay follows changes made with `cam res` or
`cam quality` without being told separately.

RSSI and SNR come from the receiver in the modem's own representation — RSSI in
0.5 dBm steps, SNR in 0.25 dB steps — so nothing is rounded on the way to the
display.

If the stream stops, the picture is dimmed and marked **NO SIGNAL** with the
age of the last frame. It also distinguishes two cases, which is worth knowing:
the receiver keeps sending its own statistics packets even when the air is
silent, so *"receiver alive, transmitter silent"* and *"nothing from the
receiver at all"* are different faults in different places.

## Offline analysis

```bash
./.venv/bin/python -m dectcam_viewer.analyze capture.bin --secs 10 --dump frames/
```

Reports packet-layer health (CRC errors, resyncs), frame-layer health (frames
completed versus dropped), the announced stream parameters, and JPEG size
statistics. `--dump` writes out the recovered images.

## Modules

| File | Purpose |
|---|---|
| `proto.py` | wire format — Python mirror of `dectcam_proto.h` |
| `reassembly.py` | fragments → complete JPEG frames |
| `source.py` | serial, SPI (Raspberry Pi) and file byte sources; serial and SPI also write |
| `spiblock.py` | SPI block format: header, CRC-8, sequence tracking |
| `control.py` | issues control telegrams, matches acknowledgements to them |
| `panel.py` | live display with the control side panel |
| `viewer.py` | live display, no panel |
| `analyze.py` | offline capture analysis |
| `selftest.py` | cross-checks `proto.py` against the C reference vector |

`control.py` is deliberately separate from the window: the panel says "set the
carrier to 1667" and does not have to know about sequence numbers, retries, or
which commands can be acknowledged at all. Carrier changes cannot be — the far
end answers on a channel this end has not moved to yet — so success is judged
by watching where the link ends up.

## Self-test

```bash
./.venv/bin/python -m dectcam_viewer.selftest
```

Verifies the CRC check value, that the Python encoder reproduces the C
implementation's reference vector byte for byte, resynchronisation, corruption
detection, and the metadata and statistics round trips.

Run it together with the C side after any protocol change:

```bash
cc -o /tmp/test_proto ../nrf/common/test_proto.c && /tmp/test_proto
```

## Design note: no retransmission

This is live video. A frame missing any fragment is dropped whole and counted;
a late frame is worth less than the next fresh one. The `frame_id` and
`frag_idx` fields let the reassembler recover on the very next frame after any
loss, with no handshake.

## Browser viewer

A stdlib-only HTTP server that shows and controls the stream in a web browser
(no tkinter/OpenCV window needed; the JPEG bytes are passed through untouched).

One-time setup (from the repository root):

```sh
# Windows (PowerShell)
python -m venv .venv
.\.venv\Scripts\activate
pip install -r viewer\requirements.txt

# Linux
python3 -m venv .venv
source .venv/bin/activate
pip install -r viewer/requirements.txt
```

Run it:

```sh
# Windows
cd <repo>
.\.venv\Scripts\activate
python viewer\web.py --port <COMx> --http-port 8089

# Linux
cd <repo>
source .venv/bin/activate
python viewer/web.py --port /dev/serial/by-id/usb-SEGGER_J-Link_<serial>-if00 --http-port 8089
```

Then open http://localhost:8089. Run only one viewer per serial port and HTTP
port: a second instance cannot open the port and the browser shows "reconnecting".

Finding the COM port on Windows: open Device Manager > Ports (COM & LPT). The
receiver DK shows several "JLink CDC UART Port (COMn)" entries; the first one
(VCOM0) carries the video stream. The number can change after re-plugging.
`python -m serial.tools.list_ports -v` lists them; VCOM0 has `LOCATION=...:x.0`.
`python viewer/web.py --replay capture.bin` runs without hardware (controls are inert).

Options: `--port` (default: auto-detect), `--baud 1000000`, `--http-port 8080`,
`--host 127.0.0.1`, `--replay FILE` (looped; `--replay-rate` in kB/s).

| Endpoint | |
|---|---|
| `GET /` | the UI (`#stream #fps #kbps #loss #rssi #snr #quality #res #apply`) |
| `GET /stream` | MJPEG (`multipart/x-mixed-replace`), latest frame only |
| `GET /snapshot.jpg` | most recent frame |
| `GET /api/status` | JSON: fps, kbps, loss_pct, width/height/res, jpeg_quality, target_fps, mcs, rssi_dbm, snr_db, crc_errors, pdc_crc_err, resyncs, last_frame_age_ms, jpeg_size, ... |
| `POST /api/control` | `{"quality":6}`, `{"res":"vga"}`, `{"fps":4}`, `{"mcs":2}`, `{"power":9}`; keys may be combined. Waits for the transmitter's ACK and returns `{"ok":..,"results":[{"acked":..,"result":..}]}` |

Quality is the JPEG quantiser (4..63, **lower = sharper**; the UI offers 4..30).
Resolutions: qqvga qcif hqvga qvga cif hvga vga svga xga hd sxga uxga qxga (up to QXGA
2048×1536, the OV3660 maximum). The link carries roughly 80 kB/s, so large
sizes trade frame rate for pixels: about 3.5 fps at XGA q11, 1.5 fps at UXGA q11
and 0.9 fps at QXGA q11 (~76 kB per frame). Use a higher quality number (q10-12)
at the big sizes. The camera's JPEG frame buffers are 384 kB, enough for any size.

Presets: *quality first* (the default) = VGA, q6, 5 fps; *smooth* = QVGA, q12, 15 fps.
A control request takes about 1.3 s (the ACK arrives in the video stream).
Hardware-free test: `python viewer/web_selftest.py`.

## Raspberry Pi 3B, SPI link to the receiver

Instead of the 1 Mbaud USB serial port the Pi reads the receiver nRF9131 EK
over SPI (design and block format: `docs/spi-transport.md`). The packet layer
is unchanged: SPI blocks carry the same byte stream, and control telegrams go
back in the reverse direction of each transfer.

Wiring (Pi 40-pin header to the **receiver** EK; 1 kΩ in series on SCLK, MOSI
and CE0; common ground; the Pi is powered on its own, never from the EK):

| Signal | Pi pin | BCM | In-line | EK pin |
|---|---|---|---|---|
| SCLK | 23 | GPIO11 | 1 kΩ | `P0.16` |
| MOSI | 19 | GPIO10 | 1 kΩ | `P0.13` |
| MISO | 21 | GPIO9 | – | `P0.14` |
| CE0 (CSN) | 24 | GPIO8 | 1 kΩ | `P0.18` |
| RDY | 22 | GPIO25 | – | `P0.15` |
| GND | 25 | – | – | header GND |

Enable SPI and pin the core clock (SPI0's clock derives from `core_clk`, which
scales on the Pi 3; at 400 MHz the 2/4/8 MHz settings are exact):

```sh
sudo raspi-config            # Interface Options > SPI > Yes
sudoedit /boot/firmware/config.txt
#   add:  core_freq=400
#         core_freq_min=400
sudo reboot
ls /dev/spidev0.0 /dev/gpiochip0
```

Install (the Pi extras are a separate file; `gpiod` is built against the
system libgpiod, see the comments in `requirements-pi.txt` if that fails):

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r viewer/requirements.txt -r viewer/requirements-pi.txt
```

Run (the user must be in the `spi` and `gpio` groups, or use sudo):

```sh
python viewer/web.py --spi /dev/spidev0.0 --rdy-gpio 25 --http-port 8089 --host 0.0.0.0
```

Then open `http://<pi>:8089` from any machine on the network.

Options: `--spi DEV` (selects SPI; use instead of `--port`), `--rdy-gpio BCM`
(default 25; `-1` = no RDY wire, blind polling), `--spi-hz` (default 4000000;
try 8000000 after a clean run), `--gpiochip /dev/gpiochip0`. `GET /api/status`
has an `spi` object with the block counters: `blk_ok`, `blk_bad` (header CRC-8
failed), `blk_gap` (lost blocks; the parser is reset), `blk_none` (slave was
not armed), `slave_restarts`, `rdy_timeouts`, `tx_retries`.

Hardware-free test of the block layer and `SpiSource` (fake SPI slave; needs
neither `spidev` nor `gpiod`):

```sh
python viewer/spi_selftest.py
```
