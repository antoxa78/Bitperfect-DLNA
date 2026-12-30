# Bitperfect DLNA

[![CI](https://github.com/antoxa78/Bitperfect-DLNA/actions/workflows/ci.yml/badge.svg)](https://github.com/antoxa78/Bitperfect-DLNA/actions/workflows/ci.yml)

Desktop-side tools for casting audio from a Linux PC to a UPnP/DLNA
MediaRenderer, including bit-perfect direct casting of local files and
MPRIS streams to the built-in DLNA renderer in
[Bitperfect Player](https://github.com/antoxa78/BitperfectPlayer) on an
Nvidia Shield / Android TV.

## Requirements

* Python 3 (>= 3.9) with PyGObject and GTK 3 bindings:
  `python3-gi`, `gir1.2-glib-2.0`, `gir1.2-gtk-3.0`,
  `gir1.2-gdkpixbuf-2.0`, `gir1.2-pango-1.0`, and
  `gir1.2-ayatanaappindicator3-0.1`.
* `gir1.2-xapp-1.0` (recommended) for separate left/right-click menus on
  Cinnamon/XApp hosts; without it the app falls back to standard
  AppIndicator/GTK tray menus.
* `pactl` (`pulseaudio-utils`) for audio routing and compatibility streaming
  with a running PulseAudio (`pulseaudio`) or PipeWire-Pulse
  (`pipewire-pulse`) sound server.
* `librsvg2-common` for loading the bundled SVG app and symbolic tray icons.
* `ffmpeg` (including `ffprobe`) built with PulseAudio input and FLAC/Opus
  encoders for compatibility streaming, local-file metadata, and audio
  properties.
* `libnotify-bin` for desktop notifications (`notify-send`).
* A DLNA MediaRenderer on the same network — for example Bitperfect Player
  with Settings → **DLNA Renderer** enabled (HTTP port `49494`).

On Debian, Ubuntu, and Linux Mint the required packages can be installed with
(use `pulseaudio` instead of `pipewire-pulse` on PulseAudio systems):

```bash
sudo apt install python3 python3-gi gir1.2-glib-2.0 gir1.2-gtk-3.0 \
  gir1.2-gdkpixbuf-2.0 gir1.2-pango-1.0 gir1.2-ayatanaappindicator3-0.1 \
  gir1.2-xapp-1.0 pulseaudio-utils pipewire-pulse librsvg2-common ffmpeg \
  libnotify-bin
```

For bit-perfect output, the renderer must receive the original file/stream
bytes with its volume at 100 / unmuted. On the Shield this also requires a
USB DAC and Settings → **Audio Output** set to **Bit-perfect (USB driver)**;
check the Now Playing screen for the actual sample rate and bit depth.
Transcoding, mixing or digital volume changes break bit-perfect playback.

## Files

| File | Purpose |
| --- | --- |
| `bitperfect_dlna.py` | GTK3 tray app and unified engine (MPRIS direct casting, manual files, PulseAudio compatibility fallback) |
| `dlna_cast_file.py` | Cast one local file or stream URL directly to a renderer (original bytes, Range server) |
| `dlna_cast_state.py` | Small shared state file used to coordinate manual casts with bridges |
| `dlna_pulse_cast.py` | Shared DLNA discovery/SOAP helpers and PulseAudio/PipeWire live streaming |

## Casting a local file directly (no PulseAudio, original bytes)

`dlna_cast_file.py` sends a file straight to the renderer without mixing or
transcoding, which is the path to use for bit-perfect playback:

```bash
python3 dlna_cast_file.py ~/Music/album/01.flac
```

It starts a temporary HTTP server on the laptop (with Range support for
seeking), discovers the renderer via SSDP (or pass `--location
http://<renderer-ip>:49494/device.xml`), sends the file URL and metadata,
preserves the renderer’s existing volume and mute state, and exits when
playback ends or on Ctrl+C. If another controller takes over the renderer,
the process releases its own cast without stopping that new playback.
FLAC, WAV, MP3, AAC, OGG/Opus, APE, WavPack and DSF/DFF are served
with their original extension and MIME type. It also accepts `http(s)` stream
URLs and `file:` URIs. The optional `--force-unity-gain` flag sets the
renderer volume to 100 at cast start but never unmutes it. Enable it only
with independent hardware volume control set to a safe level.

If multicast SSDP is filtered by the network, discovery also sends unicast
M-SEARCH probes to hosts on the local IPv4 subnet (up to a `/22`) for
MediaRenderer, AVTransport, LG webOS second-screen, root-device and
`ssdp:all` targets. It always merges in a fallback probe for Bitperfect
Player's default HTTP description endpoint on port `49494` (`/device.xml`),
so partial SSDP delivery does not hide additional renderers. For LG webOS
TVs that ignore SSDP and publish their description on a random TCP port,
candidate hosts are identified from LG service ports and scanned for a
MediaRenderer description. Descriptions that embed multiple MediaRenderer
devices are expanded into separate entries.

Fooyin's Run Services plugin can also launch
`python3 /path/to/Bitperfect-DLNA/dlna_cast_file.py "%filepath%"` for a single
selected track; the script accepts local files, file URIs and http(s) stream
URLs (including fooyin's `file:https://…` radio entries).

A GUI alternative is a UPnP media server (`rygel`, sharing `~/Music`) plus a
DLNA control point (`gupnp-av-cp`, BubbleUPnP, etc.) selecting the player as
the renderer; the server then hands the renderer the original file URL.

## GTK tray app (unified)

`bitperfect_dlna.py` is a GTK3 tray application (XApp, legacy status icon,
or Ayatana AppIndicator) that
unifies the player bridges, direct file casting and system-audio fallback:

* **Mode → Auto**: if an MPRIS player is playing (Rust Radio, fooyin,
  DeaDBeeF, VLC, Strawberry, ...), its original file/stream is cast
  bit-perfectly; otherwise audio sent to the virtual
  **Bitperfect_DLNA_Compat** PulseAudio sink is streamed as a live
  compatibility stream (not bit-perfect). MPRIS sources with no usable
  file/HTTP(S) URL (such as Spotify URIs) are routed to the compatibility
  sink rather than muted in the silent sink. Remote HTTPS streams from
  MPRIS or manual URL casts are relayed byte-for-byte over a temporary LAN
  HTTP server on this computer, so renderers whose Android/TLS trust store
  lacks the station's root CA can still play them without transcoding.
* **Compatibility stream**: choose FLAC (lossless) or Opus, and the Opus
  bitrate (96–320 kbps); changes restart an active compatibility stream.
* **Auto-stop manual cast** (Settings): release a manually cast file
  automatically when the renderer reports playback finished (disable to keep
  the cast active until **Stop cast**).
* **Cast controls**: while a cast is active, the tray menus show
  **Pause/Resume**, **Previous track**, **Next track** and **Stop cast**.
  They control a manual file queue directly, pause/resume and switch tracks
  through the source player for MPRIS casts (when the player advertises
  Previous/Next), and pause/resume or stop the live compatibility stream.
  **Stop cast** returns audio to the laptop speakers: MPRIS inputs are moved
  to the local hardware sink with local volume restored, and stopping a
  compatibility cast restores the hardware default sink and moves system
  streams off the compatibility sink. A **Start cast** button then appears
  while the stopped source is still playing so casting can be resumed
  explicitly.
* **Desktop notifications**, **Restore previous output on quit** and
  **Startup delay** (0–30 s, useful for autostart before the
  network/PulseAudio is ready) are in **Settings**. The app launcher uses the
  bundled Bitperfect DLNA icon
  (`icons/hicolor/512x512/apps/bitperfect-dlna-app.png`, installed as
  16–512 px PNGs plus a scalable SVG), and the tray icon reflects the current
  state (idle, connecting, casting, paused, error) using the bundled symbolic
  icons, with fixed-colour light/dark panel variants for legacy status-icon
  trays.
* **Mode → Bit-perfect only**: only MPRIS players and manual file casts;
  other apps keep playing on this computer.
* **Mode → System audio only**: everything through the PulseAudio sink.
* **Cast audio files…** (one or more files, queued sequentially) and
  **Cast audio folder…** (recursively queues all supported audio files,
  naturally sorted) are in the top level of the menu. Folder scans run in the
  background with a **Scanning folder…** indicator. The file chooser includes
  supported extensions in both uppercase and lowercase.
* **Left-click controls**: on XApp and legacy system tray desktops, left click
  opens a compact popup with only the current audio info and Pause/Resume,
  Previous track, Next track, Stop cast; right click opens the full menu. On
  Wayland and AppIndicator-only desktops the full menu opens on left click
  with the same info/controls at the top. Wayland uses AppIndicator menus
  instead of GTK/XApp popups for reliable menu interaction.
  Track information appears above the playback status; long titles are
  ellipsized to keep the popup steady, with full text in tooltips. A playback
  properties row shows codec, sample rate, bit depth, and bitrate when
  available (for local files and internet-radio streams via `ffprobe`, and
  for the compatibility stream). The tray tooltip also shows playback status,
  track information, audio properties, and the current device.
* **Renderer** submenu: lists every discovered DLNA renderer plus remembered
  devices so another one can be selected; the choice is remembered in
  settings and displayed in the parent menu row. **Rediscover renderer**,
  **Add renderer URL…** and **Clear remembered renderers** are below the list.
  When a selected device changes its DHCP address, its UPnP UDN (unique
  device identifier) is used to find it rather than silently switching to
  another device at the old IP. Device tooltips include the full name and
  description URL.
* **Mode** submenu: the parent row shows the active mode.
* **Settings** submenu: **Use as system default output**, **Restore previous
  output on quit**, **Force 100% renderer volume (bit-perfect)** (off by
  default; changes volume at cast start/restore but preserves mute),
  **Compatibility stream**, **Auto-stop manual cast**, **Desktop
  notifications**, **Start automatically on login**, **Startup delay**,
  **Discovery** (SSDP/cached/manual method, scan timeout, retry interval,
  manual URL) and **Log** (open, clear, enable).
* **About** (version, license) and **Quit**.

```bash
python3 bitperfect_dlna.py            # GTK tray
python3 bitperfect_dlna.py --no-tray  # engine only (debugging)
```

For MPRIS players that omit `xesam:url` — notably Rust Radio — the tray app
falls back to matching the current station name against Rust Radio's saved
stations in `~/.config/RustRadioGTK/saved_data.json`.

Settings live in `~/.config/bitperfect-dlna/settings.json`; logs in
`~/.local/state/bitperfect-dlna/app.log`. If you previously installed the
older `fooyin-dlna-bridge.service` or `pa-dlna.service`, do not run those
services alongside the tray app. It creates two PulseAudio sinks:
`bitperfect_dlna` (description `Bitperfect_DLNA_Compat`, the compatibility
output) and `bitperfect_dlna_silent` (internal sink for MPRIS players; ignore
it in sound settings). MPRIS players are routed to the silent sink
automatically; all other apps go to the compatibility sink.

Autostart can be toggled from the tray menu (**Start automatically on
login**), which writes `~/.config/autostart/bitperfect-dlna.desktop`. An
application-menu entry can be installed separately with:

```ini
# ~/.local/share/applications/bitperfect-dlna.desktop
[Desktop Entry]
Type=Application
Name=Bitperfect DLNA
Comment=Cast bit-perfect audio from this PC to a DLNA renderer
Exec=/usr/bin/python3 /path/to/Bitperfect-DLNA/bitperfect_dlna.py
Icon=bitperfect-dlna-app
Terminal=false
Categories=AudioVideo;Audio;Player;
```

## Casting laptop/app audio from PulseAudio

`dlna_pulse_cast.py` forwards all PulseAudio/PipeWire output (browser, music
apps, system sounds) to the DLNA renderer as a live stream:

```bash
python3 dlna_pulse_cast.py --also-local
```

It creates a virtual sink (`dlna_cast`), switches the default output to it
(or a combined sink with `--also-local` so the laptop speakers keep playing),
moves already-playing app streams into it, discovers the renderer over SSDP
and streams the sink's monitor source as lossless Ogg FLAC over HTTP
(`audio/ogg`). Use
`--codec opus --bitrate 192k` for lower bandwidth, `--no-switch-default` to
only create the sink and route apps manually, or `--location
http://<renderer-ip>:49494/device.xml` if SSDP discovery is blocked. Ctrl+C
stops casting and restores the previous default sink. If another controller
takes over the renderer, the CLI leaves that playback alone. Live system
audio is served only to the selected renderer's resolved IPv4 address(es)
and a random per-session stream URL. This is LAN access control, not
encryption; use a trusted local network.

DLNA volume and mute are applied digitally by the player. The direct file
path is bit-perfect only at volume 100 / unmuted; use an independent hardware
volume control at a safe level. The tray app and both CLIs preserve renderer
volume and mute by default (including stream restoration). The tray setting
or either CLI's `--force-unity-gain` flag explicitly opts in to setting
renderer volume to 100; neither changes mute. System-audio compatibility
mode is not bit-perfect, even at unity gain.

For a direct-ALSA MPRIS source, the tray temporarily mutes the local player
only when its initial volume is known and positive, restoring that exact
volume when the cast ends. An already-muted player or an unreadable volume
is left untouched.

## Packaging (Debian/Ubuntu/Mint)

Build the versioned `.deb` package (version is read from
`debian/changelog` and checked against `APP_VERSION`):

```bash
make deb
# or: ./packaging/build-deb.sh
```

The package is written to `dist/bitperfect-dlna_1.1.0~beta9_all.deb` and declares
all runtime dependencies listed under Requirements in its `Depends` field,
including `pulseaudio-utils`, a PipeWire-Pulse or PulseAudio server
(`pipewire-pulse | pulseaudio`), `librsvg2-common`, `ffmpeg`, and
`libnotify-bin`. Optional `gir1.2-xapp-1.0` and desktop-integration helpers are
in `Recommends` (installed by default with `apt`). Install it with:

```bash
sudo apt install ./dist/bitperfect-dlna_1.1.0~beta9_all.deb
```

`apt` resolves and installs any missing dependencies automatically (graphical
`.deb` installers use the same package-manager path). Use `apt` rather than a
bare `sudo dpkg -i` for installation, since `dpkg` does not download missing
dependencies; if `dpkg -i` was used already, finish with
`sudo apt-get install -f`.

GitHub Actions runs the regression tests, validates packaging files, builds
the `.deb`, and uploads it as the `bitperfect-dlna_1.1.0~beta9_all` workflow artifact.

Installed commands:

* `bitperfect-dlna` — GTK tray application
* `bitperfect-dlna-cast-file` — direct file/stream casting
* `bitperfect-dlna-pulse-cast` — PulseAudio/PipeWire system-audio casting

## Regression checks

```bash
python3 -m unittest discover -s tests -v
```

Tests use mocked discovery/playback and temporary GTK widgets; they do not
change audio routing or saved settings. GTK tests skip when no display is
available. Popup geometry tests need X11/XWayland for synthetic input:

```bash
GDK_BACKEND=x11 python3 -m unittest discover -s tests -v
```

The optional native XApp left/right popup probe uses the live desktop tray:

```bash
BITPERFECT_XAPP_INTEGRATION=1 python3 -m unittest tests.test_regressions.XAppIntegrationTests -v
```
