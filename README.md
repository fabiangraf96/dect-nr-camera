# DectCam

DECT NR+ (ETSI TS 103 636) is a non-cellular radio standard: no SIM card, no operator, no subscription, unlike LTE/5G. It is designed for longer range than e.g. WiFi, and offers much higher data rates than LPWAN technologies such as LoRaWAN, enough to stream live video.

Live video link from an ESP32-S3 camera over a DECT NR+ link (2 × nRF9131 EK) to a Raspberry Pi web viewer.
A Browser UI allows adjusting all radio and camera settings at runtime.

<p align="center">
  <img src="docs/webui_range.png" alt="Browser UI with live image and settings" width="800" />
</p>

## Architecture

```
OV3660 ─ ESP32-S3 ══ SPI ══ nRF9131 EK (TX) ~~ DECT NR+ ~~ nRF9131 EK (RX) ══ SPI ══ Raspberry Pi ── HTTP :8089 ──► browser
 camera   JPEG frags  master   slave                          slave                  master   viewer (Python)
```

- Camera board splits each JPEG into fragments of one DECT transport block; the radio boards forward them opaquely.
- SPI block protocol: 2048 B blocks, slave `RDY` line, mode 0 (see [`docs/spi-transport.md`](docs/spi-transport.md)).
- UART transport (1 Mbaud, RTS/CTS) is still selectable as fallback (default build without `-DFILE_SUFFIX=spi`); see [`docs/wiring.md`](docs/wiring.md).

## Hardware

- (1) ESP32-S3 camera board with OV2640/OV3660 and PSRAM (developed on Freenove ESP32-S3 WROOM CAM)
- (2) TX nRF9131 EK and (3) RX nRF9131 EK (DECT NR+ modem firmware installed)
- (4) Raspberry Pi 3B (Raspberry Pi OS, SPI enabled, 2.5 A supply)
- 6 × 1 kΩ resistors, jumper wires, common ground

<p align="center">
  <img src="docs/setup.jpg" alt="Setup photo" width="400" />
</p>

<p align="center">
  <img src="docs/setup_description.png" alt="Setup with numbered components" width="700" /><br />
  <em>Setup: transmitter (1 ESP32-S3 camera, 2 TX EK, power bank) right, receiver (3 RX EK, 4 Raspberry Pi 3B) left.</em>
</p>

## Wiring

SPI master → slave lines (MOSI, SCK, CSN) get a 1 kΩ series resistor. Every board is powered separately; only ground is shared. EK VDD_IO must be 3.0 V.

ESP32-S3 (1, master) ↔ TX EK (2, slave):

| Signal | ESP32-S3 (1) | TX EK (2) | Part |
|---|---|---|---|
| MOSI → | `GPIO42` | `P0.13` | 1 kΩ |
| MISO ← | `GPIO21` | `P0.14` | – |
| RDY ← | `GPIO41` | `P0.15` | – |
| SCK → | `GPIO47` | `P0.16` | 1 kΩ |
| CSN → | `GPIO2` | `P0.18` | 1 kΩ |
| GND | `GND` | `GND` | – |

RX EK (3, slave) ↔ Raspberry Pi 3B (4, master):

| Signal | RX EK (3) | Pi (4) header pin | BCM | Part |
|---|---|---|---|---|
| MOSI ← | `P0.13` | 19 | GPIO10 | 1 kΩ |
| MISO → | `P0.14` | 21 | GPIO9 | – |
| RDY → | `P0.15` | 22 | GPIO25 | – |
| SCK ← | `P0.16` | 23 | GPIO11 | 1 kΩ |
| CSN ← | `P0.18` | 24 | GPIO8 (CE0) | 1 kΩ |
| GND | `GND` | 25 | – | – |

Breadboard layout, UART wiring and pin rationale: [`docs/wiring.md`](docs/wiring.md).

## Build and flash

`scripts/` is not tracked; use the plain commands.

nRF (nRF Connect SDK, `-DFILE_SUFFIX=spi` selects the SPI overlay/conf; separate build dirs):

```bash
cd nrf
west build -b nrf9131ek/nrf9131/ns -d build/tx-9131ek-spi tx -- -DFILE_SUFFIX=spi
west build -b nrf9131ek/nrf9131/ns -d build/rx-9131ek-spi rx -- -DFILE_SUFFIX=spi
west flash -d build/tx-9131ek-spi --dev-id <tx-serial>
west flash -d build/rx-9131ek-spi --dev-id <rx-serial>
```

ESP32-S3 (ESP-IDF):

```bash
cd esp32
idf.py set-target esp32s3
idf.py -B build_spi -DSDKCONFIG_DEFAULTS="sdkconfig.defaults;sdkconfig.spi.defaults" \
       -DSDKCONFIG=sdkconfig.spi_gen build
idf.py -B build_spi -DSDKCONFIG=sdkconfig.spi_gen -p /dev/ttyUSB0 flash monitor
```

UART variant: omit `-DFILE_SUFFIX=spi` / the SPI sdkconfig defaults (see [`nrf/README.md`](nrf/README.md), [`esp32/README.md`](esp32/README.md)).

## Raspberry Pi setup

`/boot/firmware/config.txt`:

```
dtparam=spi=on
core_freq=400
core_freq_min=400
```

Reboot, then:

```bash
python3 -m venv .venv
.venv/bin/pip install -r viewer/requirements.txt -r viewer/requirements-pi.txt
.venv/bin/python viewer/web.py --spi /dev/spidev0.0 --rdy-gpio 25 \
    --http-port 8089 --host 0.0.0.0 --spi-hz 4000000
```

Open `http://<pi>:8089/`. If `gpiod` fails to build: `sudo apt install python3-dev gcc libgpiod-dev`.

Optional systemd unit `/etc/systemd/system/dectcam-viewer.service`:

```ini
[Unit]
Description=DECT NR+ camera viewer
After=network.target

[Service]
User=fabian
WorkingDirectory=/home/fabian/dectcam
ExecStart=/home/fabian/dectcam/.venv/bin/python viewer/web.py --spi /dev/spidev0.0 --rdy-gpio 25 --http-port 8089 --host 0.0.0.0 --spi-hz 4000000
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

`sudo systemctl enable --now dectcam-viewer`

## Viewer on a PC (UART variant)

```bash
cd viewer
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
./run_viewer.sh                                  # OpenCV window
python web.py --port <serial-port> --http-port 8089   # browser UI
```

Details: [`viewer/README.md`](viewer/README.md).

## Controls

- Camera: resolution, JPEG quality, frame rate
- Data link: MCS 0–4, TX power 0–13
- Control channel (RX → TX): fixed MCS 0, maximum power

Adjusted in the web UI; commands travel PC/Pi → RX EK → radio → TX EK → ESP32.

## Repository layout

```
nrf/      TX/RX firmware (Zephyr / nRF Connect SDK); common/ shared code
esp32/    camera firmware (ESP-IDF)
viewer/   reassembly, web UI, SPI/serial sources (Python)
docs/     documentation
```

## Docs

- [`docs/architecture.md`](docs/architecture.md)
- [`docs/protocol.md`](docs/protocol.md)
- [`docs/spi-transport.md`](docs/spi-transport.md)
- [`docs/wiring.md`](docs/wiring.md)
- [`docs/pinout.md`](docs/pinout.md)
- [`docs/results.md`](docs/results.md)
- [`docs/sweep_quality.md`](docs/sweep_quality.md)

## License

GPL-3.0-only, see [`LICENSE`](LICENSE).

The Nordic DECT NR+ PHY and modem libraries are proprietary and not covered by this license; they are obtained via the nRF Connect SDK under Nordic's license terms.