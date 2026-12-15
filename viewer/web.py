# SPDX-License-Identifier: GPL-3.0-only
"""Browser viewer entry point: ``python web.py [--port DEV] [--http-port 8080]``."""

from dectcam_viewer.webserver import main

if __name__ == "__main__":
    raise SystemExit(main())
