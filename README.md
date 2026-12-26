# Match3D Reborn — WebView2 → Chromium bridge (Linux / Wayland)

Run **Reborn Social** and **Browse poses** in Match3D Reborn on Linux with native
Wayland, using your own Chromium-based browser instead of Microsoft Edge WebView2.

## Why this exists

The Reborn Social feed and the Pose Library are drawn with **Microsoft Edge
WebView2**, which renders a **blank window on native Wayland** (it only works
under X11/XWayland).

This bridge is a drop-in replacement: a small Windows DLL that speaks the
WebView2 API the game uses, forwarding everything to a native Linux host. The
host opens the same pages in **your real browser** (Chromium, Google Chrome or
Brave, running native Wayland). No game files are modified, no extra Steam
launch options are required, and it works with any Proton or stock Wine build.

What you get:

- Reborn Social opens in its own window instead of a blank one
- Browse poses (Pose Library) works — it has no non-WebView2 fallback
- Live Stream works (WebRTC + PipeWire in native Chromium)
- Your login stays logged in (dedicated browser profile)
- On Hyprland 0.57+: the window floats, pins above the game (also in
  fullscreen), hides when you close it, and the game window is refocused
  automatically. On other compositors (or older Hyprland) it stays a plain
  window: everything else keeps working

## Requirements

- Linux with a Wayland session
- Match3D Reborn running through Steam/Proton (any Proton or stock Wine; the
  community [m3dr-unix-patcher](https://github.com/kinragiez/m3dr-unix-patcher)
  is not required but works fine alongside it)
- A Chromium-based browser installed natively: `chromium`, `google-chrome` or
  `brave` (auto-detected)
- `python3` 3.10 or newer (standard library only — no pip packages)
- Optional: Hyprland 0.57+, for the floating-overlay behavior (see below)

## Install

### 1. Close the game

Close Match3D Reborn completely and wait a few seconds, so Wine's
`wineserver` can exit. The registration step must happen while nothing is
running, otherwise Wine overwrites the changes.

### 2. Get this repo

```bash
git clone https://github.com/cataldoc/m3dr-webview2-bridge.git
cd m3dr-webview2-bridge
```

(Or press the green **Code** button → **Download ZIP**, extract it, and `cd`
into the extracted folder.)

### 3. Run the installer

```bash
sh install.sh
```

The installer:

1. finds the Match3D Reborn Wine prefix **automatically**, reading only
   Steam's own configuration files (it never scans your disk);
2. shows you everything it is going to do (and any warning) and asks for
   **one confirmation**;
3. copies the bridge files into `~/.local/share/m3dr-webview2-bridge`;
4. registers the bridge in the game prefix.

Useful options (see `sh install.sh --help`):

| Option | What it does |
|---|---|
| `--dry-run` | print everything, write nothing |
| `--yes` | skip the confirmation |
| `--prefix <path>` | register in this Wine prefix directly (skip discovery) |
| `--root <path>` | install somewhere else (default: `~/.local/share/m3dr-webview2-bridge`) |
| `--steam <path>` | your Steam folder, if the installer did not find it |

If the installer cannot find the game, it tells you what to do — the most
common case is: **launch the game once through Steam** (Steam creates the
prefix on the first launch), then run the installer again.

### 4. Start the game

Launch Match3D Reborn and click **Reborn Social** (or **Browse poses**). You
should see a browser window open on top of the game. The first time, log in
once — afterwards the session is remembered.

That's it. The host starts and stops automatically with the game.

## Optional: floating overlay on Hyprland

By default the bridge window is a normal window. On Hyprland 0.57+ you can
make it float, pin it on top of the game (also in fullscreen) and keep it
centered, so it behaves like an in-game overlay. Add this rule to your
Hyprland config (Lua; on older versions use `windowrulev2` with the same
idea):

```lua
hl.window_rule({
  match = { class = "^(chrome-social\\.match3d\\.top__.*|chrome-match3d\\.top__.*)$" },
  float = true, pin = true, center = true,
})
```

The host also uses Hyprland to hide the overlay when you close it and to
refocus the game window (set `M3DR_GAME_CLASS` to your game's window class,
e.g. `steam_app_1234560`). If `hyprctl` is missing or Hyprland is older than
0.57, everything still works — the window simply stays a plain window, and
`host.log` says so.

Note: the class regex above matches Chromium and Google Chrome app windows.
Brave in `--app=` mode uses a different window class; if your overlay is not
caught by the rule, check the actual class with `hyprctl clients` and add it.

## Configuration

All settings are environment variables. To set them for the game: Steam →
right-click the game → **Properties** → **General** → **Launch Options**, e.g.:

```text
M3DR_WEBVIEW_VAAPI=1 %command%
```

The launch script forwards all `M3DR_*` variables to the host automatically.

| Variable | Default | What it does |
|---|---|---|
| `M3DR_WEBVIEW_BROWSER` | auto-detect | Force a browser binary, e.g. `/usr/bin/brave` |
| `M3DR_WEBVIEW_VAAPI` | off | `1` enables VA-API/NVDEC hardware video decode (useful for video/live streams on NVIDIA) |
| `M3DR_GAME_CLASS` | empty | Hyprland class of the game window, used to refocus it after hiding the overlay (e.g. `steam_app_1234560`) |
| `M3DR_WEBVIEW_PORT` | `47852` | TCP port between the DLL and the host |
| `M3DR_CDP_PORT` | `47920` | Base port for browser debugging; view N uses base+N (the game's first view uses 47921) |
| `M3DR_WEBVIEW_DATA_DIR` | `<install root>/../webview2-chromium` | Browser profile directory (login, cookies) |
| `M3DR_WEBVIEW_LOG` | `<install root>/host.log` | Host log file |
| `M3DR_WEBVIEW_BRIDGE_LOG` | `<install root>/bridge.log` | Bridge (DLL-side) log file |
| `M3DR_WEBVIEW_LAUNCHER` | auto | Absolute path to `launch-host.sh`, overriding auto-detection |
| `M3DR_WEBVIEW_NO_WATCHDOG` | off | `1` disables the auto-exit when the game closes |

Logs live in the install directory: `bridge.log` (DLL side), `launch.log`
(escape from the Steam runtime) and `host.log` (host side).

## Troubleshooting

**The installer says it cannot find the game.**
Two cases:

- *The Match3D shortcut exists but the game was never launched through
  Steam/Proton*: Steam creates the Wine prefix on the first launch — start
  the game once, then run `sh install.sh` again.
- *The shortcut was renamed, or the game does not run through Steam at all*:
  run the installer interactively and it will show the alternatives it can
  see (other Steam shortcuts, `$WINEPREFIX`, `~/.wine`, manual path); or pass
  the prefix directly: `sh install.sh --prefix /path/to/prefix`.

**The installer says the registry keys already exist.**
A real Edge WebView2 runtime (or a previous bridge install with a different
folder) is already registered in that prefix. With the game closed, remove the
four `EdgeUpdate` blocks for `{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}` from the
prefix's `system.reg`, then run the installer again. Nothing is written until
the confirmation step, so an aborted run never leaves partial state.

**Nothing happens / blank window when I click Reborn Social.**
Check the three logs in the install directory, in this order: `bridge.log`
(the DLL loaded?), `launch.log` (the host was started?), `host.log` (the host
is running and found your browser?). Most problems show up in one of them.

**`bridge.log` says `launch-host.sh not found`.**
The install directory layout is broken or the DLL was moved. Re-run
`sh install.sh` (it refreshes the files), or set `M3DR_WEBVIEW_LAUNCHER` to
the absolute path of `launch-host.sh`.

**The browser window never opens.**
Make sure a Chromium-based browser is installed (`chromium`, `google-chrome`
or `brave`), or point `M3DR_WEBVIEW_BROWSER` at it. `host.log` says which
browser was picked.

**It worked before but now it's blank again.**
Most likely `system.reg` was overwritten because the game (or `wineserver`)
was still running when the bridge was registered. Close everything, wait a
few seconds, and run `sh install.sh` again.

**The overlay does not float / pin / stay above the game.**
Add the Hyprland rule above. Note that hide/pin/resize need Hyprland 0.57+;
on older versions the window opens but those tricks are skipped (`host.log`
says "Hyprland >= 0.57 not available").

**Video or live streams stutter.**
Try `M3DR_WEBVIEW_VAAPI=1` in the launch options (hardware video decode via
VA-API/NVDEC).

**I use Flatpak or Snap Steam.**
Support is experimental there — see
[Flatpak and Snap Steam (experimental)](#flatpak-and-snap-steam-experimental).

## Build the DLL yourself (optional)

Most people can just use the prebuilt `bridge/EmbeddedBrowserWebView.dll`.
If you prefer to compile it yourself, install mingw-w64 (on Arch/CachyOS:
`sudo pacman -S mingw-w64-gcc`) and run:

```bash
cd bridge
./build-dll.sh
```

You should see `built .../EmbeddedBrowserWebView.dll`. The script compiles
`wv2bridge.c` with `x86_64-w64-mingw32-gcc -shared -O2 -Wall -Wextra`, links
`ws2_32`, `ole32` and `user32`, and strips the debug sections. Then re-run
`sh install.sh` to refresh the installed copy (or copy the fresh DLL over the
one in your install directory manually).

## Uninstall

1. Close the game.
2. Remove the four `EdgeUpdate` blocks for `{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}`
   that the installer (or `register.sh`) added to the prefix's `system.reg`.
3. Delete the install directory (`~/.local/share/m3dr-webview2-bridge`).
   Optionally also delete `~/.local/share/webview2-chromium` — that is the
   browser profile with the saved login/cookies (see `M3DR_WEBVIEW_DATA_DIR`)
   — and `~/.config/m3dr-webview2-bridge` (the installer's saved settings).
4. Remove the Hyprland rule if you added one.

## Technical notes

<details>
<summary>How it works, registry details, and other gory bits</summary>

### Architecture

```text
Match3D.Native.dll (WebView2 API)
        |  LoadLibrary("EmbeddedBrowserWebView.dll")
        v
EmbeddedBrowserWebView.dll  -- COM subset, event marshaling on an STA thread
        |  TCP 127.0.0.1:47852 (newline-delimited JSON)
        v
m3dr_webview_host.py  -- launches the browser, speaks CDP over a local WebSocket
        |  --remote-debugging-port (CDP), --app=<url>, --ozone-platform=wayland
        v
Chromium / Google Chrome / Brave (native Wayland)
```

- The DLL implements the subset of the WebView2 COM API used by the game
  (`CreateWebViewEnvironmentWithOptionsInternal`, controller/view lifecycle,
  navigation, script execution, web messages) and pins itself in memory so
  `WebView2Loader`'s `FreeLibrary` cannot unload active COM vtables.
- The host is pure Python standard library: a minimal RFC 6455 WebSocket
  client for CDP, no pip dependencies. It injects a small bootstrap script
  that recreates `window.chrome.webview` (`postMessage`, `addEventListener`)
  so the game's pages work unchanged.
- The CDP port is bound to `127.0.0.1` only and no `--remote-allow-origins`
  flag is set, so other local web pages cannot connect to the debug socket.
- The host exits when the game process (`3DXChat.exe`) disappears, or if the
  game never starts and no client connects within 60 seconds of host startup
  (`M3DR_WEBVIEW_NO_WATCHDOG=1` disables it).

### Why the weird folder layout and registry keys

- The game's WebView2 loader finds the runtime through the EdgeUpdate
  registry keys under `HKLM\Software[\Wow6432Node]\Microsoft\EdgeUpdate`:
  `Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}` (`location` + `pv`) and
  `ClientState\{...}` (`EBWebView`). `WebView2Loader` looks in the 32-bit
  view (`KEY_WOW64_32KEY`), so the `Wow6432Node` blocks are the ones that
  matter; the 64-bit ones are kept as a fallback. `register.sh` writes both.
- The `pv` value (`131.0.2903.51`) must look like a version (`A.B.C.D`) and
  be at least the SDK minimum; the version folder name and the `EBWebView`
  value must stay consistent with it. The loader then looks for the DLL at
  `<EBWebView value>/EBWebView/x64/EmbeddedBrowserWebView.dll`; the symlink
  `131.0.2903.51/EBWebView -> ../EBWebView` makes that resolve to the real
  `EBWebView` folder.
- Wine maps the `Z:` drive to the Unix root, so registry paths look like
  `Z:\home\you\...`; inside `.reg`/`system.reg` string values every
  backslash is doubled.

### How the installer finds your prefix

`install.sh` (a thin wrapper around `tools/install.py`) never scans your
filesystem. It reads only Steam's own configuration, at fixed relative paths:

1. typical Steam locations (`~/.local/share/Steam`, `~/.steam/*`, Flatpak and
   Snap trees, `$XDG_DATA_HOME`), each validated by the presence of
   `steamapps/` and `libraryfolders.vdf`;
2. the library list from `libraryfolders.vdf` (text or binary VDF);
3. your Steam shortcuts from `userdata/<id>/config/shortcuts.vdf` (text or
   binary VDF — the AppID is a 32-bit unsigned number), matched against
   `Match3D`/`3DXChat` markers;
4. the prefix at `steamapps/compatdata/<AppID>/pfx` of every library.

If the game was never launched through Steam/Proton, or the shortcut was
renamed, the installer offers the alternatives it can see (other prefixes,
`$WINEPREFIX`, `~/.wine`, manual path) instead of guessing. A saved answer is
kept in `~/.config/m3dr-webview2-bridge/config` (plain `KEY=VALUE`, parsed as
data) so re-runs do not ask again. `--dry-run` prints the whole plan without
writing anything.

### Escaping the Steam Linux Runtime

The game runs inside pressure-vessel (Steam Linux Runtime), which has no
browser of its own. `launch-host.sh` detects the container and re-executes the
host on the real system with `steam-runtime-launch-client --alongside-steam
--host` (fallback: `flatpak-spawn --host`, then a direct host loader). That is
why the Chromium window is native Wayland and not containerized. The escape
tools do not pass the caller's environment by default, so the script hands the
`M3DR_*` variables to `/usr/bin/env` as explicit `NAME=VALUE` assignments
after `--`. Under Flatpak Steam (double sandbox) the script prefers
`flatpak-spawn --host` first — see the caveats below.

### Path resolution

Everything is derived from the DLL's own location: the DLL walks up from its
directory looking for `launch-host.sh`, and the host derives its data/log
directories from its own location. `M3DR_WEBVIEW_LAUNCHER` and
`M3DR_WEBVIEW_BRIDGE_LOG` override the defaults. No hardcoded user paths
anywhere.

### Tested environment

Developed and tested on CachyOS with Hyprland 0.57 and custom Proton
builds; the bridge itself only needs any Proton or stock Wine plus a
Chromium-based browser with native Wayland support.

</details>

## Advanced

### Manual install (without the installer)

Everything `install.sh` does, by hand — useful for packaging or debugging:

1. Close the game (see step 1 above).
2. Copy the files:

   ```bash
   mkdir -p ~/.local/share/m3dr-webview2-bridge/EBWebView/x64
   cp bridge/EmbeddedBrowserWebView.dll ~/.local/share/m3dr-webview2-bridge/EBWebView/x64/
   cp host/launch-host.sh host/m3dr_webview_host.py ~/.local/share/m3dr-webview2-bridge/
   chmod +x ~/.local/share/m3dr-webview2-bridge/launch-host.sh
   ```

3. Create the version symlink (`-sfn` makes it safe to re-run):

   ```bash
   mkdir -p ~/.local/share/m3dr-webview2-bridge/131.0.2903.51
   ln -sfn ../EBWebView ~/.local/share/m3dr-webview2-bridge/131.0.2903.51/EBWebView
   ```

4. Find your prefix: Steam keeps each game's Wine prefix in
   `steamapps/compatdata/<AppID>/pfx` under one of your Steam libraries (the
   library list is in `libraryfolders.vdf`). The AppID of a non-Steam shortcut
   is visible in Steam's shortcut settings, or in
   `userdata/<id>/config/shortcuts.vdf`.
5. Register (with the game closed):

   ```bash
   ./register.sh /path/to/steamapps/compatdata/<APPID>/pfx
   ```

   With stock Wine instead of Steam's Proton, the prefix is wherever you keep
   it (for example `~/.wine`); the command is the same.
6. The install directory must be visible inside the Steam Linux Runtime
   container. Your home directory (`~/.local/share/...`) is mounted by
   default; if you install somewhere else (for example `/opt`), add it with
   `STEAM_COMPAT_MOUNTS` in the launch options.

### Flatpak and Snap Steam (experimental)

The installer detects Flatpak (`~/.var/app/com.valvesoftware.Steam/...`) and
Snap (`~/snap/steam/...`) Steam trees and proceeds, but support there is
**experimental and not verified**:

- **Flatpak**: the install root must be visible inside the sandbox. The
  supported way is a filesystem grant (unverified):

  ```bash
  flatpak override --user --filesystem=~/.local/share/m3dr-webview2-bridge com.valvesoftware.Steam
  flatpak override --user --talk-name=org.freedesktop.Flatpak com.valvesoftware.Steam
  ```

  The second one is needed for `flatpak-spawn --host` (the escape used under
  the double sandbox). Library paths recorded by Flatpak Steam are sandbox
  paths; the installer remaps them when the target exists on the host.
- **Snap**: confinement may make the install root invisible to the runtime;
  there is no tested workaround yet.

If Reborn Social stays blank under Flatpak/Snap, check `launch.log` and
`host.log` in the install directory, and please
[open an issue](https://github.com/cataldoc/m3dr-webview2-bridge/issues) with
the logs — feedback from Flatpak/Snap users is very welcome.

## License

MIT — see [LICENSE](LICENSE).
