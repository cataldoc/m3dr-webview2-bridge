#!/usr/bin/env python3
"""Match3D Reborn WebView2-to-Chromium bridge installer.

Finds the game's Wine/Proton prefix using Steam's own metadata only (fixed
relative paths, never a filesystem scan), copies the bridge files into an
install root, creates the version symlink, and registers the bridge in the
prefix by delegating to register.sh.

Run through ./install.sh, or directly: python3 tools/install.py [flags].
All user-facing messages are in English.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

GAME_MARKERS = ("match3d", "3dxchat")
DEFAULT_ROOT = "~/.local/share/m3dr-webview2-bridge"
CONFIG_DIR_NAME = "m3dr-webview2-bridge"
FLATPAK_ID = "com.valvesoftware.Steam"
# wv2bridge.c: BRIDGE_PATH_LEN is the GetModuleFileNameW buffer capacity on
# the FULL DLL load path (plan v3, note 2): validate the whole Z: path, not
# just the install root. ~58 UTF-16 code units of overhead for
# "<PV>\EBWebView\x64\EmbeddedBrowserWebView.dll" plus the Z: prefix.
BRIDGE_PATH_LEN = 1024
DLL_PATH_OVERHEAD = 58
WINEPREFIX_ENV = "WINEPREFIX"

BROWSER_CANDIDATES = (
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/google-chrome",
    "/usr/bin/brave-browser-stable",
    "/usr/bin/brave-browser",
    "/usr/bin/brave",
)
BROWSER_NAMES = (
    "chromium", "chromium-browser", "google-chrome-stable", "google-chrome",
    "brave-browser-stable", "brave-browser", "brave",
)


class InstallError(Exception):
    """Fatal, user-facing error."""


def say(msg: str = "", **kw) -> None:
    print(msg, **kw)


def log(msg: str) -> None:
    """Verbose trace of every file/path the installer looks at."""
    say(f"  [i] {msg}")


def warn(msg: str) -> None:
    say(f"  [!] {msg}")


def fail(msg: str):
    raise InstallError(msg)


# --------------------------------------------------------------------------
# VDF parsing (text and binary KeyValues)
#
# Binary format verified byte-by-byte on a real shortcuts.vdf (26/12/2026):
# every field is <type:1B><key>\0<value>; 0x00 = nested map (closed by 0x08),
# 0x01 = NUL-terminated string, 0x02 = int32 little-endian (appid: bit 31 set,
# read as UNSIGNED), 0x05 = UTF-16LE NUL-terminated, 0x07/0x0A = 8 bytes.
# Keys may mix cases ("appid", "AppName", "Exe", "StartDir"), so all key
# lookups are case-insensitive.
# --------------------------------------------------------------------------

class VDFError(Exception):
    pass


def _vdf_text_tokens(s: str):
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if c in " \t\r\n":
            i += 1
        elif s.startswith("//", i):
            j = s.find("\n", i)
            i = n if j < 0 else j + 1
        elif s.startswith("/*", i):
            j = s.find("*/", i)
            i = n if j < 0 else j + 2
        elif c in "{}":
            yield ("open" if c == "{" else "close", c)
            i += 1
        elif c == '"':
            j, buf = i + 1, []
            while j < n and s[j] != '"':
                if s[j] == "\\" and j + 1 < n:
                    buf.append({"n": "\n", "t": "\t", "r": "\r"}.get(s[j + 1], s[j + 1]))
                    j += 2
                else:
                    buf.append(s[j])
                    j += 1
            yield ("str", "".join(buf))
            i = j + 1
        else:
            j = i
            while j < n and s[j] not in ' \t\r\n{}"':
                j += 1
            yield ("str", s[i:j])
            i = j


def _vdf_map_from_tokens(toks, pos=0):
    out: dict = {}
    while pos < len(toks):
        kind, val = toks[pos]
        if kind == "close":
            return out, pos + 1
        if kind != "str":
            raise VDFError(f"unexpected token {val!r} in text VDF")
        key, pos = val, pos + 1
        if pos < len(toks):
            k2, v2 = toks[pos]
            if k2 == "open":
                out[key], pos = _vdf_map_from_tokens(toks, pos + 1)
            elif k2 == "str":
                out[key], pos = v2, pos + 1
            else:  # "key" } -> empty value
                pos += 1
        else:
            pos += 1
    return out, pos


def parse_vdf_text(text: str) -> dict:
    result, _ = _vdf_map_from_tokens(list(_vdf_text_tokens(text)))
    return result


def parse_vdf_binary(data: bytes) -> dict:
    pos = 0

    def read_cstr(p: int):
        end = data.find(b"\x00", p)
        if end < 0:
            raise VDFError("truncated VDF binary: unterminated string")
        return data[p:end].decode("utf-8", "replace"), end + 1

    def parse_map(p: int, depth: int):
        out: dict = {}
        if depth > 16:
            raise VDFError("VDF binary nesting too deep (corrupt file?)")
        while p < len(data):
            t = data[p]
            p += 1
            if t == 0x08:  # close current map
                return out, p
            key, p = read_cstr(p)
            if t == 0x00:  # nested map
                out[key], p = parse_map(p, depth + 1)
            elif t == 0x01:  # NUL-terminated string
                val, p = read_cstr(p)
                out[key] = val
            elif t == 0x02:  # int32 LE; appid has bit 31 set -> unsigned
                if p + 4 > len(data):
                    raise VDFError("truncated VDF binary: int32 value")
                out[key] = int.from_bytes(data[p:p + 4], "little", signed=False)
                p += 4
            elif t in (0x03, 0x04, 0x06):  # other 4-byte types: consume, keep raw
                if p + 4 > len(data):
                    raise VDFError("truncated VDF binary: 4-byte value")
                out[key] = int.from_bytes(data[p:p + 4], "little", signed=False)
                p += 4
            elif t == 0x05:  # UTF-16LE NUL-terminated: scan 2 bytes at a time
                start = p
                while p + 1 < len(data):
                    if data[p] == 0 and data[p + 1] == 0:
                        break
                    p += 2
                else:
                    raise VDFError("truncated VDF binary: UTF-16 string")
                out[key] = data[start:p].decode("utf-16-le", "replace")
                p += 2
            elif t in (0x07, 0x0A):  # 8-byte types: consume, keep raw
                if p + 8 > len(data):
                    raise VDFError("truncated VDF binary: 8-byte value")
                out[key] = int.from_bytes(data[p:p + 8], "little", signed=False)
                p += 8
            else:
                raise VDFError(
                    f"unknown VDF binary type 0x{t:02x} before key at offset {p - 1}")
        return out, p

    result, _ = parse_map(0, 0)
    return result


def load_vdf(path: Path):
    """Parse a VDF file as text or binary. Returns (dict, warning_or_None).

    Binary VDF contains NUL bytes; text VDF never does. Empty or malformed
    files produce a warning and an empty dict (the installer continues).
    """
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise InstallError(f"cannot read {path}: {exc}") from exc
    if not data.strip():
        return {}, f"{path}: empty file, skipped"
    if b"\x00" in data:
        try:
            return parse_vdf_binary(data), None
        except VDFError as exc:
            return {}, f"{path}: binary VDF parse error ({exc}), skipped"
    try:
        return parse_vdf_text(data.decode("utf-8", "replace")), None
    except VDFError as exc:
        return {}, f"{path}: text VDF parse error ({exc}), skipped"


def vdf_get(d, *names):
    """Case-insensitive key lookup. Returns (value, matched_key) or (None, None)."""
    if not isinstance(d, dict):
        return None, None
    lowered = {k.lower(): v for k, v in d.items()}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()], name
    return None, None


# --------------------------------------------------------------------------
# Paths, sandbox flavors, saved config
# --------------------------------------------------------------------------

def flatpak_home() -> Path:
    return Path.home() / ".var" / "app" / FLATPAK_ID


def _path_under(base: Path, p: Path) -> bool:
    """True if p is under base, checking logical AND resolved paths: $HOME
    may contain symlinks (e.g. /home -> /var/home on Silverblue/Bazzite)."""
    bases = [base]
    try:
        bases.append(base.resolve())
    except OSError:
        pass
    variants = [p]
    try:
        variants.append(p.resolve())
    except OSError:
        pass
    return any(v.is_relative_to(b) for v in variants for b in bases)


def is_flatpak_path(p: Path) -> bool:
    """True if p is (or resolves into) the Flatpak Steam persisted home."""
    return _path_under(flatpak_home(), p)


def is_snap_path(p: Path) -> bool:
    return _path_under(Path.home() / "snap", p)


def flatpak_remap(p: Path) -> Path:
    """Map a sandbox-spelled path (/home/<user>/...) to the host.

    Flatpak Steam writes its config from inside the sandbox, so paths in
    libraryfolders.vdf (and in shortcut Exe/StartDir values) are spelled with
    the sandbox $HOME. On the host they live under .var/app/<id>. Never
    re-prefix a path that is already inside the persisted home.
    """
    fh_path = flatpak_home()
    if _path_under(fh_path, p):
        return p  # already inside the persisted home
    home = Path.home()
    try:
        rel = p.relative_to(home)
    except ValueError:
        try:
            rel = p.relative_to(home.resolve())
        except (ValueError, OSError):
            return p
    candidate = fh_path / rel
    if candidate.exists():
        return candidate
    return p


def config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    if xdg and not xdg.startswith("/"):
        warn(f"$XDG_CONFIG_HOME is not absolute ({xdg!r}), ignored")
        xdg = ""
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / CONFIG_DIR_NAME / "config"


def load_saved_config() -> dict:
    """Parse KEY=VALUE lines as DATA (never sourced/evaluated)."""
    cp = config_path()
    values = {}
    if not cp.is_file():
        return values
    log(f"reading saved config {cp}")
    try:
        text = cp.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        warn(f"cannot read {cp}: {exc}")
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def save_config(values: dict) -> None:
    cp = config_path()
    cp.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Saved by the m3dr-webview2-bridge installer (KEY=VALUE, parsed as data)."]
    for key in sorted(values):
        lines.append(f"{key}={values[key]}")
    cp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"saved config {cp}")


# --------------------------------------------------------------------------
# Steam discovery: candidates, libraries, shortcuts, prefix resolution
# --------------------------------------------------------------------------

def steam_root_candidates() -> list:
    """Fixed, bounded list of typical Steam locations (no traversal)."""
    cands = []
    xdg = os.environ.get("XDG_DATA_HOME", "")
    if xdg.startswith("/"):
        cands.append(Path(xdg) / "Steam")
    elif xdg:
        warn(f"$XDG_DATA_HOME is not absolute ({xdg!r}), ignored")
    # Always include the XDG default too (dedup happens in valid_steam_roots).
    cands.append(Path.home() / ".local" / "share" / "Steam")
    cands += [
        Path.home() / ".steam" / "steam",
        Path.home() / ".steam" / "root",
        Path.home() / ".steam" / "debian-installation",
        Path.home() / "snap" / "steam" / "common" / ".local" / "share" / "Steam",
        flatpak_home() / "data" / "Steam",
        flatpak_home() / ".local" / "share" / "Steam",
    ]
    return cands


def validate_steam_root(p: Path) -> bool:
    """A valid Steam root has steamapps/ and a libraryfolders.vdf."""
    if not (p / "steamapps").is_dir():
        return False
    return ((p / "steamapps" / "libraryfolders.vdf").is_file()
            or (p / "config" / "libraryfolders.vdf").is_file())


def valid_steam_roots() -> list:
    """L1: check the fixed candidates (existence + validation, dedup)."""
    valid, seen = [], set()
    for cand in steam_root_candidates():
        if not cand.exists():
            log(f"candidate {cand}: not present")
            continue
        rp = cand.resolve()
        if str(rp) in seen:
            log(f"candidate {cand}: same as already checked ({rp}), skipped")
            continue
        seen.add(str(rp))
        if validate_steam_root(rp):
            log(f"candidate {rp}: VALID Steam root")
            valid.append((str(cand), rp))
        else:
            log(f"candidate {rp}: present but not a valid Steam root "
                f"(no steamapps/ or libraryfolders.vdf)")
    return valid


def select_one(items: list, label: str, interactive: bool, yes: bool):
    """Numbered selection; never picks silently under --yes/non-TTY."""
    if not items:
        return None
    if len(items) == 1:
        return items[0][1]
    if not interactive or yes:
        fail(f"multiple {label} found and interactive selection is not "
             f"possible (--yes or non-interactive stdin). Re-run without "
             f"--yes, or pass an explicit flag (--steam/--prefix).")
    say(f"Multiple {label} found:")
    for i, (display, _value) in enumerate(items, 1):
        say(f"  {i}) {display}")
    while True:
        raw = input(f"Select {label} [1-{len(items)}]: ").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(items):
            return items[int(raw) - 1][1]
        say("Invalid choice.")


def library_paths(steam_root: Path, is_flatpak: bool) -> list:
    """Root + paths from libraryfolders.vdf (modern and legacy schemas)."""
    libs, seen = [], set()

    def add(p: Path):
        if is_flatpak:
            p = flatpak_remap(p)
        try:
            rp = p.resolve()
        except OSError:
            rp = p
        key = str(rp)
        if key not in seen and rp.is_dir():
            seen.add(key)
            libs.append(rp)
            log(f"library {rp}")

    add(steam_root)  # entry "0" is always the root itself
    for rel in ("steamapps/libraryfolders.vdf", "config/libraryfolders.vdf"):
        f = steam_root / rel
        if not f.is_file():
            continue
        data, warning = load_vdf(f)
        if warning:
            warn(warning)
            continue
        folders, _ = vdf_get(data, "libraryfolders")
        if not isinstance(folders, dict):
            warn(f"{f}: no 'libraryfolders' section, skipped")
            continue
        for _idx, entry in folders.items():
            if isinstance(entry, dict):
                path_val, _ = vdf_get(entry, "path")
            else:  # legacy schema: "1" "/path"
                path_val = entry
            if not isinstance(path_val, str) or not path_val:
                continue
            add(Path(path_val.replace("\\\\", "\\")))
        break  # first existing file wins (both copies are identical in practice)
    return libs


def iter_shortcut_files(steam_root: Path):
    """Bounded glob: userdata/<numeric-id>/config/shortcuts.vdf."""
    ud = steam_root / "userdata"
    if not ud.is_dir():
        return
    for user_dir in sorted(ud.iterdir()):
        if not user_dir.name.isdigit():
            continue
        f = user_dir / "config" / "shortcuts.vdf"
        if f.is_file():
            yield f


def _marker_hit(value) -> bool:
    if not isinstance(value, str):
        return False
    low = value.lower()
    return any(m in low for m in GAME_MARKERS)


def _compatdata_id_from_path(value) -> "int | None":
    """Heuristic: compatdata/<id>/pfx inside a path string (quotes stripped)."""
    if not isinstance(value, str):
        return None
    m = re.search(r"compatdata/(\d+)/pfx", value.strip().strip('"'))
    if not m:
        return None
    try:
        return int(m.group(1)) & 0xFFFFFFFF
    except ValueError:
        return None


def _compat_data_path_from_options(entry) -> "Path | None":
    """STEAM_COMPAT_DATA_PATH=<dir> in LaunchOptions (shell-style parse)."""
    options, _ = vdf_get(entry, "launchoptions")
    if not isinstance(options, str) or "STEAM_COMPAT_DATA_PATH" not in options:
        return None
    try:
        tokens = shlex.split(options)
    except ValueError as exc:
        warn(f"LaunchOptions not parseable ({exc}), STEAM_COMPAT_DATA_PATH skipped")
        return None
    for tok in tokens:
        if tok.startswith("STEAM_COMPAT_DATA_PATH="):
            raw = tok.split("=", 1)[1]
            if not raw:
                return None
            p = Path(os.path.expandvars(os.path.expanduser(raw)))
            log(f"STEAM_COMPAT_DATA_PATH={p} from LaunchOptions")
            return p
    return None


def entry_prefix_candidates(entry, libraries: list, is_flatpak: bool) -> list:
    """Prefix candidates for one shortcut entry, in priority order:
    1. STEAM_COMPAT_DATA_PATH/pfx (even without appid);
    2. compatdata/<appid>/pfx in every library (appid as uint32; text VDFs
       store it as a string, binary VDFs as an unsigned int32);
    3. heuristic compatdata/<id>/pfx from Exe or StartDir: both the library
       spelling and the full path embedded in the string (covers prefixes
       outside the libraries, Flatpak remapping included).
    """
    out, seen = [], set()

    def add(p: Path):
        if is_flatpak:
            p = flatpak_remap(p)
        key = str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)

    cdp = _compat_data_path_from_options(entry)
    if cdp is not None:
        # Precedence (plan v3, step 8): when STEAM_COMPAT_DATA_PATH is set it
        # IS the prefix for this entry; do not offer other candidates.
        add(cdp / "pfx")
        return out
    appid, _ = vdf_get(entry, "appid")
    if isinstance(appid, str):
        try:
            appid = int(appid.strip()) & 0xFFFFFFFF
        except ValueError:
            appid = None
    if isinstance(appid, int) and appid != 0:
        for lib in libraries:
            add(lib / "steamapps" / "compatdata" / str(appid) / "pfx")
    else:
        for key in ("exe", "startdir"):
            value, _ = vdf_get(entry, key)
            hid = _compatdata_id_from_path(value)
            if hid is None:
                continue
            for lib in libraries:
                add(lib / "steamapps" / "compatdata" / str(hid) / "pfx")
            # Full path embedded in the string, if any (outside libraries).
            m = re.search(r"(/[^\"]*?compatdata/\d+/pfx)", value or "")
            if m:
                add(Path(m.group(1)))
            break
    return out


def discover_prefix(steam_root: Path, is_flatpak: bool, interactive: bool,
                    yes: bool, dry_run: bool):
    """Steps 6-10 of the plan: libraries -> shortcuts -> prefix candidates."""
    libraries = library_paths(steam_root, is_flatpak)
    if not libraries:
        warn(f"no libraries found under {steam_root}")
    matching = []
    for f in iter_shortcut_files(steam_root):
        data, warning = load_vdf(f)
        if warning:
            warn(warning)
            continue
        shortcuts, _ = vdf_get(data, "shortcuts")
        if not isinstance(shortcuts, dict):
            continue
        for _idx, entry in shortcuts.items():
            if not isinstance(entry, dict):
                continue
            hits = False
            for key in ("appname", "exe", "startdir"):
                value, _ = vdf_get(entry, key)
                if _marker_hit(value):
                    hits = True
                    break
            if not hits:
                continue
            appname, _ = vdf_get(entry, "appname")
            name = appname if isinstance(appname, str) and appname else "(unnamed)"
            log(f"shortcut match: {name!r} in {f}")
            matching.append((name, entry, f))
    if not matching:
        return None, libraries, []
    candidates = []
    seen_resolved = set()
    for name, entry, f in matching:
        produced = 0
        for p in entry_prefix_candidates(entry, libraries, is_flatpak):
            if not (p / "system.reg").is_file():
                log(f"prefix candidate missing system.reg: {p}")
                continue
            produced += 1  # valid prefix for THIS entry (dedup below may skip it)
            rp = p.resolve() if p.exists() else p
            if rp in seen_resolved:
                log(f"prefix candidate {p}: same prefix as another candidate, skipped")
                continue
            seen_resolved.add(rp)
            candidates.append((f"{name} -> {p}", p))
        if produced == 0:
            warn(f"shortcut {name!r} produced no valid prefix candidate")
    if not candidates:
        fail("Match3D shortcut(s) found but no valid prefix. If the game "
             "was never launched through Steam/Proton, start it once from "
             "Steam, then re-run install.sh. Otherwise pass --prefix <path>.")
    chosen = select_one(candidates, "prefix candidates", interactive, yes)
    return chosen, libraries, [c for c in candidates if c[1] == chosen]


def all_shortcut_prefixes(steam_root: Path, is_flatpak: bool) -> list:
    """All non-Steam shortcut entries with a resolvable, valid prefix.

    Used by the step-10 interactive menu (Steam found but no Match3D
    shortcut: the user may have renamed it). Deduplicated by resolved path.
    """
    out = []
    seen = set()
    libraries = library_paths(steam_root, is_flatpak)
    for f in iter_shortcut_files(steam_root):
        data, _warning = load_vdf(f)
        shortcuts, _ = vdf_get(data, "shortcuts")
        if not isinstance(shortcuts, dict):
            continue
        for _idx, entry in shortcuts.items():
            if not isinstance(entry, dict):
                continue
            appname, _ = vdf_get(entry, "appname")
            name = appname if isinstance(appname, str) and appname else "(unnamed)"
            for p in entry_prefix_candidates(entry, libraries, is_flatpak):
                if not (p / "system.reg").is_file():
                    continue
                rp = p.resolve() if p.exists() else p
                if rp in seen:
                    continue
                seen.add(rp)
                out.append((f"shortcut {name!r} -> {p}", p))
                break
    return out


# --------------------------------------------------------------------------
# Wine without Steam (L4)
# --------------------------------------------------------------------------

GAME_FILE_NAMES = {"match3d reborn.exe", "3dxchat.exe", "match3d.native.dll"}


def prefix_has_game_marker(pfx: Path, max_depth: int = 6) -> bool:
    """Bounded shallow search for game files inside ONE prefix (no scan)."""
    base_depth = len(pfx.parts)
    try:
        for root, dirs, files in os.walk(pfx):
            if any(f.lower() in GAME_FILE_NAMES for f in files):
                return True
            if len(Path(root).parts) - base_depth >= max_depth:
                dirs[:] = []
    except OSError:
        pass
    return False


# --------------------------------------------------------------------------
# system.reg: EdgeUpdate GUID state (preflight / idempotency)
# --------------------------------------------------------------------------

GUID_RE = re.compile(r"\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5\}", re.IGNORECASE)
SECTION_RE = re.compile(r"^\[(?P<sec>[^\]]+)\]\s*(?:\d+\s*)*$")
VALUE_RE = re.compile(r"^\"(?P<name>[^\"]+)\"=\"(?P<val>[^\"]*)\"")


def parse_guid_blocks(text: str) -> dict:
    """EdgeUpdate sections of a system.reg TEXT: {lowercased_section: {name: value}}.

    Case-insensitive section/value names, last-write-wins for duplicates,
    section-header timestamps and #time= lines ignored (Wine rewrites them).
    """
    blocks: dict = {}
    current = None
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        m = SECTION_RE.match(line)
        if m:
            # Inside the file every backslash is doubled; normalize to single.
            sec = m.group("sec").replace("\\\\", "\\")
            current = sec.lower() if GUID_RE.search(sec) else None
            if current:
                blocks.setdefault(current, {})
            continue
        if current is None:
            continue
        m = VALUE_RE.match(line)
        if m:
            blocks[current][m.group("name").lower()] = m.group("val")
    return blocks


def guid_state(system_reg: Path, root: Path, pv: str) -> str:
    """'absent' | 'registered' | 'conflict' (plan v3, round 5 #4 / note 5).

    Mirrors register.sh, which refuses when the GUID appears ANYWHERE in
    system.reg (grep -iq over the whole file): a GUID outside the four
    EdgeUpdate blocks (e.g. in a value or comment) is a conflict too,
    detected here BEFORE anything is written. Keys and the drive letter
    compare case-insensitively; the Unix path compares case-sensitively.
    """
    try:
        text = system_reg.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise InstallError(f"cannot read {system_reg}: {exc}") from exc
    blocks = parse_guid_blocks(text)
    if not blocks:
        return "conflict" if GUID_RE.search(text) else "absent"
    # register.sh writes doubled backslashes inside .reg string values.
    expected_loc = "z:" + str(root).replace("/", "\\\\")
    expected_eb = expected_loc + "\\\\" + pv
    guid = "{f3017226-fe2a-4295-8bdf-00c3a9a7e4c5}"

    def zpath_eq(have: str, want: str) -> bool:
        # Drive letter case-insensitive, Unix path case-sensitive (note 5).
        return have[:2].lower() == want[:2].lower() and have[2:] == want[2:]

    required = {
        "software\\microsoft\\edgeupdate\\clients\\" + guid:
            [("location", expected_loc, "z"), ("pv", pv, "plain")],
        "software\\microsoft\\edgeupdate\\clientstate\\" + guid:
            [("ebwebview", expected_eb, "z")],
        "software\\wow6432node\\microsoft\\edgeupdate\\clients\\" + guid:
            [("location", expected_loc, "z"), ("pv", pv, "plain")],
        "software\\wow6432node\\microsoft\\edgeupdate\\clientstate\\" + guid:
            [("ebwebview", expected_eb, "z")],
    }
    for section, checks in required.items():
        got = blocks.get(section)
        if not got:
            return "conflict"
        for name, want, kind in checks:
            have = got.get(name)
            if have is None:
                return "conflict"
            if kind == "z":
                if not zpath_eq(have, want):
                    return "conflict"
            elif have.lower() != want.lower():
                return "conflict"
    return "registered"


def read_pv(register_sh: Path) -> str:
    """PV is read from register.sh (single source at install time)."""
    try:
        text = register_sh.read_text(encoding="utf-8")
    except OSError as exc:
        raise InstallError(f"cannot read {register_sh}: {exc}") from exc
    m = re.search(r"^PV='([^']+)'", text, re.MULTILINE)
    if not m:
        fail(f"cannot find PV='...' in {register_sh}; is the repo intact?")
    return m.group(1)


# --------------------------------------------------------------------------
# Input validation
# --------------------------------------------------------------------------

def _check_root_chars(s: str, what: str) -> None:
    for bad, label in (('"', "double quote"), ("\\", "backslash"),
                       ("\n", "newline"), ("\r", "carriage return"),
                       ("\0", "NUL")):
        if bad in s:
            fail(f"{what} must not contain {label}: {s!r}")
    if any(ord(c) < 0x20 for c in s):
        fail(f"{what} must not contain control characters: {s!r}")


def normalize_root(root_str: str) -> Path:
    """Validate and absolutize the install root (plan v3, round 5 #4 /
    round 7 note 15.2). The exact UTF-16 length check against the full DLL
    path happens in preflight(), where PV is known."""
    if not root_str:
        fail("--root must not be empty")
    _check_root_chars(root_str, "--root")
    p = Path(os.path.abspath(os.path.expandvars(os.path.expanduser(root_str))))
    _check_root_chars(str(p), "--root (after expansion)")
    stripped = str(p).rstrip("/")
    if not stripped:
        fail("--root must not be '/' (or only slashes): register.sh would "
             "reduce it to an empty string")
    p = Path(stripped)
    # Conservative length guard; preflight() re-checks exactly (UTF-16,
    # full DLL path with the real PV).
    if len(str(p)) + DLL_PATH_OVERHEAD + 8 >= BRIDGE_PATH_LEN:
        fail(f"--root is too long: the full DLL path would exceed "
             f"{BRIDGE_PATH_LEN} UTF-16 code units")
    return p


def normalize_path_arg(p_str: str, flag: str) -> Path:
    if not p_str:
        fail(f"{flag} must not be empty")
    return Path(os.path.abspath(os.path.expandvars(os.path.expanduser(p_str))))


# --------------------------------------------------------------------------
# Preflight, warnings, confirmation, execution
# --------------------------------------------------------------------------

def repo_source_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def wineserver_running() -> bool:
    try:
        r = subprocess.run(["pgrep", "-u", str(os.getuid()), "-x", "wineserver"],
                           capture_output=True)
        return r.returncode == 0
    except (OSError, ValueError):
        return False


def find_browser():
    forced = os.environ.get("M3DR_WEBVIEW_BROWSER", "")
    if forced:
        if os.path.isfile(forced) and os.access(forced, os.X_OK):
            return forced
        # A bare command name (e.g. M3DR_WEBVIEW_BROWSER=brave) is resolved
        # through PATH, like the host does.
        return shutil.which(forced)
    for cand in BROWSER_CANDIDATES:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    for name in BROWSER_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return None


def preflight(root: Path, pfx: Path, dry_run: bool) -> dict:
    """Every check that must pass BEFORE any write or the confirmation."""
    st = {"warnings": [], "guid": "absent", "pv": None}
    src = repo_source_dir()
    for rel in ("bridge/EmbeddedBrowserWebView.dll", "host/launch-host.sh",
                "host/m3dr_webview_host.py", "register.sh"):
        f = src / rel
        if not f.is_file():
            fail(f"source file missing: {f} (is the repo intact?)")
    log(f"source files present in {src}")
    st["pv"] = read_pv(src / "register.sh")
    log(f"PV read from register.sh: {st['pv']}")
    # Exact UTF-16 length check on the FULL DLL load path (note 15.2).
    full_dll = ("Z:" + str(root).replace("/", "\\") + "\\" + st["pv"]
                + "\\EBWebView\\x64\\EmbeddedBrowserWebView.dll")
    dll_len = len(full_dll.encode("utf-16-le")) // 2
    if dll_len >= BRIDGE_PATH_LEN:
        fail(f"the full DLL path is {dll_len} UTF-16 code units; the bridge "
             f"supports < {BRIDGE_PATH_LEN} (install root too long)")
    # Intermediate paths must be directories, not regular files or broken
    # symlinks (a broken symlink would crash execute() later).
    for sub in (root, root / "EBWebView", root / "EBWebView" / "x64",
                root / st["pv"]):
        if (sub.exists() or sub.is_symlink()) and not sub.is_dir():
            fail(f"{sub} exists (or is a broken symlink) and is not a "
                 f"directory; refusing to continue (nothing was written)")
    sysreg = pfx / "system.reg"
    if not sysreg.is_file():
        fail(f"{sysreg} not found - is that a Wine/Proton prefix?")
    log(f"prefix {pfx}: system.reg present")
    z = pfx / "dosdevices" / "z:"
    if z.is_symlink() or z.exists():
        target = os.readlink(z) if z.is_symlink() else ""
        if target != "/":
            fail(f"{z} should be a symlink to / (Wine convention), "
                 f"found: {target!r}")
        log("dosdevices/z: -> / OK")
    if wineserver_running():
        if dry_run:
            st["warnings"].append(
                "wineserver is running: registration is BLOCKED until the "
                "game (and any Wine app) is closed. This is a dry run, so "
                "nothing was done; re-run for real with the game closed.")
        else:
            log("wineserver is running, waiting up to 5s for it to exit...")
            for _ in range(5):
                time.sleep(1)
                if not wineserver_running():
                    break
            if wineserver_running():
                fail("a wineserver is still running for your user. Close the "
                     "game and any other Wine/Proton app, wait a few seconds "
                     "for wineserver to exit, then run this script again.")
    st["guid"] = guid_state(sysreg, root, st["pv"])
    log(f"EdgeUpdate GUID state in system.reg: {st['guid']}")
    if st["guid"] == "conflict":
        fail("EdgeUpdate keys for the WebView2 runtime GUID already exist in "
             "system.reg but do not match this install root/version (a real "
             "Edge WebView2 runtime, or a previous bridge install with a "
             "different root). Remove those blocks first, then run this "
             "script again. Nothing was written.")
    eb = root / st["pv"] / "EBWebView"
    if eb.exists() and not eb.is_symlink():
        fail(f"{eb} exists and is not a symlink; refusing to continue "
             f"(nothing was written). Remove or move it, then re-run.")
    log(f"{eb}: symlink slot OK")
    return st


def nonblocking_warnings(root: Path, is_flatpak: bool, is_snap: bool) -> list:
    """Checks that inform the confirmation summary but never block."""
    out = []
    if find_browser() is None:
        out.append("no Chromium-based browser found (chromium, google-chrome "
                   "or brave). Install one, or set M3DR_WEBVIEW_BROWSER in "
                   "the game's launch options.")
    home = Path.home()
    logical_outside = not root.is_relative_to(home)
    try:
        real_outside = not root.resolve().is_relative_to(home.resolve())
    except OSError:
        real_outside = False
    if logical_outside or real_outside:
        out.append(f"the install root {root} is outside your home directory: "
                   "the Steam Linux Runtime may not see it. If the bridge "
                   "does not load, add it to STEAM_COMPAT_MOUNTS in the "
                   "game's launch options (see README).")
    if is_flatpak:
        out.append("Flatpak Steam detected: support is EXPERIMENTAL and not "
                   "verified. The install root must be visible inside the "
                   "sandbox: run 'flatpak override --user --filesystem="
                   f"{root} {FLATPAK_ID}' and 'flatpak override --user "
                   "--talk-name=org.freedesktop.Flatpak "
                   f"{FLATPAK_ID}' (both unverified; see README).")
    if is_snap:
        out.append("Snap Steam detected: support is EXPERIMENTAL. Snap "
                   "confinement may make the install root invisible to the "
                   "runtime; see README.")
    return out


def confirm(summary_lines: list, warnings: list, yes: bool,
            interactive: bool) -> None:
    say("")
    say("Planned actions:")
    for line in summary_lines:
        say(f"  - {line}")
    if warnings:
        say("")
        say("Warnings:")
        for w in warnings:
            say(f"  [!] {w}")
    if yes:
        say("")
        say("--yes given: proceeding without confirmation.")
        return
    if not interactive:
        fail("confirmation is required but stdin is not a terminal. Re-run "
             "interactively, or pass --yes to accept the plan above.")
    while True:
        try:
            raw = input("\nProceed? [Y/n]: ").strip().lower()
        except EOFError:
            raw = "n"
        if raw in ("", "y", "yes"):
            return
        if raw in ("n", "no"):
            say("Aborted: nothing was written.")
            sys.exit(1)
        say("Please answer y, yes, n or no.")


def atomic_copy(src: Path, dst: Path, executable: bool = False) -> None:
    """Copy via a temp file in the target dir + os.replace (atomic)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(dst.parent), prefix=".m3dr-install-")
    os.close(fd)
    try:
        shutil.copyfile(src, tmp)
        mode = stat.S_IMODE(os.stat(src).st_mode)
        if executable:
            mode |= stat.S_IXUSR
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def execute(root: Path, pfx: Path, src: Path, pv: str, st: dict,
            save_cfg: "dict | None", dry_run: bool) -> None:
    if dry_run:
        say("")
        say("Dry run: nothing was written.")
        return
    if save_cfg:
        save_config(save_cfg)
    layout = [
        (src / "bridge" / "EmbeddedBrowserWebView.dll",
         root / "EBWebView" / "x64" / "EmbeddedBrowserWebView.dll", False),
        (src / "host" / "launch-host.sh", root / "launch-host.sh", True),
        (src / "host" / "m3dr_webview_host.py", root / "m3dr_webview_host.py",
         False),
    ]
    for s, d, exe in layout:
        atomic_copy(s, d, executable=exe)
        log(f"installed {d}")
    link = root / pv / "EBWebView"
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink():
        link.unlink()
    elif link.exists():
        fail(f"{link} exists and is not a symlink; nothing else was changed. "
             f"Remove or move it, then re-run.")
    link.symlink_to(os.path.join("..", "EBWebView"))
    log(f"symlinked {link} -> ../EBWebView")
    if st["guid"] != "registered":
        reg_sh = src / "register.sh"
        r = subprocess.run(["sh", str(reg_sh), str(pfx), str(root)],
                           capture_output=True, text=True)
        print(r.stdout, end="")
        if r.returncode != 0:
            print(r.stderr, end="", file=sys.stderr)
            fail(f"register.sh failed (exit {r.returncode}); files were "
                 f"installed under {root} but the prefix was NOT registered.")
    else:
        log("bridge already registered in this prefix with this root/version")


def verify(root: Path, pfx: Path, pv: str, st: dict) -> None:
    missing = [p for p in (
        root / "EBWebView" / "x64" / "EmbeddedBrowserWebView.dll",
        root / "launch-host.sh",
        root / "m3dr_webview_host.py",
        root / pv / "EBWebView" / "x64" / "EmbeddedBrowserWebView.dll",
    ) if not p.exists()]
    if missing:
        fail(f"final verification failed, missing: {missing}")
    if st["guid"] != "registered":
        state = guid_state(pfx / "system.reg", root, pv)
        if state != "registered":
            fail(f"final verification failed: system.reg state is {state!r}")
    log("final verification OK")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser():
    import argparse
    ap = argparse.ArgumentParser(
        prog="install.sh",
        description="Install the Match3D Reborn WebView2-to-Chromium bridge. "
                    "Finds the game's Wine/Proton prefix from Steam metadata "
                    "only (no filesystem scan), copies the bridge files, and "
                    "registers them in the prefix.")
    ap.add_argument("--dry-run", action="store_true",
                    help="print everything that would be done, write nothing")
    ap.add_argument("--yes", "-y", action="store_true",
                    help="skip the final confirmation")
    ap.add_argument("--prefix", metavar="PATH",
                    help="Wine/Proton prefix to register (skip discovery)")
    ap.add_argument("--root", metavar="PATH",
                    help=f"install root (default: {DEFAULT_ROOT})")
    ap.add_argument("--steam", metavar="PATH",
                    help="Steam root directory (skip candidate discovery)")
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    try:
        if args.steam is not None and args.prefix is not None:
            fail("--steam and --prefix are mutually exclusive")
        root = normalize_root(args.root if args.root is not None else DEFAULT_ROOT)

        pfx = None
        steam_root = None
        is_flatpak = is_snap = False
        pending_config = None
        game_name = None

        if args.prefix is not None:
            pfx = normalize_path_arg(args.prefix, "--prefix")
            log(f"--prefix given: {pfx}")
            # Derive sandbox flavors from the prefix location too (note 15.3).
            is_flatpak = is_flatpak_path(pfx)
            is_snap = is_snap_path(pfx)
        else:
            if args.steam is not None:
                steam_root = normalize_path_arg(args.steam, "--steam")
                if not validate_steam_root(steam_root):
                    fail(f"{steam_root} is not a valid Steam root (no steamapps/ "
                         f"or libraryfolders.vdf)")
                log(f"--steam given: {steam_root}")
            else:
                # L0.5: saved config (re-validated; fallback to L1 with warning).
                saved = load_saved_config()
                saved_root = saved.get("STEAM_ROOT", "")
                if saved_root:
                    p = normalize_path_arg(saved_root, "STEAM_ROOT (config)")
                    if validate_steam_root(p):
                        steam_root = p
                        log(f"saved STEAM_ROOT={steam_root} re-validated OK")
                    else:
                        warn(f"saved STEAM_ROOT={saved_root} failed re-validation; "
                             f"falling back to candidate discovery")
                if steam_root is None:
                    valid = valid_steam_roots()
                    if not valid:
                        # L3: ask (interactive, without --yes) or handle
                        # non-interactively.
                        env_pfx = os.environ.get(WINEPREFIX_ENV, "")
                        if env_pfx and (not interactive or args.yes):
                            p = Path(os.path.expandvars(os.path.expanduser(env_pfx)))
                            if (p / "system.reg").is_file():
                                warn("no Steam root found, but $WINEPREFIX is "
                                     "set and valid; using it")
                                pfx = p
                            else:
                                warn(f"$WINEPREFIX={p} has no system.reg, "
                                     f"ignored")
                        if pfx is None:
                            if interactive and not args.yes:
                                say("Steam was not found in the usual locations.")
                                try:
                                    raw = input("Steam folder (Enter to skip and "
                                                "look for a Wine prefix instead): ").strip()
                                except EOFError:
                                    raw = ""
                                if raw:
                                    p = normalize_path_arg(raw, "Steam folder")
                                    if validate_steam_root(p):
                                        steam_root = p
                                        pending_config = {"STEAM_ROOT": str(p)}
                                    else:
                                        fail(f"{p} is not a valid Steam root")
                            else:
                                fail("no Steam root found and interactive input "
                                     "is not possible (--yes or non-TTY). Pass "
                                     "--steam <path> or --prefix <path>, or set "
                                     "$WINEPREFIX, or run interactively.")
                    else:
                        steam_root = select_one(valid, "Steam installations",
                                                interactive, args.yes)
            if pfx is None and steam_root is not None:
                is_flatpak = is_flatpak_path(steam_root)
                is_snap = is_snap_path(steam_root)
                if is_flatpak:
                    warn(f"Steam root {steam_root} is inside the Flatpak "
                         f"persisted home (experimental support)")
                if is_snap:
                    warn(f"Steam root {steam_root} is inside a Snap tree "
                         f"(experimental support)")
                pfx, _libs, matches = discover_prefix(
                    steam_root, is_flatpak, interactive, args.yes,
                    args.dry_run)
                if matches:
                    game_name = matches[0][0]
            if pfx is None:
                # Step 10 / L4: no Match3D shortcut found (or no Steam root).
                if steam_root is not None:
                    warn("Steam was found but no Match3D shortcut was found "
                         "in its shortcuts.vdf files.")
                if steam_root is not None and (not interactive or args.yes):
                    # Never pick a Wine prefix silently in this case (round 7
                    # risk R3): ask for --prefix.
                    fail("no Match3D shortcut found under the given Steam root. "
                         "If the shortcut was renamed or the game runs outside "
                         "Steam, pass --prefix <path> explicitly (or run "
                         "interactively to see the alternatives menu).")
                if interactive and not args.yes:
                    # Single menu: non-Steam shortcuts with a valid prefix,
                    # $WINEPREFIX, ~/.wine (unverified), manual path. Loops on
                    # invalid choices.
                    options = []
                    if steam_root is not None:
                        options += all_shortcut_prefixes(steam_root, is_flatpak)
                    env_pfx = os.environ.get(WINEPREFIX_ENV, "")
                    if env_pfx:
                        p = Path(os.path.expandvars(os.path.expanduser(env_pfx)))
                        if (p / "system.reg").is_file():
                            options.append((f"$WINEPREFIX ({p})", p))
                        else:
                            warn(f"$WINEPREFIX={p} has no system.reg, ignored")
                    wine = Path.home() / ".wine"
                    if (wine / "system.reg").is_file():
                        label = f"~/.wine ({wine}) (unverified)"
                        if not prefix_has_game_marker(wine):
                            label += ", no game files found"
                        options.append((label, wine))
                    options.append(("type a prefix path manually", None))
                    while pfx is None:
                        say("Choose the Wine/Proton prefix to register:")
                        for i, (display, _value) in enumerate(options, 1):
                            say(f"  {i}) {display}")
                        try:
                            raw = input(f"Select [1-{len(options)}]: ").strip()
                        except EOFError:
                            fail("input closed; pass --prefix <path> explicitly")
                        if raw.isdigit() and 1 <= int(raw) <= len(options):
                            chosen = options[int(raw) - 1][1]
                            if chosen is None:
                                try:
                                    mp = input("Prefix path: ").strip()
                                except EOFError:
                                    mp = ""
                                if mp:
                                    p = normalize_path_arg(mp, "prefix path")
                                    if not (p / "system.reg").is_file():
                                        fail(f"{p} does not look like a "
                                             f"Wine/Proton prefix (no system.reg)")
                                    chosen = p
                            if chosen is not None:
                                pfx = chosen
                        else:
                            say("Invalid choice.")
                # L4 without a Steam root is handled by the menu above
                # (interactive) or by the L3 rules (non-interactive).
                if pfx is None:
                    fail("no Match3D prefix found. If the game runs through "
                         "Steam, check that its shortcut mentions Match3D; "
                         "otherwise pass --prefix <path> explicitly.")

        pfx = pfx.resolve() if pfx.exists() else pfx
        if not (pfx / "system.reg").is_file():
            fail(f"{pfx} does not look like a Wine/Proton prefix "
                 f"(no system.reg)")
        # Flavors also for manually chosen / L4 prefixes (round 8 #4).
        is_flatpak = is_flatpak or is_flatpak_path(pfx)
        is_snap = is_snap or is_snap_path(pfx)

        st = preflight(root, pfx, args.dry_run)
        warnings = nonblocking_warnings(root, is_flatpak, is_snap)
        warnings += st["warnings"]
        summary = [
            f"install root: {root}",
            f"prefix:       {pfx}",
        ]
        if game_name:
            summary.append(f"game shortcut: {game_name}")
        if pending_config:
            summary.append(f"save the Steam root to {config_path()} (for re-runs)")
        summary += [
            "copy bridge files (DLL, launch-host.sh, m3dr_webview_host.py)",
            f"symlink {st['pv']}/EBWebView -> ../EBWebView",
            ("register in system.reg (via register.sh)"
             if st["guid"] != "registered"
             else "system.reg already registered (files will be refreshed)"),
        ]
        if args.dry_run:
            # A dry run is a preview: print the plan and exit without asking.
            say("")
            say("Planned actions (dry run):")
            for line in summary:
                say(f"  - {line}")
            if warnings:
                say("")
                say("Warnings:")
                for w in warnings:
                    say(f"  [!] {w}")
        else:
            confirm(summary, warnings, args.yes, interactive)
        execute(root, pfx, repo_source_dir(), st["pv"], st, pending_config,
                args.dry_run)
        if not args.dry_run:
            verify(root, pfx, st["pv"], st)
            say("")
            say(f"OK: bridge installed under {root} and registered in {pfx}.")
            say("Next: start the game and open Reborn Social (or Browse poses).")
        return 0
    except InstallError as exc:
        say(f"\nerror: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        say("\nAborted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
