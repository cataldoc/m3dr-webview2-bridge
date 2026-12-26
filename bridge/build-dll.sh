#!/bin/sh
# Builds EmbeddedBrowserWebView.dll (the Windows-side bridge) with mingw-w64.
#
# Most users can just use the prebuilt DLL shipped in this repo; build it
# yourself only if you prefer.
#
# Requirements:
#   - x86_64-w64-mingw32-gcc (Arch/CachyOS: pacman -S mingw-w64-gcc)
#
# Output: bridge/EmbeddedBrowserWebView.dll (debug sections stripped)
set -eu
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
CC=${CC:-x86_64-w64-mingw32-gcc}
STRIP=${STRIP:-x86_64-w64-mingw32-strip}
if ! command -v "$CC" >/dev/null 2>&1; then
    echo "error: $CC not found (install mingw-w64-gcc)" >&2
    exit 1
fi
"$CC" -shared -O2 -Wall -Wextra -o "$DIR/EmbeddedBrowserWebView.dll" \
    "$DIR/wv2bridge.c" "$DIR/wv2bridge.def" -lws2_32 -lole32 -luser32
if command -v "$STRIP" >/dev/null 2>&1; then
    "$STRIP" --strip-debug --keep-section=.edata --keep-section=.reloc \
        "$DIR/EmbeddedBrowserWebView.dll"
fi
echo "built $DIR/EmbeddedBrowserWebView.dll"
