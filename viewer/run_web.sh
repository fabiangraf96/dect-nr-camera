#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-only
# Launch the browser viewer, then open http://127.0.0.1:8080/
#
#   ./run_web.sh                          # autodetects the receiver's video port
#   ./run_web.sh --port /dev/serial/by-id/usb-SEGGER_J-Link_001051093599-if00
#   ./run_web.sh --replay capture.bin     # hardware-free; controls are inert
#   ./run_web.sh --host 0.0.0.0 --http-port 8000
set -eu
cd "$(dirname "$0")"

# NCS sets these and they break the venv's python.
unset PYTHONHOME PYTHONPATH

exec ./.venv/bin/python web.py "$@"
