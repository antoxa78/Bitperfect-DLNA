#!/usr/bin/env python3
"""Follow fooyin's MPRIS playback and cast bit-perfect original files to DLNA.

Fooyin keeps its normal queue, library and controls, but its own audio output is
routed to a silent PulseAudio sink (so pa-dlna and the speakers stay quiet).
This bridge watches org.mpris.MediaPlayer2.fooyin:

  * local files are served byte-for-byte with HTTP Range support and sent to
    the DLNA renderer instead of transcoded audio;
  * internet-radio entries are passed through as their original stream URL;
  * play/pause/stop and seek are forwarded to the renderer (AVTransport);
  * metadata/title changes on the same stream update the renderer in place via
    SetNextAVTransportURI.

Run as a user service; needs Gio/GLib (PyGObject), pactl and a running fooyin.
"""

from __future__ import annotations

import argparse
import html
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Optional, Tuple

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("GLibUnix", "2.0")
from gi.repository import Gio, GLib, GLibUnix

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dlna_cast_file as direct  # noqa: E402
import dlna_cast_state as cast_state  # noqa: E402
import dlna_pulse_cast as bridge  # noqa: E402


MPRIS_DEST = "org.mpris.MediaPlayer2.fooyin"
MPRIS_PATH = "/org/mpris/MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"


def log(message: str) -> None:
    print(f"fooyin-dlna: {message}", flush=True)


def normalize_track_url(raw: str) -> Optional[Tuple[str, object]]:
    """Return ('url', http_url) or ('file', Path) for fooyin's xesam:url.

    Fooyin reports radio entries as ``file:https://…`` (and local files as
    ``file:///…``), so the http(s) form must be checked before the file scheme.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.startswith("file:http://") or raw.startswith("file:https://"):
        return "url", raw[len("file:"):]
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


def format_seek_target(ms: int) -> str:
    ms = max(0, int(ms))
    return f"{ms // 3_600_000:02d}:{(ms // 60_000) % 60:02d}:{(ms // 1000) % 60:02d}.{ms % 1000:03d}"


def guess_url_mime(url: str) -> str:
    suffix = Path(urllib.parse.urlsplit(url).path).suffix.lower()
    return direct.MIME_TYPES.get(suffix, "audio/mpeg")


class FooyinMpris:
    def __init__(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._seek_subscription: Optional[int] = None

    def _get(self, prop: str):
        result = self.bus.call_sync(
            MPRIS_DEST, MPRIS_PATH,
            "org.freedesktop.DBus.Properties", "Get",
            GLib.Variant("(ss)", (PLAYER_IFACE, prop)),
            GLib.VariantType("(v)"),
            Gio.DBusCallFlags.NONE, 1200, None,
        )
        return result.unpack()[0]

    def snapshot(self) -> Optional[dict]:
        try:
            status = str(self._get("PlaybackStatus"))
            metadata = self._get("Metadata") or {}
            position = int(self._get("Position") or 0)
            return {"status": status, "metadata": metadata, "position_us": position}
        except Exception:
            return None

    def subscribe_seeked(self, callback) -> None:
        def handler(_conn, _sender, _path, _iface, _signal, params):
            try:
                callback(int(params.unpack()[0]))
            except Exception:
                pass

        self._seek_subscription = self.bus.signal_subscribe(
            MPRIS_DEST, PLAYER_IFACE, "Seeked", MPRIS_PATH,
            None, Gio.DBusSignalFlags.NONE, handler,
        )


class FooyinSilentSink:
    """Null sink that swallows fooyin's own audio so pa-dlna/pa won't cast it."""

    def __init__(self, name: str):
        self.name = name
        self.module_id: Optional[str] = None
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None

    @staticmethod
    def _pactl(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["pactl", *args], text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def _sink_index(self) -> Optional[int]:
        result = self._pactl("list", "short", "sinks")
        for line in result.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                parts = line.split()
            if len(parts) >= 2 and parts[1].strip() == self.name:
                try:
                    return int(parts[0].strip())
                except ValueError:
                    pass
        return None

    def _ensure_sink_locked(self) -> Optional[int]:
        index = self._sink_index()
        if index is not None:
            return index
        result = self._pactl(
            "load-module", "module-null-sink",
            f"sink_name={self.name}",
            "sink_properties=device.description=Fooyin_Silent",
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None
        if self.module_id is None:
            self.module_id = result.stdout.strip().splitlines()[0].strip()
        return self._sink_index()

    def route_fooyin(self) -> None:
        with self.lock:
            silent_index = self._ensure_sink_locked()
            if silent_index is None:
                return
            result = self._pactl("list", "sink-inputs")
            chunks = re.split(r"(?m)^Sink Input #(\d+)\s*$", result.stdout)
            for i in range(1, len(chunks) - 1, 2):
                input_id = chunks[i].strip()
                block = chunks[i + 1]
                if not re.search(r'application\.name\s*=\s*"fooyin"', block):
                    continue
                match = re.search(r"(?m)^\s*Sink:\s*(\d+)", block)
                if match and int(match.group(1)) == silent_index:
                    continue
                self._pactl("move-sink-input", input_id, self.name)

    def start_watcher(self) -> None:
        self.route_fooyin()
        self._thread = threading.Thread(
            target=self._watch_loop, name="fooyin-pulse-watch", daemon=True
        )
        self._thread.start()

    def _watch_loop(self) -> None:
        try:
            self._proc = subprocess.Popen(
                ["pactl", "subscribe"], text=True,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            assert self._proc.stdout is not None
            for line in self._proc.stdout:
                if self._stop.is_set():
                    break
                if "sink-input" in line or "sink" in line:
                    try:
                        self.route_fooyin()
                    except Exception:
                        pass
        except Exception:
            pass

    def stop_watcher(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def restore_and_cleanup(self) -> None:
        self.stop_watcher()
        with self.lock:
            silent_index = self._sink_index()
            default_sink = self._pactl("get-default-sink").stdout.strip()
            if silent_index is not None and default_sink and default_sink != self.name:
                result = self._pactl("list", "sink-inputs")
                chunks = re.split(r"(?m)^Sink Input #(\d+)\s*$", result.stdout)
                for i in range(1, len(chunks) - 1, 2):
                    input_id = chunks[i].strip()
                    block = chunks[i + 1]
                    if not re.search(r'application\.name\s*=\s*"fooyin"', block):
                        continue
                    match = re.search(r"(?m)^\s*Sink:\s*(\d+)", block)
                    if match and int(match.group(1)) == silent_index:
                        self._pactl("move-sink-input", input_id, default_sink)
            if self.module_id:
                self._pactl("unload-module", self.module_id)
                self.module_id = None


class FooyinDlnaBridge:
    def __init__(self, args):
        self.args = args
        self.mpris = FooyinMpris()
        self.silent = FooyinSilentSink(args.sink)
        self.renderer: Optional[bridge.Renderer] = None
        self.renderer_last_try = 0.0
        self._timeout_id: Optional[int] = None

        self.active_key: Optional[str] = None
        self.active_url: Optional[str] = None
        self.active_mime: Optional[str] = None
        self.active_meta_key: Optional[tuple] = None
        self.active_server: Optional[direct.FileServer] = None
        self.active_seekable = False
        self.pending_resume_seek_us = 0
        self.seek_pending_us: Optional[int] = None
        self.play_grace_until = 0.0
        self.cast_not_before = 0.0
        self.last_state = "STOPPED"
        self.last_error = ""

    # ── Renderer discovery / SOAP helpers ─────────────────────────────────

    def get_renderer(self) -> Optional[bridge.Renderer]:
        if self.renderer is not None:
            return self.renderer
        now = time.monotonic()
        if now - self.renderer_last_try < 5.0:
            return None
        self.renderer_last_try = now
        try:
            self.renderer = bridge.resolve_renderer(self.args.location, self.args.name)
            log(f'renderer "{self.renderer.friendly_name}" at {self.renderer.location}')
        except Exception as exc:
            if self.args.verbose:
                log(f"renderer discovery failed: {exc}")
            self.renderer = None
        return self.renderer

    def drop_renderer(self, reason: str) -> None:
        if self.renderer is not None or self.args.verbose:
            log(f"renderer unavailable: {reason}")
        self.renderer = None
        self.renderer_last_try = time.monotonic()

    def _call(self, renderer: bridge.Renderer, action: str, args: dict, timeout: float = 3.0) -> str:
        return bridge.soap_call(
            renderer.avtransport_control, renderer.avtransport_type,
            action, args, timeout=timeout,
        )

    def _state_and_uri(self, renderer: bridge.Renderer) -> Tuple[str, str]:
        info = self._call(renderer, "GetTransportInfo", {"InstanceID": "0"})
        media = self._call(renderer, "GetMediaInfo", {"InstanceID": "0"})
        state_match = re.search(r"<CurrentTransportState>([^<]*)</CurrentTransportState>", info)
        uri_match = re.search(r"<CurrentURI>([^<]*)</CurrentURI>", media)
        state = state_match.group(1) if state_match else "UNKNOWN"
        uri = html.unescape(uri_match.group(1)) if uri_match else ""
        return state, uri

    def _ensure_volume(self, renderer: bridge.Renderer) -> None:
        if not (renderer.rendering_control and renderer.rendering_control_type):
            return
        try:
            bridge.soap_call(renderer.rendering_control, renderer.rendering_control_type,
                             "SetMute", {"InstanceID": "0", "Channel": "Master", "DesiredMute": "0"},
                             timeout=2.0)
            bridge.soap_call(renderer.rendering_control, renderer.rendering_control_type,
                             "SetVolume", {"InstanceID": "0", "Channel": "Master", "DesiredVolume": "100"},
                             timeout=2.0)
        except Exception as exc:
            if self.args.verbose:
                log(f"volume setup failed: {exc}")

    def _didl(self, url: str, mime: str, metadata: dict) -> str:
        title = str(metadata.get("title") or "")
        artist = str(metadata.get("artist") or "")
        album = str(metadata.get("album") or "")
        duration_ms = int(int(metadata.get("length_us") or 0) // 1000)
        return direct.didl_lite(url, mime, title, artist, album, duration_ms)

    def _seek(self, renderer: bridge.Renderer, position_us: int) -> None:
        target = format_seek_target(int(position_us) // 1000)
        self._call(renderer, "Seek", {
            "InstanceID": "0",
            "Unit": "REL_TIME",
            "Target": target,
        })

    def _try_seek(self, renderer: bridge.Renderer, position_us: int) -> None:
        try:
            self._seek(renderer, position_us)
        except Exception as exc:
            if self.args.verbose:
                log(f"seek ignored: {exc}")

    # ── Cast state management ─────────────────────────────────────────────

    def reset_cast(self, stop_renderer: bool) -> None:
        if stop_renderer:
            renderer = self.renderer
            if renderer is not None:
                try:
                    self._call(renderer, "Stop", {"InstanceID": "0"}, timeout=2.0)
                except Exception:
                    pass
        if self.active_server is not None:
            try:
                self.active_server.shutdown()
            except Exception:
                pass
        self.active_key = None
        self.active_url = None
        self.active_mime = None
        self.active_meta_key = None
        self.active_server = None
        self.active_seekable = False
        self.pending_resume_seek_us = 0
        self.play_grace_until = 0.0

    def _prepare_url(self, renderer: bridge.Renderer, kind: str, source) -> Tuple[str, str, Optional[direct.FileServer]]:
        if kind == "file":
            path = Path(source)
            if not path.is_file():
                raise RuntimeError(f"not a file: {path}")
            mime = direct.mime_for(path)
            server = direct.FileServer(path, mime, 0)
            server.start()
            remote_host = urllib.parse.urlsplit(renderer.location).hostname or "127.0.0.1"
            ip = bridge.local_ip_for(remote_host)
            url = f"http://{ip}:{server.port}{server.track_path}"
            return url, mime, server
        url = str(source)
        return url, guess_url_mime(url), None

    def start_cast(
        self,
        renderer: bridge.Renderer,
        key: str,
        kind: str,
        source,
        metadata: dict,
        position_us: int,
        autoplay: bool,
    ) -> None:
        url, mime, server = self._prepare_url(renderer, kind, source)
        try:
            self._ensure_volume(renderer)
            self._call(renderer, "SetAVTransportURI", {
                "InstanceID": "0",
                "CurrentURI": url,
                "CurrentURIMetaData": self._didl(url, mime, metadata),
            })
            if autoplay:
                self._call(renderer, "Play", {"InstanceID": "0", "Speed": "1"})
                self.play_grace_until = time.monotonic() + 2.5
                if server is not None and position_us > 1_000_000:
                    self._try_seek(renderer, position_us)
            else:
                self.pending_resume_seek_us = position_us if server is not None and position_us > 1_000_000 else 0
        except Exception:
            if server is not None:
                server.shutdown()
            raise

        old_server = self.active_server
        self.active_key = key
        self.active_url = url
        self.active_mime = mime
        self.active_meta_key = (metadata.get("title"), metadata.get("artist"), metadata.get("album"), metadata.get("length_us"))
        self.active_server = server
        self.active_seekable = server is not None
        if old_server is not None:
            old_server.shutdown()
        title = metadata.get("title") or url
        log(f"{'playing' if autoplay else 'loaded'}: {title} -> {url}")

    def ensure_playing(
        self,
        renderer: bridge.Renderer,
        metadata: dict,
        meta_key: tuple,
        position_us: int,
    ) -> None:
        if meta_key != self.active_meta_key and self.active_url is not None:
            # Same stream/file, new title/artist (internet radio ICY updates).
            try:
                self._call(renderer, "SetNextAVTransportURI", {
                    "InstanceID": "0",
                    "NextURI": self.active_url,
                    "NextURIMetaData": self._didl(self.active_url, self.active_mime or "audio/mpeg", metadata),
                })
                self.active_meta_key = meta_key
                if self.args.verbose:
                    log(f"metadata updated: {metadata.get('title')}")
            except Exception:
                pass

        state, uri = self._state_and_uri(renderer)
        self.last_state = state
        now = time.monotonic()
        if self.active_url is not None and uri != self.active_url and state not in ("TRANSITIONING",):
            # Another controller (or a previous pa-dlna session) replaced our stream.
            self._enqueue_restore(renderer, metadata, position_us)
            return
        if state in ("PLAYING", "TRANSITIONING"):
            return
        if now < self.play_grace_until:
            return
        if state in ("PAUSED_PLAYBACK", "STOPPED") and uri == self.active_url:
            if state == "PAUSED_PLAYBACK" or not self.active_seekable:
                # Resume the existing stream/item; do not re-open a live stream
                # (a seek/restart on an endless radio URL is not useful).
                try:
                    self._call(renderer, "Play", {"InstanceID": "0", "Speed": "1"})
                    self.play_grace_until = time.monotonic() + 2.5
                    if self.active_seekable and position_us > 1_000_000:
                        self._try_seek(renderer, position_us)
                except Exception:
                    raise
                return
        if state in ("PAUSED_PLAYBACK", "STOPPED", "NO_MEDIA_PRESENT", "UNKNOWN"):
            self._enqueue_restore(renderer, metadata, position_us)

    def _enqueue_restore(self, renderer: bridge.Renderer, metadata: dict, position_us: int) -> None:
        url = self.active_url
        if url is None:
            return
        try:
            self._call(renderer, "SetAVTransportURI", {
                "InstanceID": "0",
                "CurrentURI": url,
                "CurrentURIMetaData": self._didl(url, self.active_mime or "audio/mpeg", metadata),
            })
            self._call(renderer, "Play", {"InstanceID": "0", "Speed": "1"})
            self.play_grace_until = time.monotonic() + 2.5
            if self.active_seekable and position_us > 1_000_000:
                self._try_seek(renderer, position_us)
        except Exception:
            raise

    def ensure_paused(
        self,
        renderer: bridge.Renderer,
        metadata: dict,
        meta_key: tuple,
    ) -> None:
        if meta_key != self.active_meta_key and self.active_url is not None:
            try:
                self._call(renderer, "SetNextAVTransportURI", {
                    "InstanceID": "0",
                    "NextURI": self.active_url,
                    "NextURIMetaData": self._didl(self.active_url, self.active_mime or "audio/mpeg", metadata),
                })
                self.active_meta_key = meta_key
            except Exception:
                pass
        state, _uri = self._state_and_uri(renderer)
        self.last_state = state
        if state in ("PLAYING", "TRANSITIONING"):
            try:
                self._call(renderer, "Pause", {"InstanceID": "0"})
            except Exception:
                pass

    # ── Manual-cast override (fooyin Run Services) ───────────────────────

    def manual_override_active(self) -> bool:
        data = cast_state.read_override()
        if not data:
            return False
        mode = str(data.get("mode") or "")
        pid = int(data.get("pid") or 0)
        url = str(data.get("url") or "")
        try:
            age = time.time() - float(data.get("created") or 0)
        except (TypeError, ValueError):
            age = 0.0

        if mode == "file":
            if cast_state.pid_alive(pid):
                return True
            cast_state.clear_override()
            return False

        if mode == "url":
            renderer = self.get_renderer()
            if renderer is None:
                if age < 8.0:
                    return True
                cast_state.clear_override()
                return False
            try:
                state, uri = self._state_and_uri(renderer)
            except Exception:
                # Renderer temporarily unreachable: keep yielding briefly.
                return age < 30.0
            if age < 4.0 and uri != url:
                # The casting script may still be doing SSDP discovery.
                return True
            if uri == url and state in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"):
                return True
            cast_state.clear_override()
            return False

        cast_state.clear_override()
        return False

    # ── Periodic sync with fooyin ────────────────────────────────────────

    def tick(self) -> bool:
        try:
            self.silent.route_fooyin()
            if self.manual_override_active():
                # A Run-Services cast (dlna_cast_file.py) owns the renderer.
                # Step aside without stopping it, then resume fooyin when the
                # manual cast ends.
                if self.active_key is not None:
                    self.reset_cast(stop_renderer=False)
                    log("manual cast active — bridge suspended")
                return True

            snapshot = self.mpris.snapshot()
            if snapshot is None:
                if self.active_key is not None:
                    self.reset_cast(stop_renderer=True)
                return True

            status = snapshot["status"]
            meta = snapshot["metadata"] or {}
            position_us = int(snapshot["position_us"] or 0)

            artist_value = meta.get("xesam:artist")
            if isinstance(artist_value, list):
                artist = ", ".join(str(x) for x in artist_value if str(x))
            else:
                artist = str(artist_value or "")
            title = str(meta.get("xesam:title") or "")
            album = str(meta.get("xesam:album") or "")
            length_us = int(meta.get("mpris:length") or 0)
            trackid = str(meta.get("mpris:trackid") or "")
            raw_url = str(meta.get("xesam:url") or "")
            metadata = {
                "title": title,
                "artist": artist,
                "album": album,
                "length_us": length_us,
            }
            meta_key = (title, artist, album, length_us)
            normalized = normalize_track_url(raw_url)

            seek_us = self.seek_pending_us
            self.seek_pending_us = None

            if normalized is None or status == "Stopped":
                if self.active_key is not None:
                    self.reset_cast(stop_renderer=True)
                return True

            kind, source = normalized
            if kind == "url":
                key = f"url:{source}"
            else:
                key = f"file:{trackid}|{source}"

            if kind == "file" and not Path(source).is_file():
                if self.active_key is not None:
                    self.reset_cast(stop_renderer=True)
                if self.args.verbose:
                    log(f"missing file: {source}")
                return True

            if self.active_key is None and time.monotonic() < self.cast_not_before:
                return True

            renderer = self.get_renderer()
            if renderer is None:
                return True

            if self.active_key is None:
                if status == "Playing":
                    try:
                        self.start_cast(renderer, key, kind, source, metadata, position_us, autoplay=True)
                    except RuntimeError:
                        return True
                    self.pending_resume_seek_us = 0
                elif status == "Paused":
                    # Preload the track paused so Play can start immediately.
                    try:
                        self.start_cast(renderer, key, kind, source, metadata, position_us, autoplay=False)
                    except RuntimeError:
                        return True
            elif key != self.active_key:
                self.start_cast(renderer, key, kind, source, metadata, position_us,
                                autoplay=(status == "Playing"))
                if status == "Playing":
                    self.pending_resume_seek_us = 0
            elif status == "Playing":
                self.ensure_playing(renderer, metadata, meta_key, position_us)
                if self.pending_resume_seek_us > 0:
                    self._try_seek(renderer, self.pending_resume_seek_us)
                    self.pending_resume_seek_us = 0
            elif status == "Paused":
                self.ensure_paused(renderer, metadata, meta_key)

            if seek_us is not None and self.active_key is not None and status != "Stopped":
                if self.active_seekable:
                    self._try_seek(renderer, max(0, seek_us))
        except Exception as exc:
            message = f"{exc.__class__.__name__}: {exc}"
            if message != self.last_error:
                log(f"error: {message}")
                self.last_error = message
            self.reset_cast(stop_renderer=False)
            self.drop_renderer(message)
        return True

    def on_seeked(self, position_us: int) -> None:
        self.seek_pending_us = max(0, int(position_us))

    def start(self) -> None:
        self.silent.start_watcher()
        # Give pa-dlna a moment to notice its sink-input was moved away and
        # close its HTTP stream cleanly before we replace the renderer's URI
        # with our direct-file stream.
        self.cast_not_before = time.monotonic() + 1.5
        self.mpris.subscribe_seeked(self.on_seeked)
        interval_ms = max(100, int(self.args.interval * 1000))
        self._timeout_id = GLib.timeout_add(interval_ms, self.tick)

    def cleanup(self) -> None:
        if self._timeout_id is not None:
            GLib.source_remove(self._timeout_id)
            self._timeout_id = None
        try:
            self.reset_cast(stop_renderer=True)
        except Exception:
            pass
        try:
            self.silent.restore_and_cleanup()
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Follow fooyin MPRIS playback and cast original files/streams to a DLNA renderer."
    )
    parser.add_argument("--location", help="renderer device description URL (skips SSDP discovery)")
    parser.add_argument("--name", default="", help="friendly-name substring when choosing a renderer")
    parser.add_argument("--sink", default="fooyin_silent", help="silent PulseAudio sink for fooyin's own audio")
    parser.add_argument("--interval", type=float, default=0.35, help="MPRIS poll interval in seconds")
    parser.add_argument("--verbose", "-v", action="store_true", help="log extra diagnostics")
    args = parser.parse_args()

    bridge_instance = FooyinDlnaBridge(args)
    loop = GLib.MainLoop()

    def request_stop(*_args):
        loop.quit()
        return True

    GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, request_stop)
    GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, request_stop)

    log("starting (watching org.mpris.MediaPlayer2.fooyin)")
    try:
        bridge_instance.start()
        loop.run()
    finally:
        bridge_instance.cleanup()
        log("stopped")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
