#!/usr/bin/env python3
"""Bitperfect DLNA - GTK3 tray app for casting PC audio to a DLNA renderer.

Modes:
  * auto       - any playing MPRIS player is cast bit-perfectly from its
                 original file/stream URL; otherwise audio routed to the
                 virtual "Bitperfect_DLNA_Compat" PulseAudio sink is streamed
                 as a live (non-bit-perfect) compatibility stream.
  * bitperfect - MPRIS players and manual file casts only.
  * system     - compatibility sink only (all audio through PulseAudio).

The tray menu also offers a one-off file cast, renderer rediscovery, toggling
the compatibility sink as the system default output, autostart on login,
an About dialog, and quitting.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import logging.handlers
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple, Union

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("Pango", "1.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3, Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

try:
    # Separate namespace only on newer GLib (2.80+).
    gi.require_version("GLibUnix", "2.0")
    from gi.repository import GLibUnix
except (ImportError, ValueError):
    GLibUnix = None

try:
    gi.require_version("XApp", "1.0")
    from gi.repository import XApp
except Exception:
    XApp = None

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dlna_cast_file as direct  # noqa: E402
import dlna_cast_state as cast_state  # noqa: E402
import dlna_pulse_cast as core  # noqa: E402
def normalize_track_url(raw: str) -> Optional[Tuple[str, object]]:
    """Return ('url', http_url) or ('file', Path) for an MPRIS xesam:url.

    Some players report radio entries as ``file:https://…`` (and local files
    as ``file:///…``), so the http(s) form must be checked before the file
    scheme. Fooyin builds that URL with QUrl::fromLocalFile(), which
    percent-encodes query delimiters and existing escapes; undo that layer
    so stream URLs with ``?`` reach the renderer intact.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.startswith("file:http://") or raw.startswith("file:https://"):
        return "url", urllib.parse.unquote(raw[len("file:"):])
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme in ("http", "https"):
        return "url", raw
    if parsed.scheme == "file":
        path = parsed.path
        if not path:
            rest = raw[len("file:"):]
            if rest.startswith("//"):
                rest = rest[2:]
                slash = rest.find("/")
                path = rest[slash:] if slash >= 0 else rest
            else:
                path = rest
        return "file", Path(urllib.parse.unquote(path))
    if not parsed.scheme:
        return "file", Path(raw)
    return None


def _cue_unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return value[1:-1]
    return value


def _cue_time_ms(value: str) -> Optional[int]:
    match = re.fullmatch(r"(\d+):(\d{1,2}):(\d{1,2})", value.strip())
    if not match:
        return None
    minutes, seconds, frames = (int(group) for group in match.groups())
    return (minutes * 60 + seconds) * 1000 + round(frames * 1000 / 75)


def parse_cue_sheet(text: str) -> List[dict]:
    """Parse the subset of CUE sheets needed to locate audio tracks.

    Returns tracks in sheet order with ``file``, ``number``, ``title``,
    ``performer``, ``album`` and ``start_ms`` (from INDEX 01)."""
    tracks: List[dict] = []
    album_title = ""
    album_performer = ""
    current_file: Optional[str] = None
    current: Optional[dict] = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        keyword = parts[0].upper()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if keyword == "FILE":
            match = re.match(r'(?:"([^"]+)"|(\S+))', rest)
            if match:
                current_file = match.group(1) or match.group(2)
                current = None
        elif keyword == "TRACK":
            match = re.match(r"(\d+)", rest)
            if not match:
                continue
            current = {
                "file": current_file,
                "number": int(match.group(1)),
                "title": "",
                "performer": album_performer,
                "album": album_title,
                "start_ms": None,
            }
            tracks.append(current)
        elif keyword == "TITLE":
            value = _cue_unquote(rest)
            if current is None:
                album_title = value
            else:
                current["title"] = value
        elif keyword == "PERFORMER":
            value = _cue_unquote(rest)
            if current is None:
                album_performer = value
            else:
                current["performer"] = value
        elif keyword == "INDEX" and current is not None:
            match = re.match(r"(\d+)\s+(.+)", rest)
            if not match or int(match.group(1)) != 1:
                continue
            start_ms = _cue_time_ms(match.group(2))
            if start_ms is not None:
                current["start_ms"] = start_ms
    for track in tracks:
        if not track.get("performer"):
            track["performer"] = album_performer
        if not track.get("album"):
            track["album"] = album_title
    return tracks


def _read_cue_sheet(path: Path) -> str:
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "cp1251", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _cue_file_matches(cue_file: Optional[str], source: Path) -> bool:
    if not cue_file:
        return False
    reference = cue_file.replace("\\", "/").rsplit("/", 1)[-1]
    return reference.casefold() == source.name.casefold()


def _cue_norm(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def find_cue_track(
    source: Path,
    metadata: dict,
    track_number: int = 0,
    file_duration_ms: int = 0,
) -> Optional[dict]:
    """Match an MPRIS local-file track to a sibling CUE sheet track.

    Many MPRIS players expose CUE-sheet tracks as the containing FLAC/image
    URL while reporting the virtual track's title and duration. Returns the
    matching CUE segment with ``start_ms``/``end_ms`` so the renderer can be
    positioned at the track instead of playing the image from byte zero."""
    try:
        directory = source.resolve().parent
        cue_paths = sorted(
            entry for entry in directory.iterdir()
            if entry.is_file() and entry.suffix.casefold() == ".cue"
        )
    except OSError:
        return None
    candidates: List[dict] = []
    for cue_path in cue_paths:
        try:
            tracks = parse_cue_sheet(_read_cue_sheet(cue_path))
        except Exception:
            continue
        file_tracks = [
            track for track in tracks
            if _cue_file_matches(track.get("file"), source)
            and track.get("start_ms") is not None
        ]
        if not file_tracks:
            continue
        file_tracks.sort(key=lambda track: (track["start_ms"], track.get("number", 0)))
        for index, track in enumerate(file_tracks):
            start_ms = int(track["start_ms"])
            end_ms: Optional[int] = None
            for following in file_tracks[index + 1:]:
                following_start = int(following["start_ms"])
                if following_start > start_ms:
                    end_ms = following_start
                    break
            if end_ms is None and file_duration_ms > start_ms:
                end_ms = file_duration_ms
            candidates.append({
                "start_ms": start_ms,
                "end_ms": end_ms,
                "title": track.get("title") or "",
                "performer": track.get("performer") or "",
                "album": track.get("album") or "",
                "number": track.get("number") or 0,
                "cue_path": str(cue_path),
            })
    if not candidates:
        return None

    length_ms = int(metadata.get("length_us") or 0) // 1000
    title = _cue_norm(metadata.get("title"))
    artist = _cue_norm(metadata.get("artist"))
    album = _cue_norm(metadata.get("album"))
    best: Optional[dict] = None
    best_score = 0
    for candidate in candidates:
        start_ms = int(candidate["start_ms"])
        end_ms = candidate.get("end_ms")
        if length_ms > 0 and end_ms is None:
            end_ms = start_ms + length_ms
            candidate["end_ms"] = end_ms
        segment_ms = (end_ms - start_ms) if end_ms is not None and end_ms > start_ms else None

        candidate_title = _cue_norm(candidate.get("title"))
        title_ok = bool(title and candidate_title and title == candidate_title)
        if title and candidate_title:
            if not title_ok:
                continue
        number_ok = bool(
            track_number and candidate.get("number") == track_number
        )
        duration_ok = False
        if length_ms > 0 and segment_ms:
            tolerance = max(1500, int(segment_ms * 0.02))
            if abs(segment_ms - length_ms) > tolerance:
                continue
            duration_ok = True
        elif length_ms > 0 and not segment_ms:
            continue
        else:
            duration_ok = True

        if not (title_ok or (number_ok and duration_ok)):
            continue
        score = 0
        if title_ok:
            score += 60
        if number_ok:
            score += 25
        elif track_number and candidate.get("number"):
            score -= 15
        if duration_ok and length_ms > 0:
            score += 50
        candidate_artist = _cue_norm(candidate.get("performer"))
        if artist and candidate_artist:
            if artist == candidate_artist:
                score += 5
            else:
                score -= 10
        candidate_album = _cue_norm(candidate.get("album"))
        if album and candidate_album and album == candidate_album:
            score += 5
        if score > best_score:
            best = candidate
            best_score = score
    return best


def format_seek_target(ms: int) -> str:
    ms = max(0, int(ms))
    return f"{ms // 3_600_000:02d}:{(ms // 60_000) % 60:02d}:{(ms // 1000) % 60:02d}.{ms % 1000:03d}"


def guess_url_mime(url: str) -> str:
    suffix = Path(urllib.parse.urlsplit(url).path).suffix.lower()
    return direct.MIME_TYPES.get(suffix, "audio/mpeg")


APP_ID = "bitperfect-dlna"
APP_NAME = "Bitperfect DLNA"
APP_VERSION = "1.1.0~beta9"
APP_AUTHOR = "Antoxa78"
APP_WEBSITE = "https://github.com/antoxa78/Bitperfect-DLNA"
APP_DESCRIPTION = (
    "Cast audio from this PC to a UPnP/DLNA MediaRenderer.\n\n"
    "Supports direct original-byte playback of local files and MPRIS streams, "
    "PulseAudio/PipeWire compatibility streaming (FLAC or Opus), automatic "
    "renderer discovery, and compact tray playback controls.\n\n"
    f"Created by {APP_AUTHOR}"
)
LOG = logging.getLogger("bitperfect-dlna")

CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
CONFIG_DIR = CONFIG_HOME / APP_ID
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local/state")) / APP_ID
LOG_FILE = STATE_DIR / "app.log"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
AUTOSTART_FILE = CONFIG_HOME / "autostart" / f"{APP_ID}.desktop"

COMPAT_SINK = "bitperfect_dlna"
COMPAT_DESC = "Bitperfect_DLNA_Compat"
SILENT_SINK = "bitperfect_dlna_silent"
SILENT_DESC = "Bitperfect_DLNA_Silent"

MODES = (
    ("auto", "Auto — bit-perfect first, system fallback"),
    ("bitperfect", "Bit-perfect only (MPRIS + files)"),
    ("system", "System audio only (compatibility)"),
)

MODE_SHORT_LABELS = {"auto": "Auto", "bitperfect": "Bit-perfect", "system": "System audio"}

PREFERRED_PLAYERS = ("fooyin", "deadbeef", "strawberry", "rhythmbox", "vlc", "audacious")
MPRIS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_PATH = "/org/mpris/MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"

COMPAT_CODECS = (
    ("flac", "FLAC (lossless)"),
    ("opus", "Opus (lossy)"),
)
COMPAT_BITRATES = ("96k", "128k", "192k", "256k", "320k")

DISCOVERY_METHODS = (
    ("ssdp", "SSDP only"),
    ("cached_first", "Cached renderer first"),
    ("manual", "Manual renderer URL"),
)
DISCOVERY_TIMEOUTS = (1.0, 1.5, 2.0, 3.0, 5.0)
DISCOVERY_RETRY_INTERVALS = (2.0, 5.0, 10.0, 30.0, 60.0)

STARTUP_DELAYS = (0.0, 3.0, 5.0, 10.0, 20.0, 30.0)
APP_ICON_NAME = "bitperfect-dlna-app"
APP_ICON_SIZES = (16, 22, 24, 32, 48, 64, 128, 256, 512)
TRAY_ICON_STATES = ("idle", "connecting", "casting", "paused", "error")
TRAY_ICON_SIZES = (16, 22, 24, 32, 48, 64)
ICON_DIR = Path(__file__).resolve().parent / "icons"
ICON_THEME_DIR = ICON_DIR / "hicolor"
TRAY_ICON_DIR = ICON_DIR / "tray"


# ── Settings ──────────────────────────────────────────────────────────────────

DEFAULT_SETTINGS = {
    "mode": "auto",
    "use_default_sink": True,
    "previous_default_sink": None,
    "renderer_location": None,
    "renderer_udn": None,
    "compat_codec": "flac",
    "compat_bitrate": "192k",
    "manual_auto_stop": True,
    "force_unity_gain": False,
    "discovery_method": "ssdp",
    "discovery_timeout": 1.5,
    "discovery_retry_interval": 5.0,
    "manual_renderer_url": "",
    "remembered_renderers": [],
    "notifications": True,
    "restore_default_sink_on_quit": True,
    "log_file_enabled": True,
    "startup_delay": 0.0,
    "last_cast_dir": None,
}


def renderer_to_dict(renderer: core.Renderer) -> dict:
    return {
        "name": renderer.friendly_name,
        "location": renderer.location,
        "udn": renderer.udn,
        "avtransport_control": renderer.avtransport_control,
        "avtransport_type": renderer.avtransport_type,
        "rendering_control": renderer.rendering_control,
        "rendering_control_type": renderer.rendering_control_type,
    }


def renderer_from_dict(data) -> Optional[core.Renderer]:
    if not isinstance(data, dict):
        return None
    location = data.get("location")
    name = data.get("name")
    avtransport_control = data.get("avtransport_control")
    avtransport_type = data.get("avtransport_type")
    if not all(isinstance(v, str) and v for v in (
        location, name, avtransport_control, avtransport_type
    )):
        return None
    rendering_control = data.get("rendering_control")
    rendering_control_type = data.get("rendering_control_type")
    return core.Renderer(
        location=location,
        friendly_name=name,
        udn=str(data.get("udn") or ""),
        avtransport_control=avtransport_control,
        avtransport_type=avtransport_type,
        rendering_control=(
            rendering_control if isinstance(rendering_control, str) and rendering_control else None
        ),
        rendering_control_type=(
            rendering_control_type
            if isinstance(rendering_control_type, str) and rendering_control_type
            else None
        ),
    )


def load_settings() -> dict:
    settings = dict(DEFAULT_SETTINGS)
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            settings.update(data)
    except Exception:
        pass
    if settings.get("mode") not in {m for m, _ in MODES}:
        settings["mode"] = "auto"
    settings["use_default_sink"] = bool(settings.get("use_default_sink", True))
    if settings.get("compat_codec") not in {c for c, _ in COMPAT_CODECS}:
        settings["compat_codec"] = "flac"
    if settings.get("compat_bitrate") not in COMPAT_BITRATES:
        settings["compat_bitrate"] = "192k"
    settings.pop("mpris_priority", None)
    settings.pop("tray_icon", None)
    settings["manual_auto_stop"] = bool(settings.get("manual_auto_stop", True))
    # Only an explicit JSON true opts in to overriding renderer volume.
    settings["force_unity_gain"] = settings.get("force_unity_gain") is True
    settings["notifications"] = bool(settings.get("notifications", True))
    settings["restore_default_sink_on_quit"] = bool(
        settings.get("restore_default_sink_on_quit", True)
    )
    settings["log_file_enabled"] = bool(settings.get("log_file_enabled", True))
    try:
        startup_delay = float(settings.get("startup_delay", 0.0))
    except (TypeError, ValueError):
        startup_delay = 0.0
    if not (0.0 <= startup_delay <= 120.0):
        startup_delay = 0.0
    settings["startup_delay"] = startup_delay
    if settings.get("discovery_method") not in {m for m, _ in DISCOVERY_METHODS}:
        settings["discovery_method"] = "ssdp"
    try:
        timeout = float(settings.get("discovery_timeout", 1.5))
    except (TypeError, ValueError):
        timeout = 1.5
    if not (0.2 <= timeout <= 60.0):
        timeout = 1.5
    settings["discovery_timeout"] = timeout
    try:
        retry = float(settings.get("discovery_retry_interval", 5.0))
    except (TypeError, ValueError):
        retry = 5.0
    if not (1.0 <= retry <= 3600.0):
        retry = 5.0
    settings["discovery_retry_interval"] = retry
    manual_url = settings.get("manual_renderer_url")
    settings["manual_renderer_url"] = manual_url.strip() if isinstance(manual_url, str) else ""
    remembered = []
    raw_remembered = settings.get("remembered_renderers")
    if isinstance(raw_remembered, list):
        for item in raw_remembered:
            parsed = renderer_from_dict(item)
            if parsed is not None:
                remembered.append(renderer_to_dict(parsed))
    settings["remembered_renderers"] = remembered
    return settings


def save_settings(settings: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_FILE)
    except Exception as exc:
        LOG.debug("Could not save settings: %s", exc)


# ── Autostart ─────────────────────────────────────────────────────────────────

def _desktop_exec_arg(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return f'"{escaped}"'


def autostart_command() -> str:
    python = sys.executable or "/usr/bin/python3"
    script = Path(__file__).resolve()
    return f"{_desktop_exec_arg(python)} {_desktop_exec_arg(str(script))}"


def autostart_enabled() -> bool:
    return AUTOSTART_FILE.is_file()


def set_autostart(enabled: bool) -> bool:
    """Enable or disable autostart on login. Returns True on success."""
    try:
        if enabled:
            AUTOSTART_FILE.parent.mkdir(parents=True, exist_ok=True)
            content = "\n".join([
                "[Desktop Entry]",
                "Type=Application",
                f"Name={APP_NAME}",
                "Comment=Cast bit-perfect audio from this PC to a DLNA renderer",
                f"Exec={autostart_command()}",
                "Icon=bitperfect-dlna-app",
                "Terminal=false",
                "Categories=AudioVideo;Audio;Player;",
                "X-GNOME-Autostart-enabled=true",
                "",
            ])
            tmp = AUTOSTART_FILE.with_suffix(".tmp")
            tmp.write_text(content, encoding="utf-8")
            tmp.replace(AUTOSTART_FILE)
            LOG.info("Autostart enabled: %s", AUTOSTART_FILE)
        elif AUTOSTART_FILE.exists():
            AUTOSTART_FILE.unlink()
            LOG.info("Autostart disabled")
        return True
    except Exception as exc:
        LOG.warning("Could not change autostart: %s", exc)
        return False


_RUST_RADIO_URL_CACHE: Dict[str, object] = {"mtime": None, "map": {}}


def rustradio_station_urls() -> Dict[str, str]:
    """Map station names to stream URLs from Rust Radio's saved stations.

    Rust Radio's MPRIS metadata currently omits xesam:url, so direct-cast
    bridges cannot see the stream URL. Its saved_data.json still knows every
    favorite/recent/playlist station by name and URL; use that as a fallback.
    """
    path = Path.home() / ".config" / "RustRadioGTK" / "saved_data.json"
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return {}
    if _RUST_RADIO_URL_CACHE.get("mtime") == mtime:
        return _RUST_RADIO_URL_CACHE.get("map") or {}  # type: ignore[return-value]
    mapping: Dict[str, str] = {}

    def add_station(obj: dict) -> None:
        name = str(obj.get("name") or "").strip().lower()
        url = str(obj.get("url_resolved") or obj.get("url") or "").strip()
        if name and (url.startswith("http://") or url.startswith("https://")):
            mapping.setdefault(name, url)

    def walk(node) -> None:
        if isinstance(node, dict):
            if "name" in node and ("url_resolved" in node or "url" in node):
                add_station(node)
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if isinstance(data, dict):
        for key in ("recent_stations", "favorites", "playlists", "stations"):
            if key in data:
                walk(data[key])
    _RUST_RADIO_URL_CACHE["mtime"] = mtime
    _RUST_RADIO_URL_CACHE["map"] = mapping
    return mapping


def resolve_missing_mpris_url(player: dict, meta: dict) -> str:
    """Best-effort URL lookup for MPRIS players that omit xesam:url."""
    ident = f"{player.get('suffix', '')} {player.get('identity', '')}".lower()
    ident = re.sub(r"[^a-z0-9]", "", ident)
    if "rustradio" not in ident:
        return ""
    candidates: List[str] = []
    artist = meta.get("xesam:artist")
    if isinstance(artist, list):
        candidates.extend(str(x) for x in artist if str(x).strip())
    elif artist:
        candidates.append(str(artist))
    for key in ("xesam:album", "xesam:title"):
        value = meta.get(key)
        if value:
            candidates.append(str(value))
    mapping = rustradio_station_urls()
    for candidate in candidates:
        url = mapping.get(candidate.strip().lower())
        if url:
            return url
    return ""


# ── PulseAudio helpers ────────────────────────────────────────────────────────

class PulseOutputs:
    def __init__(self):
        self.lock = threading.Lock()
        self.module_ids: Dict[str, str] = {}

    @staticmethod
    def pactl(*args: str) -> subprocess.CompletedProcess:
        # The output is parsed, so keep its labels untranslated.
        env = dict(os.environ)
        lc_all = env.pop("LC_ALL", None)
        if lc_all:
            env["LC_CTYPE"] = lc_all
        env["LC_MESSAGES"] = "C"
        env.pop("LANGUAGE", None)
        try:
            return subprocess.run(
                ["pactl", *args], text=True, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
            )
        except Exception as exc:
            LOG.debug("pactl %s failed to run: %s", " ".join(args), exc)
            return subprocess.CompletedProcess(["pactl", *args], 1, "", str(exc))

    def short_sinks(self) -> List[Tuple[int, str]]:
        res = self.pactl("list", "short", "sinks")
        sinks: List[Tuple[int, str]] = []
        for line in res.stdout.splitlines():
            parts = [p.strip() for p in line.split("\t")]
            if len(parts) < 2:
                parts = line.split()
            if len(parts) >= 2:
                try:
                    sinks.append((int(parts[0]), parts[1]))
                except ValueError:
                    pass
        return sinks

    def sink_index_map(self) -> Dict[str, int]:
        indices: Dict[str, int] = {}
        for index, sink_name in self.short_sinks():
            indices.setdefault(sink_name, index)
        return indices

    def sink_index(self, name: str) -> Optional[int]:
        return self.sink_index_map().get(name)

    def _ensure_sink_locked(
        self, name: str, description: str,
        indices: Optional[Dict[str, int]] = None,
    ) -> bool:
        if (name in indices) if indices is not None else (self.sink_index(name) is not None):
            return False
        res = self.pactl(
            "load-module", "module-null-sink",
            f"sink_name={name}",
            f"sink_properties=device.description={description}",
        )
        if res.returncode != 0:
            raise RuntimeError(f"pactl load-module failed: {res.stderr.strip()}")
        module_id = res.stdout.strip().splitlines()[0].strip() if res.stdout.strip() else ""
        if module_id:
            self.module_ids[name] = module_id
        LOG.info("Created PulseAudio sink %s (%s)", name, description)
        return True

    def ensure_sinks(self) -> Dict[str, int]:
        with self.lock:
            indices = self.sink_index_map()
            created = self._ensure_sink_locked(COMPAT_SINK, COMPAT_DESC, indices)
            created = self._ensure_sink_locked(SILENT_SINK, SILENT_DESC, indices) or created
            if created:
                indices = self.sink_index_map()
            return indices

    def sink_inputs(self) -> List[dict]:
        with self.lock:
            return self._sink_inputs_locked()

    def _sink_inputs_locked(self) -> List[dict]:
        res = self.pactl("list", "sink-inputs")
        chunks = re.split(r"(?m)^Sink Input #(\d+)\s*$", res.stdout)
        inputs = []
        for i in range(1, len(chunks) - 1, 2):
            input_id = int(chunks[i].strip())
            block = chunks[i + 1]
            sink_match = re.search(r"(?m)^\s*Sink:\s*(\d+)", block)
            app_match = re.search(r'(?m)^\s*application\.name\s*=\s*"([^"]*)"', block)
            media_match = re.search(r'(?m)^\s*media\.name\s*=\s*"([^"]*)"', block)
            if not sink_match:
                continue
            inputs.append({
                "id": input_id,
                "sink_index": int(sink_match.group(1)),
                "app": app_match.group(1) if app_match else "",
                "media": media_match.group(1) if media_match else "",
            })
        return inputs

    @staticmethod
    def _is_excluded(app: str) -> bool:
        low = app.lower()
        return not low or low.startswith("speech-dispatcher")

    @staticmethod
    def _norm_app(name: str) -> str:
        return re.sub(r"[^a-z0-9]", "", name.lower())

    @staticmethod
    def _is_mpris_app(app: str, mpris_names: Set[str]) -> bool:
        low = app.strip().lower()
        return low in mpris_names or PulseOutputs._norm_app(low) in mpris_names

    def local_sink(self, preferred: Optional[str] = None) -> Optional[str]:
        """Return a real (non-virtual) output sink for local playback."""
        ours = {COMPAT_SINK, SILENT_SINK}
        indices = self.sink_index_map()
        if preferred and preferred not in ours and preferred in indices:
            return preferred
        current = self.get_default_sink()
        if isinstance(current, str) and current not in ours and current in indices:
            return current
        return next(
            (name for _idx, name in sorted(indices.items(), key=lambda item: item[1])
             if name not in ours),
            None,
        )

    def move_mpris_inputs_to_sink(
        self, names: Set[str], target_sink: Optional[str],
        sink_indices: Optional[Dict[str, int]] = None,
        inputs: Optional[List[dict]] = None,
    ) -> None:
        if not names or not target_sink:
            return
        with self.lock:
            if sink_indices is None:
                sink_indices = self.sink_index_map()
            target_idx = sink_indices.get(target_sink)
            if target_idx is None:
                return
            if inputs is None:
                inputs = self._sink_inputs_locked()
            for inp in inputs:
                app = inp["app"].strip().lower()
                if not self._is_mpris_app(app, names):
                    continue
                if inp["sink_index"] == target_idx:
                    continue
                res = self.pactl("move-sink-input", str(inp["id"]), target_sink)
                if res.returncode == 0:
                    inp["sink_index"] = target_idx

    def route_mpris_inputs(
        self, mpris_names: Set[str], mode: str,
        sink_indices: Optional[Dict[str, int]] = None,
        inputs: Optional[List[dict]] = None,
        fallback_mpris_names: Optional[Set[str]] = None,
        local_names: Optional[Set[str]] = None,
        local_sink: Optional[str] = None,
    ) -> Optional[List[dict]]:
        with self.lock:
            if sink_indices is None:
                sink_indices = self.sink_index_map()
            silent_idx = sink_indices.get(SILENT_SINK)
            if inputs is None:
                inputs = self._sink_inputs_locked()
            for inp in inputs:
                app = inp["app"].strip().lower()
                is_mpris = self._is_mpris_app(app, mpris_names)
                is_local = bool(
                    local_names and local_sink
                    and self._is_mpris_app(app, local_names)
                )
                on_silent = silent_idx is not None and inp["sink_index"] == silent_idx
                if is_local:
                    target_name = local_sink
                elif is_mpris:
                    target_name = SILENT_SINK if mode in ("auto", "bitperfect") else COMPAT_SINK
                elif mode == "auto" and fallback_mpris_names is not None and (
                    on_silent or self._is_mpris_app(app, fallback_mpris_names)
                ):
                    # No castable URL: keep the stream audible through the
                    # compatibility sink, including an input previously silenced.
                    target_name = COMPAT_SINK
                elif mode == "system" and on_silent:
                    target_name = COMPAT_SINK
                else:
                    continue
                target_idx = sink_indices.get(target_name or "")
                if target_idx is not None and inp["sink_index"] != target_idx:
                    res = self.pactl("move-sink-input", str(inp["id"]), target_name)
                    if res.returncode == 0:
                        inp["sink_index"] = target_idx
            return inputs

    def compat_inputs(
        self, ignored_names: Set[str],
        sink_indices: Optional[Dict[str, int]] = None,
        inputs: Optional[List[dict]] = None,
    ) -> List[dict]:
        with self.lock:
            if sink_indices is None:
                sink_indices = self.sink_index_map()
            compat_idx = sink_indices.get(COMPAT_SINK)
            if compat_idx is None:
                return []
            if inputs is None:
                inputs = self._sink_inputs_locked()
            active = []
            for inp in inputs:
                if inp["sink_index"] != compat_idx:
                    continue
                app = inp["app"].strip().lower()
                if self._is_excluded(app) or self._is_mpris_app(app, ignored_names):
                    continue
                active.append(inp)
            return active

    def move_inputs_off_sinks(
        self, sink_names: Set[str], target_sink: Optional[str],
        sink_indices: Optional[Dict[str, int]] = None,
        inputs: Optional[List[dict]] = None,
    ) -> None:
        if not target_sink:
            return
        with self.lock:
            if sink_indices is None:
                sink_indices = self.sink_index_map()
            target_idx = sink_indices.get(target_sink)
            if target_idx is None:
                return
            source_indices = {sink_indices.get(name) for name in sink_names}
            source_indices.discard(None)
            if inputs is None:
                inputs = self._sink_inputs_locked()
            for inp in inputs:
                if inp["sink_index"] not in source_indices:
                    continue
                if inp["sink_index"] == target_idx:
                    continue
                res = self.pactl("move-sink-input", str(inp["id"]), target_sink)
                if res.returncode == 0:
                    inp["sink_index"] = target_idx

    def move_other_inputs_to_compat(self, mpris_names: Set[str]) -> None:
        with self.lock:
            sink_indices = self.sink_index_map()
            compat_idx = sink_indices.get(COMPAT_SINK)
            silent_idx = sink_indices.get(SILENT_SINK)
            if compat_idx is None:
                return
            for inp in self._sink_inputs_locked():
                app = inp["app"].strip().lower()
                if self._is_excluded(app) or self._is_mpris_app(app, mpris_names):
                    continue
                if silent_idx is not None and inp["sink_index"] == silent_idx:
                    continue
                if inp["sink_index"] != compat_idx:
                    self.pactl("move-sink-input", str(inp["id"]), COMPAT_SINK)

    def get_default_sink(self) -> Optional[str]:
        res = self.pactl("get-default-sink")
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip().splitlines()[0].strip()
        info = self.pactl("info")
        match = re.search(r"(?m)^Default Sink:\s*(\S+)", info.stdout)
        return match.group(1) if match else None

    def set_default_sink(self, name: str) -> None:
        res = self.pactl("set-default-sink", name)
        if res.returncode != 0:
            LOG.warning("set-default-sink %s failed: %s", name, res.stderr.strip())

    def fallback_sink(self) -> Optional[str]:
        ours = {COMPAT_SINK, SILENT_SINK}
        for _idx, name in self.short_sinks():
            if name not in ours:
                return name
        return None

    def _sink_owner_module(self, name: str) -> Optional[str]:
        res = self.pactl("list", "sinks")
        chunks = re.split(r"(?m)^Sink #(\d+)\s*$", res.stdout)
        for i in range(1, len(chunks) - 1, 2):
            block = chunks[i + 1]
            name_match = re.search(r"(?m)^\s*Name:\s*(\S+)", block)
            if not name_match or name_match.group(1) != name:
                continue
            owner = re.search(r"(?m)^\s*Owner Module:\s*(\d+)", block)
            if owner:
                return owner.group(1)
        return None

    def cleanup(self, restore_default: Optional[str]) -> None:
        with self.lock:
            try:
                ours = {COMPAT_SINK, SILENT_SINK}
                indices = self.sink_index_map()
                current = self.get_default_sink()
                if current and current not in ours and current in indices:
                    # Respect the user's current non-virtual default sink if
                    # they changed it while the engine was running.
                    target = current
                elif (restore_default and restore_default not in ours
                      and restore_default in indices):
                    target = restore_default
                else:
                    target = next(
                        (name for _idx, name in self.short_sinks() if name not in ours),
                        None,
                    )
                if current in ours and target:
                    self.set_default_sink(target)
                # Move any remaining streams off our virtual sinks before
                # unloading, onto the restored default (not the first sink in
                # pactl's list, which is often an unused HDMI output).
                if target:
                    our_indices = {indices.get(name) for name in ours}
                    our_indices.discard(None)
                    for inp in self._sink_inputs_locked():
                        if inp["sink_index"] in our_indices:
                            self.pactl("move-sink-input", str(inp["id"]), target)
                for name in (COMPAT_SINK, SILENT_SINK):
                    module = self.module_ids.pop(name, None) or self._sink_owner_module(name)
                    if module:
                        self.pactl("unload-module", module)
            except Exception as exc:
                LOG.debug("Pulse cleanup error: %s", exc)


# ── MPRIS monitor ─────────────────────────────────────────────────────────────

def known_mpris_volume(value) -> Optional[float]:
    """Return a known finite nonnegative MPRIS volume, or None if unreadable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        volume = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return volume if math.isfinite(volume) and volume >= 0.0 else None


class MprisMonitor:
    def __init__(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.identity_cache: Dict[str, str] = {}

    def _get(self, bus_name: str, interface: str, prop: str):
        result = self.bus.call_sync(
            bus_name, MPRIS_PATH,
            "org.freedesktop.DBus.Properties", "Get",
            GLib.Variant("(ss)", (interface, prop)),
            GLib.VariantType("(v)"),
            Gio.DBusCallFlags.NONE, 600, None,
        )
        return result.unpack()[0]

    def _get_all(self, bus_name: str, interface: str) -> dict:
        result = self.bus.call_sync(
            bus_name, MPRIS_PATH,
            "org.freedesktop.DBus.Properties", "GetAll",
            GLib.Variant("(s)", (interface,)),
            GLib.VariantType("(a{sv})"),
            Gio.DBusCallFlags.NONE, 600, None,
        )
        return result.unpack()[0]

    def set_volume(self, bus_name: str, volume: float) -> bool:
        """Set an MPRIS player's Volume property (used to mute direct-ALSA
        players that PulseAudio cannot route to the silent sink)."""
        try:
            self.bus.call_sync(
                bus_name, MPRIS_PATH,
                "org.freedesktop.DBus.Properties", "Set",
                GLib.Variant("(ssv)", (
                    PLAYER_IFACE, "Volume", GLib.Variant("d", float(volume)),
                )),
                GLib.VariantType("()"),
                Gio.DBusCallFlags.NONE, 600, None,
            )
            return True
        except Exception as exc:
            LOG.debug("MPRIS Set Volume %.2f failed for %s: %s", volume, bus_name, exc)
            return False

    def command(self, bus_name: str, method: str) -> bool:
        """Invoke a no-argument MPRIS Player method (Play/Pause/Next/...)."""
        try:
            self.bus.call_sync(
                bus_name, MPRIS_PATH, PLAYER_IFACE, method, None, None,
                Gio.DBusCallFlags.NONE, 600, None,
            )
            return True
        except Exception as exc:
            LOG.debug("MPRIS %s failed for %s: %s", method, bus_name, exc)
            return False

    def poll(self) -> List[dict]:
        try:
            names_result = self.bus.call_sync(
                "org.freedesktop.DBus", "/org/freedesktop/DBus",
                "org.freedesktop.DBus", "ListNames", None,
                GLib.VariantType("(as)"), Gio.DBusCallFlags.NONE, 800, None,
            )
            names = list(names_result.unpack()[0])
        except Exception as exc:
            LOG.debug("D-Bus ListNames failed: %s", exc)
            return []

        players = []
        live = set()
        for bus_name in names:
            if not bus_name.startswith(MPRIS_PREFIX):
                continue
            suffix = bus_name[len(MPRIS_PREFIX):].lower()
            if suffix in ("playerctld", ""):
                continue
            live.add(bus_name)
            identity = self.identity_cache.get(bus_name)
            if identity is None:
                try:
                    identity = str(self._get(bus_name, "org.mpris.MediaPlayer2", "Identity"))
                except Exception:
                    identity = suffix
                self.identity_cache[bus_name] = identity
            try:
                properties = self._get_all(bus_name, PLAYER_IFACE)
                status = str(properties.get("PlaybackStatus") or "")
                metadata = properties.get("Metadata") or {}
                position = int(properties.get("Position") or 0)
                volume_value = properties.get("Volume")
                can_next = bool(properties.get("CanGoNext"))
                can_previous = bool(properties.get("CanGoPrevious"))
            except Exception:
                try:
                    status = str(self._get(bus_name, PLAYER_IFACE, "PlaybackStatus"))
                    metadata = self._get(bus_name, PLAYER_IFACE, "Metadata") or {}
                    position = int(self._get(bus_name, PLAYER_IFACE, "Position") or 0)
                    try:
                        volume_value = self._get(bus_name, PLAYER_IFACE, "Volume")
                    except Exception:
                        volume_value = None
                    try:
                        can_next = bool(self._get(bus_name, PLAYER_IFACE, "CanGoNext"))
                    except Exception:
                        can_next = False
                    try:
                        can_previous = bool(self._get(bus_name, PLAYER_IFACE, "CanGoPrevious"))
                    except Exception:
                        can_previous = False
                except Exception:
                    continue
            volume = known_mpris_volume(volume_value)
            players.append({
                "bus": bus_name,
                "suffix": suffix,
                "identity": identity,
                "status": status,
                "meta": metadata,
                "position_us": position,
                "volume": volume,
                "can_next": can_next,
                "can_previous": can_previous,
            })
        for name in list(self.identity_cache):
            if name not in live:
                self.identity_cache.pop(name, None)
        return players


# ── Engine ────────────────────────────────────────────────────────────────────

def collect_audio_files(folder: Path) -> List[Path]:
    """Return supported audio files under folder in natural sorted order."""
    if not folder.is_dir():
        return []

    def natural_key(path: Path):
        text = str(path.relative_to(folder)).lower()
        return [
            (0, int(part)) if part.isdigit() else (1, part)
            for part in re.split(r"(\d+)", text)
        ]

    files = [
        path for path in folder.rglob("*")
        if path.is_file() and path.suffix.lower() in direct.MIME_TYPES
    ]
    files.sort(key=natural_key)
    return files


def _format_sample_rate(value) -> str:
    try:
        hz = int(value)
    except (TypeError, ValueError, OverflowError):
        return ""
    if hz <= 0:
        return ""
    khz = hz / 1000.0
    if abs(khz - round(khz)) < 1e-9:
        text = str(int(round(khz)))
    else:
        text = f"{khz:.4f}".rstrip("0").rstrip(".")
    return f"{text} kHz"


def format_audio_properties(properties: Optional[dict]) -> str:
    if not properties:
        return ""
    parts: List[str] = []
    codec = str(properties.get("codec") or "").strip()
    if codec:
        parts.append(codec)
    sample_rate = _format_sample_rate(properties.get("sample_rate"))
    if sample_rate:
        parts.append(sample_rate)
    try:
        bit_depth = int(properties.get("bit_depth") or 0)
    except (TypeError, ValueError):
        bit_depth = 0
    if bit_depth > 0:
        parts.append(f"{bit_depth}-bit")
    try:
        bitrate_kbps = int(properties.get("bitrate_kbps") or 0)
    except (TypeError, ValueError):
        bitrate_kbps = 0
    if bitrate_kbps > 0:
        parts.append(f"{bitrate_kbps:,} kbps")
    return " · ".join(parts)


@dataclass(frozen=True)
class UiState:
    mode: str
    use_default_sink: bool
    renderer: str
    status: str
    detail: str = ""
    audio_properties: str = ""
    manual_active: bool = False
    manual_playing: bool = False
    manual_paused: bool = False
    manual_has_next: bool = False
    manual_has_prev: bool = False
    cast_active: bool = False
    cast_paused: bool = False
    cast_has_prev: bool = False
    cast_has_next: bool = False
    cast_restart_available: bool = False
    renderers: Tuple[Tuple[str, str], ...] = ()
    renderer_location: str = ""
    renderer_udn: str = ""
    renderer_udns: Tuple[str, ...] = ()
    searching: bool = False
    compat_codec: str = "flac"
    compat_bitrate: str = "192k"
    manual_auto_stop: bool = True
    force_unity_gain: bool = False
    discovery_method: str = "ssdp"
    discovery_timeout: float = 1.5
    discovery_retry_interval: float = 5.0
    manual_renderer_url: str = ""
    notifications: bool = True
    restore_default_sink_on_quit: bool = True
    log_file_enabled: bool = True
    startup_delay: float = 0.0


class ManualSourceError(RuntimeError):
    """A queued file or URL cannot be opened (not a renderer failure)."""


class Engine:
    TICK_SECONDS = 0.35
    # Nothing playing or casting: poll less to save wakeups and pactl spawns.
    IDLE_TICK_SECONDS = 1.0
    RENDERER_FAILURE_GRACE_SECONDS = 10.0
    MPRIS_TRANSITION_GRACE_SECONDS = 5.0
    MPRIS_TAIL_GRACE_MS = 5000
    MPRIS_CUE_SYNC_TOLERANCE_MS = 500

    def __init__(self, on_state, on_notify=None):
        self.on_state = on_state
        self.on_notify = on_notify
        self.settings = load_settings()
        self.pulse = PulseOutputs()
        self.monitor: Optional[MprisMonitor] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._next_wait = self.TICK_SECONDS
        self._lock = threading.Lock()
        self._pending_manual: Optional[List[str]] = None
        self._cancel_manual_request = False
        self._manual_pause_toggle = False
        self._manual_next_request = False
        self._manual_prev_request = False
        self._cast_pause_toggle = False
        self._cast_next_request = False
        self._cast_prev_request = False
        self._cast_stop_request = False
        self._cast_start_request = False
        self._cast_restart_available = False
        self.compat_stopped = False
        self._default_dirty = False
        self._rediscover = False
        self._reset_renderer = False
        self._compat_restart = False
        self._pending_renderer_location: Optional[str] = None
        self._pending_renderer_udn: Optional[str] = None
        self._default_initialized = False
        self._default_wanted: Optional[bool] = None
        self._last_state: Optional[UiState] = None
        self._renderer_failure_since: Optional[float] = None

        self.renderer: Optional[core.Renderer] = None
        self.renderers: List[core.Renderer] = []
        self.searching = False
        self.renderer_last_try = 0.0
        self._last_renderer_error = ""

        # MPRIS bit-perfect cast
        self.mpris_key: Optional[str] = None
        self.mpris_url: Optional[str] = None
        self.mpris_mime: Optional[str] = None
        self.mpris_kind: Optional[str] = None
        self.mpris_source: Optional[str] = None
        # Virtual CUE-sheet track range (start_ms/end_ms) when an MPRIS
        # player reports a whole-image URL for an individual CUE track.
        self.mpris_cue: Optional[dict] = None
        # Actual media resource duration advertised in DIDL. CUE tracks use
        # the whole image duration so seek targets past the virtual track end
        # pass renderer validation.
        self.mpris_resource_duration_us = 0
        self.mpris_meta_key: Optional[tuple] = None
        self.mpris_server: Optional[Union[direct.FileServer, direct.StreamRelayServer]] = None
        self.mpris_seekable = False
        self.mpris_grace_until = 0.0
        self.mpris_pending_seek_us = 0
        self.mpris_seek_attempts = 0
        # True when the renderer was paused because the MPRIS source itself
        # paused; resuming that source may Play the renderer again. Pauses
        # initiated on the renderer while the source keeps playing stay
        # paused instead of being auto-resumed.
        self.mpris_paused_by_source = False
        self.mpris_paused_by_renderer = False
        self.mpris_player_bus: Optional[str] = None
        self.mpris_muted_bus: Optional[str] = None
        self.mpris_muted_volume: Optional[float] = None
        self.mpris_hist: Optional[dict] = None
        self.mpris_seen_active = False
        # Set when playback is stopped on the renderer itself; prevents the
        # poll loop from immediately re-casting the same still-playing track.
        self.mpris_suppressed_key: Optional[str] = None
        # Player bus explicitly stopped from the tray Start/Stop controls.
        # Unlike a renderer-initiated stop, this remains active while the
        # source is paused or changes tracks until Start cast is pressed.
        self.mpris_stopped_bus: Optional[str] = None
        self._mpris_deferred_transition = False
        self._mpris_castable_bus_seen: Dict[str, float] = {}
        self._mpris_cue_resync_pending = False
        self._mpris_cue_resync_attempts = 0
        self._mpris_renderer_metadata_dirty = False
        self._mpris_audio_properties: Dict[str, object] = {}
        self._stream_properties_cache: Dict[str, Dict[str, object]] = {}

        # Compatibility system-audio cast
        self.compat_server: Optional[core.StreamServer] = None
        self.compat_url: Optional[str] = None
        self.compat_mime = "audio/ogg"
        self.compat_paused = False
        self._cast_control_active = False
        self._cast_control_paused = False
        self._cast_control_has_prev = False
        self._cast_control_has_next = False
        self.compat_active = False
        self.compat_last_input = 0.0
        self.compat_grace_until = 0.0
        self.compat_seen_active = False
        self.compat_inputs_signature: Optional[tuple] = None
        self.compat_suppressed = False
        self.compat_suppressed_signature: Optional[tuple] = None

        # Manual file cast
        self.manual_pending: Optional[str] = None
        self.manual_queue: List[str] = []
        self.manual_history: List[str] = []
        self.manual_source: Optional[str] = None
        self.manual_paused = False
        self.manual_active = False
        self.manual_url: Optional[str] = None
        self.manual_title = ""
        self.manual_server: Optional[direct.FileServer] = None
        self.manual_seen_active = False
        self.manual_deadline = 0.0
        self.manual_cancel_requested = False
        self._manual_audio_properties: Dict[str, object] = {}
        # Gapless next track, pre-queued on the renderer via
        # SetNextAVTransportURI. Holds the prepared source, its FileServer
        # (kept alive across the boundary), URL and display metadata.
        # manual_next_unsupported latches per renderer session when
        # SetNext fails, so polling falls back to STOPPED-advance.
        self.manual_next: Optional[dict] = None
        self.manual_next_unsupported = False
        self._manual_next_failed: Optional[str] = None

        self.status_text = "Starting…"
        self.status_detail = ""
        self._legacy_checked = False

    # ── commands (UI thread) ─────────────────────────────────────────────

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="bitperfect-dlna-engine", daemon=True)
        self._thread.start()

    def stop(self, wait: bool = True) -> None:
        self._stop.set()
        self._wake.set()
        if wait and self._thread is not None:
            # Discovery may outlast four seconds. Do not let process exit
            # abandon the worker before its finally block restores audio.
            self._thread.join()

    def set_mode(self, mode: str) -> None:
        if mode not in {m for m, _ in MODES}:
            return
        with self._lock:
            if self.settings.get("mode") != mode:
                self.settings["mode"] = mode
                save_settings(self.settings)
                self._clear_stop_suppressions()
                LOG.info("Mode set to %s", mode)
        self._wake.set()

    def set_use_default_sink(self, enabled: bool) -> None:
        with self._lock:
            if self.settings.get("use_default_sink") != enabled:
                self.settings["use_default_sink"] = enabled
                save_settings(self.settings)
                self._default_dirty = True
                LOG.info("Use as system default output: %s", enabled)
        self._wake.set()

    def set_compat_codec(self, codec: str) -> None:
        if codec not in {c for c, _ in COMPAT_CODECS}:
            return
        with self._lock:
            if self.settings.get("compat_codec") != codec:
                self.settings["compat_codec"] = codec
                save_settings(self.settings)
                self._compat_restart = True
                self._clear_stop_suppressions()
                LOG.info("Compatibility codec set to %s", codec)
        self._wake.set()

    def set_compat_bitrate(self, bitrate: str) -> None:
        if bitrate not in COMPAT_BITRATES:
            return
        with self._lock:
            if self.settings.get("compat_bitrate") != bitrate:
                self.settings["compat_bitrate"] = bitrate
                save_settings(self.settings)
                self._compat_restart = True
                self._clear_stop_suppressions()
                LOG.info("Compatibility bitrate set to %s", bitrate)
        self._wake.set()

    def set_manual_auto_stop(self, enabled: bool) -> None:
        with self._lock:
            if self.settings.get("manual_auto_stop") != enabled:
                self.settings["manual_auto_stop"] = enabled
                save_settings(self.settings)
                LOG.info("Manual cast auto-stop: %s", enabled)
        self._wake.set()

    def set_force_unity_gain(self, enabled: bool) -> None:
        with self._lock:
            if self.settings.get("force_unity_gain") != enabled:
                self.settings["force_unity_gain"] = enabled
                save_settings(self.settings)
                LOG.info("Force renderer volume to 100%%: %s", enabled)
        # Applies to future cast starts/restores, not to current playback.
        self._wake.set()

    def set_discovery_method(self, method: str) -> None:
        if method not in {m for m, _ in DISCOVERY_METHODS}:
            return
        with self._lock:
            if self.settings.get("discovery_method") != method:
                self.settings["discovery_method"] = method
                save_settings(self.settings)
                LOG.info("Discovery method set to %s", method)
                self._reset_renderer = True
        self._wake.set()

    def set_discovery_timeout(self, timeout: float) -> None:
        try:
            timeout = float(timeout)
        except (TypeError, ValueError):
            return
        if not (0.2 <= timeout <= 60.0):
            return
        with self._lock:
            if self.settings.get("discovery_timeout") != timeout:
                self.settings["discovery_timeout"] = timeout
                save_settings(self.settings)
                LOG.info("Discovery timeout set to %.2fs", timeout)
        self._wake.set()

    def set_discovery_retry_interval(self, interval: float) -> None:
        try:
            interval = float(interval)
        except (TypeError, ValueError):
            return
        if not (1.0 <= interval <= 3600.0):
            return
        with self._lock:
            if self.settings.get("discovery_retry_interval") != interval:
                self.settings["discovery_retry_interval"] = interval
                save_settings(self.settings)
                LOG.info("Discovery retry interval set to %.2fs", interval)
        self._wake.set()

    def set_manual_renderer_url(self, url: str) -> None:
        url = url.strip()
        with self._lock:
            changed = self.settings.get("manual_renderer_url") != url
            if url and (self.settings.get("discovery_method") != "manual"
                        or self.settings.get("renderer_udn")):
                changed = True
            if changed:
                self.settings["manual_renderer_url"] = url
                if url:
                    self.settings["discovery_method"] = "manual"
                    # Explicit URL entry is a new user selection.
                    self.settings["renderer_location"] = url
                    self.settings["renderer_udn"] = None
                elif self.settings.get("discovery_method") == "manual":
                    self.settings["discovery_method"] = "ssdp"
                save_settings(self.settings)
                self._reset_renderer = True
                LOG.info("Manual renderer URL set to %r", url)
        self._wake.set()

    def add_remembered_renderer(self, renderer: core.Renderer) -> None:
        self._remember_renderer(renderer)
        with self._lock:
            self.settings["renderer_location"] = renderer.location
            self.settings["renderer_udn"] = renderer.udn or None
            if self.settings.get("discovery_method") == "manual":
                # In manual mode the discovery URL is the only one used, so
                # keep it in sync with the renderer the user just selected.
                self.settings["manual_renderer_url"] = renderer.location
            save_settings(self.settings)
            self._pending_renderer_location = renderer.location
            self._pending_renderer_udn = renderer.udn or None
        self._wake.set()

    def clear_remembered_renderers(self) -> None:
        with self._lock:
            if self.settings.get("remembered_renderers"):
                self.settings["remembered_renderers"] = []
                save_settings(self.settings)
                LOG.info("Remembered renderers cleared")
        self._wake.set()

    def _remember_renderer(self, renderer: core.Renderer) -> None:
        entry = renderer_to_dict(renderer)
        with self._lock:
            items = list(self.settings.get("remembered_renderers") or [])
            updated = []
            replaced = False
            for old in items:
                if not isinstance(old, dict):
                    continue
                old_udn = str(old.get("udn") or "")
                if renderer.udn and old_udn:
                    # Several embedded renderers can share one description
                    # location; the UDN is the device identity.
                    same = old_udn == renderer.udn
                else:
                    same = (
                        old.get("location") == renderer.location
                        and old_udn == renderer.udn
                    )
                if same:
                    if not replaced:
                        updated.append(entry)
                        replaced = True
                else:
                    updated.append(old)
            if not replaced:
                updated.append(entry)
            updated = updated[-32:]
            if updated != items:
                self.settings["remembered_renderers"] = updated
                save_settings(self.settings)

    def _remembered_renderers(self) -> List[core.Renderer]:
        with self._lock:
            raw = list(self.settings.get("remembered_renderers") or [])
        result: List[core.Renderer] = []
        for item in raw:
            parsed = renderer_from_dict(item)
            if parsed is not None:
                result.append(parsed)
        return result

    def _discovery_timeout_value(self) -> float:
        try:
            return float(self.settings.get("discovery_timeout", 1.5))
        except (TypeError, ValueError):
            return 1.5

    def _discovery_retry_value(self) -> float:
        try:
            return float(self.settings.get("discovery_retry_interval", 5.0))
        except (TypeError, ValueError):
            return 5.0

    def set_notifications(self, enabled: bool) -> None:
        with self._lock:
            if self.settings.get("notifications") != enabled:
                self.settings["notifications"] = enabled
                save_settings(self.settings)
                LOG.info("Desktop notifications: %s", enabled)
        self._wake.set()

    def set_restore_default_sink_on_quit(self, enabled: bool) -> None:
        with self._lock:
            if self.settings.get("restore_default_sink_on_quit") != enabled:
                self.settings["restore_default_sink_on_quit"] = enabled
                save_settings(self.settings)
                LOG.info("Restore previous output on quit: %s", enabled)
        self._wake.set()

    def set_log_file_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        changed = False
        with self._lock:
            if self.settings.get("log_file_enabled") != enabled:
                self.settings["log_file_enabled"] = enabled
                save_settings(self.settings)
                changed = True
        if changed:
            if enabled:
                set_file_logging(True)
                LOG.info("Log file enabled")
            else:
                LOG.info("Log file disabled")
                set_file_logging(False)
        self._wake.set()

    def set_startup_delay(self, delay: float) -> None:
        try:
            delay = float(delay)
        except (TypeError, ValueError):
            return
        if not (0.0 <= delay <= 120.0):
            return
        with self._lock:
            if self.settings.get("startup_delay") != delay:
                self.settings["startup_delay"] = delay
                save_settings(self.settings)
                LOG.info("Startup delay set to %.1fs", delay)
        self._wake.set()

    def remember_cast_dir(self, folder: str) -> None:
        with self._lock:
            if self.settings.get("last_cast_dir") != folder:
                self.settings["last_cast_dir"] = folder
                save_settings(self.settings)

    def request_manual_files(self, paths: List[str]) -> None:
        paths = [p for p in paths if p]
        if not paths:
            return
        with self._lock:
            self._pending_manual = paths
            self._cancel_manual_request = False
        self._wake.set()

    def toggle_cast_pause(self) -> None:
        with self._lock:
            if self.manual_active or self.manual_pending is not None:
                self._manual_pause_toggle = True
            else:
                self._cast_pause_toggle = True
        self._wake.set()

    def cast_next(self) -> None:
        with self._lock:
            if self.manual_active:
                self._manual_next_request = True
            else:
                self._cast_next_request = True
        self._wake.set()

    def cast_previous(self) -> None:
        with self._lock:
            if self.manual_active:
                self._manual_prev_request = True
            else:
                self._cast_prev_request = True
        self._wake.set()

    def stop_cast(self) -> None:
        with self._lock:
            if self.manual_active or self.manual_pending is not None:
                self._cancel_manual_request = True
            else:
                self._cast_stop_request = True
        self._wake.set()

    def start_cast(self) -> None:
        with self._lock:
            self._cast_start_request = True
        self._wake.set()

    def rediscover(self) -> None:
        with self._lock:
            self._rediscover = True
        self._wake.set()

    def select_renderer(self, location: str, udn: Optional[str] = None) -> None:
        selected_udn = (udn or "").strip() or None
        with self._lock:
            changed = False
            if selected_udn is not None:
                if (self.settings.get("renderer_location") != location
                        or self.settings.get("renderer_udn") != selected_udn):
                    self.settings["renderer_location"] = location
                    self.settings["renderer_udn"] = selected_udn
                    changed = True
                    LOG.info("Renderer selected: %s (%s)", location, selected_udn)
            elif self.settings.get("renderer_location") != location or any(
                r.location == location and r.udn != self.settings.get("renderer_udn")
                for r in self.renderers
            ):
                self.settings["renderer_location"] = location
                self.settings["renderer_udn"] = None
                changed = True
                LOG.info("Renderer selected: %s", location)
            if (self.settings.get("discovery_method") == "manual"
                    and self.settings.get("manual_renderer_url") != location):
                self.settings["manual_renderer_url"] = location
                changed = True
            if changed:
                save_settings(self.settings)
            self._pending_renderer_location = location
            self._pending_renderer_udn = selected_udn
        self._wake.set()

    # ── renderer access ──────────────────────────────────────────────────

    def _choose_renderer(self, renderers: List[core.Renderer]) -> Optional[core.Renderer]:
        with self._lock:
            location = self.settings.get("renderer_location")
            udn = self.settings.get("renderer_udn")
            method = self.settings.get("discovery_method", "ssdp")
        if location or udn:
            # Remembered descriptions are menu entries, not proof that a
            # device is online. Only choose freshly fetched descriptions.
            if udn:
                # A DHCP address can be reused by a different renderer.
                return next((r for r in renderers if r.udn == udn), None)
            return next((r for r in renderers if r.location == location), None)
        if method == "cached_first":
            cached = core._load_cached_location()
            if cached:
                for renderer in renderers:
                    if renderer.location == cached:
                        return renderer
        preferred = [r for r in renderers if "bitperfect" in r.friendly_name.lower()]
        return (preferred or renderers)[0] if renderers else None

    @staticmethod
    def _dedupe_renderers(renderers: List[core.Renderer]) -> List[core.Renderer]:
        unique: List[core.Renderer] = []
        seen = set()
        for renderer in renderers:
            key = renderer.udn or renderer.location
            if key in seen:
                continue
            seen.add(key)
            unique.append(renderer)
        unique.sort(key=lambda r: r.friendly_name.lower())
        return unique

    def _log_renderer_error(self, message: str, warning: bool = True) -> None:
        if message == self._last_renderer_error:
            return
        self._last_renderer_error = message
        if warning:
            LOG.warning("Renderer discovery: %s", message)
        else:
            LOG.info("Renderer discovery: %s", message)

    def _fetch_explicit_renderer(
        self, location: Optional[str], udn: Optional[str], timeout: float
    ) -> Optional[core.Renderer]:
        remembered = self._remembered_renderers()
        candidates: List[str] = []
        if location:
            candidates.append(location)
        if udn:
            for renderer in remembered:
                if renderer.udn == udn and renderer.location not in candidates:
                    candidates.append(renderer.location)
        for url in candidates:
            try:
                if udn:
                    renderer = core.fetch_renderer(
                        url, timeout=max(2.0, timeout), udn=udn
                    )
                else:
                    renderer = core.fetch_renderer(url, timeout=max(2.0, timeout))
                if udn and renderer.udn != udn:
                    LOG.warning("Selected renderer identity mismatch at %s; ignoring", url)
                    continue
                self._remember_renderer(renderer)
                return renderer
            except Exception as exc:
                LOG.debug("Direct fetch of %s failed: %s", url, exc)
        return None

    def _get_renderer(self) -> Optional[core.Renderer]:
        if self.renderer is not None:
            return self.renderer
        now = time.monotonic()
        if now - self.renderer_last_try < self._discovery_retry_value():
            return None
        self.renderer_last_try = now
        timeout = self._discovery_timeout_value()
        fetch_timeout = max(2.0, timeout)
        with self._lock:
            method = self.settings.get("discovery_method", "ssdp")
            manual_url = str(self.settings.get("manual_renderer_url") or "").strip()
            location = self.settings.get("renderer_location")
            udn = self.settings.get("renderer_udn")
        self.searching = True
        self._publish()
        renderers: List[core.Renderer] = []
        chosen: Optional[core.Renderer] = None
        try:
            if method == "manual":
                if not manual_url:
                    raise RuntimeError("manual renderer URL is not configured")
                if location == manual_url and udn:
                    renderer = core.fetch_renderer(
                        manual_url, timeout=fetch_timeout, udn=udn
                    )
                else:
                    renderer = core.fetch_renderer(manual_url, timeout=fetch_timeout)
                renderers = [renderer]
                if location == manual_url and udn and renderer.udn != udn:
                    raise RuntimeError("manual renderer identity changed; reselect the device")
                self._remember_renderer(renderer)
                with self._lock:
                    if (self.settings.get("renderer_location") != renderer.location
                            or self.settings.get("renderer_udn") != (renderer.udn or None)):
                        self.settings["renderer_location"] = renderer.location
                        self.settings["renderer_udn"] = renderer.udn or None
                        save_settings(self.settings)
                chosen = renderer
            elif method == "cached_first" and not (location or udn):
                cached = core._load_cached_location()
                if cached:
                    try:
                        renderer = core.fetch_renderer(cached, timeout=fetch_timeout)
                        renderers = [renderer]
                        self._remember_renderer(renderer)
                        chosen = renderer
                    except Exception as exc:
                        LOG.debug("Cached renderer %s unavailable: %s", cached, exc)
                if chosen is None:
                    renderers = core.discover_renderers(
                        timeout=timeout, fetch_timeout=fetch_timeout
                    )
                    for renderer in renderers:
                        self._remember_renderer(renderer)
                    chosen = self._choose_renderer(renderers)
            else:
                try:
                    renderers = core.discover_renderers(
                        timeout=timeout, fetch_timeout=fetch_timeout
                    )
                except Exception:
                    if not (location or udn):
                        raise
                    # No SSDP replies must not bypass direct-URL recovery.
                    LOG.debug("SSDP failed; trying the selected URL", exc_info=True)
                for renderer in renderers:
                    self._remember_renderer(renderer)
                chosen = self._choose_renderer(renderers)
                if chosen is None and (location or udn):
                    # The selected/remembered renderer was not found by SSDP
                    # (or has moved); try fetching its description URL directly.
                    direct = self._fetch_explicit_renderer(location, udn, timeout)
                    if direct is not None:
                        renderers.append(direct)
                        chosen = direct
        except Exception as exc:
            message = str(exc)
            if message != self._last_renderer_error:
                LOG.warning("Renderer discovery failed: %s", message)
                self._last_renderer_error = message
            self.searching = False
            self.renderers = []
            self.renderer = None
            return None
        self.searching = False
        self.renderers = self._dedupe_renderers(renderers)
        LOG.info("Discovered renderers: %s", [
            f"{r.friendly_name} ({r.location})" for r in self.renderers
        ])
        if chosen is None:
            self._log_renderer_error("selected renderer not found")
            self.renderer = None
            return None
        self._last_renderer_error = ""
        previous = self.renderer
        self.renderer = chosen
        if previous is None or (previous.udn or previous.location) != (chosen.udn or chosen.location):
            self._renderer_failure_since = None
            self._notify("Renderer connected", chosen.friendly_name)
        core._save_cached_location(chosen.location)
        with self._lock:
            # Persist a moved device's new address only if the selection has
            # not changed while discovery was in flight.
            if (location or udn) and (
                self.settings.get("renderer_location"), self.settings.get("renderer_udn")
            ) == (location, udn):
                if (location, udn) != (chosen.location, chosen.udn or None):
                    self.settings["renderer_location"] = chosen.location
                    self.settings["renderer_udn"] = chosen.udn or None
                    save_settings(self.settings)
        LOG.info('Renderer: "%s" at %s', chosen.friendly_name, chosen.location)
        return self.renderer

    def _drop_renderer(self, reason: str) -> None:
        if self.renderer is not None:
            LOG.warning("Renderer connection lost: %s", reason)
            self._notify("Renderer disconnected", self.renderer.friendly_name)
        else:
            LOG.debug("Renderer error: %s", reason)
        self.renderer = None
        self.renderer_last_try = time.monotonic()
        self._renderer_failure_since = None
        # A different renderer may support SetNext even if this one
        # did not; re-probe gapless on the next session.
        self.manual_next_unsupported = False

    def _handle_renderer_error(self, exc: Exception) -> None:
        now = time.monotonic()
        if self._renderer_failure_since is None:
            self._renderer_failure_since = now
        if now - self._renderer_failure_since < self.RENDERER_FAILURE_GRACE_SECONDS:
            LOG.warning("Renderer operation failed (%s); retrying", exc)
            self._set_ui("Renderer busy — retrying…", self.status_detail)
            return
        LOG.warning("Renderer operation failed: %s", exc)
        self._renderer_failure_since = None
        self._abort_casts()
        self._drop_renderer(str(exc))
        self._set_ui("Renderer unavailable — retrying…")

    def _call(self, renderer: core.Renderer, action: str, args: dict, timeout: float = 5.0) -> str:
        return core.soap_call(
            renderer.avtransport_control, renderer.avtransport_type,
            action, args, timeout=timeout,
        )

    def _state_and_uri(self, renderer: core.Renderer) -> Tuple[str, str]:
        import html

        info = self._call(renderer, "GetTransportInfo", {"InstanceID": "0"})
        media = self._call(renderer, "GetMediaInfo", {"InstanceID": "0"})
        state_match = re.search(r"<CurrentTransportState>([^<]*)</CurrentTransportState>", info)
        uri_match = re.search(r"<CurrentURI>([^<]*)</CurrentURI>", media)
        state = state_match.group(1) if state_match else "UNKNOWN"
        state = core.normalize_transport_state(state)
        uri = html.unescape(uri_match.group(1)) if uri_match else ""
        return state, uri

    def _renderer_external_playback(
        self, renderer: core.Renderer,
        state: Optional[str] = None, uri: Optional[str] = None,
    ) -> bool:
        """True when the renderer is playing content we did not cast.

        Loading a local file (or another controller's cast) directly on the
        player changes CurrentURI away from our cast. Yielding instead of
        restoring keeps the user's local playback from being interrupted."""
        if state is None or uri is None:
            state, uri = self._state_and_uri(renderer)
        if state not in ("PLAYING", "PAUSED_PLAYBACK") or not uri:
            return False
        own = {
            url for url in (self.manual_url, self.mpris_url, self.compat_url)
            if url
        }
        if self.manual_next and self.manual_next.get("url"):
            own.add(self.manual_next["url"])
        return uri not in own

    def _ensure_volume(self, renderer: core.Renderer) -> None:
        core.apply_renderer_volume_policy(
            renderer, force_unity_gain=self.settings.get("force_unity_gain") is True
        )

    def _try_seek(self, renderer: core.Renderer, position_us: int) -> None:
        try:
            self._call(renderer, "Seek", {
                "InstanceID": "0",
                "Unit": "REL_TIME",
                "Target": format_seek_target(max(0, int(position_us)) // 1000),
            })
        except Exception as exc:
            LOG.debug("Seek ignored: %s", exc)

    @staticmethod
    def _didl(url: str, mime: str, metadata: dict) -> str:
        return direct.didl_lite(
            url, mime,
            str(metadata.get("title") or ""),
            str(metadata.get("artist") or ""),
            str(metadata.get("album") or ""),
            int(int(metadata.get("length_us") or 0) // 1000),
        )

    # ── MPRIS parsing ────────────────────────────────────────────────────

    @staticmethod
    def _parse_player(player: dict) -> Optional[dict]:
        meta = player.get("meta") or {}
        raw_url = str(meta.get("xesam:url") or "")
        if not raw_url:
            raw_url = resolve_missing_mpris_url(player, meta)
        normalized = normalize_track_url(raw_url)
        artist_value = meta.get("xesam:artist")
        if isinstance(artist_value, list):
            artist = ", ".join(str(x) for x in artist_value if str(x))
        else:
            artist = str(artist_value or "")
        volume = known_mpris_volume(player.get("volume"))
        info = {
            "bus": player["bus"],
            "suffix": player["suffix"],
            "identity": player["identity"],
            "status": player["status"],
            "position_us": int(player.get("position_us") or 0),
            "volume": volume,
            "can_next": bool(player.get("can_next")),
            "can_previous": bool(player.get("can_previous")),
            "metadata": {
                "title": str(meta.get("xesam:title") or ""),
                "artist": artist,
                "album": str(meta.get("xesam:album") or ""),
                "length_us": int(meta.get("mpris:length") or 0),
            },
            "trackid": str(meta.get("mpris:trackid") or ""),
            "normalized": normalized,
        }
        try:
            info["track_number"] = max(0, int(meta.get("xesam:trackNumber") or 0))
        except (TypeError, ValueError):
            info["track_number"] = 0
        if normalized is not None:
            kind, source = normalized
            if kind == "url":
                info["kind"] = "url"
                info["source"] = source
                info["key"] = f"url:{source}"
            else:
                info["kind"] = "file"
                info["source"] = source
                info["key"] = f"file:{info['trackid']}|{source}"
        return info

    @staticmethod
    def _preferred_rank(suffix: str) -> int:
        try:
            return PREFERRED_PLAYERS.index(suffix.lower())
        except ValueError:
            return len(PREFERRED_PLAYERS)

    def _select_mpris(self, infos: List[dict]) -> Tuple[Optional[dict], Optional[str]]:
        playing = [
            p for p in infos
            if p.get("status") == "Playing" and p.get("normalized") is not None
        ]
        if playing:
            playing.sort(key=lambda p: (self._preferred_rank(p["suffix"]), p["suffix"]))
            return playing[0], "playing"
        if self.mpris_player_bus:
            for p in infos:
                if p["bus"] == self.mpris_player_bus and p.get("status") == "Paused" and p.get("normalized") is not None:
                    return p, "paused"
        return None, None

    # ── MPRIS casting ────────────────────────────────────────────────────

    @staticmethod
    def _mpris_names(players: List[dict]) -> Set[str]:
        names: Set[str] = set()
        for player in players:
            for candidate in (player.get("suffix"), player.get("identity")):
                name = str(candidate or "").strip().lower()
                if name:
                    names.add(name)
                    names.add(PulseOutputs._norm_app(name))
        names.discard("")
        return names

    def _local_output_sink(self, sink_indices: Dict[str, int]) -> Optional[str]:
        preferred = self.settings.get("previous_default_sink")
        if (isinstance(preferred, str)
                and preferred not in (COMPAT_SINK, SILENT_SINK)
                and preferred in sink_indices):
            return preferred
        local = self.pulse.local_sink(None)
        return local if isinstance(local, str) else None

    @staticmethod
    def _mpris_has_pulse_input(info: dict, sink_inputs: List[dict]) -> bool:
        names = set()
        for candidate in (info.get("suffix"), info.get("identity")):
            text = str(candidate or "").strip().lower()
            if text:
                names.add(PulseOutputs._norm_app(text))
        names.discard("")
        if not names:
            return False
        return any(
            PulseOutputs._norm_app(str(inp.get("app") or "")) in names
            for inp in (sink_inputs or [])
        )

    def _restore_mpris_local_mute(self) -> None:
        bus = self.mpris_muted_bus
        volume = self.mpris_muted_volume
        self.mpris_muted_bus = None
        self.mpris_muted_volume = None
        if bus and volume is not None and self.monitor is not None:
            if self.monitor.set_volume(bus, volume):
                LOG.info("Restored local MPRIS volume for %s -> %.2f", bus, volume)

    def _mute_mpris_local_output(self, info: dict) -> None:
        bus = info.get("bus")
        if not bus or self.mpris_muted_bus == bus:
            return
        self._restore_mpris_local_mute()
        volume = known_mpris_volume(info.get("volume"))
        # Never take ownership of a mute we did not create. If the volume
        # is unknown, leave it alone rather than guess a restoration level.
        if volume is None or volume == 0.0:
            return
        if self.monitor is not None and self.monitor.set_volume(bus, 0.0):
            self.mpris_muted_bus = bus
            self.mpris_muted_volume = volume
            LOG.info(
                "Muted local MPRIS output for %s while casting directly",
                info.get("identity") or info.get("suffix") or bus,
            )

    def _release_mpris(self, renderer: Optional[core.Renderer], stop: bool) -> None:
        self._restore_mpris_local_mute()
        if stop and renderer is not None and self.mpris_key is not None:
            try:
                self._call(renderer, "Stop", {"InstanceID": "0"}, timeout=2.0)
            except Exception:
                pass
        if self.mpris_server is not None:
            try:
                self.mpris_server.shutdown()
            except Exception:
                pass
        if self.mpris_key is not None:
            LOG.info("Released MPRIS cast %s", self.mpris_key)
        self.mpris_key = None
        self.mpris_url = None
        self.mpris_mime = None
        self.mpris_kind = None
        self.mpris_source = None
        self.mpris_cue = None
        self.mpris_resource_duration_us = 0
        self.mpris_meta_key = None
        self.mpris_server = None
        self.mpris_seekable = False
        self.mpris_grace_until = 0.0
        self.mpris_pending_seek_us = 0
        self.mpris_seek_attempts = 0
        self.mpris_paused_by_source = False
        self.mpris_hist = None
        self.mpris_seen_active = False
        self.mpris_paused_by_renderer = False
        self._mpris_cue_resync_pending = False
        self._mpris_cue_resync_attempts = 0
        self._mpris_renderer_metadata_dirty = False
        self._mpris_audio_properties = {}

    def _mpris_seek_target_us(self, position_us: int) -> int:
        start_ms = int((self.mpris_cue or {}).get("start_ms") or 0)
        return max(0, int(position_us)) + start_ms * 1000

    def _mpris_needs_seek(self, position_us: int) -> bool:
        cue_start_ms = int((self.mpris_cue or {}).get("start_ms") or 0)
        return position_us > 1_000_000 or cue_start_ms > 0

    @staticmethod
    def _mpris_didl_metadata(metadata: dict, resource_duration_us: int) -> dict:
        if resource_duration_us <= 0:
            return metadata
        result = dict(metadata)
        result["length_us"] = int(resource_duration_us)
        return result

    def _mpris_start(self, renderer: core.Renderer, info: dict, position_us: int) -> None:
        kind = info["kind"]
        source = info["source"]
        metadata = info["metadata"]
        server: Optional[Union[direct.FileServer, direct.StreamRelayServer]] = None
        file_meta: Optional[dict] = None
        cue: Optional[dict] = None
        resource_duration_us = 0
        resolved_source = str(source)
        source_url = str(source)
        if kind == "file":
            path = Path(source)
            if not path.is_file():
                raise RuntimeError(f"not a file: {path}")
            resolved_source = str(path.resolve())
            mime = direct.mime_for(path)
            file_meta = direct.probe_metadata(path)
            resource_duration_us = max(
                0, int(file_meta.get("duration_ms") or 0)
            ) * 1000
            cue = find_cue_track(
                path, metadata, int(info.get("track_number") or 0),
                int(file_meta.get("duration_ms") or 0),
            )
            server = direct.FileServer(path, mime, 0)
            server.start()
            remote_host = urllib.parse.urlsplit(renderer.location).hostname or "127.0.0.1"
            ip = core.local_ip_for(remote_host)
            url = f"http://{ip}:{server.port}{server.track_path}"
        else:
            source_url = str(source)
            audio_props = self._url_audio_properties(source_url)
            mime = direct.mime_for_stream(source_url, audio_props)
            server, url = self._start_url_relay(renderer, source_url, mime)
        cue_start_ms = int((cue or {}).get("start_ms") or 0)
        seek_target_us = max(0, int(position_us)) + cue_start_ms * 1000
        needs_seek = (
            kind == "file"
            and server is not None
            and (position_us > 1_000_000 or cue_start_ms > 0)
        )
        didl_metadata = self._mpris_didl_metadata(metadata, resource_duration_us)
        try:
            self._ensure_volume(renderer)
            self._call(renderer, "SetAVTransportURI", {
                "InstanceID": "0",
                "CurrentURI": url,
                "CurrentURIMetaData": self._didl(url, mime, didl_metadata),
            }, timeout=core.RENDERER_START_TIMEOUT)
            self._call(renderer, "Play", {"InstanceID": "0", "Speed": "1"},
                       timeout=core.RENDERER_START_TIMEOUT)
            self.mpris_grace_until = time.monotonic() + 2.5
            if needs_seek:
                self._try_seek(renderer, seek_target_us)
        except Exception:
            if server is not None:
                server.shutdown()
            raise

        old_server = self.mpris_server
        self.mpris_key = info["key"]
        self.mpris_url = url
        self.mpris_mime = mime
        self.mpris_kind = kind
        self.mpris_source = resolved_source if kind == "file" else source_url
        self.mpris_cue = cue
        self.mpris_resource_duration_us = resource_duration_us if kind == "file" else 0
        self.mpris_meta_key = (
            metadata.get("title"), metadata.get("artist"),
            metadata.get("album"), metadata.get("length_us"),
        )
        self.mpris_server = server
        self.mpris_seekable = kind == "file" and server is not None
        self.mpris_pending_seek_us = seek_target_us if needs_seek else 0
        self.mpris_seek_attempts = 0
        self.mpris_paused_by_source = False
        self.mpris_paused_by_renderer = False
        self.mpris_player_bus = info["bus"]
        self.mpris_seen_active = False
        self._mpris_cue_resync_pending = False
        self._mpris_cue_resync_attempts = 0
        self._mpris_renderer_metadata_dirty = False
        if kind == "file":
            self._mpris_audio_properties = direct.audio_properties(file_meta or {})
        else:
            self._mpris_audio_properties = audio_props
        if old_server is not None:
            old_server.shutdown()
        if cue is not None:
            LOG.info(
                "Bit-perfect cast: %s (CUE offset %dms) (%s) -> %s",
                metadata.get("title") or url, cue["start_ms"],
                info.get("identity"), url,
            )
        else:
            LOG.info("Bit-perfect cast: %s (%s) -> %s",
                     metadata.get("title") or url, info.get("identity"), url)

    @staticmethod
    def _is_lg_renderer(renderer: core.Renderer) -> bool:
        name = (renderer.friendly_name or "").lower()
        return bool(re.search(r"\blg\b", name)) or "webos" in name or "web0s" in name

    def _start_url_relay(
        self, renderer: core.Renderer, url: str, mime: str
    ) -> Tuple[Optional[direct.StreamRelayServer], str]:
        """Relay remote streams over LAN HTTP when the renderer needs it.

        Older renderers may not trust the station's root CA. Fetching the
        original stream bytes here (the PC trusts the CA) and serving them
        over plain HTTP keeps the stream bit-identical without touching the
        renderer's TLS trust store. LG webOS renderers also require bounded
        Range-capable HTTP responses even for plain HTTP radio streams, so
        relay those too; plain HTTP streams stay direct for other renderers.
        """
        scheme = urllib.parse.urlsplit(url).scheme.lower()
        if scheme != "https" and not (
            scheme == "http" and self._is_lg_renderer(renderer)
        ):
            return None, url
        server = direct.StreamRelayServer(url, mime, 0)
        try:
            server.start()
            remote_host = urllib.parse.urlsplit(renderer.location).hostname or "127.0.0.1"
            ip = core.local_ip_for(remote_host)
            local_url = f"http://{ip}:{server.port}{server.stream_path}"
            LOG.info("Relaying HTTPS stream %s -> %s", url, local_url)
            return server, local_url
        except Exception:
            server.shutdown()
            raise

    def _url_audio_properties(self, url: str) -> Dict[str, object]:
        cached = self._stream_properties_cache.get(url)
        if cached is not None:
            return dict(cached)
        properties = direct.audio_properties(direct.probe_stream_metadata(url))
        if properties:
            if len(self._stream_properties_cache) >= 64:
                self._stream_properties_cache.clear()
            self._stream_properties_cache[url] = dict(properties)
        return dict(properties)

    def _mpris_restore(self, renderer: core.Renderer, metadata: dict, position_us: int) -> None:
        url = self.mpris_url
        if url is None:
            return
        self._ensure_volume(renderer)
        self._call(renderer, "SetAVTransportURI", {
            "InstanceID": "0",
            "CurrentURI": url,
            "CurrentURIMetaData": self._didl(
                url, self.mpris_mime or "audio/mpeg",
                self._mpris_didl_metadata(metadata, self.mpris_resource_duration_us),
            ),
        }, timeout=core.RENDERER_START_TIMEOUT)
        self._call(renderer, "Play", {"InstanceID": "0", "Speed": "1"},
                   timeout=core.RENDERER_START_TIMEOUT)
        self.mpris_grace_until = time.monotonic() + 2.5
        needs_seek = self.mpris_seekable and self._mpris_needs_seek(position_us)
        if needs_seek:
            target_us = self._mpris_seek_target_us(position_us)
            self._try_seek(renderer, target_us)
            self.mpris_pending_seek_us = target_us
        else:
            self.mpris_pending_seek_us = 0
        self.mpris_seek_attempts = 0
        self.mpris_paused_by_source = False
        self.mpris_paused_by_renderer = False
        self._mpris_cue_resync_pending = False
        self._mpris_cue_resync_attempts = 0
        self._mpris_renderer_metadata_dirty = False

    def _mpris_verify_pending_seek(self, renderer: core.Renderer, position_us: int) -> None:
        """Retry/verify the initial seek once the renderer is playing.

        UPnP renderers often ignore a Seek sent immediately after
        SetAVTransportURI/Play while still TRANSITIONING; the next polled
        PLAYING state is the first reliable point to seek. Query the
        renderer position once enough to avoid repeated seeks."""
        if self.mpris_pending_seek_us <= 0 or not self.mpris_seekable:
            return
        expected_us = self._mpris_seek_target_us(position_us)
        expected_ms = expected_us // 1000
        current_ms: Optional[int] = None
        try:
            position_xml = self._call(renderer, "GetPositionInfo", {"InstanceID": "0"})
            match = re.search(r"<RelTime>([^<]*)</RelTime>", position_xml)
            if match:
                current_ms = self._position_ms(match.group(1))
        except Exception as exc:
            LOG.debug("Pending seek position query failed: %s", exc)
        if current_ms is not None and abs(current_ms - expected_ms) <= 3000:
            self.mpris_pending_seek_us = 0
            self.mpris_seek_attempts = 0
            return
        if self.mpris_seek_attempts >= 4:
            LOG.debug(
                "Pending MPRIS seek not confirmed (renderer=%sms target=%dms)",
                current_ms, expected_ms,
            )
            self.mpris_pending_seek_us = 0
            self.mpris_seek_attempts = 0
            return
        self.mpris_seek_attempts += 1
        LOG.info(
            "Applying deferred MPRIS seek: renderer=%sms target=%dms (attempt %d)",
            current_ms, expected_ms, self.mpris_seek_attempts,
        )
        self._try_seek(renderer, expected_us)

    def _mpris_ensure_playing(self, renderer: core.Renderer, info: dict, meta_key: tuple, position_us: int) -> bool:
        metadata = info["metadata"]
        state, uri = self._state_and_uri(renderer)
        now = time.monotonic()
        if self._renderer_external_playback(renderer, state, uri):
            LOG.info("Renderer switched to external playback; releasing MPRIS cast %s", info.get("key"))
            self.mpris_suppressed_key = info.get("key") or self.mpris_key
            self._release_mpris(renderer, stop=False)
            return True
        if state in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"):
            self.mpris_seen_active = True
        if state in ("STOPPED", "NO_MEDIA_PRESENT"):
            if now < self.mpris_grace_until and not self.mpris_seen_active:
                return
            LOG.info("Renderer playback stopped; releasing MPRIS cast %s", info.get("key"))
            self.mpris_suppressed_key = info.get("key") or self.mpris_key
            self._release_mpris(renderer, stop=False)
            return
        if ((meta_key != self.mpris_meta_key
             or self._mpris_renderer_metadata_dirty)
                and self.mpris_url is not None):
            try:
                self._call(renderer, "SetNextAVTransportURI", {
                    "InstanceID": "0",
                    "NextURI": self.mpris_url,
                    "NextURIMetaData": self._didl(
                        self.mpris_url, self.mpris_mime or "audio/mpeg",
                        self._mpris_didl_metadata(
                            metadata, self.mpris_resource_duration_us
                        ),
                    ),
                })
                self.mpris_meta_key = meta_key
                self._mpris_renderer_metadata_dirty = False
            except Exception:
                pass
        if self.mpris_url is not None and uri != self.mpris_url and state not in ("TRANSITIONING",):
            self._mpris_restore(renderer, metadata, position_us)
            return
        if state in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"):
            if state in ("PLAYING", "TRANSITIONING"):
                self.mpris_paused_by_source = False
                self.mpris_paused_by_renderer = False
                if state == "PLAYING":
                    self._mpris_verify_pending_seek(renderer, position_us)
                    if self._mpris_cue_resync_pending:
                        self._mpris_resync_cue_position(renderer, position_us)
            elif state == "PAUSED_PLAYBACK" and self.mpris_paused_by_source:
                # The source itself was paused and is playing again; resume
                # the renderer we paused for it. A renderer-initiated pause
                # leaves this flag false and stays paused.
                self._call(renderer, "Play", {"InstanceID": "0", "Speed": "1"})
                self.mpris_grace_until = now + 2.5
                self.mpris_paused_by_source = False
                self.mpris_paused_by_renderer = False
                if self.mpris_seekable and self._mpris_needs_seek(position_us):
                    target_us = self._mpris_seek_target_us(position_us)
                    self._try_seek(renderer, target_us)
                    self.mpris_pending_seek_us = target_us
                    self.mpris_seek_attempts = 0
            elif state == "PAUSED_PLAYBACK":
                self.mpris_paused_by_renderer = True
            return
        if now < self.mpris_grace_until:
            return False
        if state == "UNKNOWN":
            self._mpris_restore(renderer, metadata, position_us)
        return False

    def _mpris_resync_cue_position(self, renderer: core.Renderer, position_us: int) -> None:
        """Re-align the renderer with the source at a CUE track boundary.

        The renderer can lag the source by its HTTP startup/buffer delay, so
        at a contiguous CUE boundary it may still be playing the previous
        track for a moment. Seek it to the current source position inside the
        new CUE track when the drift exceeds the tolerance.
        """
        if not self.mpris_cue or not self.mpris_url:
            self._mpris_cue_resync_pending = False
            return
        expected_us = self._mpris_seek_target_us(position_us)
        try:
            position_xml = self._call(
                renderer, "GetPositionInfo", {"InstanceID": "0"}, timeout=1.0
            )
        except Exception as exc:
            self._mpris_cue_resync_attempts += 1
            if self._mpris_cue_resync_attempts >= 3:
                self._mpris_cue_resync_pending = False
            LOG.debug("CUE resync position query failed: %s", exc)
            return
        match = re.search(r"<RelTime>([^<]*)</RelTime>", position_xml)
        current_ms = self._position_ms(match.group(1)) if match else None
        if current_ms is None:
            self._mpris_cue_resync_pending = False
            return
        drift_ms = current_ms - expected_us // 1000
        if abs(drift_ms) > self.MPRIS_CUE_SYNC_TOLERANCE_MS:
            LOG.info(
                "CUE track boundary drift %+dms — resyncing renderer", drift_ms
            )
            self._try_seek(renderer, expected_us)
            self.mpris_grace_until = time.monotonic() + 2.5
        self._mpris_cue_resync_pending = False
        self._mpris_cue_resync_attempts = 0

    def _mpris_ensure_paused(self, renderer: core.Renderer, info: dict, meta_key: tuple) -> bool:
        metadata = info["metadata"]
        self.mpris_paused_by_source = True
        self.mpris_paused_by_renderer = False
        state, uri = self._state_and_uri(renderer)
        now = time.monotonic()
        if self._renderer_external_playback(renderer, state, uri):
            LOG.info("Renderer switched to external playback; releasing paused MPRIS cast %s", info.get("key"))
            self.mpris_suppressed_key = info.get("key") or self.mpris_key
            self._release_mpris(renderer, stop=False)
            return True
        if state in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"):
            self.mpris_seen_active = True
        if state in ("STOPPED", "NO_MEDIA_PRESENT"):
            if now < self.mpris_grace_until and not self.mpris_seen_active:
                return False
            LOG.info("Renderer playback stopped; releasing paused MPRIS cast %s", info.get("key"))
            self.mpris_suppressed_key = info.get("key") or self.mpris_key
            self._release_mpris(renderer, stop=False)
            return False
        if meta_key != self.mpris_meta_key and self.mpris_url is not None:
            try:
                self._call(renderer, "SetNextAVTransportURI", {
                    "InstanceID": "0",
                    "NextURI": self.mpris_url,
                    "NextURIMetaData": self._didl(
                        self.mpris_url, self.mpris_mime or "audio/mpeg",
                        self._mpris_didl_metadata(
                            metadata, self.mpris_resource_duration_us
                        ),
                    ),
                })
                self.mpris_meta_key = meta_key
            except Exception:
                pass
        if state in ("PLAYING", "TRANSITIONING"):
            try:
                self._call(renderer, "Pause", {"InstanceID": "0"})
            except Exception:
                pass
        return False

    def _detect_mpris_seek(self, info: dict) -> Optional[int]:
        if not self.mpris_seekable or info.get("key") != self.mpris_key:
            return None
        now = time.monotonic()
        position = int(info.get("position_us") or 0)
        status = info.get("status")
        pending: Optional[int] = None
        hist = self.mpris_hist
        if hist and hist["key"] == info.get("key") and hist["status"] == status:
            expected = hist["pos"]
            if status == "Playing":
                expected += int((now - hist["mono"]) * 1_000_000)
            if abs(position - expected) > 3_000_000:
                pending = max(0, position)
        self.mpris_hist = {
            "key": info.get("key"),
            "status": status,
            "pos": position,
            "mono": now,
        }
        return pending

    def _mpris_continue_cue(self, info: dict, meta_key: tuple) -> bool:
        """Keep the current file playing when the MPRIS player advances to
        the next contiguous CUE-sheet track in the same image. The renderer
        already crossed the boundary inside the uninterrupted FLAC stream;
        only local metadata needs updating. Non-contiguous jumps still go
        through a fresh cast with an offset seek."""
        if self.mpris_kind != "file" or self.mpris_cue is None or self.mpris_url is None:
            return False
        if info.get("kind") != "file" or not self.mpris_source:
            return False
        source = info.get("source")
        if not source:
            return False
        try:
            path = Path(str(source))
            if str(path.resolve()) != self.mpris_source:
                return False
        except OSError:
            return False
        previous_end_ms = self.mpris_cue.get("end_ms")
        if previous_end_ms is None:
            return False
        file_meta = direct.probe_metadata(path)
        metadata = info.get("metadata") or {}
        cue = find_cue_track(
            path, metadata, int(info.get("track_number") or 0),
            int(file_meta.get("duration_ms") or 0),
        )
        if cue is None:
            return False
        if abs(int(cue.get("start_ms") or 0) - int(previous_end_ms)) > 1500:
            return False
        previous = self.mpris_cue
        self.mpris_key = info["key"]
        self.mpris_meta_key = meta_key
        self.mpris_cue = cue
        self.mpris_player_bus = info["bus"]
        self.mpris_pending_seek_us = 0
        self.mpris_seek_attempts = 0
        self.mpris_paused_by_source = False
        self._mpris_cue_resync_pending = True
        self._mpris_cue_resync_attempts = 0
        self._mpris_renderer_metadata_dirty = True
        self._mpris_audio_properties = direct.audio_properties(file_meta)
        LOG.info(
            "Gapless CUE transition: %s -> %s (same file, continuing without seek)",
            previous.get("title") or "", cue.get("title") or "",
        )
        return True

    def _handle_mpris(self, renderer: core.Renderer, info: dict, action_state: str) -> bool:
        if info is None or info.get("normalized") is None:
            return False
        if action_state == "playing" and info.get("key") == self.mpris_suppressed_key:
            return False
        meta_key = (
            info["metadata"].get("title"), info["metadata"].get("artist"),
            info["metadata"].get("album"), info["metadata"].get("length_us"),
        )
        position_us = info.get("position_us", 0)
        seek_pending = self._detect_mpris_seek(info)
        external = False
        if action_state == "playing":
            if info.get("_metadata_gap") and self.mpris_key == info["key"]:
                # Source metadata temporarily lost its URL between local
                # tracks; leave the active renderer file and mute alone.
                external = False
            elif self.mpris_key != info["key"]:
                if not self._mpris_continue_cue(info, meta_key):
                    if self._mpris_wait_for_current_tail(renderer):
                        # The source player advanced to the next local file
                        # slightly before the renderer finished the current
                        # one. Let the current file play out instead of
                        # cutting its tail and restoring local routing.
                        LOG.info(
                            "Deferring MPRIS track change until the current file ends"
                        )
                        self._mpris_deferred_transition = True
                    else:
                        # A new MPRIS key is an explicit source change (another
                        # file/track chosen on the PC), so it takes the renderer
                        # back from local playback. The previous cast already
                        # yielded when the renderer switched to local content.
                        self._mpris_start(renderer, info, position_us)
            else:
                external = bool(self._mpris_ensure_playing(
                    renderer, info, meta_key, position_us
                ))
            self.mpris_player_bus = info["bus"]
        elif action_state == "paused":
            if not (info.get("_metadata_gap") and self.mpris_key == info["key"]):
                if self.mpris_key == info["key"]:
                    external = bool(self._mpris_ensure_paused(renderer, info, meta_key))
        if seek_pending is not None and self.mpris_key == info["key"]:
            target_us = self._mpris_seek_target_us(seek_pending)
            self._try_seek(renderer, target_us)
            self.mpris_pending_seek_us = target_us
            self.mpris_seek_attempts = 0
        return external

    def _mpris_wait_for_current_tail(self, renderer: core.Renderer) -> bool:
        """True while the renderer is still playing the last seconds of our
        current local-file cast and the source already moved to the next file."""
        if (self.mpris_kind != "file" or not self.mpris_url
                or self.mpris_cue is not None):
            return False
        try:
            state, uri = self._state_and_uri(renderer)
            if state not in ("PLAYING", "TRANSITIONING") or uri != self.mpris_url:
                return False
            info = self._call(renderer, "GetPositionInfo", {"InstanceID": "0"}, timeout=1.0)
        except Exception:
            return False
        duration_match = re.search(r"<TrackDuration>([^<]*)</TrackDuration>", info)
        relative_match = re.search(r"<RelTime>([^<]*)</RelTime>", info)
        duration_ms = self._position_ms(duration_match.group(1)) if duration_match else None
        if not duration_ms and self.mpris_resource_duration_us > 0:
            duration_ms = self.mpris_resource_duration_us // 1000
        relative_ms = self._position_ms(relative_match.group(1)) if relative_match else None
        if not duration_ms or relative_ms is None:
            return False
        remaining_ms = duration_ms - relative_ms
        return 0 <= remaining_ms <= self.MPRIS_TAIL_GRACE_MS

    # ── External manual cast override (dlna_cast_file.py / fooyin Run) ───

    def _external_override_active(self, renderer: core.Renderer) -> bool:
        data = cast_state.read_override()
        if not data:
            return False
        mode = str(data.get("mode") or "")
        try:
            pid = int(data.get("pid") or 0)
        except (TypeError, ValueError):
            return False
        url = str(data.get("url") or "")
        try:
            age = time.time() - float(data.get("created") or 0)
        except (TypeError, ValueError):
            age = 0.0
        if mode == "file":
            if not cast_state.pid_alive(pid):
                cast_state.clear_override(pid)
                return False
            try:
                state, uri = self._state_and_uri(renderer)
            except Exception:
                return True  # Cannot establish ownership while offline.
            if age < 4.0 or not uri or uri == url:
                return True
            # A still-running CLI process no longer owns the renderer.
            cast_state.clear_override(pid)
            return False
        if mode == "url":
            try:
                state, uri = self._state_and_uri(renderer)
            except Exception:
                return age < 30.0
            if age < 4.0 and uri != url:
                return True
            if uri == url and state in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"):
                return True
            cast_state.clear_override()
            return False
        cast_state.clear_override()
        return False

    # ── Compatibility stream ─────────────────────────────────────────────

    def _release_compat(self, renderer: Optional[core.Renderer], stop: bool) -> None:
        if stop and renderer is not None and self.compat_active:
            try:
                self._call(renderer, "Stop", {"InstanceID": "0"}, timeout=2.0)
            except Exception:
                pass
        if self.compat_server is not None:
            try:
                self.compat_server.shutdown()
            except Exception:
                pass
        if self.compat_active:
            LOG.info("Released compatibility system-audio stream")
        self.compat_server = None
        self.compat_url = None
        self.compat_mime = "audio/ogg"
        self.compat_active = False
        self.compat_grace_until = 0.0
        self.compat_seen_active = False
        self.compat_paused = False

    def _compat_audio_properties(self) -> Dict[str, object]:
        codec = self.settings.get("compat_codec", "flac")
        props: Dict[str, object] = {
            "codec": "FLAC" if codec == "flac" else "Opus",
            "sample_rate": 48000,
        }
        if codec == "flac":
            props["bit_depth"] = 16
        else:
            bitrate = str(self.settings.get("compat_bitrate", "192k")).strip().lower()
            if bitrate.endswith("k"):
                bitrate = bitrate[:-1]
            try:
                kbps = int(bitrate)
            except ValueError:
                kbps = 0
            if kbps > 0:
                props["bitrate_kbps"] = kbps
        return props

    def _start_compat(self, renderer: core.Renderer) -> None:
        codec = self.settings.get("compat_codec", "flac")
        bitrate = self.settings.get("compat_bitrate", "192k")
        remote_host = urllib.parse.urlsplit(renderer.location).hostname
        if not remote_host:
            raise RuntimeError("renderer has no host")
        server = core.StreamServer(
            0, f"{COMPAT_SINK}.monitor", codec, bitrate, False, allowed_host=remote_host
        )
        server.start()
        try:
            ip = core.local_ip_for(remote_host)
            url = f"http://{ip}:{server.port}{server.stream_path}"
            self._ensure_volume(renderer)
            self._call(renderer, "SetAVTransportURI", {
                "InstanceID": "0",
                "CurrentURI": url,
                "CurrentURIMetaData": direct.didl_lite(
                    url, server.mime, "PC system audio", "Compatibility mode", "", 0
                ),
            }, timeout=core.RENDERER_START_TIMEOUT)
            self._call(renderer, "Play", {"InstanceID": "0", "Speed": "1"},
                       timeout=core.RENDERER_START_TIMEOUT)
        except Exception:
            server.shutdown()
            raise
        old = self.compat_server
        self.compat_server = server
        self.compat_url = url
        self.compat_mime = server.mime
        self.compat_active = True
        self.compat_grace_until = time.monotonic() + 2.5
        self.compat_seen_active = False
        self.compat_paused = False
        self.compat_stopped = False
        self.compat_suppressed = False
        self.compat_suppressed_signature = None
        if old is not None:
            old.shutdown()
        LOG.info("Compatibility stream started (%s %s): %s", codec, bitrate, url)

    def _handle_compat(self, renderer: core.Renderer) -> bool:
        if self.compat_suppressed:
            return False
        if not self.compat_active:
            if self._renderer_external_playback(renderer):
                LOG.info("Renderer playing external source; deferring compatibility stream")
                self.compat_suppressed = True
                self.compat_suppressed_signature = self.compat_inputs_signature
                return True
            self._start_compat(renderer)
            return False
        state, uri = self._state_and_uri(renderer)
        now = time.monotonic()
        if self.compat_url is None:
            return False
        if self._renderer_external_playback(renderer, state, uri):
            LOG.info("Renderer switched to external playback; releasing compatibility stream")
            self.compat_suppressed = True
            self.compat_suppressed_signature = self.compat_inputs_signature
            self._release_compat(renderer, stop=False)
            return True
        if state in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"):
            self.compat_seen_active = True
        if state in ("STOPPED", "NO_MEDIA_PRESENT"):
            if now < self.compat_grace_until and not self.compat_seen_active:
                return False
            LOG.info("Renderer playback stopped; releasing compatibility stream")
            self.compat_suppressed = True
            self.compat_suppressed_signature = self.compat_inputs_signature
            self._cast_restart_available = True
            self._release_compat(renderer, stop=False)
            return False
        if uri != self.compat_url and state not in ("TRANSITIONING",):
            self._compat_restore(renderer)
            return False
        if state in ("PLAYING", "TRANSITIONING"):
            self.compat_paused = False
            return False
        # A pause initiated on the renderer must be respected; restoring or
        # sending Play here would make the stream start playing again.
        if state == "PAUSED_PLAYBACK":
            self.compat_paused = True
            return False
        if now < self.compat_grace_until:
            return False
        if state == "UNKNOWN":
            self._compat_restore(renderer)
        return False

    def _compat_restore(self, renderer: core.Renderer) -> None:
        url = self.compat_url
        if url is None:
            return
        self._ensure_volume(renderer)
        self._call(renderer, "SetAVTransportURI", {
            "InstanceID": "0",
            "CurrentURI": url,
            "CurrentURIMetaData": direct.didl_lite(
                url, self.compat_mime or "audio/ogg",
                "PC system audio", "Compatibility mode", "", 0
            ),
        }, timeout=core.RENDERER_START_TIMEOUT)
        self._call(renderer, "Play", {"InstanceID": "0", "Speed": "1"},
                   timeout=core.RENDERER_START_TIMEOUT)
        self.compat_grace_until = time.monotonic() + 2.5
        self.compat_paused = False

    # ── Manual file cast ─────────────────────────────────────────────────

    def _release_manual(self, renderer: Optional[core.Renderer], stop: bool) -> None:
        if stop and renderer is not None and self.manual_active:
            try:
                self._call(renderer, "Stop", {"InstanceID": "0"}, timeout=2.0)
            except Exception:
                pass
        if self.manual_server is not None:
            try:
                self.manual_server.shutdown()
            except Exception:
                pass
        if renderer is not None:
            self._clear_manual_next(renderer)
        else:
            self._drop_manual_next()
        if self.manual_active:
            LOG.info("Released manual cast %s", self.manual_title)
        self.manual_active = False
        self.manual_url = None
        self.manual_server = None
        self.manual_title = ""
        self.manual_source = None
        self.manual_paused = False
        self.manual_seen_active = False
        self.manual_deadline = 0.0
        self.manual_cancel_requested = False
        self._manual_audio_properties = {}

    def _prepare_manual(self, renderer: core.Renderer, raw_path: str) -> dict:
        """Resolve a manual source and start its FileServer, without
        touching the renderer. Used for the current track and for the
        gapless next track, whose server must be alive before the
        boundary so the renderer can preload it."""
        normalized = direct.normalize_input(raw_path)
        if normalized is None:
            raise RuntimeError(f"unsupported source: {raw_path}")
        kind, value = normalized
        server = None
        audio_props: Dict[str, object] = {}
        if kind == "file":
            path = Path(value).resolve()
            if not path.is_file():
                raise RuntimeError(f"not a file: {path}")
            mime = direct.mime_for(path)
            meta = direct.probe_metadata(path)
            title = meta.get("title") or path.stem
            artist = meta.get("artist") or ""
            album = meta.get("album") or ""
            duration_ms = int(meta.get("duration_ms") or 0)
            audio_props = direct.audio_properties(meta)
            server = direct.FileServer(path, mime, 0)
            server.start()
            remote_host = urllib.parse.urlsplit(renderer.location).hostname or "127.0.0.1"
            ip = core.local_ip_for(remote_host)
            url = f"http://{ip}:{server.port}{server.track_path}"
            display = path.name
        else:
            source_url = str(value)
            title = urllib.parse.unquote(
                Path(urllib.parse.urlsplit(source_url).path).name
            ) or source_url
            artist = ""
            album = ""
            duration_ms = 0
            display = title
            audio_props = self._url_audio_properties(source_url)
            mime = direct.mime_for_stream(source_url, audio_props)
            server, url = self._start_url_relay(renderer, source_url, mime)
        return {
            "source": raw_path,
            "kind": kind,
            "value": value,
            "server": server,
            "url": url,
            "mime": mime,
            "title": title,
            "artist": artist,
            "album": album,
            "duration_ms": duration_ms,
            "display": display,
            "audio_props": audio_props,
        }

    @staticmethod
    def _shutdown_prepared(prepared: Optional[dict]) -> None:
        if prepared is not None and prepared.get("server") is not None:
            try:
                prepared["server"].shutdown()
            except Exception:
                pass

    def _adopt_manual(self, prepared: dict) -> None:
        """Make a prepared source the current manual track."""
        self.manual_server = prepared["server"]
        self.manual_url = prepared["url"]
        self.manual_title = prepared["display"]
        self.manual_source = prepared["source"]
        self.manual_active = True
        self.manual_paused = False
        self.manual_seen_active = False
        self.manual_deadline = time.monotonic() + 10.0
        self.manual_cancel_requested = False
        self._manual_audio_properties = prepared["audio_props"]

    def _start_manual(self, renderer: core.Renderer, raw_path: str) -> None:
        try:
            prepared = self._prepare_manual(renderer, raw_path)
        except Exception as exc:
            raise ManualSourceError(str(exc)) from exc
        try:
            self._ensure_volume(renderer)
            self._call(renderer, "SetAVTransportURI", {
                "InstanceID": "0",
                "CurrentURI": prepared["url"],
                "CurrentURIMetaData": direct.didl_lite(
                    prepared["url"], prepared["mime"], prepared["title"],
                    prepared["artist"], prepared["album"],
                    prepared["duration_ms"],
                ),
            }, timeout=core.RENDERER_START_TIMEOUT)
            self._call(renderer, "Play", {"InstanceID": "0", "Speed": "1"},
                       timeout=core.RENDERER_START_TIMEOUT)
        except Exception:
            self._shutdown_prepared(prepared)
            raise
        self._adopt_manual(prepared)
        LOG.info("Manual cast: %s -> %s", prepared["display"], prepared["url"])
        self._notify(
            "Casting file",
            f"{prepared['display']} → {renderer.friendly_name}",
        )
        self._queue_manual_next(renderer)

    def _start_manual_skipping(
        self, renderer: core.Renderer, path: str, backwards: bool = False
    ) -> Optional[str]:
        """Start path, moving on past files that cannot be opened. Returns
        the last error if nothing could be started. Renderer errors still
        propagate to the caller."""
        while True:
            try:
                self._start_manual(renderer, path)
                return None
            except ManualSourceError as exc:
                LOG.warning("Skipping %s: %s", path, exc)
                self._notify("Skipped unplayable file", Path(path).name)
                if backwards and self.manual_history:
                    path = self.manual_history.pop()
                elif self.manual_queue:
                    path = self.manual_queue.pop(0)
                else:
                    return str(exc)

    # ── Manual gapless (SetNextAVTransportURI) ───────────────────────────

    def _drop_manual_next(self) -> None:
        self._shutdown_prepared(self.manual_next)
        self.manual_next = None

    def _clear_manual_next(self, renderer: core.Renderer) -> None:
        """Withdraw a queued next track: empty NextURI on the renderer
        plus local server shutdown. Best-effort; local state is dropped
        even if the renderer does not answer."""
        if self.manual_next is None:
            return
        try:
            self._call(renderer, "SetNextAVTransportURI", {
                "InstanceID": "0",
                "NextURI": "",
                "NextURIMetaData": "",
            }, timeout=2.0)
        except Exception as exc:
            LOG.debug("Clearing gapless next failed: %s", exc)
        self._drop_manual_next()

    def _queue_manual_next(self, renderer: core.Renderer) -> None:
        """Pre-queue manual_queue[0] on the renderer for a gapless
        transition. The track stays in manual_queue until the boundary;
        manual_next only holds its prepared server/URL. Any failure
        latches manual_next_unsupported and polling falls back to the
        old STOPPED-advance behavior."""
        if (
            self.manual_next_unsupported
            or self.manual_next is not None
            or not self.manual_active
            or not self.manual_queue
        ):
            return
        raw_path = self.manual_queue[0]
        if raw_path == self._manual_next_failed:
            return
        try:
            prepared = self._prepare_manual(renderer, raw_path)
        except Exception as exc:
            # Unreadable next file: leave it queued; STOPPED-advance will
            # surface the error when its turn comes, as before.
            LOG.warning("Gapless next prepare failed for %s: %s", raw_path, exc)
            self._manual_next_failed = raw_path
            return
        if prepared["url"] == self.manual_url:
            # Same URI reads as a metadata update on renderers, not a
            # queued replay; do not pretend this is gapless.
            self._shutdown_prepared(prepared)
            return
        try:
            self._call(renderer, "SetNextAVTransportURI", {
                "InstanceID": "0",
                "NextURI": prepared["url"],
                "NextURIMetaData": direct.didl_lite(
                    prepared["url"], prepared["mime"], prepared["title"],
                    prepared["artist"], prepared["album"],
                    prepared["duration_ms"],
                ),
            })
        except Exception as exc:
            LOG.warning(
                "SetNextAVTransportURI failed (%s); "
                "falling back to stop-and-advance queue", exc,
            )
            self._shutdown_prepared(prepared)
            self.manual_next_unsupported = True
            return
        self.manual_next = prepared
        LOG.info(
            "Gapless next queued: %s -> %s",
            prepared["display"], prepared["url"],
        )

    def _sync_manual_next(self, renderer: core.Renderer) -> None:
        """Reconcile the queued next track with manual_queue after queue
        edits (next/previous requests, new cast list): replace it when
        the head changed, withdraw it when the queue emptied, queue it
        when one appeared."""
        if self.manual_next is not None:
            head = self.manual_queue[0] if self.manual_queue else None
            if head is None:
                self._clear_manual_next(renderer)
            elif head != self.manual_next["source"]:
                self._clear_manual_next(renderer)
                self._queue_manual_next(renderer)
        else:
            self._queue_manual_next(renderer)

    def _promote_manual_next(self, renderer: core.Renderer) -> bool:
        """The renderer transitioned to the queued next URI: promote it
        to current without SetAV/Play, retire the old server, and queue
        the following track. Returns False if there is nothing queued."""
        prepared = self.manual_next
        if prepared is None:
            return False
        self.manual_next = None
        if self.manual_queue and self.manual_queue[0] == prepared["source"]:
            self.manual_queue.pop(0)
        if self.manual_source:
            self.manual_history.append(self.manual_source)
        old_server = self.manual_server
        self._adopt_manual(prepared)
        # The renderer is already playing this URI; do not restart the
        # startup deadline logic as if it were a fresh cast.
        self.manual_seen_active = True
        if old_server is not None:
            try:
                old_server.shutdown()
            except Exception:
                pass
        LOG.info(
            "Gapless transition: %s -> %s",
            prepared["display"], prepared["url"],
        )
        self._notify(
            "Casting file",
            f"{prepared['display']} → {renderer.friendly_name}",
        )
        self._queue_manual_next(renderer)
        return True

    @staticmethod
    def _position_ms(value: str) -> Optional[int]:
        match = re.fullmatch(r"(\d+):([0-5]\d):([0-5]\d)(?:\.(\d{1,3}))?", value.strip())
        if not match:
            return None
        hours, minutes, seconds, fraction = match.groups()
        milliseconds = int((fraction or "0").ljust(3, "0"))
        return (
            int(hours) * 3_600_000
            + int(minutes) * 60_000
            + int(seconds) * 1_000
            + milliseconds
        )

    def _manual_finished_naturally(self, renderer: core.Renderer) -> bool:
        """Only advance a manual queue after the renderer reports end-of-track.

        UPnP reports a user-issued Stop and natural completion with the same
        STOPPED state. Relative time close to a known duration is the best
        available distinction; unknown/inconsistent position data is treated
        as an explicit stop so queued tracks do not unexpectedly restart.
        """
        try:
            position = self._call(renderer, "GetPositionInfo", {"InstanceID": "0"})
        except Exception as exc:
            LOG.debug("Could not confirm manual track completion: %s", exc)
            return False
        duration_match = re.search(r"<TrackDuration>([^<]*)</TrackDuration>", position)
        relative_match = re.search(r"<RelTime>([^<]*)</RelTime>", position)
        if not duration_match or not relative_match:
            return False
        duration_ms = self._position_ms(duration_match.group(1))
        relative_ms = self._position_ms(relative_match.group(1))
        if not duration_ms or relative_ms is None:
            return False
        tolerance_ms = max(2500, duration_ms // 50)
        return relative_ms >= duration_ms - tolerance_ms

    def _poll_manual(self, renderer: core.Renderer) -> bool:
        if not self.manual_active:
            return False
        with self._lock:
            pause_toggle = self._manual_pause_toggle
            self._manual_pause_toggle = False
            next_request = self._manual_next_request
            self._manual_next_request = False
            prev_request = self._manual_prev_request
            self._manual_prev_request = False
        if self.manual_cancel_requested:
            self._release_manual(renderer, stop=True)
            return
        if next_request:
            if self.manual_queue:
                next_path = self.manual_queue.pop(0)
                if self.manual_source:
                    self.manual_history.append(self.manual_source)
                LOG.info("Manual next: %s", next_path)
                # A queued gapless next for this same track is superseded
                # by the explicit jump; _release_manual drops its server
                # and _start_manual re-queues whatever follows.
                self._release_manual(renderer, stop=False)
                self._start_manual_skipping(renderer, next_path)
            return
        if prev_request:
            if self.manual_history:
                prev_path = self.manual_history.pop()
                if self.manual_source:
                    self.manual_queue.insert(0, self.manual_source)
                LOG.info("Manual previous: %s", prev_path)
                self._release_manual(renderer, stop=False)
                self._start_manual_skipping(renderer, prev_path, backwards=True)
            return
        if pause_toggle:
            state, _uri = self._state_and_uri(renderer)
            if state == "PLAYING":
                self._call(renderer, "Pause", {"InstanceID": "0"})
                self.manual_paused = True
            elif state == "PAUSED_PLAYBACK":
                self._call(renderer, "Play", {"InstanceID": "0", "Speed": "1"})
                self.manual_paused = False
            return
        state, uri = self._state_and_uri(renderer)
        if (self.manual_url is not None
                and state in ("PLAYING", "PAUSED_PLAYBACK") and uri
                and uri != self.manual_url
                and not (self.manual_next is not None and uri == self.manual_next.get("url"))):
            LOG.info("Renderer switched to external playback; releasing manual cast")
            self._release_manual(None, stop=False)
            self.manual_queue = []
            self.manual_history = []
            return True
        if (
            self.manual_next is not None
            and uri == self.manual_next["url"]
            and uri != self.manual_url
        ):
            # Gapless boundary crossed: the renderer is already on the
            # queued track. Promote locally; no SetAV/Play from here.
            self._promote_manual_next(renderer)
            return
        if (
            self.manual_next is not None
            and state in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK")
            and uri
            and uri != self.manual_url
            and uri != self.manual_next["url"]
        ):
            # Something else took over the renderer; our queued next is
            # stale. Drop it locally without fighting for the transport.
            LOG.info("Renderer URI changed externally; dropping gapless next")
            self._drop_manual_next()
        # Queue may have been edited (new cast list, next/previous);
        # keep the renderer's queued next in sync with the head.
        self._sync_manual_next(renderer)
        if state == "PAUSED_PLAYBACK":
            self.manual_paused = True
        elif state == "PLAYING":
            self.manual_paused = False
        if state in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"):
            self.manual_seen_active = True
        elif state in ("STOPPED", "NO_MEDIA_PRESENT"):
            if self.manual_seen_active:
                if self.settings.get("manual_auto_stop", True):
                    if self.manual_queue and self._manual_finished_naturally(renderer):
                        next_path = self.manual_queue.pop(0)
                        if self.manual_source:
                            self.manual_history.append(self.manual_source)
                        LOG.info("Manual cast finished, playing next: %s", next_path)
                        self._release_manual(renderer, stop=False)
                        self._start_manual_skipping(renderer, next_path)
                    else:
                        if self.manual_queue:
                            LOG.info("Manual cast stopped before track end; clearing queued tracks")
                            self.manual_queue = []
                            self.manual_history = []
                        self._release_manual(renderer, stop=False)
                return
            if time.monotonic() > self.manual_deadline:
                self._release_manual(renderer, stop=False)
                return

    # ── Default sink management ──────────────────────────────────────────

    def _wants_compat_default(self) -> bool:
        """True only while system audio can actually reach the renderer;
        otherwise pointing apps at the null sink just silences them."""
        return (
            bool(self.settings.get("use_default_sink", True))
            and self.settings.get("mode", "auto") in ("auto", "system")
            and self.renderer is not None
            and not self.compat_stopped
            and not self.compat_suppressed
        )

    def _apply_default_setting(self, mpris_names: Set[str]) -> None:
        desired = self._wants_compat_default()
        current = self.pulse.get_default_sink()
        if desired:
            if current and current not in (COMPAT_SINK, SILENT_SINK):
                if self.settings.get("previous_default_sink") != current:
                    with self._lock:
                        self.settings["previous_default_sink"] = current
                        save_settings(self.settings)
            if current != COMPAT_SINK:
                self.pulse.set_default_sink(COMPAT_SINK)
                LOG.info("System default sink -> %s", COMPAT_SINK)
            self.pulse.move_other_inputs_to_compat(mpris_names)
        else:
            if current == COMPAT_SINK:
                target = self.settings.get("previous_default_sink")
                if not target or target in (COMPAT_SINK, SILENT_SINK) or self.pulse.sink_index(target) is None:
                    target = self.pulse.fallback_sink()
                if target:
                    self.pulse.set_default_sink(target)
                    LOG.info("System default sink restored -> %s", target)

    # ── Main loop ────────────────────────────────────────────────────────

    def _set_ui(self, status: str, detail: str = "") -> None:
        self.status_text = status
        self.status_detail = detail

    def _publish(self) -> None:
        def same_renderer(left: core.Renderer, right: core.Renderer) -> bool:
            if left.udn and right.udn:
                return left.udn == right.udn
            return left.location == right.location

        display_renderers: List[Tuple[str, core.Renderer]] = [
            (renderer.friendly_name, renderer) for renderer in self.renderers
        ]
        for renderer in self._remembered_renderers():
            if any(same_renderer(renderer, existing) for _name, existing in display_renderers):
                continue
            display_renderers.append(
                (f"{renderer.friendly_name} (remembered)", renderer)
            )
        display: List[Tuple[str, str]] = [
            (name, renderer.location) for name, renderer in display_renderers
        ]
        display_udns = tuple(renderer.udn or "" for _name, renderer in display_renderers)
        if self.manual_active:
            active_audio_properties = self._manual_audio_properties
        elif self.mpris_key is not None:
            active_audio_properties = self._mpris_audio_properties
        elif self.compat_active:
            active_audio_properties = self._compat_audio_properties()
        else:
            active_audio_properties = {}
        state = UiState(
            mode=self.settings.get("mode", "auto"),
            use_default_sink=bool(self.settings.get("use_default_sink", True)),
            renderer=(
                self.renderer.friendly_name if self.renderer is not None
                else "Searching…" if self.searching else "No renderer"
            ),
            status=self.status_text,
            detail=self.status_detail,
            audio_properties=format_audio_properties(active_audio_properties),
            manual_active=self.manual_active or self.manual_pending is not None,
            manual_playing=self.manual_active,
            manual_paused=self.manual_paused,
            manual_has_next=bool(self.manual_queue),
            manual_has_prev=bool(self.manual_history),
            cast_active=self._cast_control_active,
            cast_paused=self._cast_control_paused,
            cast_has_prev=self._cast_control_has_prev,
            cast_has_next=self._cast_control_has_next,
            cast_restart_available=self._cast_restart_available,
            renderers=tuple(display),
            renderer_location=self.renderer.location if self.renderer is not None else "",
            renderer_udn=(
                self.renderer.udn if self.renderer is not None else ""
            ) or "",
            renderer_udns=display_udns,
            searching=self.searching,
            compat_codec=self.settings.get("compat_codec", "flac"),
            compat_bitrate=self.settings.get("compat_bitrate", "192k"),
            manual_auto_stop=bool(self.settings.get("manual_auto_stop", True)),
            force_unity_gain=self.settings.get("force_unity_gain") is True,
            discovery_method=self.settings.get("discovery_method", "ssdp"),
            discovery_timeout=float(self.settings.get("discovery_timeout", 1.5)),
            discovery_retry_interval=float(
                self.settings.get("discovery_retry_interval", 5.0)
            ),
            manual_renderer_url=str(self.settings.get("manual_renderer_url") or ""),
            notifications=bool(self.settings.get("notifications", True)),
            restore_default_sink_on_quit=bool(
                self.settings.get("restore_default_sink_on_quit", True)
            ),
            log_file_enabled=bool(self.settings.get("log_file_enabled", True)),
            startup_delay=float(self.settings.get("startup_delay", 0.0)),
        )
        if state != self._last_state:
            self._last_state = state
            try:
                self.on_state(state)
            except Exception:
                LOG.debug("State callback failed", exc_info=True)

    def _notify(self, title: str, body: str) -> None:
        if self.on_notify is None:
            return
        if not self.settings.get("notifications", True):
            return
        try:
            self.on_notify(title, body)
        except Exception:
            LOG.debug("Notification callback failed", exc_info=True)

    def _clear_stop_suppressions(self) -> None:
        self.mpris_suppressed_key = None
        self.mpris_stopped_bus = None
        self.compat_suppressed = False
        self.compat_suppressed_signature = None
        self.compat_inputs_signature = None

    def _abort_casts(self) -> None:
        # Renderer communication failed: clean local resources without SOAP.
        self.manual_pending = None
        self.manual_queue = []
        self.manual_history = []
        self._release_manual(None, stop=False)
        self._release_mpris(None, stop=False)
        self._release_compat(None, stop=False)
        self._clear_stop_suppressions()

    def _tick(self) -> None:
        self._next_wait = self.TICK_SECONDS
        self._cast_control_active = False
        self._cast_control_paused = False
        self._cast_control_has_prev = False
        self._cast_control_has_next = False
        self._mpris_deferred_transition = False
        self._cast_restart_available = False
        sink_indices = self.pulse.ensure_sinks()

        # Apply UI-triggered rediscovery / discovery-setting changes.
        with self._lock:
            rediscover = self._rediscover
            self._rediscover = False
            reset_renderer = self._reset_renderer
            self._reset_renderer = False
        if rediscover:
            LOG.info("Rediscovering renderer")
            try:
                Path(core._renderer_cache_path()).unlink(missing_ok=True)
            except Exception:
                pass
            reset_renderer = True
        if reset_renderer:
            self._abort_casts()
            self.renderer = None
            self.renderers = []
            self.searching = True
            self.renderer_last_try = 0.0

        with self._lock:
            pending_location = self._pending_renderer_location
            pending_udn = self._pending_renderer_udn
            self._pending_renderer_location = None
            self._pending_renderer_udn = None
        if pending_location is not None:
            if pending_udn:
                match = next(
                    (r for r in self.renderers if r.udn == pending_udn), None
                )
            else:
                match = next(
                    (r for r in self.renderers if r.location == pending_location),
                    None,
                )
            if match is not None:
                pending_udn = match.udn or None
            same_current = (
                match is not None
                and self.renderer is not None
                and (
                    (match.udn and match.udn == self.renderer.udn)
                    if pending_udn
                    else match.location == self.renderer.location
                )
            )
            if same_current:
                self._clear_stop_suppressions()
            else:
                self._abort_casts()
                self.renderer = match
                self.renderer_last_try = 0.0 if match is None else time.monotonic()
                if match is not None:
                    core._save_cached_location(match.location)
                    with self._lock:
                        if (self.settings.get("renderer_location") == pending_location
                                and (pending_udn is None
                                     or self.settings.get("renderer_udn") in (
                                         None, "", pending_udn
                                     ))):
                            if (self.settings.get("renderer_udn")
                                    != (match.udn or None)):
                                self.settings["renderer_udn"] = match.udn or None
                                save_settings(self.settings)
                    LOG.info('Renderer selected: "%s" at %s', match.friendly_name, match.location)

        # Poll MPRIS and route player outputs to the silent (or compat) sink.
        if self.monitor is None:
            self.monitor = MprisMonitor()
        try:
            raw_players = self.monitor.poll()
        except Exception as exc:
            LOG.debug("MPRIS poll failed: %s", exc)
            raw_players = []
        infos = [self._parse_player(p) for p in raw_players]
        infos = [p for p in infos if p is not None]
        LOG.debug("MPRIS poll: %s", [
            (p.get("suffix"), p.get("status"), p.get("key")) for p in infos
        ])
        all_mpris_names = self._mpris_names(raw_players)
        mode = self.settings.get("mode", "auto")
        now_mono = time.monotonic()
        for info in infos:
            bus = info.get("bus")
            if bus and info.get("normalized") is not None:
                self._mpris_castable_bus_seen[str(bus)] = now_mono
        for bus, seen in list(self._mpris_castable_bus_seen.items()):
            if now_mono - seen > 30.0:
                self._mpris_castable_bus_seen.pop(bus, None)
        mpris_names = (
            self._mpris_names([p for p in infos if p.get("normalized") is not None])
            if mode == "auto" else all_mpris_names
        )
        if mode == "auto" and self.mpris_player_bus:
            # During Fooyin/player track loading, metadata can briefly lack a
            # playable URL. Keep that known local MPRIS player routed to the
            # silent cast sink instead of reclassifying it as system audio.
            protected = []
            for info in infos:
                bus = str(info.get("bus") or "")
                if info.get("normalized") is not None or bus != self.mpris_player_bus:
                    continue
                seen = self._mpris_castable_bus_seen.get(bus)
                if seen is not None and now_mono - seen <= self.MPRIS_TRANSITION_GRACE_SECONDS:
                    protected.append(info)
            if protected:
                mpris_names = mpris_names | self._mpris_names(protected)
        with self._lock:
            cast_start_request = self._cast_start_request
            self._cast_start_request = False
        if cast_start_request:
            self.mpris_suppressed_key = None
            self.mpris_stopped_bus = None
            self.compat_suppressed = False
            self.compat_suppressed_signature = None
            if self.compat_stopped:
                self.compat_stopped = False
                if mode in ("auto", "system"):
                    if self.settings.get("use_default_sink", True):
                        self._default_dirty = True
                    else:
                        self.pulse.move_other_inputs_to_compat(mpris_names)
            LOG.info("Start cast requested")
        if self.mpris_stopped_bus is not None:
            stopped_infos = [
                info for info in infos
                if info.get("bus") == self.mpris_stopped_bus
            ]
            if not stopped_infos:
                self.mpris_stopped_bus = None
            else:
                current_key = next(
                    (info.get("key") for info in stopped_infos if info.get("key")),
                    None,
                )
                if current_key:
                    self.mpris_suppressed_key = current_key
        suppressed_names = set()
        if self.mpris_suppressed_key is not None or self.mpris_stopped_bus is not None:
            suppressed_infos = [
                info for info in infos
                if (
                    self.mpris_suppressed_key is not None
                    and info.get("key") == self.mpris_suppressed_key
                ) or (
                    self.mpris_stopped_bus is not None
                    and info.get("bus") == self.mpris_stopped_bus
                )
            ]
            suppressed_names = self._mpris_names(suppressed_infos)
        # Apply default-sink changes before taking the sink-input snapshot so
        # inputs moved to COMPAT_SINK are seen by this tick's compat poll.
        with self._lock:
            default_dirty = self._default_dirty
            self._default_dirty = False
        was_wanted = self._default_wanted
        wanted = self._wants_compat_default()
        if default_dirty or not self._default_initialized:
            self._apply_default_setting(mpris_names)
            self._default_initialized = True
            self._default_wanted = wanted
        elif was_wanted is None:
            self._default_wanted = wanted
        elif wanted != was_wanted:
            self._apply_default_setting(mpris_names)
            self._default_wanted = wanted
        offline = self.renderer is None
        use_default = bool(self.settings.get("use_default_sink", True))
        # Sinks that nothing is going to stream: move their apps back.
        dead_sinks: Set[str] = set()
        if offline:
            dead_sinks.add(SILENT_SINK)
        if not wanted and (was_wanted or (use_default and (offline or mode == "bitperfect"))):
            dead_sinks.add(COMPAT_SINK)
        local_sink = (
            self._local_output_sink(sink_indices)
            if suppressed_names or dead_sinks else None
        )
        if dead_sinks:
            self.pulse.move_inputs_off_sinks(dead_sinks, local_sink, sink_indices=sink_indices)
        if offline:
            # No renderer: leave players audible on this computer.
            sink_inputs = self.pulse.sink_inputs()
        else:
            sink_inputs = self.pulse.route_mpris_inputs(
                mpris_names, mode, sink_indices,
                fallback_mpris_names=all_mpris_names - mpris_names if mode == "auto" else None,
                local_names=suppressed_names or None,
                local_sink=local_sink,
            )
        for info in infos:
            info["direct_audio"] = not self._mpris_has_pulse_input(info, sink_inputs)

        # Consume commands from the tray.
        with self._lock:
            pending_manual = self._pending_manual
            self._pending_manual = None
            cancel_manual = self._cancel_manual_request
            self._cancel_manual_request = False
            if pending_manual:
                self.manual_pending = pending_manual[0]
                self.manual_queue = list(pending_manual[1:])
                self.manual_history = []
                self._manual_next_failed = None
            if cancel_manual:
                self.manual_pending = None
                self.manual_queue = []
                self.manual_history = []
                self.manual_cancel_requested = True
            cast_pause_request = self._cast_pause_toggle
            self._cast_pause_toggle = False
            cast_next_request = self._cast_next_request
            self._cast_next_request = False
            cast_prev_request = self._cast_prev_request
            self._cast_prev_request = False
            cast_stop_request = self._cast_stop_request
            self._cast_stop_request = False

        if self._stop.is_set():
            return
        renderer = self._get_renderer()
        if self._stop.is_set():
            return

        with self._lock:
            compat_restart = self._compat_restart
            self._compat_restart = False
        if compat_restart:
            LOG.info("Restarting compatibility stream with new codec/bitrate")
            self._release_compat(renderer, stop=renderer is not None)

        # Priority 1: manually selected file.
        if self.manual_pending is not None:
            if renderer is None:
                self._set_ui("Waiting for renderer…", Path(self.manual_pending).name)
                self._publish()
                return
            path = self.manual_pending
            self.manual_pending = None
            try:
                self._release_compat(renderer, stop=False)
                self._release_mpris(renderer, stop=False)
                if self.manual_active:
                    self._release_manual(renderer, stop=False)
                error = self._start_manual_skipping(renderer, path)
                if error is not None:
                    raise ManualSourceError(error)
            except Exception as exc:
                LOG.warning("Manual cast failed: %s", exc)
                self.manual_queue = []
                self.manual_history = []
                self._release_manual(renderer, stop=False)
                self._set_ui(f"Cast failed: {exc}")
                self._publish()
                return

        if self.manual_active:
            external = False
            try:
                external = self._poll_manual(renderer) is True
            except Exception as exc:
                self._handle_renderer_error(exc)
                self._publish()
                return
            self._renderer_failure_since = None
            if external:
                self._set_ui("Playing on renderer")
                self._publish()
                return
            if self.manual_active:
                detail = self.manual_title
                if self.manual_queue:
                    detail = f"{detail} (+{len(self.manual_queue)} queued)"
                self._set_ui("Direct playback", detail)
                self._publish()
                return

        # No renderer: keep waiting without touching anything else.
        if renderer is None:
            if self.renderers:
                self._set_ui("Select a renderer")
            else:
                self._set_ui("Renderer not found — retrying…")
            self._publish()
            return

        # Yield to an external one-off cast (fooyin Run Services / direct script).
        if self._external_override_active(renderer):
            if self.compat_active:
                self._release_compat(renderer, stop=False)
            if self.mpris_key is not None:
                self._release_mpris(renderer, stop=False)
            self._set_ui("External cast active")
            self._publish()
            return

        # Decide what should own the renderer.
        allow_mpris = mode in ("auto", "bitperfect")
        allow_compat = mode in ("auto", "system")
        selected = None
        mstate = None
        if allow_mpris:
            if self.mpris_stopped_bus is not None:
                # An explicit tray Stop cast suppresses this player until
                # Start cast, including while paused or between tracks.
                if any(
                    info.get("bus") == self.mpris_stopped_bus
                    and info.get("status") == "Playing"
                    for info in infos
                ):
                    self._cast_restart_available = True
            else:
                suppressed_is_playing = (
                    self.mpris_suppressed_key is not None
                    and any(
                        info.get("key") == self.mpris_suppressed_key
                        and info.get("status") == "Playing"
                        for info in infos
                    )
                )
                if self.mpris_suppressed_key is not None and not suppressed_is_playing:
                    self.mpris_suppressed_key = None
                if self.mpris_suppressed_key is not None and suppressed_is_playing:
                    self._cast_restart_available = True
            candidates = [
                info for info in infos
                if info.get("key") != self.mpris_suppressed_key
                and (
                    self.mpris_stopped_bus is None
                    or info.get("bus") != self.mpris_stopped_bus
                )
            ]
            selected, mstate = self._select_mpris(candidates)
            if (selected is None and self.mpris_key is not None
                    and self.mpris_player_bus):
                gap_info = None
                for info in infos:
                    bus = str(info.get("bus") or "")
                    seen = self._mpris_castable_bus_seen.get(bus)
                    if (bus == self.mpris_player_bus
                            and info.get("normalized") is None
                            and info.get("status") in ("Playing", "Paused")
                            and seen is not None
                            and now_mono - seen <= self.MPRIS_TRANSITION_GRACE_SECONDS):
                        gap_info = info
                        break
                if gap_info is not None:
                    # Source metadata is momentarily without a URL between
                    # local tracks; keep the current cast alive so the active
                    # renderer file can finish its tail without a Stop.
                    selected = dict(gap_info)
                    selected["key"] = self.mpris_key
                    selected["normalized"] = ("file", str(self.mpris_source or ""))
                    selected["_metadata_gap"] = True
                    mstate = "playing" if selected.get("status") == "Playing" else "paused"

        compat_now = False
        if allow_compat:
            if self.compat_stopped:
                self._cast_restart_available = True
            ignore = mpris_names if mode != "system" else set()
            compat_inputs = self.pulse.compat_inputs(ignore, sink_indices, sink_inputs)
            # Track system-audio inputs wherever they currently live: when a
            # renderer-side stop suppresses casting, the default sink is
            # restored and inputs are moved local, but the same playback must
            # stay suppressed until the input set actually changes.
            system_inputs = {
                inp.get("id"): inp for inp in compat_inputs
            }
            for inp in sink_inputs or []:
                app = str(inp.get("app") or "").strip().lower()
                if (PulseOutputs._is_excluded(app)
                        or PulseOutputs._is_mpris_app(app, ignore)):
                    continue
                system_inputs.setdefault(inp.get("id"), inp)
            compat_signature = tuple(sorted(
                (inp.get("id"), inp.get("app", ""), inp.get("media", ""))
                for inp in system_inputs.values()
            ))
            self.compat_inputs_signature = compat_signature
            if self.compat_suppressed:
                if self.compat_suppressed_signature is None:
                    self.compat_suppressed_signature = compat_signature
                elif compat_signature != self.compat_suppressed_signature:
                    self.compat_suppressed = False
                    self.compat_suppressed_signature = None
            if self.compat_suppressed and compat_signature:
                # A renderer-side Stop or takeover released the stream;
                # let the tray offer Start cast instead of leaving PC audio
                # stranded on the compatibility sink with no controls.
                self._cast_restart_available = True
            if compat_inputs:
                self.compat_last_input = time.monotonic()
                compat_now = not self.compat_suppressed and not self.compat_stopped
            elif (not self.compat_suppressed and not self.compat_stopped
                  and self.compat_active
                  and time.monotonic() - self.compat_last_input < 2.0):
                compat_now = True

        if mode == "auto":
            if selected is not None and mstate == "playing":
                action = "mpris_playing"
            elif compat_now:
                action = "system"
            elif selected is not None and mstate == "paused" and self.mpris_key is not None:
                action = "mpris_paused"
            else:
                action = "idle"
        elif mode == "bitperfect":
            if selected is not None and mstate == "playing":
                action = "mpris_playing"
            elif selected is not None and mstate == "paused" and self.mpris_key is not None:
                action = "mpris_paused"
            else:
                action = "idle"
        else:  # system
            action = "system" if compat_now else "idle"
        LOG.debug("tick mode=%s action=%s compat_now=%s mpris_key=%s compat_active=%s selected=%s",
                  mode, action, compat_now, self.mpris_key, self.compat_active,
                  (selected or {}).get("suffix") if selected else None)

        try:
            if action in ("mpris_playing", "mpris_paused"):
                if self.compat_active:
                    self._release_compat(renderer, stop=False)
                external = False
                cast_active = False
                if selected is not None:
                    external = self._handle_mpris(renderer, selected, mstate or "") is True
                    cast_active = self.mpris_key is not None and (
                        selected.get("key") == self.mpris_key
                        or self._mpris_deferred_transition
                    )
                    if cast_active and cast_stop_request:
                        self.mpris_suppressed_key = self.mpris_key
                        self.mpris_stopped_bus = selected.get("bus")
                        self._release_mpris(renderer, stop=True)
                        cast_active = False
                        self._cast_restart_available = True
                        local_sink = self._local_output_sink(sink_indices)
                        if local_sink:
                            self.pulse.move_mpris_inputs_to_sink(
                                self._mpris_names([selected]), local_sink,
                                sink_indices=sink_indices, inputs=sink_inputs,
                            )
                    if cast_active and cast_next_request and selected.get("can_next"):
                        self.monitor.command(selected["bus"], "Next")
                    if cast_active and cast_prev_request and selected.get("can_previous"):
                        self.monitor.command(selected["bus"], "Previous")
                    if cast_active and cast_pause_request:
                        if self.mpris_paused_by_renderer:
                            self._call(renderer, "Play", {"InstanceID": "0", "Speed": "1"})
                            self.mpris_paused_by_renderer = False
                            self.mpris_grace_until = time.monotonic() + 2.5
                        elif action == "mpris_paused":
                            if not self.monitor.command(selected["bus"], "Play"):
                                LOG.debug(
                                    "MPRIS Play failed for %s", selected.get("bus")
                                )
                        elif not self.monitor.command(selected["bus"], "PlayPause"):
                            self._call(renderer, "Pause", {"InstanceID": "0"})
                            self.mpris_paused_by_renderer = True
                    if cast_active and selected.get("direct_audio"):
                        self._mute_mpris_local_output(selected)
                    else:
                        self._restore_mpris_local_mute()
                    self._cast_control_active = cast_active
                    self._cast_control_paused = cast_active and (
                        action == "mpris_paused" or self.mpris_paused_by_renderer
                    )
                    self._cast_control_has_prev = cast_active and bool(
                        selected.get("can_previous")
                    )
                    self._cast_control_has_next = cast_active and bool(
                        selected.get("can_next")
                    )
                    metadata = selected["metadata"]
                    title = metadata.get("title") or ""
                    artist = metadata.get("artist") or ""
                    label = selected.get("identity") or selected.get("suffix") or ""
                    detail = title
                    if title and artist:
                        detail = f"{title} — {artist}"
                    elif not detail:
                        detail = selected.get("suffix", "")
                    if external:
                        self._set_ui("Playing on renderer")
                    elif selected.get("key") == self.mpris_suppressed_key:
                        self._set_ui("Idle")
                    elif action == "mpris_paused" or self.mpris_paused_by_renderer:
                        self._set_ui(f"Bit-perfect paused — {label}", detail)
                    else:
                        self._set_ui(f"Bit-perfect — {label}", detail)
                else:
                    self._set_ui("Idle")
            elif action == "system":
                if self.mpris_key is not None:
                    self._release_mpris(renderer, stop=False)
                external = self._handle_compat(renderer) is True
                cast_active = (
                    self.compat_active and not external and not self.compat_suppressed
                )
                if cast_active and cast_stop_request:
                    self.compat_suppressed = True
                    self.compat_suppressed_signature = self.compat_inputs_signature
                    self.compat_stopped = True
                    self._cast_restart_available = True
                    local_sink = self._local_output_sink(sink_indices)
                    if local_sink:
                        # Return system audio to the laptop speakers instead of
                        # leaving applications on the now-unloaded compat sink.
                        self.pulse.set_default_sink(local_sink)
                        self.pulse.move_inputs_off_sinks(
                            {COMPAT_SINK}, local_sink,
                            sink_indices=sink_indices, inputs=sink_inputs,
                        )
                        LOG.info("Stopped compatibility cast; default sink -> %s", local_sink)
                    self._release_compat(renderer, stop=True)
                    cast_active = False
                elif cast_active and cast_pause_request:
                    if self.compat_paused:
                        self._call(renderer, "Play", {"InstanceID": "0", "Speed": "1"})
                        self.compat_paused = False
                        self.compat_grace_until = time.monotonic() + 2.5
                    else:
                        self._call(renderer, "Pause", {"InstanceID": "0"})
                        self.compat_paused = True
                self._cast_control_active = cast_active
                self._cast_control_paused = cast_active and self.compat_paused
                if external:
                    self._set_ui("Playing on renderer")
                elif self.compat_suppressed:
                    self._set_ui("Idle")
                elif cast_active and self.compat_paused:
                    self._set_ui("System audio paused (compatibility)", "not bit-perfect")
                else:
                    self._set_ui("System audio (compatibility)", "not bit-perfect")
            else:
                if self.compat_active:
                    self._release_compat(renderer, stop=True)
                if self.mpris_key is not None:
                    self._release_mpris(renderer, stop=True)
                if not self._legacy_checked:
                    self._legacy_checked = True
                    try:
                        state, uri = self._state_and_uri(renderer)
                        if "/audio-content/uuid:" in uri and state in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"):
                            self._call(renderer, "Stop", {"InstanceID": "0"}, timeout=2.0)
                            LOG.info("Stopped stale legacy pa-dlna stream")
                    except Exception:
                        pass
                self._set_ui("Idle")
                if not self.manual_active:
                    self._next_wait = self.IDLE_TICK_SECONDS
        except Exception as exc:
            self._handle_renderer_error(exc)
        else:
            self._renderer_failure_since = None

        self._publish()

    def _run(self) -> None:
        LOG.info("Engine started (mode=%s, default_sink=%s)",
                 self.settings.get("mode"), self.settings.get("use_default_sink"))
        try:
            delay = float(self.settings.get("startup_delay", 0.0) or 0.0)
            if delay > 0:
                LOG.info("Waiting %.1fs before starting engine", delay)
                if self._stop.wait(delay):
                    return
            while not self._stop.is_set():
                try:
                    self._tick()
                except Exception:
                    LOG.exception("Unhandled engine tick error")
                    self._set_ui("Error — retrying…")
                    self._publish()
                self._wake.wait(self._next_wait)
                self._wake.clear()
        finally:
            self._cleanup()

    def _cleanup(self) -> None:
        try:
            renderer = self.renderer
            self._release_manual(renderer, stop=True)
            self._release_mpris(renderer, stop=True)
            self._release_compat(renderer, stop=True)
        except Exception:
            pass
        try:
            if self.settings.get("restore_default_sink_on_quit", True):
                restore = self.settings.get("previous_default_sink")
            else:
                restore = None
            self.pulse.cleanup(restore)
        except Exception:
            LOG.debug("Pulse cleanup failed", exc_info=True)
        LOG.info("Engine stopped")


# ── GTK tray UI ───────────────────────────────────────────────────────────────

def _app_icon_file(pixels: int = max(APP_ICON_SIZES)) -> Path:
    return (
        ICON_THEME_DIR
        / f"{pixels}x{pixels}"
        / "apps"
        / f"{APP_ICON_NAME}.png"
    )


def _app_icon_vector_file() -> Path:
    return ICON_THEME_DIR / "scalable" / "apps" / f"{APP_ICON_NAME}.svg"


def _tray_icon_name(state: str) -> str:
    if state not in TRAY_ICON_STATES:
        state = "idle"
    return f"bitperfect-dlna-{state}-symbolic"


def _tray_icon_symbolic_file(state: str) -> Path:
    return (
        ICON_THEME_DIR
        / "symbolic"
        / "apps"
        / f"{_tray_icon_name(state)}.svg"
    )


def _tray_icon_png_file(
    state: str,
    pixels: int = max(TRAY_ICON_SIZES),
    dark_panel: bool = True,
) -> Path:
    if state not in TRAY_ICON_STATES:
        state = "idle"
    panel_dir = "for-dark-panel" if dark_panel else "for-light-panel"
    return TRAY_ICON_DIR / panel_dir / str(pixels) / f"bitperfect-dlna-{state}.png"


def _tray_state_icon(state: UiState) -> str:
    """Map engine/UI state to one of the packaged tray icon states."""
    status = (state.status or "").strip().lower()
    if status.startswith(("cast failed", "error", "renderer unavailable")):
        return "error"
    if state.manual_paused or "paused" in status:
        return "paused"
    if status.startswith((
        "starting", "waiting for renderer", "renderer busy", "renderer not found",
    )):
        return "connecting"
    if state.manual_playing or status.startswith((
        "playing on renderer", "direct playback", "bit-perfect", "system audio",
        "external cast active",
    )):
        return "casting"
    if state.searching:
        return "connecting"
    return "idle"


def _install_icon_asset(src: Path, dst: Path) -> bool:
    if not src.is_file():
        return False
    try:
        content = src.read_bytes()
        if not dst.exists() or dst.read_bytes() != content:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(content)
            return True
    except Exception:
        pass
    return False


def install_user_icons() -> None:
    """Install the bundled app and symbolic tray icons into the user hicolor
    theme for hosts that resolve icons by name (XApp/Cinnamon, AppIndicator)."""
    data_home = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local/share"))
    hicolor_dir = data_home / "icons" / "hicolor"
    changed = False
    for pixels in APP_ICON_SIZES:
        src = _app_icon_file(pixels)
        dst = hicolor_dir / f"{pixels}x{pixels}" / "apps" / src.name
        changed |= _install_icon_asset(src, dst)
    vector = _app_icon_vector_file()
    changed |= _install_icon_asset(
        vector, hicolor_dir / "scalable" / "apps" / vector.name
    )
    for state in TRAY_ICON_STATES:
        src = _tray_icon_symbolic_file(state)
        changed |= _install_icon_asset(
            src, hicolor_dir / "symbolic" / "apps" / src.name
        )
    if changed and shutil.which("gtk-update-icon-cache"):
        try:
            subprocess.run(
                ["gtk-update-icon-cache", "-f", "-t", str(hicolor_dir)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass


def _panel_prefers_dark() -> bool:
    try:
        settings = Gtk.Settings.get_default()
        if settings is not None:
            if settings.get_property("gtk-application-prefer-dark-theme"):
                return True
            theme_name = str(settings.get_property("gtk-theme-name") or "").lower()
            if "dark" in theme_name:
                return True
    except Exception:
        pass
    return False


def _load_tray_pixbuf(
    state: str = "idle",
    dark_panel: Optional[bool] = None,
) -> Optional[GdkPixbuf.Pixbuf]:
    if dark_panel is None:
        dark_panel = _panel_prefers_dark()
    for pixels in (64, 48, 32, 24, 22, 16):
        path = _tray_icon_png_file(state, pixels, dark_panel)
        try:
            return GdkPixbuf.Pixbuf.new_from_file_at_size(str(path), 24, 24)
        except Exception:
            continue
    for pixels in (64, 48, 32, 24):
        path = _app_icon_file(pixels)
        try:
            return GdkPixbuf.Pixbuf.new_from_file_at_size(str(path), 24, 24)
        except Exception:
            continue
    try:
        return Gtk.IconTheme.get_default().load_icon(APP_ICON_NAME, 24, 0)
    except Exception:
        return None


def _add_unix_signal(signum: int, callback) -> int:
    """Register a GLib Unix signal handler across GLib/PyGObject versions.

    GLib 2.80 exposes the binding as GLibUnix.signal_add_full while newer
    releases also provide GLibUnix.signal_add; GLib.unix_signal_add remains
    available on all GLib 2.x releases.
    """
    add = getattr(GLibUnix, "signal_add", None)
    if add is None:
        add = getattr(GLibUnix, "signal_add_full", None)
    if add is None:
        add = getattr(GLib, "unix_signal_add", None)
    if add is None:
        raise AttributeError("No GLib Unix signal handler binding available")
    return add(GLib.PRIORITY_DEFAULT, signum, callback)


def _is_wayland_display() -> bool:
    display = Gdk.Display.get_default()
    return display is not None and display.__gtype__.name == "GdkWaylandDisplay"


_MENU_ICON_PROVIDER = None


_WAYLAND_MENU_GLYPHS = {
    "preferences-system": "⚙",
    "video-display": "▣",
    "edit-find": "⌕",
    "dialog-information": "ⓘ",
    "audio-x-generic": "♫",
    "audio-card": "◉",
    "emblem-system": "⚙",
    "network-wired": "↔",
    "preferences-system-time": "◷",
    "view-refresh": "↻",
    "insert-link": "↗",
    "list-add": "+",
    "edit-clear": "×",
    "preferences-desktop-notification": "♧",
    "system-run": "▶",
    "folder-open": "▱",
    "media-playback-pause": "Ⅱ",
    "media-playback-start": "▶",
    "media-skip-backward": "◂",
    "media-skip-forward": "▸",
    "media-playback-stop": "■",
    "text-x-generic": "▤",
    "help-about": "ⓘ",
    "application-exit": "⇥",
    "image-x-generic": "▧",
}


def _set_menu_item_label(item, text: str, icon_name: Optional[str] = None) -> None:
    """Set a menu label while preserving its AppIndicator-safe text icon."""
    if getattr(item, "_bitperfect_text_icon", False):
        if icon_name is not None:
            item._bitperfect_icon_prefix = _WAYLAND_MENU_GLYPHS.get(icon_name, "•")
        prefix = item._bitperfect_icon_prefix
        item._bitperfect_base_label = text
        # AppIndicator exports a single label for Wayland menus. Keep the
        # symbol in a distinct visual column by giving it a full-em gap.
        item.set_label(f"{prefix}\u2003{text}")
    else:
        item.set_label(text)


def _menu_icon_image(icon_name: str) -> Gtk.Image:
    """Create a theme-aware, high-contrast menu icon.

    Colored icons from some icon themes are too dark for dark GTK menus.
    Prefer symbolic variants and tint them explicitly so the GTK and
    AppIndicator menu backends render them with consistent contrast.
    """
    global _MENU_ICON_PROVIDER
    theme = Gtk.IconTheme.get_default()
    symbolic_name = icon_name
    if not symbolic_name.endswith("-symbolic"):
        candidate = f"{symbolic_name}-symbolic"
        try:
            if theme is not None and theme.has_icon(candidate):
                symbolic_name = candidate
        except Exception:
            pass
    image = Gtk.Image.new_from_icon_name(symbolic_name, Gtk.IconSize.MENU)
    if symbolic_name.endswith("-symbolic"):
        if _MENU_ICON_PROVIDER is None:
            _MENU_ICON_PROVIDER = Gtk.CssProvider()
            _MENU_ICON_PROVIDER.load_from_data(
                b"image.bitperfect-menu-icon { color: #eaf6ff; }"
            )
        context = image.get_style_context()
        context.add_class("bitperfect-menu-icon")
        context.add_provider(
            _MENU_ICON_PROVIDER, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
    return image


def _set_menu_submenu(item, menu: Gtk.Menu) -> None:
    item.set_submenu(menu)


def _get_menu_submenu(item):
    return item.get_submenu()


def _icon_menu_item(label: str, icon_name: str) -> Gtk.MenuItem:
    if _is_wayland_display():
        # Ayatana's DBusMenu bridge can place Gtk.ImageMenuItem pixmaps over
        # the text column in Cinnamon. A single text label avoids the broken
        # two-column export while keeping a clear icon-like marker.
        item = Gtk.MenuItem()
        item._bitperfect_text_icon = True
        item._bitperfect_icon_prefix = _WAYLAND_MENU_GLYPHS.get(icon_name, "•")
        _set_menu_item_label(item, label)
        return item
    item = Gtk.ImageMenuItem(label=label)
    item.set_image(_menu_icon_image(icon_name))
    item.set_always_show_image(True)
    return item


def _icon_check_item(label: str, icon_name: Optional[str] = None) -> Gtk.CheckMenuItem:
    if icon_name and _is_wayland_display():
        item = Gtk.CheckMenuItem()
        item._bitperfect_text_icon = True
        item._bitperfect_icon_prefix = _WAYLAND_MENU_GLYPHS.get(icon_name, "•")
        _set_menu_item_label(item, label)
        return item
    item = Gtk.CheckMenuItem()
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    if icon_name:
        box.pack_start(_menu_icon_image(icon_name), False, False, 0)
    box.pack_start(Gtk.Label(label=label), False, False, 0)
    item.add(box)
    return item


def _configure_menu_label(item, chars: int = 36, fixed: bool = False, emphasis: bool = False) -> None:
    label = item.get_child()
    if isinstance(label, Gtk.Label):
        label.set_single_line_mode(True)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_max_width_chars(chars)
        if fixed:
            label.set_width_chars(chars)
        if emphasis:
            attributes = Pango.AttrList()
            attributes.insert(Pango.attr_weight_new(Pango.Weight.SEMIBOLD))
            label.set_attributes(attributes)


def _set_menu_text(
    item, text: str, tooltip: Optional[str] = None, max_chars: int = 36
) -> None:
    # AppIndicator's Wayland menu renderer may clip long labels instead of
    # honoring Gtk.Label ellipsizing. Keep a readable prefix and the full text
    # in the tooltip; also normalize newlines so rows stay one line tall.
    full_label = " ".join(text.split())
    label = full_label
    prefix = getattr(item, "_bitperfect_icon_prefix", "")
    available_chars = max(1, max_chars - len(prefix) - (1 if prefix else 0))
    if len(label) > available_chars:
        label = label[:available_chars - 1].rstrip() + "…"
    if getattr(item, "_bitperfect_base_label", None) != label or not prefix:
        if not prefix and item.get_label() == label:
            pass
        else:
            _set_menu_item_label(item, label)
    tooltip = text if tooltip is None else tooltip
    if item.get_tooltip_text() != tooltip:
        item.set_tooltip_text(tooltip)


class TrayApp:
    def __init__(self):
        self.engine = Engine(self._on_engine_state_threadsafe, self._on_notify_threadsafe)
        self._state: Optional[UiState] = None
        self._updating = False
        self._quitting = False
        self._chooser = None
        self._state_lock = threading.Lock()
        self._pending_state: Optional[UiState] = None
        self._state_update_id = 0
        self._pending_control_visibility: Optional[Tuple[bool, bool, bool, bool, bool]] = None
        self._tooltip = ""
        self._pause_icon = "media-playback-pause"
        self._tray_icon_state = "idle"
        self._wayland_backend = _is_wayland_display()

        self.indicator = AyatanaAppIndicator3.Indicator.new(
            APP_ID,
            _tray_icon_name("idle"),
            AyatanaAppIndicator3.IndicatorCategory.APPLICATION_STATUS,
        )
        try:
            self.indicator.set_icon_theme_path(str(ICON_DIR))
        except Exception as exc:
            LOG.debug("Could not set indicator icon theme path: %s", exc)
        self.indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.PASSIVE)
        self.indicator.set_title(APP_NAME)
        self._use_status_icon = False
        self.status_icon = None

        self.menu = Gtk.Menu()

        self.renderer_menu = Gtk.Menu()
        self.renderer_item = _icon_menu_item("Renderer", "video-display")
        _configure_menu_label(self.renderer_item)
        _set_menu_submenu(self.renderer_item, self.renderer_menu)
        self._renderer_entries: Tuple[Tuple[str, str], ...] = ()
        self._renderer_searching = True
        self._renderer_no_selection: Optional[Gtk.RadioMenuItem] = None
        self.renderer_radio_items: Dict[str, Gtk.RadioMenuItem] = {}
        self._renderer_radio_by_id: Dict[str, Gtk.RadioMenuItem] = {}
        placeholder = _icon_menu_item("Searching for DLNA devices...", "edit-find")
        placeholder.set_sensitive(False)
        self.renderer_menu.append(placeholder)

        self.status_item = _icon_menu_item("Starting…", "dialog-information")
        self.status_item.set_sensitive(False)
        _configure_menu_label(self.status_item, fixed=True)

        self.detail_item = _icon_menu_item("No audio playing", "audio-x-generic")
        self.detail_item.set_sensitive(False)
        _configure_menu_label(self.detail_item, fixed=True, emphasis=True)

        self.properties_item = _icon_menu_item("No audio properties", "audio-card")
        self.properties_item.set_sensitive(False)
        _configure_menu_label(self.properties_item, fixed=True)


        mode_menu = Gtk.Menu()
        self.mode_items: Dict[str, Gtk.RadioMenuItem] = {}
        group: Optional[Gtk.RadioMenuItem] = None
        for mode_id, label in MODES:
            if group is None:
                item = Gtk.RadioMenuItem(label=label)
                group = item
            else:
                item = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
            item.connect("toggled", self._on_mode_toggled, mode_id)
            mode_menu.append(item)
            self.mode_items[mode_id] = item
        self.mode_menu_item = _icon_menu_item("Mode", "emblem-system")
        _set_menu_submenu(self.mode_menu_item, mode_menu)

        compat_menu = Gtk.Menu()
        self.compat_codec_items: Dict[str, Gtk.RadioMenuItem] = {}
        group = None
        for codec_id, label in COMPAT_CODECS:
            if group is None:
                item = Gtk.RadioMenuItem(label=label)
                group = item
            else:
                item = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
            item.connect("toggled", self._on_compat_codec_toggled, codec_id)
            compat_menu.append(item)
            self.compat_codec_items[codec_id] = item
        compat_menu.append(Gtk.SeparatorMenuItem())
        self.compat_bitrate_items: Dict[str, Gtk.RadioMenuItem] = {}
        group = None
        for bitrate in COMPAT_BITRATES:
            label = f"Opus · {bitrate.removesuffix('k')} kbps"
            if group is None:
                item = Gtk.RadioMenuItem(label=label)
                group = item
            else:
                item = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
            item.connect("toggled", self._on_compat_bitrate_toggled, bitrate)
            compat_menu.append(item)
            self.compat_bitrate_items[bitrate] = item
        self.compat_menu_item = _icon_menu_item("Compatibility stream", "audio-x-generic")
        _set_menu_submenu(self.compat_menu_item, compat_menu)

        discovery_menu = Gtk.Menu()

        method_menu = Gtk.Menu()
        self.discovery_method_items: Dict[str, Gtk.RadioMenuItem] = {}
        group = None
        for method_id, label in DISCOVERY_METHODS:
            if group is None:
                item = Gtk.RadioMenuItem(label=label)
                group = item
            else:
                item = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
            item.connect("toggled", self._on_discovery_method_toggled, method_id)
            method_menu.append(item)
            self.discovery_method_items[method_id] = item
        method_item = _icon_menu_item("Discovery method", "network-wired")
        _set_menu_submenu(method_item, method_menu)
        discovery_menu.append(method_item)

        timeout_menu = Gtk.Menu()
        self.discovery_timeout_items: Dict[float, Gtk.RadioMenuItem] = {}
        group = None
        for value in DISCOVERY_TIMEOUTS:
            label = f"{value:g} s"
            if group is None:
                item = Gtk.RadioMenuItem(label=label)
                group = item
            else:
                item = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
            item.connect("toggled", self._on_discovery_timeout_toggled, value)
            timeout_menu.append(item)
            self.discovery_timeout_items[value] = item
        timeout_item = _icon_menu_item("Scan timeout", "preferences-system-time")
        _set_menu_submenu(timeout_item, timeout_menu)
        discovery_menu.append(timeout_item)

        retry_menu = Gtk.Menu()
        self.discovery_retry_items: Dict[float, Gtk.RadioMenuItem] = {}
        group = None
        for value in DISCOVERY_RETRY_INTERVALS:
            label = f"{value:g} s"
            if group is None:
                item = Gtk.RadioMenuItem(label=label)
                group = item
            else:
                item = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
            item.connect("toggled", self._on_discovery_retry_toggled, value)
            retry_menu.append(item)
            self.discovery_retry_items[value] = item
        retry_item = _icon_menu_item("Retry interval", "view-refresh")
        _set_menu_submenu(retry_item, retry_menu)
        discovery_menu.append(retry_item)

        discovery_menu.append(Gtk.SeparatorMenuItem())
        self.set_manual_url_item = _icon_menu_item("Set manual discovery URL…", "insert-link")
        self.set_manual_url_item.connect("activate", self._on_set_manual_url)
        discovery_menu.append(self.set_manual_url_item)
        self.discovery_menu_item = _icon_menu_item("Discovery", "edit-find")
        _set_menu_submenu(self.discovery_menu_item, discovery_menu)

        self.notifications_item = _icon_check_item("Desktop notifications", "preferences-desktop-notification")
        self.notifications_item.connect("toggled", self._on_notifications_toggled)
        self.restore_sink_item = _icon_check_item("Restore previous output on quit", "audio-card")
        self.restore_sink_item.connect("toggled", self._on_restore_sink_toggled)

        delay_menu = Gtk.Menu()
        self.startup_delay_items: Dict[float, Gtk.RadioMenuItem] = {}
        group = None
        for value in STARTUP_DELAYS:
            label = "No delay" if value == 0 else f"{value:g} s"
            if group is None:
                item = Gtk.RadioMenuItem(label=label)
                group = item
            else:
                item = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
            item.connect("toggled", self._on_startup_delay_toggled, value)
            delay_menu.append(item)
            self.startup_delay_items[value] = item
        delay_item = _icon_menu_item("Startup delay", "preferences-system-time")
        _set_menu_submenu(delay_item, delay_menu)
        self.startup_delay_item = delay_item

        self.default_item = _icon_check_item("Use as system default output", "audio-card")
        self.default_item.connect("toggled", self._on_default_toggled)

        self.autostart_item = _icon_check_item("Start automatically on login", "system-run")
        self.autostart_item.set_active(autostart_enabled())
        self.autostart_item.connect("toggled", self._on_autostart_toggled)

        initial_log_file = bool(self.engine.settings.get("log_file_enabled", True))
        self.log_file_item = _icon_check_item("Enable log file", "text-x-generic")
        self.log_file_item.set_active(initial_log_file)
        self.log_file_item.connect("toggled", self._on_log_file_toggled)
        self.clear_log_item = _icon_menu_item("Clear log file", "edit-clear")
        self.clear_log_item.connect("activate", self._on_clear_log)

        self.manual_auto_item = _icon_check_item("Auto-stop manual cast")
        self.manual_auto_item.connect("toggled", self._on_manual_auto_toggled)


        self.cast_item = _icon_menu_item("Cast audio files…", "audio-x-generic")
        self.cast_item.connect("activate", self._on_cast_file)

        self.cast_folder_item = _icon_menu_item("Cast audio folder…", "folder-open")
        self.cast_folder_item.connect("activate", self._on_cast_folder)


        self.start_item = _icon_menu_item("Start cast", "media-playback-start")
        self.start_item.set_sensitive(False)
        self.start_item.connect("activate", self._on_start_cast)

        self.pause_item = _icon_menu_item("Pause", "media-playback-pause")
        self.pause_item.set_sensitive(False)
        self.pause_item.connect("activate", self._on_toggle_pause)

        self.prev_item = _icon_menu_item("Previous track", "media-skip-backward")
        self.prev_item.set_sensitive(False)
        self.prev_item.connect("activate", lambda *_: self.engine.cast_previous())

        self.next_item = _icon_menu_item("Next track", "media-skip-forward")
        self.next_item.set_sensitive(False)
        self.next_item.connect("activate", lambda *_: self.engine.cast_next())

        self.stop_item = _icon_menu_item("Stop cast", "media-playback-stop")
        self.stop_item.set_sensitive(False)
        self.stop_item.connect("activate", self._on_cancel_manual)


        self.rediscover_item = _icon_menu_item("Rediscover renderer", "view-refresh")
        self.rediscover_item.connect("activate", lambda *_: self.engine.rediscover())

        self.add_renderer_item = _icon_menu_item("Add renderer URL…", "list-add")
        self.add_renderer_item.connect("activate", self._on_add_renderer_url)
        self.clear_remembered_item = _icon_menu_item("Clear remembered renderers", "edit-clear")
        self.clear_remembered_item.connect("activate", self._on_clear_remembered)
        self._renderer_actions = (
            Gtk.SeparatorMenuItem(), self.rediscover_item,
            self.add_renderer_item, self.clear_remembered_item,
        )
        self._append_renderer_actions(self.renderer_menu)

        self.log_item = _icon_menu_item("Open log file", "text-x-generic")
        self.log_item.connect("activate", self._on_open_log)

        self.about_item = _icon_menu_item("About", "help-about")
        self.about_item.connect("activate", self._on_about)


        self.quit_item = _icon_menu_item("Quit", "application-exit")
        self.quit_item.connect("activate", lambda *_: self.quit())

        self.force_unity_item = _icon_check_item("Force 100% renderer volume (bit-perfect)")
        self.force_unity_item.set_tooltip_text(
            "Only enable with safe, independent hardware volume control. "
            "Applies on cast start or restore; never changes mute."
        )
        self.force_unity_item.connect("toggled", self._on_force_unity_toggled)

        log_menu = Gtk.Menu()
        log_menu.append(self.log_item)
        log_menu.append(self.clear_log_item)
        log_menu.append(Gtk.SeparatorMenuItem())
        log_menu.append(self.log_file_item)
        self.log_menu_item = _icon_menu_item("Log", "text-x-generic")
        _set_menu_submenu(self.log_menu_item, log_menu)

        # Set-once options, grouped: audio, behaviour, startup, advanced.
        settings_menu = Gtk.Menu()
        for item in (
            self.default_item, self.restore_sink_item,
            self.force_unity_item, self.compat_menu_item,
            Gtk.SeparatorMenuItem(),
            self.manual_auto_item, self.notifications_item,
            Gtk.SeparatorMenuItem(),
            self.autostart_item, self.startup_delay_item,
            Gtk.SeparatorMenuItem(),
            self.discovery_menu_item, self.log_menu_item,
        ):
            settings_menu.append(item)
        self.settings_menu_item = _icon_menu_item("Settings", "preferences-system")
        _set_menu_submenu(self.settings_menu_item, settings_menu)

        # Full menu: now playing, controls, then everyday actions on top.
        self.menu.append(self.detail_item)
        self.menu.append(self.properties_item)
        self.menu.append(self.status_item)
        self.controls_separator = Gtk.SeparatorMenuItem()
        self.menu.append(self.controls_separator)
        self.menu.append(self.start_item)
        self.menu.append(self.pause_item)
        self.menu.append(self.prev_item)
        self.menu.append(self.next_item)
        self.menu.append(self.stop_item)
        self.post_controls_separator = Gtk.SeparatorMenuItem()
        self.menu.append(self.post_controls_separator)
        self.menu.append(self.cast_item)
        self.menu.append(self.cast_folder_item)
        self.menu.append(Gtk.SeparatorMenuItem())
        self.menu.append(self.renderer_item)
        self.menu.append(self.mode_menu_item)
        self.menu.append(Gtk.SeparatorMenuItem())
        self.menu.append(self.settings_menu_item)
        self.menu.append(self.about_item)
        self.menu.append(Gtk.SeparatorMenuItem())
        self.menu.append(self.quit_item)

        self.menu.show_all()

        # Compact popup shown on left click (StatusIcon backend): playback
        # controls and current audio info only.
        self.control_menu = Gtk.Menu()
        self.compact_status_item = _icon_menu_item("Starting…", "dialog-information")
        self.compact_status_item.set_sensitive(False)
        _configure_menu_label(self.compact_status_item, fixed=True)
        self.compact_detail_item = _icon_menu_item("No audio playing", "audio-x-generic")
        self.compact_detail_item.set_sensitive(False)
        _configure_menu_label(self.compact_detail_item, fixed=True, emphasis=True)
        self.compact_properties_item = _icon_menu_item("No audio properties", "audio-card")
        self.compact_properties_item.set_sensitive(False)
        _configure_menu_label(self.compact_properties_item, fixed=True)
        self.control_menu.append(self.compact_detail_item)
        self.control_menu.append(self.compact_properties_item)
        self.control_menu.append(self.compact_status_item)
        self.compact_controls_separator = Gtk.SeparatorMenuItem()
        self.control_menu.append(self.compact_controls_separator)
        self.compact_start_item = _icon_menu_item("Start cast", "media-playback-start")
        self.compact_start_item.set_sensitive(False)
        self.compact_start_item.connect("activate", self._on_start_cast)
        self.control_menu.append(self.compact_start_item)
        self.compact_pause_item = _icon_menu_item("Pause", "media-playback-pause")
        self.compact_pause_item.set_sensitive(False)
        self.compact_pause_item.connect("activate", self._on_toggle_pause)
        self.control_menu.append(self.compact_pause_item)
        self.compact_prev_item = _icon_menu_item("Previous track", "media-skip-backward")
        self.compact_prev_item.set_sensitive(False)
        self.compact_prev_item.connect("activate", lambda *_: self.engine.cast_previous())
        self.control_menu.append(self.compact_prev_item)
        self.compact_next_item = _icon_menu_item("Next track", "media-skip-forward")
        self.compact_next_item.set_sensitive(False)
        self.compact_next_item.connect("activate", lambda *_: self.engine.cast_next())
        self.control_menu.append(self.compact_next_item)
        self.compact_stop_item = _icon_menu_item("Stop cast", "media-playback-stop")
        self.compact_stop_item.set_sensitive(False)
        self.compact_stop_item.connect("activate", self._on_cancel_manual)
        self.control_menu.append(self.compact_stop_item)
        self.control_menu.show_all()
        self._pause_items = [self.pause_item, self.compact_pause_item]
        self._prev_items = [self.prev_item, self.compact_prev_item]
        self._next_items = [self.next_item, self.compact_next_item]
        self._stop_items = [self.stop_item, self.compact_stop_item]
        self._start_items = [self.start_item, self.compact_start_item]
        for item in (
            *self._pause_items, *self._prev_items, *self._next_items,
            *self._stop_items, *self._start_items,
        ):
            # AppIndicator/GTK may call show_all() again when attaching the
            # menu. These rows are state-managed and must not reappear just
            # because the menu backend initializes or remaps the menu.
            item.set_no_show_all(True)
            item.hide()
            item.set_sensitive(False)
        # controls_separator stays visible in the full menu so the header is
        # always divided from the actions below it.
        for separator in (
            self.post_controls_separator, self.compact_controls_separator,
        ):
            separator.set_no_show_all(True)
            separator.hide()
        self.menu.connect("deactivate", self._on_playback_menu_deactivate)
        self.control_menu.connect("deactivate", self._on_playback_menu_deactivate)

        # Prefer XApp.StatusIcon (Cinnamon/MATE/XApp hosts): it supports
        # separate primary (left) and secondary (right) menus.
        self.xapp_icon = None
        self._use_xapp = False
        if XApp is not None and not self._wayland_backend:
            try:
                self.xapp_icon = XApp.StatusIcon.new_with_name(APP_ID)
                self.xapp_icon.set_icon_name(_tray_icon_name("idle"))
                self.xapp_icon.set_tooltip_text(APP_NAME)
                self.xapp_icon.set_primary_menu(self.control_menu)
                self.xapp_icon.set_secondary_menu(self.menu)
                # XApp opens menus in its default button-release handler.
                # Close every open tray menu on press so that handler always
                # pops up an unmapped menu (re-showing a mapped menu, or
                # showing one menu while another is mapped, wedges GTK).
                self._xapp_was_open = False
                self.xapp_icon.connect("button-press-event", self._on_xapp_button_press)
                self.xapp_icon.connect("button-release-event", self._on_xapp_button_release)
                self.xapp_icon.set_visible(True)
                self._use_xapp = True
                LOG.info(
                    "Using XApp.StatusIcon tray backend "
                    "(left click controls, right click menu)"
                )
            except Exception as exc:
                LOG.warning("Could not create XApp.StatusIcon: %s", exc)
                self.xapp_icon = None
                self._use_xapp = False

        self.status_icon = None
        self._tray_poll_attempts = 0
        self._status_backend_logged = False
        if self._wayland_backend:
            # GTK3's XApp popup path can wedge in gtk_menu_popup_at_rect on
            # Wayland, busy-spinning the UI thread and growing memory without
            # bound. Export the menu through AppIndicator instead so the
            # desktop renders it outside this process.
            self.indicator.set_menu(self.menu)
            self.indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
            LOG.info("Using AppIndicator tray backend (Wayland-safe menu)")
        elif not self._use_xapp:
            # Prefer Gtk.StatusIcon when the desktop supports a legacy tray so
            # left click can open the compact controls while right click opens
            # the full menu. Otherwise fall back to AppIndicator.
            self.status_icon = Gtk.StatusIcon()
            pixbuf = _load_tray_pixbuf(self._tray_icon_state)
            if pixbuf is not None:
                self.status_icon.set_from_pixbuf(pixbuf)
            else:
                self.status_icon.set_from_icon_name(_tray_icon_name(self._tray_icon_state))
            self.status_icon.set_tooltip_text(APP_NAME)
            self.status_icon.connect("activate", self._on_status_activate)
            self.status_icon.connect("popup-menu", self._on_status_popup_menu)
            self.status_icon.set_visible(True)
            GLib.timeout_add(250, self._poll_tray_backend)

        _add_unix_signal(signal.SIGINT, self._signal_quit)
        _add_unix_signal(signal.SIGTERM, self._signal_quit)

    def _poll_tray_backend(self) -> bool:
        if self._quitting:
            return False
        if self.status_icon is not None:
            try:
                embedded = self.status_icon.is_embedded()
            except Exception:
                embedded = False
            if embedded:
                self._use_status_icon = True
                try:
                    self.indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.PASSIVE)
                except Exception:
                    pass
                if not self._status_backend_logged:
                    self._status_backend_logged = True
                    LOG.info(
                        "Using Gtk.StatusIcon tray backend "
                        "(left click controls, right click menu)"
                    )
                return False
        self._tray_poll_attempts += 1
        if not self._use_status_icon and self._tray_poll_attempts == 6:
            # No legacy tray appeared after 1.5 s: fall back to AppIndicator.
            try:
                self.indicator.set_menu(self.menu)
                self.indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
                LOG.info("Using AppIndicator tray backend")
            except Exception as exc:
                LOG.warning("Could not activate AppIndicator: %s", exc)
        if self._tray_poll_attempts >= 40:
            if not self._use_status_icon and self.status_icon is not None:
                self.status_icon.set_visible(False)
                self.status_icon = None
            return False
        return True

    @staticmethod
    def _close_submenus(menu: Gtk.Menu) -> None:
        for child in menu.get_children():
            if not isinstance(child, Gtk.MenuItem):
                continue
            submenu = _get_menu_submenu(child)
            if submenu is None:
                continue
            TrayApp._close_submenus(submenu)
            if submenu.get_mapped():
                submenu.popdown()

    def _close_other_tray_menu(self, menu: Gtk.Menu) -> None:
        self._close_submenus(self.menu)
        self._close_submenus(self.control_menu)
        other = self.menu if menu is self.control_menu else self.control_menu
        if other.get_mapped():
            other.popdown()

    def _close_tray_menus(self) -> None:
        self._close_submenus(self.menu)
        self._close_submenus(self.control_menu)
        for menu in (self.menu, self.control_menu):
            if menu.get_mapped():
                menu.popdown()

    def _on_xapp_button_press(self, _icon, _x, _y, button, _time, _panel_position) -> None:
        if button not in (1, 3):
            return
        pressed_menu = self.control_menu if button == 1 else self.menu
        self._xapp_was_open = pressed_menu.get_mapped()
        self._close_tray_menus()

    def _on_xapp_button_release(self, _icon, _x, _y, button, _time, _panel_position) -> None:
        if button not in (1, 3):
            return
        was_open = self._xapp_was_open
        self._xapp_was_open = False
        if not was_open:
            return
        # XApp re-opened the same menu in its default release handler; close
        # it again so clicking the same button toggles the menu off.
        menu = self.control_menu if button == 1 else self.menu
        self._close_submenus(menu)
        if menu.get_mapped():
            menu.popdown()

    def _on_status_activate(self, icon) -> None:
        LOG.debug("Status icon left click")
        self._close_other_tray_menu(self.control_menu)
        if self.control_menu.get_mapped():
            self.control_menu.popdown()
            return
        self.control_menu.popup(
            None, None, Gtk.StatusIcon.position_menu, icon, 0,
            Gtk.get_current_event_time(),
        )

    def _on_status_popup_menu(self, icon, button, activate_time) -> None:
        LOG.debug("Status icon right click")
        self._close_other_tray_menu(self.menu)
        self.menu.popup(
            None, None, Gtk.StatusIcon.position_menu, icon, button, activate_time,
        )

    def _signal_quit(self, *_args) -> bool:
        GLib.idle_add(self._signal_quit_idle)
        return True

    def _signal_quit_idle(self) -> bool:
        self.quit()
        return False

    def _on_engine_state_threadsafe(self, state: UiState) -> None:
        with self._state_lock:
            if self._quitting:
                return
            self._pending_state = state
            if not self._state_update_id:
                self._state_update_id = GLib.idle_add(self._flush_engine_state)

    def _flush_engine_state(self) -> bool:
        with self._state_lock:
            state = self._pending_state
            self._pending_state = None
            self._state_update_id = 0
        if state is not None and not self._quitting:
            self._apply_state(state)
        return False

    def _on_notify_threadsafe(self, title: str, body: str) -> None:
        GLib.idle_add(self._show_notification, title, body)

    def _show_notification(self, title: str, body: str) -> bool:
        if self._quitting:
            return False
        try:
            subprocess.Popen(
                ["notify-send", "-a", APP_NAME, "-i", APP_ICON_NAME, title, body],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            LOG.debug("Could not show notification: %s", exc)
        return False

    def _apply_control_visibility(
        self, visibility: Tuple[bool, bool, bool, bool, bool]
    ) -> None:
        pause, previous, next_track, stop, start = visibility
        for items, visible in (
            (self._pause_items, pause),
            (self._prev_items, previous),
            (self._next_items, next_track),
            (self._stop_items, stop),
            (self._start_items, start),
        ):
            for item in items:
                if item.get_visible() != visible:
                    item.set_visible(visible)
                if item.get_sensitive() != visible:
                    item.set_sensitive(visible)
        any_controls = any(visibility)
        for separator in (
            self.post_controls_separator, self.compact_controls_separator,
        ):
            if separator.get_visible() != any_controls:
                separator.set_visible(any_controls)

    def _set_control_visibility(self, state: UiState) -> None:
        visibility = (
            state.manual_playing or state.cast_active,
            (state.manual_playing and state.manual_has_prev)
            or (state.cast_active and state.cast_has_prev),
            (state.manual_playing and state.manual_has_next)
            or (state.cast_active and state.cast_has_next),
            state.manual_active or state.cast_active,
            state.cast_restart_available,
        )
        if self.menu.get_mapped() or self.control_menu.get_mapped():
            self._pending_control_visibility = visibility
            return
        self._pending_control_visibility = None
        self._apply_control_visibility(visibility)

    def _on_playback_menu_deactivate(self, *_args) -> None:
        GLib.idle_add(self._flush_control_visibility)

    def _flush_control_visibility(self) -> bool:
        if self.menu.get_mapped() or self.control_menu.get_mapped():
            return False
        visibility = self._pending_control_visibility
        if visibility is not None:
            self._pending_control_visibility = None
            self._apply_control_visibility(visibility)
        return False

    def _apply_tray_state_icon(self, state: UiState) -> None:
        icon_state = _tray_state_icon(state)
        if icon_state == self._tray_icon_state:
            return
        self._tray_icon_state = icon_state
        icon_name = _tray_icon_name(icon_state)
        try:
            self.indicator.set_icon_full(
                icon_name, f"{APP_NAME} — {icon_state} tray icon"
            )
        except Exception as exc:
            LOG.debug("Could not set AppIndicator state icon: %s", exc)
            try:
                self.indicator.set_icon(icon_name)
            except Exception:
                pass
        if self.xapp_icon is not None:
            try:
                self.xapp_icon.set_icon_name(icon_name)
            except Exception as exc:
                LOG.debug("Could not set XApp state icon: %s", exc)
        if self.status_icon is not None:
            try:
                pixbuf = _load_tray_pixbuf(icon_state)
                if pixbuf is not None:
                    self.status_icon.set_from_pixbuf(pixbuf)
                else:
                    self.status_icon.set_from_icon_name(icon_name)
            except Exception as exc:
                LOG.debug("Could not set status icon: %s", exc)

    def _apply_state(self, state: UiState) -> bool:
        previous = self._state
        if self._quitting or state == previous:
            return False

        def changed(*fields):
            return previous is None or any(
                getattr(previous, field) != getattr(state, field) for field in fields
            )

        self._updating = True
        try:
            status = "Ready to cast" if state.status == "Idle" else state.status
            if state.manual_playing and state.manual_paused:
                status = "Paused · Direct playback"
            for item in (self.status_item, self.compact_status_item):
                _set_menu_text(item, status, max_chars=36)
            for item in (self.detail_item, self.compact_detail_item):
                _set_menu_text(item, state.detail or "No audio playing")
            properties = state.audio_properties or (
                "Audio properties unavailable" if state.detail else "No audio properties"
            )
            for item in (self.properties_item, self.compact_properties_item):
                _set_menu_text(item, properties)
            cast_paused = state.manual_paused or state.cast_paused
            if changed("manual_paused", "cast_paused", "cast_active"):
                for item in self._pause_items:
                    _set_menu_item_label(
                        item,
                        "Resume" if cast_paused else "Pause",
                        "media-playback-start" if cast_paused else "media-playback-pause",
                    )
            pause_icon = "media-playback-start" if cast_paused else "media-playback-pause"
            if pause_icon != self._pause_icon:
                self._pause_icon = pause_icon
                if not self._wayland_backend:
                    for item in self._pause_items:
                        item.set_image(_menu_icon_image(pause_icon))
            self._set_control_visibility(state)
            for field, item in (
                ("use_default_sink", self.default_item),
                ("manual_auto_stop", self.manual_auto_item),
                ("force_unity_gain", self.force_unity_item),
                ("notifications", self.notifications_item),
                ("restore_default_sink_on_quit", self.restore_sink_item),
                ("log_file_enabled", self.log_file_item),
            ):
                if changed(field):
                    item.set_active(getattr(state, field))
            for field, items in (
                ("mode", self.mode_items),
                ("startup_delay", self.startup_delay_items),
                ("discovery_method", self.discovery_method_items),
                ("discovery_timeout", self.discovery_timeout_items),
                ("discovery_retry_interval", self.discovery_retry_items),
                ("compat_codec", self.compat_codec_items),
                ("compat_bitrate", self.compat_bitrate_items),
            ):
                if changed(field):
                    item = items.get(getattr(state, field))
                    if item is not None:
                        item.set_active(True)
            if changed("mode"):
                _set_menu_text(
                    self.mode_menu_item,
                    f"Mode: {MODE_SHORT_LABELS.get(state.mode, state.mode)}",
                    dict(MODES).get(state.mode, state.mode),
                )
            if changed("compat_codec"):
                for item in self.compat_bitrate_items.values():
                    item.set_sensitive(state.compat_codec == "opus")
            if (state.renderers != self._renderer_entries
                    or (not state.renderers and state.searching != self._renderer_searching)):
                self._rebuild_renderer_menu(
                    state.renderers, state.renderer_location, state.searching,
                    getattr(state, "renderer_udns", ()),
                    getattr(state, "renderer_udn", ""),
                )
            elif changed("renderer_location", "renderer_udn"):
                self._select_renderer_menu_location(
                    state.renderer_location, getattr(state, "renderer_udn", "")
                )
            self._renderer_searching = state.searching
            renderer_label = (
                f"Renderer: {state.renderer}" if state.renderer_location else "Renderer"
            )
            _set_menu_text(self.renderer_item, renderer_label, (
                f"{state.renderer}\n{state.renderer_location}" if state.renderer_location
                else "Choose a discovered or remembered device"
            ))
            _set_menu_text(
                self.rediscover_item, "Searching…" if state.searching else "Rediscover renderer"
            )
            self.rediscover_item.set_sensitive(not state.searching)
            tooltip = "\n".join(part for part in (
                APP_NAME, status, state.detail, state.audio_properties,
                f"Renderer: {state.renderer}" if state.renderer_location else "",
            ) if part)
            if tooltip != self._tooltip:
                self._tooltip = tooltip
                if self.xapp_icon is not None:
                    self.xapp_icon.set_tooltip_text(tooltip)
                if self.status_icon is not None:
                    self.status_icon.set_tooltip_text(tooltip)
            if changed("status", "manual_paused"):
                self.indicator.set_title(f"{APP_NAME} — {status}")
            self._apply_tray_state_icon(state)
            self._state = state
        finally:
            self._updating = False
        return False

    def _on_mode_toggled(self, widget: Gtk.CheckMenuItem, mode: str) -> None:
        if self._updating or not widget.get_active():
            return
        self.engine.set_mode(mode)

    def _on_default_toggled(self, widget: Gtk.CheckMenuItem) -> None:
        if self._updating:
            return
        self.engine.set_use_default_sink(bool(widget.get_active()))

    def _on_compat_codec_toggled(self, widget: Gtk.CheckMenuItem, codec: str) -> None:
        if self._updating or not widget.get_active():
            return
        self.engine.set_compat_codec(codec)

    def _on_compat_bitrate_toggled(self, widget: Gtk.CheckMenuItem, bitrate: str) -> None:
        if self._updating or not widget.get_active():
            return
        self.engine.set_compat_bitrate(bitrate)

    def _on_manual_auto_toggled(self, widget: Gtk.CheckMenuItem) -> None:
        if self._updating:
            return
        self.engine.set_manual_auto_stop(bool(widget.get_active()))

    def _on_force_unity_toggled(self, widget: Gtk.CheckMenuItem) -> None:
        if self._updating:
            return
        self.engine.set_force_unity_gain(bool(widget.get_active()))

    def _on_discovery_method_toggled(self, widget: Gtk.CheckMenuItem, method: str) -> None:
        if self._updating or not widget.get_active():
            return
        self.engine.set_discovery_method(method)

    def _on_discovery_timeout_toggled(self, widget: Gtk.CheckMenuItem, value: float) -> None:
        if self._updating or not widget.get_active():
            return
        self.engine.set_discovery_timeout(value)

    def _on_discovery_retry_toggled(self, widget: Gtk.CheckMenuItem, value: float) -> None:
        if self._updating or not widget.get_active():
            return
        self.engine.set_discovery_retry_interval(value)

    def _on_clear_remembered(self, *_args) -> None:
        self.engine.clear_remembered_renderers()

    def _prompt_url(self, title: str, initial: str, allow_empty: bool = False) -> Optional[str]:
        dialog = Gtk.Dialog(title=title)
        dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Save" if allow_empty else "_Add", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        content = dialog.get_content_area()
        content.set_spacing(10)
        content.set_border_width(16)
        label = Gtk.Label(label="_Device description URL", use_underline=True, xalign=0)
        entry = Gtk.Entry()
        entry.set_activates_default(True)
        entry.set_width_chars(50)
        entry.set_placeholder_text("http://192.168.1.50:49494/device.xml")
        entry.set_text(initial)
        label.set_mnemonic_widget(entry)
        hint = Gtk.Label(xalign=0)
        hint.set_line_wrap(True)
        hint.set_max_width_chars(50)
        hint.get_style_context().add_class("dim-label")

        def validate(*_args):
            text = entry.get_text().strip()
            try:
                parsed = urllib.parse.urlsplit(text)
                valid = bool(parsed.scheme in ("http", "https") and parsed.hostname)
            except ValueError:
                valid = False
            valid = valid or (allow_empty and not text)
            dialog.set_response_sensitive(Gtk.ResponseType.OK, valid)
            hint.set_text(
                "Enter an http:// or https:// device description URL."
                if text and not valid else
                "Leave empty to return to automatic discovery." if allow_empty else
                "The device will be checked and saved for future use."
            )

        entry.connect("changed", validate)
        content.add(label)
        content.add(entry)
        content.add(hint)
        validate()
        dialog.show_all()
        entry.grab_focus()
        response = dialog.run()
        text = entry.get_text().strip() if response == Gtk.ResponseType.OK else None
        dialog.destroy()
        return text

    def _on_set_manual_url(self, *_args) -> None:
        initial = self._state.manual_renderer_url if self._state is not None else ""
        url = self._prompt_url("Manual renderer URL", initial, allow_empty=True)
        if url is not None:
            self.engine.set_manual_renderer_url(url)

    def _on_add_renderer_url(self, *_args) -> None:
        url = self._prompt_url("Add renderer URL", "")
        if not url:
            return
        timeout = max(
            2.0, self._state.discovery_timeout if self._state is not None else 1.5
        )
        self._run_menu_task(
            self.add_renderer_item, "Checking renderer…",
            lambda: core.fetch_renderer(url, timeout=timeout),
            self.engine.add_remembered_renderer, "Could not add renderer",
        )

    def _run_menu_task(self, item, busy_label: str, task, on_success, error_title: str) -> None:
        if self._quitting or not item.get_sensitive():
            return
        original_label = getattr(item, "_bitperfect_base_label", item.get_label())
        _set_menu_item_label(item, busy_label)
        item.set_sensitive(False)

        def finish(result, message):
            if self._quitting:
                return False
            _set_menu_item_label(item, original_label)
            item.set_sensitive(True)
            if message is not None:
                error = Gtk.MessageDialog(
                    message_type=Gtk.MessageType.ERROR,
                    buttons=Gtk.ButtonsType.OK,
                    text=error_title,
                )
                error.format_secondary_text(message)
                error.run()
                error.destroy()
            else:
                on_success(result)
            return False

        def work():
            try:
                result = task()
            except Exception as exc:
                GLib.idle_add(finish, None, str(exc))
            else:
                GLib.idle_add(finish, result, None)

        threading.Thread(target=work, name="dlna-menu-task", daemon=True).start()

    def _on_notifications_toggled(self, widget: Gtk.CheckMenuItem) -> None:
        if self._updating:
            return
        self.engine.set_notifications(bool(widget.get_active()))

    def _on_restore_sink_toggled(self, widget: Gtk.CheckMenuItem) -> None:
        if self._updating:
            return
        self.engine.set_restore_default_sink_on_quit(bool(widget.get_active()))

    def _on_log_file_toggled(self, widget: Gtk.CheckMenuItem) -> None:
        if self._updating:
            return
        self.engine.set_log_file_enabled(bool(widget.get_active()))

    def _on_clear_log(self, *_args) -> None:
        if clear_log_files():
            return
        error = Gtk.MessageDialog(
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.OK,
            text="Could not clear log file",
        )
        error.format_secondary_text(str(LOG_FILE))
        error.run()
        error.destroy()

    def _on_startup_delay_toggled(self, widget: Gtk.CheckMenuItem, value: float) -> None:
        if self._updating or not widget.get_active():
            return
        self.engine.set_startup_delay(value)

    def _queue_menu_resize(self) -> None:
        if self.menu.get_mapped() or self.renderer_menu.get_mapped():
            return
        self.renderer_menu.queue_resize()
        self.menu.queue_resize()

    def _append_renderer_actions(self, menu: Gtk.Menu) -> None:
        for item in getattr(self, "_renderer_actions", ()):
            menu.append(item)
            item.show()

    def _detach_renderer_actions(self) -> None:
        for item in getattr(self, "_renderer_actions", ()):
            parent = item.get_parent()
            if parent is not None:
                parent.remove(item)

    def _rebuild_renderer_menu(
        self,
        renderers: Tuple[Tuple[str, str], ...],
        selected_location: str,
        searching: bool,
        renderer_udns: Tuple[str, ...] = (),
        selected_udn: str = "",
    ) -> None:
        self._renderer_entries = renderers
        self._renderer_searching = searching
        self.renderer_radio_items = {}
        self._renderer_radio_by_id = {}
        self._renderer_no_selection = None
        entries: List[Tuple[str, str, str]] = []
        for index, entry in enumerate(renderers):
            if len(entry) >= 3:
                name, location, udn = entry[0], entry[1], entry[2]
            else:
                name, location = entry[0], entry[1]
                udn = renderer_udns[index] if index < len(renderer_udns) else ""
            entries.append((name, location, str(udn or "")))
        old_menu = self.renderer_menu
        renderer_mapped = old_menu is not None and old_menu.get_mapped()
        main_mapped = self.menu.get_mapped()
        # Detach first: rebuilding must not destroy the action rows.
        self._detach_renderer_actions()
        if old_menu is not None and not renderer_mapped and not main_mapped:
            # Reuse the closed menu (keeps DBusMenu hosts in sync).
            menu = old_menu
            for child in menu.get_children():
                menu.remove(child)
                child.destroy()
        else:
            menu = Gtk.Menu()
        if not entries:
            placeholder = _icon_menu_item(
                "Searching for DLNA devices..." if searching else "No DLNA devices found",
                "edit-find",
            )
            placeholder.connect("activate", lambda *_: self.engine.rediscover())
            placeholder.set_sensitive(not searching)
            placeholder.set_tooltip_text(
                "Looking for devices on your network" if searching else "Click to search again"
            )
            menu.append(placeholder)
            menu.show_all()
            max_width = 0
        else:
            counts: Dict[str, int] = {}
            pair_counts: Dict[Tuple[str, str], int] = {}
            for name, location, _udn in entries:
                counts[name] = counts.get(name, 0) + 1
                pair_counts[(name, location)] = pair_counts.get((name, location), 0) + 1
            # GTK will not deactivate the last active radio item. Keep an
            # invisible group member for the disconnected/unselected state.
            group = Gtk.RadioMenuItem()
            group.set_no_show_all(True)
            group.set_active(True)
            menu.append(group)
            self._renderer_no_selection = group
            max_width = 0
            for name, location, udn in entries:
                label = name
                if counts.get(name, 0) > 1:
                    host = urllib.parse.urlsplit(location).netloc or location
                    label = f"{name} ({host})"
                    if pair_counts.get((name, location), 0) > 1 and udn:
                        label = f"{name} ({host}, {udn.split(':')[-1][:8]})"
                item = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
                item.set_use_underline(False)
                _configure_menu_label(item, chars=56)
                _set_menu_text(item, label, f"{name}\n{location}")
                selected = (
                    bool(selected_udn) and udn == selected_udn
                ) or (
                    not selected_udn and location == selected_location
                )
                if selected:
                    item.set_active(True)
                item.connect("toggled", self._on_renderer_toggled, location, udn)
                menu.append(item)
                # Keep the location key for callers that only know the URL;
                # use the identity map when UDNs disambiguate duplicates.
                self.renderer_radio_items[location] = item
                identity = f"udn:{udn}" if udn else f"loc:{location}"
                self._renderer_radio_by_id[identity] = item
                item.show_all()
                _min_width, natural_width = item.get_preferred_width()
                max_width = max(max_width, natural_width)
            menu.show_all()
        self._append_renderer_actions(menu)
        if max_width:
            menu.set_size_request(max_width + 16, -1)
        else:
            menu.set_size_request(-1, -1)
        if menu is not old_menu:
            if old_menu is not None and renderer_mapped:
                old_menu.popdown()
            self.renderer_menu = menu
            _set_menu_submenu(self.renderer_item, menu)
            if old_menu is not None:
                old_menu.destroy()
            if renderer_mapped and main_mapped:
                # Reopen the submenu at the same place with the new contents.
                menu.popup_at_widget(
                    self.renderer_item, Gdk.Gravity.EAST, Gdk.Gravity.NORTH_WEST, None
                )
        self._queue_menu_resize()

    def _select_renderer_menu_location(
        self, location: str, udn: str = ""
    ) -> None:
        item = None
        if udn:
            item = getattr(self, "_renderer_radio_by_id", {}).get(f"udn:{udn}")
        if item is None:
            item = self.renderer_radio_items.get(location, self._renderer_no_selection)
        if item is not None:
            item.set_active(True)

    def _on_renderer_toggled(
        self, widget: Gtk.CheckMenuItem, location: str, udn: str = ""
    ) -> None:
        if self._updating or not widget.get_active():
            return
        if udn:
            self.engine.select_renderer(location, udn)
        else:
            self.engine.select_renderer(location)

    def _on_autostart_toggled(self, widget: Gtk.CheckMenuItem) -> None:
        if self._updating:
            return
        enabled = bool(widget.get_active())
        if not set_autostart(enabled):
            self._updating = True
            try:
                widget.set_active(not enabled)
            finally:
                self._updating = False

    def _on_about(self, *_args) -> None:
        dialog = Gtk.AboutDialog()
        dialog.set_program_name(APP_NAME)
        dialog.set_version(APP_VERSION)
        dialog.set_comments(APP_DESCRIPTION)
        dialog.set_website(APP_WEBSITE)
        dialog.set_website_label(f"GitHub page: {APP_WEBSITE}")
        dialog.set_authors([f"Created by {APP_AUTHOR}"])
        dialog.set_copyright(f"Created by {APP_AUTHOR} · Copyright © 2026 {APP_AUTHOR}")
        try:
            logo = GdkPixbuf.Pixbuf.new_from_file_at_size(
                str(_app_icon_file()), 96, 96
            )
            dialog.set_logo(logo)
        except Exception:
            dialog.set_logo_icon_name(APP_ICON_NAME)
        dialog.set_license_type(Gtk.License.GPL_3_0)
        dialog.set_wrap_license(True)
        dialog.connect("response", lambda d, _response: d.destroy())
        dialog.show_all()
        dialog.present()

    def _run_chooser(self, dialog) -> Optional[List[str]]:
        """Run one file chooser at a time, reopening in the last used folder."""
        if self._chooser is not None:
            dialog.destroy()
            self._chooser.present()
            return None
        last = self.engine.settings.get("last_cast_dir")
        if isinstance(last, str) and os.path.isdir(last):
            dialog.set_current_folder(last)
        self._chooser = dialog
        try:
            if dialog.run() != Gtk.ResponseType.OK:
                return None
            current = dialog.get_current_folder()
            if current:
                self.engine.remember_cast_dir(current)
            return dialog.get_filenames()
        finally:
            self._chooser = None
            dialog.destroy()

    def _on_cast_file(self, *_args) -> None:
        dialog = Gtk.FileChooserDialog(
            title="Cast audio files",
            action=Gtk.FileChooserAction.OPEN,
        )
        dialog.set_select_multiple(True)
        dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Cast", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        audio_filter = Gtk.FileFilter()
        audio_filter.set_name("Audio files")
        for extension in sorted(direct.MIME_TYPES):
            # Gtk.FileFilter patterns are case-sensitive.
            pattern = "*" + "".join(
                f"[{char.lower()}{char.upper()}]" if char.isalpha() else char
                for char in extension
            )
            audio_filter.add_pattern(pattern)
        dialog.add_filter(audio_filter)
        all_filter = Gtk.FileFilter()
        all_filter.set_name("All files")
        all_filter.add_pattern("*")
        dialog.add_filter(all_filter)
        filenames = self._run_chooser(dialog)
        if filenames:
            self.engine.request_manual_files(filenames)

    def _on_cast_folder(self, *_args) -> None:
        dialog = Gtk.FileChooserDialog(
            title="Cast audio folder",
            action=Gtk.FileChooserAction.SELECT_FOLDER,
        )
        dialog.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Cast", Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        selected = self._run_chooser(dialog)
        folder = selected[0] if selected else None
        if not folder:
            return
        def on_files(files):
            if not files:
                message = Gtk.MessageDialog(
                    message_type=Gtk.MessageType.INFO,
                    buttons=Gtk.ButtonsType.OK,
                    text="No audio files found",
                )
                message.format_secondary_text(f"No supported audio files in {folder}")
                message.run()
                message.destroy()
                return
            self.engine.request_manual_files([str(path) for path in files])

        self._run_menu_task(
            self.cast_folder_item, "Scanning folder…",
            lambda: collect_audio_files(Path(folder)), on_files, "Could not read folder",
        )

    def _on_toggle_pause(self, *_args) -> None:
        self.engine.toggle_cast_pause()

    def _on_cancel_manual(self, *_args) -> None:
        self.engine.stop_cast()

    def _on_start_cast(self, *_args) -> None:
        self.engine.start_cast()

    def _on_open_log(self, *_args) -> None:
        try:
            Gtk.show_uri(None, LOG_FILE.as_uri(), Gdk.CURRENT_TIME)
        except Exception as exc:
            LOG.debug("Could not open log file: %s", exc)

    def run(self) -> None:
        self.engine.start()
        try:
            Gtk.main()
        finally:
            self.engine.stop()

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        with self._state_lock:
            self._pending_state = None
            if self._state_update_id:
                GLib.source_remove(self._state_update_id)
                self._state_update_id = 0
        # Leave the GTK loop promptly; run() waits for cleanup afterwards.
        self.engine.stop(wait=False)
        Gtk.main_quit()


# ── Logging / main ────────────────────────────────────────────────────────────

_LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
_LOG_HANDLER_LOCK = threading.RLock()
_FILE_LOG_HANDLER: Optional[logging.Handler] = None
_NULL_LOG_HANDLER = logging.NullHandler()


def _open_file_log_handler() -> Optional[logging.Handler]:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            LOG_FILE, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
        )
    except Exception:
        return None
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    return handler


def _install_file_log_handler_locked() -> bool:
    global _FILE_LOG_HANDLER
    if _FILE_LOG_HANDLER is not None:
        return True
    handler = _open_file_log_handler()
    if handler is None:
        return False
    LOG.addHandler(handler)
    _FILE_LOG_HANDLER = handler
    return True


def _remove_file_log_handler_locked() -> None:
    global _FILE_LOG_HANDLER
    handler = _FILE_LOG_HANDLER
    _FILE_LOG_HANDLER = None
    if handler is None:
        return
    LOG.removeHandler(handler)
    try:
        handler.acquire()
        try:
            handler.flush()
            handler.close()
        finally:
            handler.release()
    except Exception:
        pass


def setup_logging(debug: bool, log_to_file: bool = True) -> None:
    global _FILE_LOG_HANDLER
    with _LOG_HANDLER_LOCK:
        for handler in list(LOG.handlers):
            LOG.removeHandler(handler)
            if handler is _NULL_LOG_HANDLER:
                continue
            try:
                handler.close()
            except Exception:
                pass
        _FILE_LOG_HANDLER = None
        LOG.setLevel(logging.DEBUG if debug else logging.INFO)
        LOG.propagate = False
        LOG.addHandler(_NULL_LOG_HANDLER)
        if log_to_file and not _install_file_log_handler_locked():
            fallback = logging.StreamHandler(sys.stderr)
            fallback.setFormatter(logging.Formatter(_LOG_FORMAT))
            LOG.addHandler(fallback)


def set_file_logging(enabled: bool) -> bool:
    with _LOG_HANDLER_LOCK:
        if enabled:
            return _install_file_log_handler_locked()
        _remove_file_log_handler_locked()
        return False


def clear_log_files() -> bool:
    with _LOG_HANDLER_LOCK:
        was_enabled = _FILE_LOG_HANDLER is not None
        _remove_file_log_handler_locked()
        paths = [LOG_FILE]
        try:
            if LOG_FILE.parent.exists():
                paths.extend(LOG_FILE.parent.glob(f"{LOG_FILE.name}.*"))
        except Exception:
            pass
        ok = True
        for path in paths:
            try:
                if path.exists():
                    path.unlink()
            except Exception:
                ok = False
        if was_enabled:
            _install_file_log_handler_locked()
        return ok


def run_headless(debug: bool) -> int:
    stop = threading.Event()
    state_holder = {}

    def on_state(state: UiState) -> None:
        state_holder["state"] = state
        print(f"[{state.mode}] {state.renderer} | {state.status} | {state.detail}", flush=True)

    def handle_signal(*_args):
        stop.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    engine = Engine(on_state)
    engine.start()
    try:
        while not stop.wait(0.5):
            pass
    finally:
        engine.stop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Bitperfect DLNA GTK tray app")
    parser.add_argument("--debug", action="store_true", help="enable debug logging")
    parser.add_argument("--no-tray", action="store_true", help="run the engine only (for debugging)")
    args = parser.parse_args()

    settings = load_settings()
    setup_logging(
        args.debug, log_to_file=bool(settings.get("log_file_enabled", True))
    )
    if args.no_tray:
        return run_headless(args.debug)

    # Single instance.
    lock_path = Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / "bitperfect-dlna.lock"
    lock_file = open(lock_path, "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Bitperfect DLNA is already running", file=sys.stderr)
        return 0

    install_user_icons()
    app = TrayApp()
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
