#!/bin/sh
# Launches m3dr_webview_host.py natively on the host Wayland session.
# Escapes Steam Linux Runtime (pressure-vessel) when invoked from inside Proton.

# All paths are derived from this script's own location: it must live next to
# m3dr_webview_host.py (see README for the install layout).
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
HOST_SCRIPT="$DIR/m3dr_webview_host.py"
LOG_BOOT="$DIR/launch.log"

# Forward the M3DR_* configuration variables to the host: the escape tools
# (steam-runtime-launch-client / flatpak-spawn) do not pass the caller's
# environment by default, so anything set in the Steam launch options would
# otherwise be silently dropped. They are handed to /usr/bin/env explicitly,
# which works regardless of the escape tool's version.
set --
for name in M3DR_WEBVIEW_PORT M3DR_CDP_PORT M3DR_WEBVIEW_BROWSER \
            M3DR_WEBVIEW_VAAPI M3DR_GAME_CLASS M3DR_WEBVIEW_DATA_DIR \
            M3DR_WEBVIEW_LOG M3DR_WEBVIEW_NO_WATCHDOG; do
    eval "value=\${$name-}"
    if [ -n "$value" ]; then
        set -- "$@" "$name=$value"
    fi
done

{
    echo "=== launch-host.sh $(date) ==="
    echo "WAYLAND_DISPLAY=$WAYLAND_DISPLAY XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR"
    if [ -d /run/host ]; then
        echo "Inside pressure-vessel container"
        if [ -f /.flatpak-info ] && grep -q 'com\.valvesoftware\.Steam' /.flatpak-info 2>/dev/null && command -v flatpak-spawn >/dev/null 2>&1; then
            # Double sandbox: Flatpak Steam + pressure-vessel. The escape must
            # go straight to the real host, not to the Flatpak sandbox.
            # EXPERIMENTAL: unverified on real Flatpak Steam, see README.
            echo "Using flatpak-spawn --host (Flatpak Steam double sandbox)"
            exec flatpak-spawn --host -- \
                /usr/bin/env "$@" /usr/bin/python3 "$HOST_SCRIPT"
        elif command -v steam-runtime-launch-client >/dev/null 2>&1; then
            echo "Using steam-runtime-launch-client --alongside-steam --host"
            exec steam-runtime-launch-client --alongside-steam --host -- \
                /usr/bin/env "$@" /usr/bin/python3 "$HOST_SCRIPT"
        elif command -v flatpak-spawn >/dev/null 2>&1; then
            echo "Using flatpak-spawn --host"
            exec flatpak-spawn --host -- \
                /usr/bin/env "$@" /usr/bin/python3 "$HOST_SCRIPT"
        else
            echo "Fallback: host ld-linux"
            exec /run/host/usr/lib/ld-linux-x86-64.so.2 --library-path /run/host/usr/lib \
                /run/host/usr/bin/python3 "$HOST_SCRIPT"
        fi
    else
        echo "Running directly on host"
        exec /usr/bin/env /usr/bin/python3 "$HOST_SCRIPT"
    fi
} >>"$LOG_BOOT" 2>&1
