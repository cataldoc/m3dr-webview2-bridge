#!/bin/sh
# Entry point of the Match3D Reborn WebView2-to-Chromium bridge installer.
# All the logic lives in tools/install.py (python3 >= 3.10, stdlib only).
# Works from a git clone and from a ZIP without executable bits:
#   ./install.sh   or   sh install.sh
set -eu
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if ! command -v python3 >/dev/null 2>&1; then
    echo "error: python3 is required (3.10 or newer)." >&2
    exit 1
fi
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "error: python3 >= 3.10 is required." >&2
    exit 1
fi
exec python3 -B "$DIR/tools/install.py" "$@"
