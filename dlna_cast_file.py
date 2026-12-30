#!/usr/bin/env python3
"""Cast one local audio file directly to a DLNA renderer (original bytes, no mixing).

Serves the file over HTTP with Range support and sends SetAVTransportURI +
Play to the discovered UPnP/DLNA MediaRenderer. Nothing goes through
PulseAudio/PipeWire and nothing is transcoded, so a lossless source (FLAC/WAV)
reaches the renderer bit-exactly; whether the DAC output is bit-perfect then
depends on the renderer's audio output mode (use Bit-perfect USB driver / DAC
and keep the DLNA volume at 100). Renderer volume and mute are preserved
by default; --force-unity-gain explicitly sets volume to 100 without unmuting.

    python3 dlna_cast_file.py ~/Music/album/01.flac
    python3 dlna_cast_file.py track.flac --location http://192.168.1.212:49494/device.xml

The script serves the file while it plays and exits when the renderer stops
(or on Ctrl+C, which also stops playback and shuts the server down).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

# Reuse the DLNA discovery/SOAP helpers from the sibling script.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import dlna_pulse_cast as bridge  # noqa: E402

# Imported lazily in main to keep --help/import side-effect free? It is tiny.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import dlna_cast_state as cast_state  # noqa: E402


MIME_TYPES = {
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".wave": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".ape": "audio/x-ape",
    ".apl": "audio/x-ape",
    ".wv": "audio/x-wavpack",
    ".dsf": "audio/x-dsf",
    ".dff": "audio/x-dff",
}


def mime_for(path: Path) -> str:
    return MIME_TYPES.get(path.suffix.lower(), "application/octet-stream")


_MIME_ALIASES = {
    "audio/aacp": "audio/aac",
    "audio/x-aac": "audio/aac",
    "audio/mp3": "audio/mpeg",
    "audio/x-flac": "audio/flac",
    "audio/x-ogg": "audio/ogg",
    "audio/x-opus+ogg": "audio/ogg",
}

_CODEC_MIME_TYPES = {
    "AAC": "audio/aac",
    "AC-3": "audio/ac3",
    "E-AC-3": "audio/eac3",
    "ALAC": "audio/mp4",
    "APE": "audio/x-ape",
    "DTS": "audio/vnd.dts",
    "FLAC": "audio/flac",
    "MP2": "audio/mpeg",
    "MP3": "audio/mpeg",
    "OPUS": "audio/ogg",
    "VORBIS": "audio/ogg",
    "PCM": "audio/wav",
    "WAVPACK": "audio/x-wavpack",
    "WMA": "audio/x-ms-wma",
    "WMA PRO": "audio/x-ms-wma",
}


def canonical_mime(mime: str) -> str:
    """Normalize non-standard stream MIME aliases for DLNA renderers."""
    value = str(mime or "").strip()
    if not value:
        return "audio/mpeg"
    return _MIME_ALIASES.get(value.lower(), value)


def mime_for_stream(url: str, properties: Optional[dict] = None) -> str:
    """Best MIME type for an HTTP(S) stream from probe metadata or URL path."""
    codec = str((properties or {}).get("codec") or "").strip().upper()
    if codec in _CODEC_MIME_TYPES:
        return _CODEC_MIME_TYPES[codec]
    suffix = Path(urllib.parse.urlsplit(url).path).suffix.lower()
    mime = MIME_TYPES.get(suffix)
    if not mime:
        mime = "audio/mpeg"
    return canonical_mime(mime)


_CODEC_LABELS = {
    "aac": "AAC",
    "ac3": "AC-3",
    "alac": "ALAC",
    "ape": "APE",
    "dts": "DTS",
    "eac3": "E-AC-3",
    "flac": "FLAC",
    "mp2": "MP2",
    "mp3": "MP3",
    "opus": "Opus",
    "vorbis": "Vorbis",
    "wavpack": "WavPack",
    "wma": "WMA",
    "wmapro": "WMA Pro",
}
_SAMPLE_FMT_BITS = {
    "u8": 8, "s16": 16, "s32": 32, "flt": 32, "dbl": 64,
}


def _positive_int(value) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if number > 0 else 0


def _codec_label(name: str) -> str:
    low = name.strip().lower()
    if not low:
        return ""
    if low.startswith("pcm_"):
        return "PCM"
    if low.startswith("dsd_"):
        return "DSD"
    return _CODEC_LABELS.get(low, low.replace("_", " ").upper())


def audio_properties(meta: dict) -> dict:
    """Return only the populated audio-format fields from a metadata dict."""
    result = {}
    for key in ("codec", "sample_rate", "bit_depth", "bitrate_kbps"):
        value = meta.get(key)
        if value:
            result[key] = value
    return result


def _probe_ffprobe(target: str, *, timeout: float, stream: bool = False,
                   title: str = "") -> dict:
    """Best-effort tags, duration, and audio format with ffprobe."""
    meta = {
        "title": title, "artist": "", "album": "", "duration_ms": 0,
        "codec": "", "sample_rate": 0, "bit_depth": 0, "bitrate_kbps": 0,
    }
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return meta
    command = [
        ffprobe, "-v", "error",
        "-select_streams", "a:0",
        "-show_entries",
        "format=duration,bit_rate:format_tags=title,artist,album_artist,album:"
        "stream=codec_name,sample_rate,bits_per_raw_sample,bits_per_sample,"
        "sample_fmt,bit_rate",
        "-of", "json",
    ]
    if stream:
        command.extend(["-analyzeduration", "2000000", "-probesize", "65536"])
    command.append(target)
    try:
        proc = subprocess.run(
            command,
            text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
        )
        payload = json.loads(proc.stdout or "{}")
        info = payload.get("format") or {}
        tags = {str(k).lower(): str(v).strip() for k, v in (info.get("tags") or {}).items()}
        if tags.get("title"):
            meta["title"] = tags["title"]
        if tags.get("artist"):
            meta["artist"] = tags["artist"]
        elif tags.get("album_artist"):
            meta["artist"] = tags["album_artist"]
        if tags.get("album"):
            meta["album"] = tags["album"]
        duration = info.get("duration")
        if duration:
            meta["duration_ms"] = max(0, int(float(duration) * 1000))
        streams = payload.get("streams") or []
        stream_info = streams[0] if streams else {}
        codec_name = str(stream_info.get("codec_name") or "").strip().lower()
        if codec_name:
            meta["codec"] = _codec_label(codec_name)
            meta["sample_rate"] = _positive_int(stream_info.get("sample_rate"))
            bit_depth = (
                _positive_int(stream_info.get("bits_per_raw_sample"))
                or _positive_int(stream_info.get("bits_per_sample"))
            )
            if not bit_depth:
                match = re.match(r"^pcm_[a-z]?(\d+)", codec_name)
                if match:
                    bit_depth = _positive_int(match.group(1))
            if not bit_depth and codec_name in ("flac", "alac", "ape", "wavpack"):
                sample_fmt = str(stream_info.get("sample_fmt") or "").rstrip("p")
                bit_depth = _SAMPLE_FMT_BITS.get(sample_fmt, 0)
            meta["bit_depth"] = bit_depth
            bit_rate = (
                _positive_int(stream_info.get("bit_rate"))
                or _positive_int(info.get("bit_rate"))
            )
            if bit_rate:
                meta["bitrate_kbps"] = max(1, (bit_rate + 500) // 1000)
    except Exception:
        pass
    return meta


def probe_metadata(path: Path) -> dict:
    """Best-effort tags, duration, and audio format for a local file."""
    return _probe_ffprobe(str(path), timeout=10, title=path.stem)


def probe_stream_metadata(url: str, timeout: float = 6.0) -> dict:
    """Best-effort audio format for an HTTP(S) stream using its headers."""
    return _probe_ffprobe(url, timeout=timeout, stream=True)


def format_upnp_duration(ms: int) -> str:
    total = max(0, int(ms)) // 1000
    return f"{total // 3600:02d}:{(total // 60) % 60:02d}:{total % 60:02d}"


def didl_lite(url: str, mime: str, title: str, artist: str, album: str, duration_ms: int = 0) -> str:
    duration_attr = f' duration="{format_upnp_duration(duration_ms)}"' if duration_ms > 0 else ""
    return (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        '<item id="0" parentID="-1" restricted="1">'
        f"<dc:title>{bridge.xml_escape(title)}</dc:title>"
        + (f"<dc:creator>{bridge.xml_escape(artist)}</dc:creator>" if artist else "")
        + (f"<upnp:artist>{bridge.xml_escape(artist)}</upnp:artist>" if artist else "")
        + (f"<upnp:album>{bridge.xml_escape(album)}</upnp:album>" if album else "")
        + "<upnp:class>object.item.audioItem.musicTrack</upnp:class>"
        + f'<res protocolInfo="http-get:*:{mime}:*"{duration_attr}>{bridge.xml_escape(url)}</res>'
        "</item></DIDL-Lite>"
    )


class FileServer:
    """Threaded HTTP file server with single-range support for media seeking."""

    def __init__(self, path: Path, mime: str, port: int = 0):
        self.path = path
        self.mime = mime
        self.size = path.stat().st_size
        self.track_path = "/track/" + urllib.parse.quote(path.name)
        self.expected_path = "/track/" + path.name
        self.httpd: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None
        self.port = port
        self._server_ref = self._make_handler_server()

    def _make_handler_server(self) -> ThreadingHTTPServer:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def do_HEAD(self):
                self._serve(include_body=False)

            def do_GET(self):
                self._serve(include_body=True)

            def _serve(self, include_body: bool):
                parsed = urllib.parse.urlsplit(self.path)
                request_path = urllib.parse.unquote(parsed.path)
                if request_path != owner.expected_path:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    return

                size = owner.size
                start, end = 0, max(0, size - 1)
                status = 200
                range_header = self.headers.get("Range")
                if range_header and range_header.lower().startswith("bytes="):
                    spec = range_header[6:].split(",", 1)[0].strip()
                    try:
                        if spec.startswith("-"):
                            suffix = int(spec[1:])
                            start = max(0, size - suffix)
                            end = size - 1
                        else:
                            first, sep, last = spec.partition("-")
                            start = int(first) if first else 0
                            end = int(last) if sep and last else size - 1
                    except ValueError:
                        start, end = 0, -1
                    if size == 0 or start < 0 or end < start or start >= size:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.close_connection = True
                        return
                    end = min(end, size - 1)
                    status = 206

                length = (end - start + 1) if size > 0 else 0
                self.send_response(status)
                self.send_header("Content-Type", owner.mime)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(length))
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                if not include_body or length == 0:
                    return

                try:
                    with open(owner.path, "rb") as handle:
                        handle.seek(start)
                        remaining = length
                        while remaining > 0:
                            chunk = handle.read(min(64 * 1024, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

        server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        server.daemon_threads = True
        return server

    def start(self) -> None:
        self.port = self._server_ref.server_address[1]
        self.httpd = self._server_ref
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="dlna-file-http", daemon=True)
        self.thread.start()

    def shutdown(self) -> None:
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:
                pass
            self.httpd = None


class StreamRelayServer:
    """Relay an HTTP(S) stream through this computer over plain HTTP.

    Some renderers reject HTTPS stations whose certificate chains to a root
    CA missing from their (older) trust store. Fetching the station here and
    forwarding its original bytes over LAN HTTP avoids renderer-side TLS
    validation while keeping the stream bit-identical (no transcoding).
    """

    READ_CHUNK = 16384
    UPSTREAM_TIMEOUT = 15.0

    def __init__(self, url: str, mime: str, port: int = 0):
        self.url = url
        self.mime = canonical_mime(mime)
        parsed = urllib.parse.urlsplit(url)
        suffix = Path(parsed.path).suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,5}", suffix):
            suffix = {
                "audio/mpeg": ".mp3",
                "audio/mp3": ".mp3",
                "audio/aac": ".aac",
                "audio/aacp": ".aac",
                "audio/mp4": ".m4a",
                "audio/ogg": ".ogg",
                "audio/opus": ".opus",
                "audio/flac": ".flac",
                "audio/wav": ".wav",
                "audio/x-wav": ".wav",
            }.get(self.mime.lower(), "")
        self.stream_path = f"/stream/{secrets.token_urlsafe(18)}{suffix}"
        self.port = port
        self.httpd: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._responses = set()
        self._connections = set()
        self._stopping = threading.Event()
        self._httpd_ref = self._make_server()

    def _make_server(self) -> ThreadingHTTPServer:
        owner = self

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            block_on_close = False

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def _short_response(self, code: int, reason: str) -> None:
                try:
                    self.send_response(code, reason)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                except OSError:
                    pass
                self.close_connection = True

            def do_HEAD(self):
                if urllib.parse.urlsplit(self.path).path != owner.stream_path:
                    self._short_response(404, "Not Found")
                    return
                total = bridge.LIVE_STREAM_SIZE
                start, end, status = 0, total - 1, 200
                range_header = self.headers.get("Range")
                if range_header:
                    try:
                        start, end = bridge.parse_byte_range(range_header, total)
                    except ValueError:
                        try:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{total}")
                            self.send_header("Content-Length", "0")
                            self.send_header("Connection", "close")
                            self.end_headers()
                        except OSError:
                            pass
                        self.close_connection = True
                        return
                    status = 206
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", owner.mime)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(end - start + 1))
                    if status == 206:
                        self.send_header(
                            "Content-Range", f"bytes {start}-{end}/{total}"
                        )
                    self.send_header("Cache-Control", "no-cache, no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                except OSError:
                    pass
                self.close_connection = True

            def do_GET(self):
                if urllib.parse.urlsplit(self.path).path != owner.stream_path:
                    self._short_response(404, "Not Found")
                    return
                if owner._stopping.is_set():
                    self._short_response(503, "Service Unavailable")
                    return
                request = urllib.request.Request(owner.url, headers={
                    "User-Agent": "Bitperfect-DLNA/1.1 (DLNA stream relay)",
                    "Accept": "*/*",
                    "Icy-MetaData": "0",
                })
                try:
                    response = urllib.request.urlopen(
                        request, timeout=owner.UPSTREAM_TIMEOUT
                    )
                except Exception:
                    self._short_response(502, "Bad Gateway")
                    return
                try:
                    with owner._lock:
                        owner._responses.add(response)
                        owner._connections.add(self.connection)
                    upstream_length = None
                    try:
                        header_length = response.headers.get("Content-Length")
                        if header_length is not None:
                            parsed_length = int(header_length)
                            if parsed_length >= 0:
                                upstream_length = parsed_length
                    except (TypeError, ValueError):
                        upstream_length = None
                    range_header = self.headers.get("Range")
                    if range_header is None and upstream_length is None:
                        # Preserve close-delimited streaming for plain clients
                        # that do not send a Range request.
                        status, length, total = 200, None, None
                        start = 0
                    else:
                        total = (
                            upstream_length
                            if upstream_length is not None
                            else bridge.LIVE_STREAM_SIZE
                        )
                        if range_header:
                            try:
                                start, end = bridge.parse_byte_range(
                                    range_header, total
                                )
                            except ValueError:
                                try:
                                    self.send_response(416)
                                    self.send_header(
                                        "Content-Range", f"bytes */{total}"
                                    )
                                    self.send_header("Content-Length", "0")
                                    self.send_header("Connection", "close")
                                    self.end_headers()
                                except OSError:
                                    pass
                                self.close_connection = True
                                return
                            status = 206
                        else:
                            start, end, status = 0, total - 1, 200
                        length = end - start + 1
                    try:
                        self.send_response(status)
                        self.send_header("Content-Type", owner.mime)
                        self.send_header("Accept-Ranges", "bytes")
                        if length is not None:
                            self.send_header("Content-Length", str(length))
                        if status == 206:
                            self.send_header(
                                "Content-Range", f"bytes {start}-{end}/{total}"
                            )
                        self.send_header("Cache-Control", "no-cache, no-store")
                        self.send_header("Pragma", "no-cache")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.flush()
                    except OSError:
                        return
                    read = getattr(response, "read1", response.read)
                    sent = 0
                    skip = (
                        start
                        if upstream_length is not None and start > 0
                        else 0
                    )
                    while not owner._stopping.is_set():
                        if length is not None and sent >= length:
                            break
                        try:
                            chunk = read(owner.READ_CHUNK)
                        except Exception:
                            break
                        if not chunk:
                            break
                        if skip:
                            if len(chunk) <= skip:
                                skip -= len(chunk)
                                continue
                            chunk = chunk[skip:]
                            skip = 0
                        if length is not None and len(chunk) > length - sent:
                            chunk = chunk[:length - sent]
                        try:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except OSError:
                            break
                        sent += len(chunk)
                finally:
                    self.close_connection = True
                    with owner._lock:
                        owner._responses.discard(response)
                        owner._connections.discard(self.connection)
                    try:
                        response.close()
                    except Exception:
                        pass

        return Server(("0.0.0.0", self.port), Handler)

    def start(self) -> None:
        self.port = self._httpd_ref.server_address[1]
        self.httpd = self._httpd_ref
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, name="dlna-stream-relay-http", daemon=True
        )
        self.thread.start()

    def shutdown(self) -> None:
        self._stopping.set()
        httpd = self.httpd
        self.httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
        with self._lock:
            responses = list(self._responses)
            connections = list(self._connections)
        for response in responses:
            try:
                response.close()
            except Exception:
                pass
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                connection.close()
            except OSError:
                pass
        if httpd is not None:
            try:
                httpd.server_close()
            except Exception:
                pass
        if self.thread is not None:
            self.thread.join(timeout=1.0)


def transport_state(renderer: bridge.Renderer) -> str:
    try:
        xml = bridge.soap_call(
            renderer.avtransport_control, renderer.avtransport_type,
            "GetTransportInfo", {"InstanceID": "0"}, timeout=3.0,
        )
        match = re.search(r"<CurrentTransportState>([^<]*)</CurrentTransportState>", xml)
        return bridge.normalize_transport_state(
            match.group(1) if match else "UNKNOWN"
        )
    except Exception:
        return "UNKNOWN"


def stop_playback(renderer: bridge.Renderer, expected_uri: str) -> None:
    bridge.stop_renderer_playback(renderer, expected_uri)


def normalize_input(raw: str) -> Optional[tuple]:
    """Accepts local paths, file URIs and http(s)/file:http(s) stream URLs."""
    raw = (raw or "").strip()
    if raw.startswith("file:http://") or raw.startswith("file:https://"):
        # Players such as fooyin expose radio streams as QUrl::fromLocalFile()
        # strings, which percent-encode ``?``/``#`` and existing escapes.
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
        return "file", Path(urllib.parse.unquote(path)).expanduser()
    if not parsed.scheme:
        return "file", Path(raw).expanduser()
    return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Cast a local audio file (or a stream URL) directly to a DLNA renderer (no PulseAudio, no transcoding)."
    )
    parser.add_argument("file", help="audio file or stream URL to cast")
    parser.add_argument("--location", help="renderer device description URL (skips SSDP discovery)")
    parser.add_argument("--name", default="", help="friendly-name substring when choosing a renderer")
    parser.add_argument("--port", type=int, default=0, help="local HTTP port (0 = pick a free port)")
    parser.add_argument("--title", default="", help="override track title")
    parser.add_argument("--artist", default="", help="override track artist")
    parser.add_argument("--album", default="", help="override track album")
    parser.add_argument("--force-unity-gain", action="store_true",
                        help="set renderer volume to 100 (requires independent safe hardware volume control; preserves mute)")
    parser.add_argument("--no-wait", action="store_true",
                        help="keep the server running until Ctrl+C instead of exiting when playback ends")
    args = parser.parse_args()

    normalized = normalize_input(args.file)
    if normalized is None:
        print(f"error: unsupported source: {args.file}", file=sys.stderr)
        return 2
    kind, value = normalized
    path: Optional[Path] = None
    direct_url: Optional[str] = None
    if kind == "file":
        path = Path(value).resolve()
        if not path.is_file():
            print(f"error: not a file: {path}", file=sys.stderr)
            return 2
        mime = mime_for(path)
        if mime == "application/octet-stream":
            print(f"warning: unknown extension '{path.suffix}', sending as octet-stream", file=sys.stderr)
        meta = probe_metadata(path)
        title = args.title or meta["title"]
        artist = args.artist or meta["artist"]
        album = args.album or meta["album"]
        duration_ms = int(meta["duration_ms"])
    else:
        direct_url = str(value)
        parsed_url = urllib.parse.urlsplit(direct_url)
        mime = MIME_TYPES.get(Path(parsed_url.path).suffix.lower(), "audio/mpeg")
        stem = urllib.parse.unquote(Path(parsed_url.path).name)
        title = args.title or stem or parsed_url.hostname or "DLNA stream"
        artist = args.artist
        album = args.album
        duration_ms = 0

    try:
        renderer = bridge.resolve_renderer(args.location, args.name)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    server: Optional[FileServer] = None
    if path is not None:
        server = FileServer(path, mime, args.port)
        server.start()
        remote_host = urllib.parse.urlsplit(renderer.location).hostname or "127.0.0.1"
        local_ip = bridge.local_ip_for(remote_host)
        stream_url = f"http://{local_ip}:{server.port}{server.track_path}"
    else:
        stream_url = direct_url or ""

    stop_event = threading.Event()

    def request_stop(*_args):
        stop_event.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    started = False
    finished = False
    override_written = False
    try:
        # Tell an active tray/Mpris cast to yield, then give it one poll
        # interval to drop its own stream before we replace the renderer URI.
        cast_state.write_override(stream_url, "url" if path is None else "file")
        override_written = True
        time.sleep(0.5)

        bridge.apply_renderer_volume_policy(renderer, force_unity_gain=args.force_unity_gain)

        bridge.soap_call(renderer.avtransport_control, renderer.avtransport_type,
                         "SetAVTransportURI", {
                             "InstanceID": "0",
                             "CurrentURI": stream_url,
                             "CurrentURIMetaData": didl_lite(
                                 stream_url, mime, title, artist, album, duration_ms
                             ),
                         }, timeout=bridge.RENDERER_START_TIMEOUT)
        started = True
        bridge.soap_call(renderer.avtransport_control, renderer.avtransport_type,
                         "Play", {"InstanceID": "0", "Speed": "1"},
                         timeout=bridge.RENDERER_START_TIMEOUT)

        print(f"Renderer : {renderer.friendly_name} ({renderer.location})")
        if path is not None:
            print(f"File     : {path}")
            print(f"Stream   : {stream_url} ({mime}, {server.size if server else 0} bytes, original bytes / no transcode)")
        else:
            print(f"Stream   : {stream_url} ({mime}) — renderer fetches it directly")
            finished = True
            print("Casting stream; the renderer continues independently.")
            return 0
        print("Casting. Press Ctrl+C to stop.")
        if not args.no_wait:
            print("Waiting for playback to finish…", flush=True)

        seen_active = False
        seen_own_uri = False
        start_deadline = time.monotonic() + 8.0
        while not stop_event.wait(0.5):
            current = bridge.renderer_current_uri(renderer)
            if current == stream_url:
                seen_own_uri = True
            elif current and (seen_own_uri or time.monotonic() > start_deadline):
                # The renderer switched to unrelated content. End our server
                # and clear the override without sending Stop to that content.
                finished = True
                print("Renderer switched to another source.")
                break
            if args.no_wait:
                continue
            state = transport_state(renderer)
            if state in ("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"):
                seen_active = True
            elif state in ("STOPPED", "NO_MEDIA_PRESENT"):
                if seen_active:
                    finished = True
                    break
                if time.monotonic() > start_deadline:
                    # Very short file or renderer never fetched it; do not hang.
                    finished = True
                    break
        if finished:
            print("Playback finished.")
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        # A manual direct stream is left playing by the renderer; the bridge
        # watches the renderer URI until it stops. Local files clear the
        # override when their server/playback ends.
        if override_written and not (kind == "url" and started and finished):
            cast_state.clear_override(os.getpid())
        if started and not finished:
            stop_playback(renderer, stream_url)
        if server is not None:
            server.shutdown()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
