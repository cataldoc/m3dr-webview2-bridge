#!/bin/sh
# Registers the bridge in a Wine/Proton prefix so the game loads
# EmbeddedBrowserWebView.dll instead of looking for the real Edge WebView2
# runtime.
#
# Usage:
#   ./register.sh /path/to/steamapps/compatdata/<appid>/pfx [install-root]
#
#   install-root   where the bridge files were copied in the install steps
#                  (default: ~/.local/share/m3dr-webview2-bridge)
#
# The game must be closed and no wineserver of yours may be running: Wine
# rewrites system.reg when the last Wine app exits, which would discard
# these keys.
set -eu

PFX=${1:?"usage: $0 /path/to/pfx [install-root]"}
ROOT=${2:-"$HOME/.local/share/m3dr-webview2-bridge"}
GUID='{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
PV='131.0.2903.51'

# Both paths must be absolute, without a trailing slash.
case "$PFX" in
    /*) ;;
    *) echo "error: the prefix path must be absolute: $PFX" >&2; exit 1 ;;
esac
while [ "${PFX%/}" != "$PFX" ]; do PFX="${PFX%/}"; done
case "$ROOT" in
    /*) ;;
    *) echo "error: the install root must be an absolute path: $ROOT" >&2; exit 1 ;;
esac
while [ "${ROOT%/}" != "$ROOT" ]; do ROOT="${ROOT%/}"; done

if [ ! -f "$PFX/system.reg" ]; then
    echo "error: $PFX/system.reg not found - is that a Wine/Proton prefix?" >&2
    exit 1
fi

# The bridge files must exist where we are about to point the registry
# (including the versioned symlink from the README install step).
if [ ! -f "$ROOT/launch-host.sh" ] || [ ! -f "$ROOT/m3dr_webview_host.py" ] ||
   [ ! -f "$ROOT/EBWebView/x64/EmbeddedBrowserWebView.dll" ] ||
   [ ! -f "$ROOT/$PV/EBWebView/x64/EmbeddedBrowserWebView.dll" ]; then
    echo "error: the bridge files are not installed under $ROOT" >&2
    echo "       (expected launch-host.sh, m3dr_webview_host.py," >&2
    echo "        EBWebView/x64/EmbeddedBrowserWebView.dll and the" >&2
    echo "        $PV/EBWebView symlink from the install steps)" >&2
    echo "       Do the install steps first, or pass the install root as second argument." >&2
    exit 1
fi

# Wine maps the Z: drive to /; the prefix must agree, or the Z:\ paths we
# write would point somewhere else inside the game.
if [ -e "$PFX/dosdevices/z:" ] || [ -L "$PFX/dosdevices/z:" ]; then
    ztarget=$(readlink "$PFX/dosdevices/z:" 2>/dev/null || echo "")
    if [ "$ztarget" != "/" ]; then
        echo "error: $PFX/dosdevices/z: should be a symlink to / (Wine convention)," >&2
        echo "       found: $ztarget" >&2
        exit 1
    fi
fi

# A wineserver of the current user would rewrite system.reg on exit.
if pgrep -u "$(id -u)" -x wineserver >/dev/null 2>&1; then
    echo "error: a wineserver is still running for your user." >&2
    echo "Close the game and any other Wine/Proton app, wait a few seconds" >&2
    echo "for wineserver to exit, then run this script again." >&2
    exit 1
fi

# The Windows registry is case-insensitive: an existing real Edge WebView2
# runtime may have registered the same GUID in lowercase.
if grep -iq -- "$GUID" "$PFX/system.reg"; then
    echo "error: EdgeUpdate keys for $GUID already exist in system.reg." >&2
    echo "If a real Edge WebView2 runtime is registered there, remove those" >&2
    echo "blocks first, then run this script again." >&2
    exit 1
fi

# Wine maps the Z: drive to the Unix root: /home/user/x -> Z:\home\user\x
ZROOT="Z:$(printf '%s' "$ROOT" | sed 's|/|\\|g')"
# Inside .reg string values every backslash must be doubled.
ZROOT_REG="Z:$(printf '%s' "$ROOT" | sed 's|/|\\\\|g')"

cat >> "$PFX/system.reg" <<EOF

[Software\\\\Microsoft\\\\EdgeUpdate\\\\Clients\\\\$GUID]
"location"="$ZROOT_REG"
"pv"="$PV"

[Software\\\\Microsoft\\\\EdgeUpdate\\\\ClientState\\\\$GUID]
"EBWebView"="$ZROOT_REG\\\\$PV"

[Software\\\\Wow6432Node\\\\Microsoft\\\\EdgeUpdate\\\\Clients\\\\$GUID]
"location"="$ZROOT_REG"
"pv"="$PV"

[Software\\\\Wow6432Node\\\\Microsoft\\\\EdgeUpdate\\\\ClientState\\\\$GUID]
"EBWebView"="$ZROOT_REG\\\\$PV"
EOF

echo "OK: registered the bridge in $PFX"
echo "    location = $ZROOT"
echo "    pv       = $PV"
echo "Next: start the game and open Reborn Social (or Browse poses)."
