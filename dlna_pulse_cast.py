#!/usr/bin/env python3
"""Stream this computer's PulseAudio/PipeWire output to a DLNA renderer.

Creates (or reuses) a null sink named ``dlna_cast``, creates a combined sink
when ``--also-local`` is given, makes the chosen sink the PulseAudio default so
applications play into it, then encodes its monitor source with ffmpeg and
serves the live stream over HTTP to the discovered UPnP/DLNA MediaRenderer.

    python3 dlna_pulse_cast.py --also-local
    python3 dlna_pulse_cast.py --codec opus --bitrate 192k
    python3 dlna_pulse_cast.py --location http://192.168.1.212:49494/device.xml

Press Ctrl+C to stop casting, restore the previous default sink and shut the
stream down. Requires: pactl (PulseAudio or PipeWire's pulse server), ffmpeg
built with the pulse input and libopus (or flac).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import errno
import html
import json
import logging
import os
import re
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Dict, List, Optional


# ── Small helpers ─────────────────────────────────────────────────────────────

def xml_escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def run_cmd(argv: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def pactl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = run_cmd(["pactl", *args])
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"pactl {' '.join(args)} failed: {detail}")
    return result


def log(message: str) -> None:
    print(message, flush=True)


# A virtual Content-Length for unbounded live streams.  Some renderers (LG
# webOS) issue a Range request and refuse to start playback unless the HEAD and
# GET responses carry a finite Content-Length/Content-Range.  Keep the value
# within signed 32-bit range so renderer HTTP parsers handle it safely.
LIVE_STREAM_SIZE = (1 << 31) - 1
# Some renderers (LG webOS) buffer several seconds before answering Play.
RENDERER_START_TIMEOUT = 15.0


def normalize_transport_state(state: str) -> str:
    """Map vendor-specific transport states onto standard UPnP states."""
    value = (state or "").strip()
    if value == "LG_TRANSITIONING":
        return "TRANSITIONING"
    return state


def parse_byte_range(value: Optional[str], size: int) -> Optional[tuple]:
    """Parse one HTTP byte range against size; return (start, end).

    Returns None when no range header is present and raises ValueError for an
    unsatisfiable or malformed range.
    """
    if not value or not value.strip().lower().startswith("bytes="):
        return None
    if size <= 0:
        raise ValueError("empty resource")
    spec = value.strip()[6:].split(",", 1)[0].strip()
    if not spec or "-" not in spec:
        raise ValueError("invalid range")
    first, _sep, last = spec.partition("-")
    try:
        if not first:
            suffix = int(last)
            if suffix <= 0:
                raise ValueError("invalid suffix range")
            return max(0, size - suffix), size - 1
        start = int(first)
        end = int(last) if last else size - 1
    except ValueError as exc:
        raise ValueError("invalid range") from exc
    if start < 0 or end < start or start >= size:
        raise ValueError("unsatisfiable range")
    return start, min(end, size - 1)


# ── UPnP discovery / SOAP control ─────────────────────────────────────────────

@dataclass
class Renderer:
    location: str
    friendly_name: str
    udn: str
    avtransport_control: str
    avtransport_type: str
    rendering_control: Optional[str]
    rendering_control_type: Optional[str]


def _parse_ssdp_headers(message: str) -> dict:
    headers = {}
    for line in message.replace("\r\n", "\n").split("\n")[1:]:
        if not line:
            break
        if ":" in line:
            name, value = line.split(":", 1)
            headers[name.strip().upper()] = value.strip()
    return headers


_MAX_UNICAST_PROBE_HOSTS = 1024
_LG_HINT_PORTS = (1809, 3000, 3001, 7000, 7250, 9197)
_DESC_PROBE_PATHS = (
    "/",
    "/description.xml",
    "/MediaRenderer/desc.xml",
    "/dmr/SDM.xml",
    "/dmr/DeviceDescription.xml",
    "/xml/device_description.xml",
    "/DeviceDescription.xml",
    "/rootDesc.xml",
    "/device.xml",
    "/upnp/dev/MediaRenderer/desc.xml",
)
_DEEP_SCAN_CACHE = {}
_DEEP_SCAN_RETRY_SECONDS = 60.0


def _ipv4_networks() -> List[tuple]:
    """Return (IPv4 address, prefix length) for active non-loopback links."""
    try:
        import fcntl
        import struct
    except Exception:
        return []
    networks: List[tuple] = []
    try:
        for _index, name in socket.if_nameindex():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                ifreq = struct.pack("256s", name.encode("utf-8", "ignore")[:15])
                flags_data = fcntl.ioctl(sock.fileno(), 0x8913, ifreq)  # SIOCGIFFLAGS
                flags = struct.unpack_from("H", flags_data, 16)[0]
                if not (flags & 0x1) or (flags & 0x8):  # IFF_UP, IFF_LOOPBACK
                    continue
                res = fcntl.ioctl(sock.fileno(), 0x8915, ifreq)  # SIOCGIFADDR
                addr = socket.inet_ntoa(res[20:24])
                if not addr or addr.startswith("127.") or addr == "0.0.0.0":
                    continue
                mask_res = fcntl.ioctl(sock.fileno(), 0x891B, ifreq)  # SIOCGIFNETMASK
                mask = socket.inet_ntoa(mask_res[20:24])
                prefix = bin(int.from_bytes(socket.inet_aton(mask), "big")).count("1")
                if not any(existing == addr for existing, _prefix in networks):
                    networks.append((addr, prefix))
            except OSError:
                pass
            finally:
                sock.close()
    except Exception:
        pass
    return networks


def _ipv4_interfaces() -> List[str]:
    """Return non-loopback IPv4 interface addresses (best effort, Linux)."""
    return [addr for addr, _prefix in _ipv4_networks()]


def _unicast_probe_hosts(networks: List[tuple]) -> List[str]:
    """Hosts on each local IPv4 link to probe with unicast SSDP M-SEARCH.

    Some Wi-Fi/AP setups filter multicast between clients even though direct
    TCP/UDP to the renderer works. Probing the local subnet (up to /22 per
    interface) lets SSDP discovery still reach those devices.
    """
    hosts: List[str] = []
    seen = set()
    for address, prefix in networks:
        try:
            ip = int.from_bytes(socket.inet_aton(address), "big")
            prefix = max(22, min(32, int(prefix)))
        except (OSError, TypeError, ValueError):
            continue
        mask = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF
        first = ip & mask
        last = first | (~mask & 0xFFFFFFFF)
        added = 0
        for candidate in range(first + 1, last):
            if candidate == ip:
                continue
            host = socket.inet_ntoa(candidate.to_bytes(4, "big"))
            if host in seen:
                continue
            seen.add(host)
            hosts.append(host)
            added += 1
            if added >= _MAX_UNICAST_PROBE_HOSTS:
                break
    return hosts


def _ssdp_search_message(search_target: str) -> bytes:
    return (
        "M-SEARCH * HTTP/1.1\r\n"
        "HOST: 239.255.255.250:1900\r\n"
        "MAN: \"ssdp:discover\"\r\n"
        "MX: 1\r\n"
        f"ST: {search_target}\r\n"
        "\r\n"
    ).encode("ascii")


def _probe_tcp_endpoints(
    endpoints, timeout: float = 1.0, connect_timeout: float = 0.2,
    max_pending: int = 800,
) -> List[tuple]:
    """Non-blocking parallel TCP connect probe for (host, port) pairs."""
    iterator = iter(endpoints)
    pending = {}
    open_endpoints: List[tuple] = []
    poller = select.poll()
    deadline = time.monotonic() + max(0.05, timeout)
    exhausted = False

    def launch() -> None:
        nonlocal exhausted
        while len(pending) < max_pending and not exhausted:
            try:
                endpoint = next(iterator)
            except StopIteration:
                exhausted = True
                break
            host, port = endpoint
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            except OSError:
                exhausted = True
                break
            sock.setblocking(False)
            try:
                rc = sock.connect_ex((host, port))
            except OSError:
                sock.close()
                continue
            if rc == 0:
                open_endpoints.append((host, port))
                sock.close()
            elif rc in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY):
                fd = sock.fileno()
                pending[fd] = (sock, endpoint, time.monotonic())
                poller.register(fd, select.POLLOUT)
            else:
                sock.close()

    try:
        launch()
        while pending or not exhausted:
            now = time.monotonic()
            for fd, (sock, _endpoint, started) in list(pending.items()):
                if now - started >= connect_timeout:
                    try:
                        poller.unregister(fd)
                    except (OSError, KeyError):
                        pass
                    pending.pop(fd, None)
                    sock.close()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not pending:
                launch()
                continue
            try:
                events = poller.poll(max(1, int(min(remaining, 0.05) * 1000)))
            except OSError:
                break
            for fd, _event in events:
                entry = pending.pop(fd, None)
                if entry is None:
                    continue
                sock, endpoint, _started = entry
                try:
                    poller.unregister(fd)
                except (OSError, KeyError):
                    pass
                try:
                    if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0:
                        open_endpoints.append(endpoint)
                except OSError:
                    pass
                sock.close()
            launch()
    finally:
        for sock, _endpoint, _started in pending.values():
            sock.close()
    return open_endpoints


def _neighbor_hosts() -> List[str]:
    """Return IPv4 neighbors from the Linux ARP table."""
    hosts: List[str] = []
    try:
        with open("/proc/net/arp", "r", encoding="utf-8") as handle:
            lines = handle.read().splitlines()[1:]
    except OSError:
        return hosts
    for line in lines:
        parts = line.split()
        if len(parts) < 4:
            continue
        address, flags = parts[0], parts[2]
        try:
            if not (int(flags, 16) & 0x2):
                continue
        except ValueError:
            continue
        if not address or address.startswith("127.") or address == "0.0.0.0":
            continue
        if address not in hosts:
            hosts.append(address)
    return hosts


def _is_renderer_description(url: str, timeout: float = 0.5) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            body = response.read(512 * 1024)
    except Exception:
        return False
    return b"MediaRenderer" in body and b"AVTransport" in body


def _probe_renderer_paths(
    host: str, ports: List[int], timeout: float = 0.5, budget: float = 2.0
) -> Optional[str]:
    if not ports:
        return None
    stop = threading.Event()
    deadline = time.monotonic() + max(0.2, budget)

    def probe(port: int) -> Optional[str]:
        for path in _DESC_PROBE_PATHS:
            remaining = deadline - time.monotonic()
            if stop.is_set() or remaining <= 0:
                return None
            url = f"http://{host}:{port}{path}"
            if _is_renderer_description(url, timeout=min(timeout, remaining)):
                stop.set()
                return url
        return None

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(ports)))
    try:
        futures = [pool.submit(probe, port) for port in ports]
        for future in concurrent.futures.as_completed(futures):
            try:
                url = future.result()
            except Exception:
                url = None
            if url:
                stop.set()
                for pending in futures:
                    pending.cancel()
                return url
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return None


def _deep_probe_lg_renderer(host: str, budget: float = 4.0) -> Optional[str]:
    key = host
    now = time.monotonic()
    if now - float(_DEEP_SCAN_CACHE.get(key) or 0.0) < _DEEP_SCAN_RETRY_SECONDS:
        return None
    started = time.monotonic()
    budget = max(0.2, float(budget))
    endpoints = ((host, port) for port in range(1000, 50001))
    open_ports = sorted({
        port for _host, port in _probe_tcp_endpoints(
            endpoints, timeout=budget, connect_timeout=0.03, max_pending=800
        )
    })
    remaining = budget - (time.monotonic() - started)
    url = _probe_renderer_paths(
        host, open_ports, timeout=0.5,
        budget=max(0.2, min(2.0, remaining)),
    )
    if url is None:
        _DEEP_SCAN_CACHE[key] = time.monotonic()
    return url


def _probe_lg_renderer_locations(skip_hosts=None) -> List[str]:
    """Find LG webOS-style renderers whose description is on a random port.

    Some LG webOS TVs ignore SSDP entirely, including unicast M-SEARCH, while
    still exposing LG service ports. Identify candidate hosts through those
    ports, then scan 1000-50000 for an HTTP description document. The whole
    probe is bounded so false-positive hosts cannot stall discovery.
    """
    skip = set(skip_hosts or ())
    hosts = [host for host in _neighbor_hosts() if host not in skip]
    if not hosts:
        return []
    hint_endpoints = [
        (host, port) for host in hosts for port in _LG_HINT_PORTS
    ]
    open_hints = _probe_tcp_endpoints(
        hint_endpoints, timeout=0.5, connect_timeout=0.2,
        max_pending=max(1, min(800, len(hint_endpoints))),
    )
    hint_counts: Dict[str, int] = {}
    for host, _port in open_hints:
        hint_counts[host] = hint_counts.get(host, 0) + 1
    candidates = sorted(hint_counts, key=lambda host: -hint_counts[host])
    locations: List[str] = []
    deadline = time.monotonic() + 4.0
    for index, host in enumerate(candidates):
        remaining = deadline - time.monotonic()
        if remaining <= 0.1:
            break
        if len(candidates) == 1:
            url = _deep_probe_lg_renderer(host)
        else:
            left = len(candidates) - index
            url = _deep_probe_lg_renderer(
                host, budget=max(0.2, remaining / left)
            )
        if url:
            locations.append(url)
    return locations


def discover_locations(timeout: float = 2.5) -> List[str]:
    """Discover UPnP device description locations via SSDP.

    Sends repeated M-SEARCH bursts (both MediaRenderer:1 and ssdp:all) over
    every local IPv4 interface, because a single multicast packet can be lost
    and devices on secondary/VPN interfaces would otherwise be missed. Also
    probes local subnet hosts with unicast M-SEARCH for networks where
    multicast is filtered.
    """
    search_targets = (
        "urn:schemas-upnp-org:device:MediaRenderer:1",
        "urn:schemas-upnp-org:service:AVTransport:1",
        "urn:lge-com:service:webos-second-screen:1",
        "upnp:rootdevice",
        "ssdp:all",
    )
    networks = _ipv4_networks()
    interfaces = [addr for addr, _prefix in networks] or _ipv4_interfaces() or [None]
    probe_hosts = _unicast_probe_hosts(networks)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setblocking(False)
    locations: List[str] = []
    seen = set()
    try:
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        except OSError:
            pass
        deadline = time.monotonic() + timeout
        next_send = 0.0
        next_unicast = 0.0
        unicast_rounds = 0
        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            if now >= next_send:
                for addr in interfaces:
                    if addr:
                        try:
                            sock.setsockopt(
                                socket.IPPROTO_IP,
                                socket.IP_MULTICAST_IF,
                                socket.inet_aton(addr),
                            )
                        except OSError:
                            continue
                    for st in search_targets:
                        try:
                            sock.sendto(_ssdp_search_message(st), ("239.255.255.250", 1900))
                        except OSError:
                            pass
                next_send = now + 0.6
            if probe_hosts and unicast_rounds < 2 and now >= next_unicast:
                for host in probe_hosts:
                    for st in search_targets:
                        try:
                            sock.sendto(_ssdp_search_message(st), (host, 1900))
                        except OSError:
                            pass
                unicast_rounds += 1
                next_unicast = now + 0.7
            wait = min(0.2, max(0.0, deadline - time.monotonic()))
            wake = min(next_send, deadline)
            if probe_hosts and unicast_rounds < 2:
                wake = min(wake, next_unicast)
            wait = min(wait, max(0.0, wake - time.monotonic()))
            try:
                readable, _, _ = select.select([sock], [], [], wait)
            except (OSError, ValueError):
                break
            if not readable:
                continue
            while True:
                try:
                    data, _addr = sock.recvfrom(8192)
                except BlockingIOError:
                    break
                except OSError:
                    break
                headers = _parse_ssdp_headers(data.decode("latin1", errors="replace"))
                location = (headers.get("LOCATION") or "").strip()
                if location and location not in seen:
                    seen.add(location)
                    locations.append(location)
    finally:
        sock.close()
    return locations


def _probe_http_renderer_locations(
    port: int = 49494, timeout: float = 0.4
) -> List[str]:
    """Probe local subnet hosts for Bitperfect Player's default HTTP endpoint.

    UDP/SSDP can be blocked or dropped while the renderer's HTTP description
    endpoint still answers (for example Android TV Wi-Fi power saving). This
    bounded non-blocking TCP probe is a last-resort fallback and limits
    concurrent sockets so a /22 scan cannot hit the process fd limit.
    """
    hosts = _unicast_probe_hosts(_ipv4_networks())
    if not hosts:
        return []
    timeout = max(0.05, float(timeout))
    open_endpoints = _probe_tcp_endpoints(
        ((host, port) for host in hosts),
        timeout=timeout,
        connect_timeout=max(0.02, min(0.2, timeout / 2.0)),
        max_pending=min(800, max(1, len(hosts))),
    )
    return [
        f"http://{host}:{port}/device.xml" for host, _port in open_endpoints
    ]


def fetch_renderers(location: str, timeout: float = 3.0) -> List[Renderer]:
    """Fetch every MediaRenderer described at a UPnP device description URL.

    The root device may itself be a renderer, or it may embed one or more
    renderer devices (``deviceList/device``); combined devices can expose
    several renderers in a single description document.
    """
    with urllib.request.urlopen(location, timeout=timeout) as response:
        xml = response.read()
    root = ET.fromstring(xml)
    # Accept both the standard default namespace and un-namespaced XML from
    # non-compliant devices by comparing local element names only.
    for elem in root.iter():
        if isinstance(elem.tag, str) and "}" in elem.tag:
            elem.tag = elem.tag.split("}", 1)[1]
    root_base = (root.findtext("URLBase") or "").strip()
    devices = root.findall(".//device")
    if not devices:
        raise RuntimeError(f"{location}: no <device> in description")
    renderers: List[Renderer] = []
    first_type = ""
    first_error = ""
    for device in devices:
        device_type = (device.findtext("deviceType") or "").strip()
        if not first_type:
            first_type = device_type
        if "MediaRenderer" not in device_type:
            continue
        base_url = (device.findtext("URLBase") or "").strip() or root_base or location
        friendly_name = device.findtext("friendlyName") or "Unknown renderer"
        udn = device.findtext("UDN") or ""
        avtransport_control = avtransport_type = None
        rendering_control = rendering_control_type = None
        for service in device.findall("serviceList/service"):
            service_type = service.findtext("serviceType") or ""
            control_url = service.findtext("controlURL") or ""
            if not service_type or not control_url:
                continue
            control = urllib.parse.urljoin(base_url, control_url)
            if ":service:AVTransport:" in service_type:
                avtransport_control = control
                avtransport_type = service_type
            elif ":service:RenderingControl:" in service_type:
                rendering_control = control
                rendering_control_type = service_type
        if not avtransport_control or not avtransport_type:
            if not first_error:
                first_error = f"{location}: AVTransport service not advertised"
            continue
        renderers.append(Renderer(
            location=location,
            friendly_name=friendly_name,
            udn=udn,
            avtransport_control=avtransport_control,
            avtransport_type=avtransport_type,
            rendering_control=rendering_control,
            rendering_control_type=rendering_control_type,
        ))
    if not renderers:
        if "MediaRenderer" in first_type:
            raise RuntimeError(first_error or f"{location}: AVTransport service not advertised")
        raise RuntimeError(f"{location}: not a MediaRenderer ({first_type})")
    return renderers


def fetch_renderer(location: str, timeout: float = 3.0, udn: str = "") -> Renderer:
    renderers = fetch_renderers(location, timeout)
    if udn:
        for renderer in renderers:
            if renderer.udn == udn:
                return renderer
        raise RuntimeError(f"{location}: renderer UDN {udn} not advertised")
    return renderers[0]


def _renderer_cache_path():
    cache_home = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(cache_home, "bitperfect-dlna-renderer.json")


def _load_cached_location() -> Optional[str]:
    try:
        with open(_renderer_cache_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        value = data.get("location") if isinstance(data, dict) else None
        return value if isinstance(value, str) and value else None
    except Exception:
        return None


def _save_cached_location(location: str) -> None:
    try:
        path = _renderer_cache_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"location": location}, handle)
    except Exception:
        pass


def discover_renderers(
    timeout: float = 2.0,
    name_filter: str = "",
    fetch_timeout: float = 2.0,
) -> List[Renderer]:
    """Discover all MediaRenderers on the network."""
    errors: List[str] = []

    def fetch_locations(locations: List[str]) -> List[Renderer]:
        fetched: List[Renderer] = []
        if not locations:
            return fetched
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(12, len(locations))
        ) as pool:
            futures = [pool.submit(fetch_renderers, loc, fetch_timeout) for loc in locations]
            for future in concurrent.futures.as_completed(futures):
                try:
                    fetched.extend(future.result())
                except Exception as exc:
                    errors.append(str(exc))
        return fetched

    def dedupe(renderers: List[Renderer]) -> List[Renderer]:
        unique: List[Renderer] = []
        seen_keys = set()
        for renderer in renderers:
            key = renderer.udn or renderer.location
            if key in seen_keys:
                continue
            seen_keys.add(key)
            unique.append(renderer)
        return unique

    locations = discover_locations(timeout=timeout)
    # Always probe the default HTTP description endpoint too: a network may
    # deliver SSDP for some renderers while filtering UDP/SSDP for others.
    probe_timeout = min(0.4, max(0.1, float(fetch_timeout) * 0.2))
    known_locations = set(locations)
    fallback_locations = [
        loc for loc in _probe_http_renderer_locations(timeout=probe_timeout)
        if loc not in known_locations
    ]
    base_locations = locations + fallback_locations
    unique = dedupe(fetch_locations(base_locations))
    discovered_hosts = {
        urllib.parse.urlsplit(renderer.location).hostname or ""
        for renderer in unique
    }
    lg_locations = [
        loc for loc in _probe_lg_renderer_locations(skip_hosts=discovered_hosts)
        if loc not in known_locations and loc not in fallback_locations
    ]
    if lg_locations:
        unique = dedupe(unique + fetch_locations(lg_locations))
    if name_filter:
        unique = [
            r for r in unique if name_filter.lower() in r.friendly_name.lower()
        ]
    if not unique:
        detail = "; ".join(errors) if errors else "no SSDP MediaRenderer responses"
        raise RuntimeError(
            "No DLNA renderer found"
            + (f" matching {name_filter!r}" if name_filter else "")
            + f" ({detail}). Use --location http://<shield-ip>:49494/device.xml"
        )
    unique.sort(key=lambda r: r.friendly_name.lower())
    return unique


def resolve_renderer(location: Optional[str], name_filter: str) -> Renderer:
    if location:
        renderer = fetch_renderer(location)
        _save_cached_location(renderer.location)
        return renderer

    # Reuse the last renderer first: repeat casts skip the SSDP/fetch latency
    # (fooyin Run Services, direct casts and pa-dlna all start quickly).
    cached = _load_cached_location()
    if cached:
        try:
            renderer = fetch_renderer(cached, timeout=1.0)
            if not name_filter or name_filter.lower() in renderer.friendly_name.lower():
                return renderer
        except Exception:
            pass

    candidates = discover_renderers(timeout=1.5, name_filter=name_filter)
    preferred = [r for r in candidates if "bitperfect" in r.friendly_name.lower()]
    chosen = (preferred or candidates)[0]
    _save_cached_location(chosen.location)
    return chosen


def soap_call(control_url: str, service_type: str, action: str, args: dict, timeout: float = 5.0) -> str:
    args_xml = "".join(f"<{name}>{xml_escape(str(value))}</{name}>" for name, value in args.items())
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        f'<u:{action} xmlns:u="{service_type}">{args_xml}</u:{action}>'
        "</s:Body></s:Envelope>"
    ).encode("utf-8")
    request = urllib.request.Request(
        control_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"{service_type}#{action}"',
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        fault = exc.read().decode("utf-8", errors="replace")
        code = re.search(r"<errorCode>(\d+)</errorCode>", fault)
        desc = re.search(r"<errorDescription>([^<]*)</errorDescription>", fault)
        message = f"UPnP {exc.code}"
        if code:
            message += f" / UPnP error {code.group(1)}"
        if desc:
            message += f" ({desc.group(1)})"
        raise RuntimeError(f"{action} failed: {message}")


def build_didl(url: str, title: str, mime: str) -> str:
    return (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        '<item id="0" parentID="-1" restricted="1">'
        f"<dc:title>{xml_escape(title)}</dc:title>"
        "<upnp:class>object.item.audioItem.musicTrack</upnp:class>"
        f'<res protocolInfo="http-get:*:{mime}:*">{xml_escape(url)}</res>'
        "</item></DIDL-Lite>"
    )


def apply_renderer_volume_policy(renderer: Renderer, *, force_unity_gain: bool = False) -> None:
    """Preserve volume and mute by default; opt-in only changes volume."""
    if force_unity_gain is not True:
        return
    if not (renderer.rendering_control and renderer.rendering_control_type):
        return
    try:
        soap_call(renderer.rendering_control, renderer.rendering_control_type, "SetVolume",
                  {"InstanceID": "0", "Channel": "Master", "DesiredVolume": "100"},
                  timeout=2.0)
    except Exception as exc:
        logging.getLogger(__name__).debug("Volume setup failed: %s", exc)


def start_renderer_playback(renderer: Renderer, stream_url: str, mime: str,
                            *, force_unity_gain: bool = False) -> None:
    apply_renderer_volume_policy(renderer, force_unity_gain=force_unity_gain)
    didl = build_didl(stream_url, "Laptop audio", mime)
    soap_call(renderer.avtransport_control, renderer.avtransport_type, "SetAVTransportURI", {
        "InstanceID": "0",
        "CurrentURI": stream_url,
        "CurrentURIMetaData": didl,
    }, timeout=RENDERER_START_TIMEOUT)
    soap_call(renderer.avtransport_control, renderer.avtransport_type, "Play", {
        "InstanceID": "0",
        "Speed": "1",
    }, timeout=RENDERER_START_TIMEOUT)


def renderer_current_uri(renderer: Renderer) -> Optional[str]:
    """Read current transport URI; None means ownership could not be verified."""
    try:
        xml = soap_call(
            renderer.avtransport_control, renderer.avtransport_type,
            "GetMediaInfo", {"InstanceID": "0"}, timeout=2.0,
        )
        match = re.search(r"<(?:[\w.-]+:)?CurrentURI>([^<]*)</(?:[\w.-]+:)?CurrentURI>", xml)
        if match:
            value = html.unescape(match.group(1)).strip()
            if value != "NOT_IMPLEMENTED":
                return value
    except Exception:
        pass
    # Some renderers implement position info but not media info.
    try:
        xml = soap_call(
            renderer.avtransport_control, renderer.avtransport_type,
            "GetPositionInfo", {"InstanceID": "0"}, timeout=2.0,
        )
        match = re.search(r"<(?:[\w.-]+:)?TrackURI>([^<]*)</(?:[\w.-]+:)?TrackURI>", xml)
        if match:
            value = html.unescape(match.group(1)).strip()
            if value != "NOT_IMPLEMENTED":
                return value
    except Exception:
        pass
    return None


def stop_renderer_playback(renderer: Renderer, expected_uri: str) -> None:
    # Stop only our own session; a new URI or unreadable state is not ours.
    if not expected_uri or renderer_current_uri(renderer) != expected_uri:
        return
    try:
        soap_call(renderer.avtransport_control, renderer.avtransport_type, "Stop",
                  {"InstanceID": "0"}, timeout=2.0)
    except Exception:
        pass


def local_ip_for(remote_host: str) -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((remote_host, 9))
        return sock.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"
    finally:
        sock.close()


# ── PulseAudio routing ────────────────────────────────────────────────────────

class PulseRouter:
    def __init__(self, sink_name: str, also_local: bool, switch_default: bool):
        self.sink_name = sink_name
        self.also_local = also_local
        self.switch_default = switch_default
        self.original_default: Optional[str] = None
        self.target_sink: Optional[str] = None
        self.null_module: Optional[str] = None
        self.combine_module: Optional[str] = None
        self.default_changed = False
        self.cleaned = False

    @staticmethod
    def default_sink() -> Optional[str]:
        result = pactl("get-default-sink", check=False)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip().splitlines()[0]
        info = pactl("info", check=False)
        match = re.search(r"^Default Sink:\s*(\S+)", info.stdout, re.MULTILINE)
        return match.group(1) if match else None

    @staticmethod
    def short_sinks() -> List[List[str]]:
        result = pactl("list", "short", "sinks", check=False)
        rows = []
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            parts = [p.strip() for p in line.split("\t")]
            if len(parts) < 2:
                parts = line.split()
            if len(parts) >= 2:
                rows.append(parts)
        return rows

    def sink_exists(self, name: str) -> bool:
        return any(row[1] == name for row in self.short_sinks())

    def setup(self) -> None:
        self.original_default = self.default_sink()
        if not self.sink_exists(self.sink_name):
            result = pactl(
                "load-module", "module-null-sink",
                f"sink_name={self.sink_name}",
                "sink_properties=device.description=DLNA_Cast",
            )
            self.null_module = result.stdout.strip()
        if not self.switch_default:
            self.target_sink = self.sink_name
            return
        target = self.sink_name
        if self.also_local and self.original_default and self.original_default != self.sink_name:
            combine_name = f"{self.sink_name}_local"
            try:
                result = pactl(
                    "load-module", "module-combine-sink",
                    f"sink_name={combine_name}",
                    f"slaves={self.original_default},{self.sink_name}",
                    "sink_properties=device.description=DLNA_Cast_Local",
                )
                self.combine_module = result.stdout.strip()
                target = combine_name
            except Exception as exc:
                log(f"warning: could not create combined sink ({exc}); using DLNA Cast only")
        self.target_sink = target
        if target != self.original_default:
            pactl("set-default-sink", target)
            self.default_changed = True

    def move_existing_streams(self) -> None:
        if not self.switch_default or not self.target_sink:
            return
        target_index = None
        for row in self.short_sinks():
            if row[1] == self.target_sink:
                target_index = row[0]
                break
        result = pactl("list", "short", "sink-inputs", check=False)
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) < 2:
                parts = line.split()
            if len(parts) < 2:
                continue
            input_id, sink_index = parts[0].strip(), parts[1].strip()
            if target_index is not None and sink_index == target_index:
                continue
            pactl("move-sink-input", input_id, target_index or self.target_sink, check=False)

    def cleanup(self) -> None:
        if self.cleaned:
            return
        self.cleaned = True
        if self.default_changed and self.original_default:
            pactl("set-default-sink", self.original_default, check=False)
        if self.combine_module:
            pactl("unload-module", self.combine_module, check=False)
            self.combine_module = None
        if self.null_module:
            pactl("unload-module", self.null_module, check=False)
            self.null_module = None


# ── HTTP live-stream server ───────────────────────────────────────────────────

class StreamServer:
    def __init__(self, port: int, monitor_source: str, codec: str, bitrate: str, verbose: bool,
                 *, allowed_host: str):
        # Restrict system audio to the selected renderer. Resolve before
        # opening a socket; never silently fall back to unrestricted access.
        self.allowed_ips = {
            item[4][0] for item in socket.getaddrinfo(
                allowed_host, None, socket.AF_INET, socket.SOCK_STREAM
            )
        }
        if not self.allowed_ips:
            raise ValueError("renderer has no IPv4 address")
        self.monitor_source = monitor_source
        self.codec = codec
        self.bitrate = bitrate
        self.verbose = verbose
        # Both encoder modes use the Ogg container (FLAC for lossless,
        # Opus for lossy), so advertise the matching Ogg MIME type/extension.
        self.mime = "audio/ogg"
        self.stream_path = f"/stream/{secrets.token_urlsafe(18)}.ogg"
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("0.0.0.0", port))
        self.listener.listen(4)
        self.listener.settimeout(0.25)
        self.port = self.listener.getsockname()[1]
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.client_conn: Optional[socket.socket] = None
        self.proc: Optional[subprocess.Popen] = None
        self.thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self._accept_loop, name="dlna-stream-http", daemon=True)
        self.thread.start()

    def _accept_loop(self) -> None:
        while not self.stopping.is_set():
            try:
                conn, addr = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_client, args=(conn, addr),
                name="dlna-stream-client", daemon=True
            ).start()

    @staticmethod
    def _read_request(conn: socket.socket) -> Optional[str]:
        conn.settimeout(5.0)
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 16384:
            chunk = conn.recv(4096)
            if not chunk:
                return None
            data += chunk
        if b"\r\n\r\n" not in data:
            return None
        return data.split(b"\r\n\r\n", 1)[0].decode("latin1", errors="replace")

    def _encoder_command(self) -> List[str]:
        cmd = [
            "ffmpeg", "-hide_banner", "-nostats",
            "-loglevel", "warning" if self.verbose else "error",
            "-f", "pulse", "-i", self.monitor_source,
            "-ac", "2", "-ar", "48000",
        ]
        if self.codec == "flac":
            # Explicitly encode 16-bit FLAC so the reported bit depth is exact.
            cmd += ["-sample_fmt", "s16", "-c:a", "flac", "-compression_level", "5"]
            cmd += ["-f", "ogg", "-page_duration", "20000", "-flush_packets", "1"]
        else:
            cmd += [
                "-c:a", "libopus", "-b:a", self.bitrate, "-vbr", "on",
                "-application", "audio", "-frame_duration", "20",
                "-f", "ogg", "-page_duration", "20000", "-flush_packets", "1",
            ]
        cmd += ["pipe:1"]
        return cmd

    def _spawn_encoder(self) -> subprocess.Popen:
        cmd = self._encoder_command()
        if self.verbose:
            log("encoder: " + " ".join(cmd))
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=None if self.verbose else subprocess.DEVNULL,
            bufsize=0,
        )

    def _handle_client(self, conn: socket.socket, addr) -> None:
        proc: Optional[subprocess.Popen] = None
        registered = False
        try:
            # Deny unselected clients before parsing or reserving a stream.
            if addr[0] not in self.allowed_ips:
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            request = self._read_request(conn)
            if not request:
                return
            lines = request.split("\r\n")
            parts = lines[0].split()
            if len(parts) < 2:
                return
            method, target = parts[0].upper(), parts[1]
            path = urllib.parse.urlsplit(target).path
            if path != self.stream_path:
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    name, value = line.split(":", 1)
                    headers[name.strip().lower()] = value.strip()
            total = LIVE_STREAM_SIZE
            start, end, status = 0, total - 1, 200
            range_header = headers.get("range")
            if range_header:
                try:
                    start, end = parse_byte_range(range_header, total)
                except ValueError:
                    conn.sendall(
                        b"HTTP/1.1 416 Range Not Satisfiable\r\n"
                        + f"Content-Range: bytes */{total}\r\n".encode("ascii")
                        + b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                    return
                status = 206
            length = end - start + 1
            status_line = "206 Partial Content" if status == 206 else "200 OK"
            if method == "HEAD":
                header = (
                    f"HTTP/1.1 {status_line}\r\n"
                    f"Content-Type: {self.mime}\r\n"
                    "Accept-Ranges: bytes\r\n"
                    f"Content-Length: {length}\r\n"
                    + (
                        f"Content-Range: bytes {start}-{end}/{total}\r\n"
                        if status == 206 else ""
                    )
                    + "Cache-Control: no-cache, no-store\r\n"
                    "Connection: close\r\n\r\n"
                )
                conn.sendall(header.encode("ascii"))
                return
            if method != "GET":
                conn.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return

            with self.lock:
                busy = self.client_conn is not None or self.stopping.is_set()
                if not busy:
                    self.client_conn = conn
                    registered = True
            if busy:
                conn.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return

            log(f"Stream client connected: {addr[0]}:{addr[1]}")
            header = (
                f"HTTP/1.1 {status_line}\r\n"
                f"Content-Type: {self.mime}\r\n"
                "Accept-Ranges: bytes\r\n"
                f"Content-Length: {length}\r\n"
                + (
                    f"Content-Range: bytes {start}-{end}/{total}\r\n"
                    if status == 206 else ""
                )
                + "Cache-Control: no-cache, no-store\r\n"
                "Pragma: no-cache\r\n"
                "Connection: close\r\n"
                "Access-Control-Allow-Origin: *\r\n\r\n"
            )
            conn.sendall(header.encode("ascii"))
            conn.settimeout(None)

            proc = self._spawn_encoder()
            with self.lock:
                self.proc = proc
            read_fd = proc.stdout.fileno()
            sent = 0
            while not self.stopping.is_set() and sent < length:
                try:
                    chunk = os.read(read_fd, 8192)
                except OSError:
                    break
                if not chunk:
                    break
                if len(chunk) > length - sent:
                    chunk = chunk[:length - sent]
                try:
                    conn.sendall(chunk)
                except OSError:
                    break
                sent += len(chunk)
        except Exception as exc:
            if self.verbose:
                log(f"stream client error: {exc}")
        finally:
            if proc is not None:
                self._terminate(proc)
            with self.lock:
                if proc is not None and self.proc is proc:
                    self.proc = None
                if registered and self.client_conn is conn:
                    self.client_conn = None
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def shutdown(self) -> None:
        self.stopping.set()
        try:
            self.listener.close()
        except OSError:
            pass
        with self.lock:
            proc = self.proc
            conn = self.client_conn
        if proc is not None:
            self._terminate(proc)
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        if self.thread is not None:
            self.thread.join(timeout=1.0)


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Send this computer's PulseAudio/PipeWire output to a DLNA renderer."
    )
    parser.add_argument("--location", help="renderer device description URL (skips SSDP discovery)")
    parser.add_argument("--name", default="", help="friendly-name substring when choosing a renderer")
    parser.add_argument("--port", type=int, default=8765, help="local HTTP port for the audio stream (default 8765)")
    parser.add_argument("--codec", choices=("flac", "opus"), default="flac",
                        help="stream codec: flac (lossless Ogg FLAC, default) or opus")
    parser.add_argument("--bitrate", default="192k", help="Opus bitrate when --codec opus (default 192k)")
    parser.add_argument("--sink", default="dlna_cast", help="PulseAudio null sink name (default dlna_cast)")
    parser.add_argument("--also-local", action="store_true",
                        help="keep playing through the current speakers too (combined sink)")
    parser.add_argument("--no-switch-default", action="store_true",
                        help="create the sink but do not make it the default / move existing streams")
    parser.add_argument("--force-unity-gain", action="store_true",
                        help="set renderer volume to 100 (requires independent safe hardware volume control; preserves mute)")
    parser.add_argument("--verbose", "-v", action="store_true", help="log encoder and stream details")
    args = parser.parse_args()

    for tool in ("pactl", "ffmpeg"):
        if shutil.which(tool) is None:
            log(f"error: required command not found: {tool}")
            return 2

    try:
        renderer = resolve_renderer(args.location, args.name)
    except Exception as exc:
        log(f"error: {exc}")
        return 1

    server: Optional[StreamServer] = None
    pulse = PulseRouter(args.sink, args.also_local, not args.no_switch_default)
    started_renderer = False
    stream_url = ""
    stop_event = threading.Event()

    def request_stop(*_args):
        stop_event.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    try:
        remote_host = urllib.parse.urlsplit(renderer.location).hostname
        if not remote_host:
            raise RuntimeError("renderer has no host")
        server = StreamServer(
            args.port, f"{args.sink}.monitor", args.codec, args.bitrate, args.verbose,
            allowed_host=remote_host,
        )
        local_ip = local_ip_for(remote_host)
        stream_url = f"http://{local_ip}:{server.port}{server.stream_path}"

        pulse.setup()
        pulse.move_existing_streams()
        server.start()
        started_renderer = True
        start_renderer_playback(renderer, stream_url, server.mime,
                                force_unity_gain=args.force_unity_gain)

        log(f"Renderer : {renderer.friendly_name} ({renderer.location})")
        log(f"Stream   : {stream_url} ({'Ogg FLAC' if args.codec == 'flac' else 'Ogg Opus ' + args.bitrate})")
        log(f"Sink     : {pulse.target_sink}" + ("" if args.no_switch_default else " (default)"))
        log("Casting laptop audio. Press Ctrl+C to stop and restore audio output.")
        grace_until = time.monotonic() + 4.0
        seen_own_uri = False
        while not stop_event.wait(0.5):
            current = renderer_current_uri(renderer)
            if current == stream_url:
                seen_own_uri = True
            elif current and (seen_own_uri or time.monotonic() >= grace_until):
                log("Renderer switched to another source; ending cast.")
                break
    except Exception as exc:
        log(f"error: {exc}")
        return_code = 1
    else:
        return_code = 0
    finally:
        if started_renderer:
            stop_renderer_playback(renderer, stream_url)
        if server is not None:
            server.shutdown()
        pulse.cleanup()
    return return_code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
