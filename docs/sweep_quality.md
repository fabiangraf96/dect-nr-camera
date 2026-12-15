# Quality vs. frame-rate sweep (nRF9131 EK pair, MCS 4)

Measured through the browser viewer's HTTP API with `scripts/sweep_quality.py`
(12 s window per row, target fps 15 so the link is the limit, RSSI about
-17 dBm, SNR about 25 dB, nothing lost on the radio or the UART).

| res | JPEG q | fps | kB/s | avg JPEG kB | frames lost |
|---|---|---|---|---|---|
| 320x240 | 4 | 9.2 | 62.4 | 6.7 | 0 % |
| 320x240 | 6 | 11.0 | 62.4 | 5.6 | 0 % |
| 320x240 | 8 | 12.7 | 63.8 | 4.9 | 0 % |
| 320x240 | 12 | 16.8 | 61.6 | 4.2 | 0 % |
| 480x320 | 4 | 6.3 | 63.7 | 9.8 | 0 % |
| 480x320 | 6 | 7.5 | 62.5 | 8.2 | 0 % |
| 480x320 | 8 | 10.3 | 64.6 | 7.2 | 0 % |
| 480x320 | 12 | 9.7 | 60.9 | 6.2 | 0 % |
| 640x480 | 4 | 4.2 | 62.9 | 17.1 | 0 % |
| 640x480 | 6 | 4.4 | 65.5 | 14.1 | 0 % |
| 640x480 | 8 | 4.9 | 61.4 | 12.6 | 0 % |
| 640x480 | 12 | 6.6 | 63.0 | 11.0 | 0 % |

## Reading

* Throughput sits at about 62-65 kB/s in every row. That is the radio's
  ceiling at MCS 4, not the camera or the UART, so frame rate is simply
  `65 kB/s / frame size`.
* Quality first means 640x480 at q 4-6: roughly 4 fps, frames 14-17 kB.
* Fluency first means 320x240 at q 8-12: 13-17 fps.
* The camera, the UART and the radio lose nothing at the target rate; the
  `target fps` setting caps the rate when a steadier stream is wanted.
* Moving the ceiling needs more radio capacity (more subslots per slot), not
  a better camera setting.
