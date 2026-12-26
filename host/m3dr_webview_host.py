#!/usr/bin/env python3
"""
Match3D Reborn - Native Wayland WebView2 Host (Chromium + CDP)
Controlled over 127.0.0.1:47852 by EmbeddedBrowserWebView.dll (Wine/Proton).
Uses native Wayland Chromium (--ozone-platform=wayland --app=...) for full
Blink + WebRTC (Live Stream) + PipeWire compatibility, zero external Python deps.
"""

import base64
import json
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

HOST = "127.0.0.1"


def _env_port(name: str, default: int) -> int:
    """Read a TCP port from the environment, falling back to the default on
    empty/invalid/out-of-range values (never crash at import time)."""
    try:
        value = int(os.environ.get(name) or "")
    except ValueError:
        return default
    return value if 1 <= value <= 65535 else default


PORT = _env_port("M3DR_WEBVIEW_PORT", 47852)
CDP_BASE_PORT = _env_port("M3DR_CDP_PORT", 47920)

# This script lives in the bridge root directory, next to launch-host.sh and
# EmbeddedBrowserWebView.dll (see README for the install layout). Everything
# is derived from here, so the bridge can be installed anywhere.
# M3DR_WEBVIEW_DATA_DIR / M3DR_WEBVIEW_LOG override the defaults.
BRIDGE_DIR = Path(__file__).resolve().parent
DATA_ROOT = Path(os.environ.get("M3DR_WEBVIEW_DATA_DIR") or str(BRIDGE_DIR.parent / "webview2-chromium"))
LOG_PATH = Path(os.environ.get("M3DR_WEBVIEW_LOG") or str(BRIDGE_DIR / "host.log"))

# Hyprland window class of the game window, used to refocus it after hiding the
# overlay. Set M3DR_GAME_CLASS to your own value (e.g. steam_app_<appid> for a
# non-Steam shortcut); when unset the refocus step is skipped.
GAME_CLASS = os.environ.get("M3DR_GAME_CLASS", "")

LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, mode="w", encoding="utf-8"),
        logging.StreamHandler(sys.stderr),
    ],
)
log = logging.getLogger("m3dr-wv2-host")

BOOTSTRAP_JS = r"""
(function() {
  if (window.__m3dr_wv2_bootstrapped__) return;
  window.__m3dr_wv2_bootstrapped__ = true;
  const listeners = new Set();
  window.__m3dr_dispatch_message = function(data) {
    const ev = new MessageEvent("message", { data: data });
    for (const fn of Array.from(listeners)) {
      try {
        if (typeof fn === "function") fn(ev);
        else if (fn && typeof fn.handleEvent === "function") fn.handleEvent(ev);
      } catch (e) { console.error("[m3dr-wv2] listener error:", e); }
    }
  };
  window.chrome = window.chrome || {};
  window.chrome.webview = {
    postMessage: function(msg) {
      try {
        const str = (typeof msg === "string") ? msg : JSON.stringify(msg);
        if (typeof window.__m3dr_post === "function") {
          window.__m3dr_post(str);
        }
      } catch (e) { console.error("[m3dr-wv2] postMessage error:", e); }
    },
    addEventListener: function(type, fn) {
      if (type === "message" && fn) listeners.add(fn);
    },
    removeEventListener: function(type, fn) {
      if (type === "message" && fn) listeners.delete(fn);
    }
  };
})();
"""


def find_chromium() -> str:
    # M3DR_WEBVIEW_BROWSER forces a specific browser binary.
    forced = os.environ.get("M3DR_WEBVIEW_BROWSER", "")
    if forced:
        return forced
    candidates = (
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/google-chrome",
        "/usr/bin/brave-browser-stable",
        "/usr/bin/brave-browser",
        "/usr/bin/brave",
    )
    for cand in candidates:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    for name in ("chromium", "chromium-browser", "google-chrome-stable", "google-chrome",
                 "brave-browser-stable", "brave-browser", "brave"):
        found = shutil.which(name)
        if found:
            return found
    return "chromium"


def sanitize_profile(raw: str) -> str:
    if not raw:
        return "default"
    parts = [p for p in re.split(r"[\\/]+", raw.strip()) if p]
    name = parts[-1] if parts else "default"
    name = re.sub(r"[^a-zA-Z0-9._-]", "_", name)
    return name[:64] or "default"


_HYPRLAND_AVAILABLE: bool | None = None


def hyprland_available() -> bool:
    """True when Hyprland >= 0.57 is running (the hide/pin/resize tricks use
    its Lua dispatcher API); otherwise they are skipped and the overlay stays
    a plain Chromium window."""
    global _HYPRLAND_AVAILABLE
    if _HYPRLAND_AVAILABLE is None:
        _HYPRLAND_AVAILABLE = False
        if shutil.which("hyprctl") is not None:
            raw = hyprctl("version", "-j")
            if raw:
                try:
                    major, minor = (int(x) for x in json.loads(raw)["version"].split(".")[:2])
                    _HYPRLAND_AVAILABLE = (major, minor) >= (0, 57)
                except (ValueError, KeyError, TypeError, AttributeError, json.JSONDecodeError):
                    pass
        if not _HYPRLAND_AVAILABLE:
            log.info("Hyprland >= 0.57 not available: overlay window tricks disabled")
    return _HYPRLAND_AVAILABLE


def hyprctl(*args) -> str:
    try:
        out = subprocess.check_output(["hyprctl", *args], stderr=subprocess.DEVNULL, text=True, timeout=2.0)
        return out.strip()
    except Exception:
        return ""


def get_active_workspace_id() -> str:
    try:
        raw = hyprctl("activeworkspace", "-j")
        if raw:
            return str(json.loads(raw).get("id", "1"))
    except Exception:
        pass
    return "1"


class SimpleWSClient:
    """Minimal RFC 6455 WebSocket client for local CDP over 127.0.0.1."""

    def __init__(self, ws_url: str):
        m = re.match(r"^ws://([^:/]+):(\d+)(/.*)$", ws_url)
        if not m:
            raise ValueError(f"Unsupported ws_url: {ws_url}")
        host, port, path = m.group(1), int(m.group(2)), m.group(3)
        self.sock = socket.create_connection((host, port), timeout=5.0)
        self.sock.settimeout(None)
        self.send_lock = threading.Lock()
        self.closed = False

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("EOF during WS handshake")
            resp += chunk
        if b"101 " not in resp.split(b"\r\n", 1)[0]:
            raise ConnectionError(f"WS handshake failed: {resp[:120]!r}")
        self._buf = resp.split(b"\r\n\r\n", 1)[1]

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("WS EOF")
            self._buf += chunk
        out = self._buf[:n]
        self._buf = self._buf[n:]
        return out

    def send_text(self, text: str):
        data = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(data)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        with self.send_lock:
            self.sock.sendall(bytes(header) + masked)

    def recv_text(self) -> str | None:
        fragments = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else None
            payload = self._recv_exact(length)
            if mask_key:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:  # Close
                self.close()
                return None
            if opcode == 0x9:  # Ping -> Pong
                with self.send_lock:
                    mask = os.urandom(4)
                    hdr = bytes([0x8A, 0x80 | len(payload)]) + mask
                    self.sock.sendall(hdr + bytes(b ^ mask[i & 3] for i, b in enumerate(payload)))
                continue
            if opcode == 0xA:  # Pong
                continue
            fragments.append(payload)
            if fin:
                return b"".join(fragments).decode("utf-8", "replace")

    def close(self):
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass


class ChromiumView:
    def __init__(self, view_id: int, profile: str, width: int, height: int, emit_fn):
        self.view_id = view_id
        self.profile = sanitize_profile(profile)
        self.width = max(320, width or 440)
        self.height = max(320, height or 862)
        self.emit = emit_fn
        self.cdp_port = CDP_BASE_PORT + view_id
        self.current_uri = ""
        self.init_scripts: list[str] = []
        self.proc: subprocess.Popen | None = None
        self.ws: SimpleWSClient | None = None
        self.cmd_id = 0
        # RLock: set_visible() holds this lock while (re)starting Chromium,
        # which calls _cdp_call() and needs the same lock again.
        self.lock = threading.RLock()
        self.visible = False
        self.closed = False
        self.launched_url = ""

    def _start_chromium(self, initial_url: str):
        if self.proc and self.proc.poll() is None:
            return
        prof_dir = DATA_ROOT / self.profile
        prof_dir.mkdir(parents=True, exist_ok=True)
        browser = find_chromium()
        log.info("Using browser id=%d: %s", self.view_id, browser)
        url = initial_url or "about:blank"
        self.launched_url = url
        features = ["UseOzonePlatform", "WebRTCPipeWireCapturer"]
        # VA-API/NVDEC hardware video decode is opt-in: M3DR_WEBVIEW_VAAPI=1
        if os.environ.get("M3DR_WEBVIEW_VAAPI", "") == "1":
            features += ["AcceleratedVideoDecodeLinuxGL", "VaapiIgnoreDriverChecks", "VaapiOnNvidiaGPUs"]
        cmd = [
            browser,
            "--ozone-platform=wayland",
            f"--enable-features={','.join(features)}",
            f"--user-data-dir={prof_dir}",
            f"--remote-debugging-port={self.cdp_port}",
            f"--window-size={self.width},{self.height}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=Translate",
            f"--app={url}",
        ]
        log.info("Launching Chromium id=%d port=%d url=%s", self.view_id, self.cdp_port, url)
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            log.error("Failed to launch %s id=%d: %s", browser, self.view_id, exc)
            return
        threading.Thread(target=self._watch_proc, daemon=True).start()
        self._connect_cdp()

    def _watch_proc(self):
        proc = self.proc
        if not proc:
            return
        proc.wait()
        if not self.closed and self.proc is proc:
            log.info("Chromium window closed by user id=%d -> notifying game hide", self.view_id)
            self.visible = False
            if self.ws:
                self.ws.close()
                self.ws = None
            self.emit({
                "event": "web_message",
                "id": self.view_id,
                "source": self.current_uri or "https://social.match3d.top/feed?overlay=1",
                "message": "hide",
            })

    def _connect_cdp(self):
        ws_url = None
        for _ in range(60):
            if self.proc and self.proc.poll() is not None:
                return
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.cdp_port}/json/list", timeout=1.0) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                for t in targets:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        ws_url = t["webSocketDebuggerUrl"]
                        break
                if ws_url:
                    break
            except Exception:
                pass
            time.sleep(0.1)

        if not ws_url:
            log.error("Failed to connect to Chromium CDP on port %d", self.cdp_port)
            return

        self.ws = SimpleWSClient(ws_url)
        log.info("Connected to Chromium CDP id=%d (%s)", self.view_id, ws_url)
        threading.Thread(target=self._cdp_reader, daemon=True).start()

        self._cdp_call("Page.enable")
        self._cdp_call("Runtime.enable")
        self._cdp_call("Runtime.addBinding", {"name": "__m3dr_post"})
        self._cdp_call("Page.addScriptToEvaluateOnNewDocument", {"source": BOOTSTRAP_JS})
        for sc in self.init_scripts:
            self._cdp_call("Page.addScriptToEvaluateOnNewDocument", {"source": sc})

        # Also evaluate bootstrap immediately in case initial_url already started loading
        self._cdp_call("Runtime.evaluate", {"expression": BOOTSTRAP_JS})
        for sc in self.init_scripts:
            self._cdp_call("Runtime.evaluate", {"expression": sc})

    def _cdp_call(self, method: str, params: dict | None = None):
        if not self.ws or self.ws.closed:
            return
        with self.lock:
            self.cmd_id += 1
            cid = self.cmd_id
        payload = {"id": cid, "method": method}
        if params:
            payload["params"] = params
        try:
            self.ws.send_text(json.dumps(payload, separators=(",", ":")))
        except OSError as exc:
            log.warning("CDP send error (%s): %s", method, exc)

    def _cdp_reader(self):
        ws = self.ws
        if not ws:
            return
        try:
            while not ws.closed and not self.closed:
                raw = ws.recv_text()
                if raw is None:
                    break
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                method = msg.get("method")
                params = msg.get("params") or {}
                if method == "Runtime.bindingCalled" and params.get("name") == "__m3dr_post":
                    text = params.get("payload", "")
                    log.info("JS->Game id=%d msg=%r", self.view_id, text[:120])
                    if text == "phone":
                        self.set_bounds(440, 860)
                    elif text == "tablet":
                        self.set_bounds(720, 860)
                    elif text == "wide":
                        self.set_bounds(1080, 860)
                    self.emit({
                        "event": "web_message",
                        "id": self.view_id,
                        "source": self.current_uri or "https://social.match3d.top/feed?overlay=1",
                        "message": text,
                    })
                elif method == "Page.frameNavigated":
                    frame = params.get("frame") or {}
                    if not frame.get("parentId"):
                        url = frame.get("url", "")
                        if url and url != "about:blank":
                            self.current_uri = url
                            log.info("Navigated id=%d uri=%s", self.view_id, url)
                            self.emit({"event": "nav_starting", "id": self.view_id, "uri": url})
                elif method == "Page.loadEventFired":
                    if self.current_uri:
                        log.info("Load FINISHED id=%d uri=%s", self.view_id, self.current_uri)
                        self.emit({"event": "nav_completed", "id": self.view_id, "success": True, "uri": self.current_uri})
        except Exception as exc:
            if not self.closed:
                log.info("CDP reader ended id=%d: %s", self.view_id, exc)

    def add_init_script(self, script: str):
        self.init_scripts.append(script)
        log.info("Added init script id=%d len=%d", self.view_id, len(script))
        if self.ws and not self.ws.closed:
            self._cdp_call("Page.addScriptToEvaluateOnNewDocument", {"source": script})

    def navigate(self, url: str):
        self.current_uri = url
        log.info("Navigate id=%d url=%s", self.view_id, url)
        if not self.proc or self.proc.poll() is not None:
            self._start_chromium(url)
            # Reload once after CDP binding/init scripts are installed so page sees window.chrome.webview & __REBORN_EMBEDDED__
            if self.ws and not self.ws.closed:
                self._cdp_call("Page.navigate", {"url": url})
        else:
            self._cdp_call("Page.navigate", {"url": url})

    def exec_script(self, script: str):
        log.info("ExecScript id=%d len=%d", self.view_id, len(script))
        self._cdp_call("Runtime.evaluate", {"expression": script})

    def post_message(self, message: str, is_json: bool = False):
        if is_json:
            js = f"window.__m3dr_dispatch_message && window.__m3dr_dispatch_message({message});"
        else:
            js = f"window.__m3dr_dispatch_message && window.__m3dr_dispatch_message({json.dumps(message)});"
        log.info("Game->JS id=%d json=%s msg=%r", self.view_id, is_json, message[:120])
        self._cdp_call("Runtime.evaluate", {"expression": js})

    def _find_window(self) -> dict | None:
        try:
            raw = hyprctl("clients", "-j")
            if not raw:
                return None
            clients = json.loads(raw)
        except Exception:
            return None
        pid = self.proc.pid if (self.proc and self.proc.poll() is None) else -1
        for c in clients:
            if pid > 0 and c.get("pid") == pid:
                return c
        # Fallback match by Chromium --app class
        for c in clients:
            cls = (c.get("class") or "").lower()
            if "social.match3d.top" in cls or ("match3d.top" in cls and "poses" in cls):
                return c
        return None

    def set_visible(self, visible: bool):
        with self.lock:
            self.visible = visible
            log.info("SetVisible id=%d visible=%s", self.view_id, visible)
            if visible:
                if not self.proc or self.proc.poll() is not None:
                    if self.current_uri:
                        self._start_chromium(self.current_uri)
                        if self.ws and not self.ws.closed:
                            self._cdp_call("Page.navigate", {"url": self.current_uri})
                    return
                if not hyprland_available():
                    return  # plain window mode: nothing to focus or pin
                win = self._find_window()
                if win:
                    addr = f"address:{win['address']}"
                    ws_id = get_active_workspace_id()
                    hyprctl("dispatch", f'hl.dsp.window.move({{ workspace = "{ws_id}", silent = true, window = "{addr}" }})')
                    if not win.get("pinned"):
                        hyprctl("dispatch", f'hl.dsp.window.pin("{addr}")')
                    hyprctl("dispatch", f'hl.dsp.focus({{ window = "{addr}" }})')
            else:
                if not hyprland_available():
                    return  # plain window mode: the window stays where it is
                win = self._find_window()
                if win:
                    addr = f"address:{win['address']}"
                    if win.get("pinned"):
                        hyprctl("dispatch", f'hl.dsp.window.pin("{addr}")')
                    hyprctl("dispatch", f'hl.dsp.window.move({{ workspace = "special:m3dr_hidden", silent = true, window = "{addr}" }})')
                    if GAME_CLASS:
                        cls = json.dumps(GAME_CLASS, ensure_ascii=False)[1:-1]  # JSON-escaped, no outer quotes
                        hyprctl("dispatch", f'hl.dsp.focus({{ window = "class:{cls}" }})')

    def set_bounds(self, width: int, height: int):
        if width >= 100 and height >= 100:
            self.width, self.height = width, height
            log.info("SetBounds id=%d %dx%d", self.view_id, width, height)
            if not hyprland_available():
                return  # plain window mode: no window resizing
            win = self._find_window()
            if win:
                addr = f"address:{win['address']}"
                hyprctl("dispatch", f'hl.dsp.focus({{ window = "{addr}" }})')
                hyprctl("dispatch", f'hl.dsp.window.resize({{ exact = true, x = {width}, y = {height} }})')
                hyprctl("dispatch", "hl.dsp.window.center()")

    def close(self):
        self.closed = True
        log.info("Close id=%d", self.view_id)
        if self.ws:
            self.ws.close()
            self.ws = None
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2.0)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None


class BridgeServer:
    def __init__(self):
        self.views: dict[int, ChromiumView] = {}
        self.clients_lock = threading.Lock()
        self.clients: list[socket.socket] = []
        self.stop_event = threading.Event()
        self.server_sock: socket.socket | None = None

    def broadcast_event(self, payload: dict):
        line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        dead = []
        with self.clients_lock:
            for c in self.clients:
                try:
                    c.sendall(line)
                except OSError:
                    dead.append(c)
            for c in dead:
                try:
                    self.clients.remove(c)
                    c.close()
                except Exception:
                    pass

    @staticmethod
    def _game_running() -> bool:
        try:
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                try:
                    raw = Path(f"/proc/{entry}/cmdline").read_bytes()
                    if b"3DXChat.exe" in raw:
                        return True
                except OSError:
                    continue
        except OSError:
            pass
        return False

    def _game_watchdog(self):
        seen_game = False
        start_ts = time.monotonic()
        while not self.stop_event.is_set():
            time.sleep(2.0)
            running = self._game_running()
            if running:
                seen_game = True
            elif seen_game:
                log.info("3DXChat.exe exited -> shutting down Chromium host cleanly")
                self.shutdown()
                return
            elif time.monotonic() - start_ts > 60.0:
                with self.clients_lock:
                    has_clients = bool(self.clients)
                if not has_clients:
                    log.info("No 3DXChat.exe or client after 60s -> exiting")
                    self.shutdown()
                    return

    def _handle_command(self, msg: dict):
        cmd = msg.get("cmd", "")
        vid = int(msg.get("id", 0))
        if cmd == "ping":
            self.broadcast_event({"event": "pong"})
            return

        if cmd == "create":
            if vid in self.views:
                self.views[vid].close()
            self.views[vid] = ChromiumView(
                vid,
                msg.get("profile", "default"),
                int(msg.get("width", 440)),
                int(msg.get("height", 862)),
                self.broadcast_event,
            )
            log.info("Created ChromiumView id=%d profile=%s", vid, self.views[vid].profile)
            return

        v = self.views.get(vid)
        if not v:
            log.warning("Command %r for unknown view id=%d", cmd, vid)
            return

        if cmd == "add_init_script":
            v.add_init_script(msg.get("script", ""))
        elif cmd == "navigate":
            v.navigate(msg.get("url", ""))
        elif cmd == "exec_script":
            v.exec_script(msg.get("script", ""))
        elif cmd == "post_message":
            v.post_message(msg.get("message", ""), bool(msg.get("is_json", False)))
        elif cmd == "set_visible":
            v.set_visible(bool(msg.get("visible", False)))
        elif cmd == "set_bounds":
            v.set_bounds(int(msg.get("width", 0)), int(msg.get("height", 0)))
        elif cmd == "close":
            v.close()
            self.views.pop(vid, None)

    def _client_reader(self, conn: socket.socket):
        buf = b""
        try:
            while not self.stop_event.is_set():
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue
                    try:
                        msg = json.loads(raw_line.decode("utf-8", "replace"))
                    except json.JSONDecodeError as exc:
                        log.warning("Invalid JSON from client: %s", exc)
                        continue
                    self._handle_command(msg)
        except OSError:
            pass
        finally:
            log.info("Client disconnected")
            with self.clients_lock:
                if conn in self.clients:
                    self.clients.remove(conn)
            try:
                conn.close()
            except OSError:
                pass
            if not self._game_running():
                log.info("Client disconnected and 3DXChat.exe gone -> shutting down")
                self.shutdown()

    def run(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind((HOST, PORT))
        except OSError as exc:
            log.error("Failed to bind %s:%d (%s)", HOST, PORT, exc)
            return
        srv.listen(8)
        srv.settimeout(1.0)
        self.server_sock = srv
        log.info("Chromium Wayland WebView2 host listening on %s:%d", HOST, PORT)

        if os.environ.get("M3DR_WEBVIEW_NO_WATCHDOG") != "1":
            threading.Thread(target=self._game_watchdog, daemon=True).start()

        while not self.stop_event.is_set():
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            log.info("Client connected from %s:%d", addr[0], addr[1])
            with self.clients_lock:
                self.clients.append(conn)
            threading.Thread(target=self._client_reader, args=(conn,), daemon=True).start()

        self.shutdown()

    def shutdown(self):
        if self.stop_event.is_set():
            return
        self.stop_event.set()
        if self.server_sock:
            try:
                self.server_sock.close()
            except OSError:
                pass
        for v in list(self.views.values()):
            v.close()
        self.views.clear()
        log.info("Host shut down cleanly")


if __name__ == "__main__":
    BridgeServer().run()
