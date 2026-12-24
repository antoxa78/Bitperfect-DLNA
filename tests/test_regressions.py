import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import bitperfect_dlna as app
import dlna_cast_file as direct
import dlna_pulse_cast as core


def renderer(location="http://renderer.test/device.xml", udn="uuid:renderer"):
    return core.Renderer(
        location, "Test renderer", udn,
        "http://renderer.test/control", "urn:schemas-upnp-org:service:AVTransport:1",
        None, None,
    )


def volume_capable_renderer():
    return replace(
        renderer(), rendering_control="http://renderer.test/rendering",
        rendering_control_type="urn:schemas-upnp-org:service:RenderingControl:1",
    )


class RendererVolumePolicyTests(unittest.TestCase):
    def test_defaults_and_existing_config_preserve_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            with patch.object(app, "SETTINGS_FILE", path):
                self.assertFalse(app.load_settings()["force_unity_gain"])
                for value, expected in ((False, False), (True, True), ("true", False),
                                        ("false", False), (1, False), (None, False)):
                    with self.subTest(value=value):
                        path.write_text(json.dumps({"force_unity_gain": value}))
                        self.assertIs(app.load_settings()["force_unity_gain"], expected)
                # Existing installations without the setting are safe too.
                path.write_text(json.dumps({"mode": "bitperfect"}))
                self.assertFalse(app.load_settings()["force_unity_gain"])

    def test_renderer_policy_does_not_unmute_even_at_unity(self):
        device = volume_capable_renderer()
        with patch.object(core, "soap_call") as soap:
            core.apply_renderer_volume_policy(device)
            soap.assert_not_called()
            core.apply_renderer_volume_policy(device, force_unity_gain=True)
            soap.assert_called_once_with(
                device.rendering_control, device.rendering_control_type, "SetVolume",
                {"InstanceID": "0", "Channel": "Master", "DesiredVolume": "100"},
                timeout=2.0,
            )
            soap.reset_mock()
            core.apply_renderer_volume_policy(renderer(), force_unity_gain=True)
            soap.assert_not_called()
            soap.side_effect = OSError("renderer offline")
            core.apply_renderer_volume_policy(device, force_unity_gain=True)

    def test_direct_cli_volume_policy(self):
        device = volume_capable_renderer()
        for enabled in (False, True):
            with self.subTest(enabled=enabled), \
                    patch.object(sys, "argv", ["cast", "https://radio.test/stream"] +
                                 (["--force-unity-gain"] if enabled else [])), \
                    patch.object(core, "resolve_renderer", return_value=device), \
                    patch.object(direct.signal, "signal"), \
                    patch.object(direct.cast_state, "write_override"), \
                    patch.object(direct.time, "sleep"), \
                    patch.object(core, "soap_call") as soap, \
                    patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(direct.main(), 0)
                self.assertEqual(
                    [c.args[2] for c in soap.call_args_list],
                    (["SetVolume"] if enabled else []) + ["SetAVTransportURI", "Play"],
                )

    def test_pulse_cli_volume_policy(self):
        device = volume_capable_renderer()
        for enabled in (False, True):
            with self.subTest(enabled=enabled), \
                    patch.object(sys, "argv", ["pulse-cast"] +
                                 (["--force-unity-gain"] if enabled else [])), \
                    patch.object(core.shutil, "which", return_value="/usr/bin/tool"), \
                    patch.object(core, "resolve_renderer", return_value=device), \
                    patch.object(core, "PulseRouter"), \
                    patch.object(core, "StreamServer") as stream, \
                    patch.object(core, "local_ip_for", return_value="127.0.0.1"), \
                    patch.object(core.signal, "signal"), \
                    patch.object(core.threading, "Event") as event, \
                    patch.object(core, "soap_call") as soap, \
                    patch.object(core, "log"):
                stream.return_value.port = 12345
                stream.return_value.stream_path = "/stream"
                stream.return_value.mime = "audio/flac"
                event.return_value.wait.return_value = True
                self.assertEqual(core.main(), 0)
                self.assertEqual(
                    [c.args[2] for c in soap.call_args_list],
                    (["SetVolume"] if enabled else []) + ["SetAVTransportURI", "Play", "Stop"],
                )


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.settings = copy.deepcopy(app.DEFAULT_SETTINGS)
        self.loader = patch.object(app, "load_settings", return_value=self.settings)
        self.saver = patch.object(app, "save_settings")
        self.cache = patch.object(core, "_save_cached_location")
        for patcher in (self.loader, self.saver, self.cache):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.states = []
        self.engine = app.Engine(self.states.append)
        self.engine.pulse = Mock()
        self.engine.monitor = Mock()
        self.engine.monitor.poll.return_value = []

    def test_force_unity_setting_persists_without_touching_playback(self):
        with patch.object(core, "soap_call") as soap:
            self.engine.set_force_unity_gain(True)
            self.engine._publish()
            self.assertTrue(self.settings["force_unity_gain"])
            self.assertTrue(self.states[-1].force_unity_gain)
            app.save_settings.assert_called_once_with(self.settings)
            soap.assert_not_called()
            self.engine.set_force_unity_gain(False)
            self.engine._publish()
            self.assertFalse(self.states[-1].force_unity_gain)
            soap.assert_not_called()

    def test_all_tray_cast_start_and_restore_paths_obey_volume_policy(self):
        device = volume_capable_renderer()
        url = "https://radio.test/stream"
        info = {"kind": "url", "source": url, "key": f"url:{url}",
                "bus": "org.mpris.MediaPlayer2.test", "metadata": {"title": "Track"}}
        self.engine._call = Mock()
        stream = Mock(port=12345, stream_path="/stream", mime="audio/flac")
        for enabled in (False, True):
            self.settings["force_unity_gain"] = enabled
            with patch.object(core, "soap_call") as soap, \
                    patch.object(direct, "probe_stream_metadata", return_value={}), \
                    patch.object(core, "StreamServer", return_value=stream), \
                    patch.object(core, "local_ip_for", return_value="127.0.0.1"):
                for name, action in (
                    ("manual", lambda: self.engine._start_manual(device, url)),
                    ("mpris start", lambda: self.engine._mpris_start(device, info, 0)),
                    ("mpris restore", lambda: self.engine._mpris_restore(device, info["metadata"], 0)),
                    ("compat start", lambda: self.engine._start_compat(device)),
                    ("compat restore", lambda: self.engine._compat_restore(device)),
                ):
                    with self.subTest(enabled=enabled, path=name):
                        soap.reset_mock()
                        action()
                        self.assertEqual(
                            [c.args[2] for c in soap.call_args_list],
                            ["SetVolume"] if enabled else [],
                        )

    def remember_selection(self, device):
        self.settings["renderer_location"] = device.location
        self.settings["renderer_udn"] = device.udn
        self.settings["remembered_renderers"] = [app.renderer_to_dict(device)]

    def test_remembered_device_is_not_a_verified_connection(self):
        self.remember_selection(renderer())
        self.assertIsNone(self.engine._choose_renderer([]))

    def test_selected_url_is_tried_when_ssdp_fails(self):
        device = renderer()
        self.remember_selection(device)
        with patch.object(core, "discover_renderers", side_effect=RuntimeError("No SSDP replies")), \
                patch.object(core, "fetch_renderer", return_value=device) as fetch:
            self.assertEqual(self.engine._get_renderer(), device)
        fetch.assert_called_once()
        self.assertIn(device, self.engine.renderers)

    def test_failed_direct_fetch_does_not_report_connected(self):
        device = renderer()
        self.remember_selection(device)
        other = renderer("http://other.test/device.xml", "uuid:other")
        with patch.object(core, "discover_renderers", return_value=[other]), \
                patch.object(core, "fetch_renderer", side_effect=OSError("offline")):
            self.assertIsNone(self.engine._get_renderer())

    def test_selection_in_manual_mode_survives_rediscovery(self):
        self.settings["discovery_method"] = "manual"
        self.settings["manual_renderer_url"] = "http://old.test/device.xml"
        self.engine.select_renderer("http://new.test/device.xml")
        self.assertEqual(self.settings["manual_renderer_url"], "http://new.test/device.xml")

    def test_completed_empty_scan_is_not_still_searching(self):
        with patch.object(core, "discover_renderers", side_effect=RuntimeError("No SSDP replies")):
            self.engine._get_renderer()
        self.engine._publish()
        self.assertTrue(self.states[0].searching)
        self.assertFalse(self.states[-1].searching)

    def test_inactive_cast_cleanup_does_not_stop_other_playback(self):
        self.engine._call = Mock()
        device = renderer()
        self.engine._release_manual(device, stop=True)
        self.engine._release_mpris(device, stop=True)
        self.engine._release_compat(device, stop=True)
        self.engine._call.assert_not_called()

    def test_active_cast_cleanup_stops_once(self):
        device = renderer()
        for attribute, release in (
            ("manual_active", self.engine._release_manual),
            ("mpris_key", self.engine._release_mpris),
            ("compat_active", self.engine._release_compat),
        ):
            with self.subTest(attribute=attribute):
                self.engine._call = Mock()
                setattr(self.engine, attribute, True)
                release(device, stop=True)
                self.engine._call.assert_called_once_with(
                    device, "Stop", {"InstanceID": "0"}, timeout=2.0
                )
                release(device, stop=True)
                self.assertEqual(self.engine._call.call_count, 1)

    def test_transient_renderer_timeout_retries_before_disconnect(self):
        device = renderer()
        self.engine.renderer = device
        notify = Mock()
        self.engine.on_notify = notify
        abort = Mock()
        self.engine._abort_casts = abort
        with patch.object(app.time, "monotonic", return_value=100.0):
            self.engine._handle_renderer_error(TimeoutError("timed out"))
        self.assertIs(self.engine.renderer, device)
        self.assertEqual(self.engine._renderer_failure_since, 100.0)
        abort.assert_not_called()
        notify.assert_not_called()
        self.assertIn("retrying", self.engine.status_text)
        with patch.object(app.time, "monotonic", return_value=105.0):
            self.engine._handle_renderer_error(TimeoutError("timed out"))
        self.assertIs(self.engine.renderer, device)
        notify.assert_not_called()
        with patch.object(app.time, "monotonic", return_value=111.0):
            self.engine._handle_renderer_error(TimeoutError("timed out"))
        self.assertIsNone(self.engine.renderer)
        abort.assert_called_once()
        notify.assert_called_once_with("Renderer disconnected", device.friendly_name)
        self.assertIsNone(self.engine._renderer_failure_since)
        self.assertEqual(self.engine.status_text, "Renderer unavailable — retrying…")

    def test_successful_tick_clears_transient_renderer_failure(self):
        self.engine.renderer = renderer()
        self.engine.manual_active = True
        self.engine.manual_title = "Current track"
        self.engine._poll_manual = Mock()
        self.engine._publish = Mock()
        self.engine._renderer_failure_since = 100.0
        self.engine._tick()
        self.assertIsNone(self.engine._renderer_failure_since)
        self.assertEqual(self.engine.status_text, "Direct playback")

    def test_codec_change_does_not_stop_manual_playback(self):
        self.engine.renderer = renderer()
        self.engine.manual_active = True
        self.engine.manual_seen_active = True
        self.engine.manual_title = "Current track"
        self.engine._state_and_uri = Mock(return_value=("PLAYING", "http://track.test"))
        self.engine._call = Mock()
        self.engine.set_compat_codec("opus")
        self.engine._tick()
        self.engine._call.assert_not_called()
        self.assertTrue(self.engine.manual_active)

    def test_shutdown_waits_for_slow_operation_and_cleanup(self):
        entered = threading.Event()
        completed = threading.Event()

        def slow_tick():
            entered.set()
            self.engine._stop.wait(10)
            # Simulate a request already in flight exceeding the old join timeout.
            threading.Event().wait(4.1)

        self.engine._tick = slow_tick
        self.engine._cleanup = completed.set
        self.engine.start()
        self.assertTrue(entered.wait(2))
        try:
            self.engine.stop()
            self.assertTrue(completed.is_set())
        finally:
            self.engine._thread.join(10)

    def test_manual_file_publishes_and_clears_audio_properties(self):
        class Server:
            port = 12345
            track_path = "/track/track.flac"

            def start(self):
                pass

            def shutdown(self):
                pass

        metadata = {
            "title": "Track", "artist": "Artist", "album": "Album",
            "duration_ms": 1000, "codec": "FLAC", "sample_rate": 44100,
            "bit_depth": 16, "bitrate_kbps": 1411,
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "track.flac"
            path.write_bytes(b"audio")
            self.engine._ensure_volume = Mock()
            self.engine._call = Mock()
            with patch.object(direct, "FileServer", return_value=Server()), \
                    patch.object(direct, "probe_metadata", return_value=metadata), \
                    patch.object(core, "local_ip_for", return_value="127.0.0.1"):
                self.engine._start_manual(renderer(), str(path))
        self.engine._publish()
        self.assertEqual(
            self.states[-1].audio_properties,
            "FLAC · 44.1 kHz · 16-bit · 1,411 kbps",
        )
        self.engine._release_manual(None, stop=False)
        self.engine._publish()
        self.assertEqual(self.states[-1].audio_properties, "")

    def test_mpris_file_publishes_audio_properties(self):
        class Server:
            port = 12346
            track_path = "/track/track.flac"

            def start(self):
                pass

            def shutdown(self):
                pass

        metadata = {
            "title": "Track", "artist": "Artist", "album": "Album",
            "duration_ms": 1000, "codec": "FLAC", "sample_rate": 96000,
            "bit_depth": 24, "bitrate_kbps": 2500,
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "track.flac"
            path.write_bytes(b"audio")
            info = {
                "kind": "file", "source": str(path), "key": f"file:track|{path}",
                "bus": "org.mpris.MediaPlayer2.fooyin", "identity": "fooyin",
                "metadata": {
                    "title": "Track", "artist": "Artist",
                    "album": "Album", "length_us": 1_000_000,
                },
            }
            self.engine._ensure_volume = Mock()
            self.engine._call = Mock()
            self.engine._try_seek = Mock()
            with patch.object(direct, "FileServer", return_value=Server()), \
                    patch.object(direct, "probe_metadata", return_value=metadata), \
                    patch.object(core, "local_ip_for", return_value="127.0.0.1"):
                self.engine._mpris_start(renderer(), info, 0)
        self.engine._publish()
        self.assertEqual(
            self.states[-1].audio_properties,
            "FLAC · 96 kHz · 24-bit · 2,500 kbps",
        )
        self.engine._release_mpris(None, stop=False)
        self.engine._publish()
        self.assertEqual(self.states[-1].audio_properties, "")

    def test_mpris_stream_publishes_probed_audio_properties(self):
        url = "https://radio.test/stream"
        info = {
            "kind": "url", "source": url,
            "key": f"url:{url}", "bus": "org.mpris.MediaPlayer2.rustradio",
            "identity": "Rust Radio",
            "metadata": {
                "title": "Station", "artist": "Artist",
                "album": "Album", "length_us": 0,
            },
        }
        metadata = {
            "codec": "MP3", "sample_rate": 44100, "bitrate_kbps": 320,
        }
        self.engine._ensure_volume = Mock()
        self.engine._call = Mock()
        with patch.object(direct, "probe_stream_metadata", return_value=metadata) as probe:
            self.engine._mpris_start(renderer(), info, 0)
            self.engine._publish()
            self.assertEqual(
                self.states[-1].audio_properties,
                "MP3 · 44.1 kHz · 320 kbps",
            )
            self.engine._release_mpris(None, stop=False)
            self.engine._publish()
            self.assertEqual(self.states[-1].audio_properties, "")
            # Re-casting the same station uses the cached probe result.
            self.engine._mpris_start(renderer(), info, 0)
            self.engine._publish()
            self.assertEqual(
                self.states[-1].audio_properties,
                "MP3 · 44.1 kHz · 320 kbps",
            )
        probe.assert_called_once_with(url)

    def test_empty_stream_probe_result_is_not_cached(self):
        url = "https://radio.test/stream"
        with patch.object(direct, "probe_stream_metadata", return_value={}) as probe:
            self.assertEqual(self.engine._url_audio_properties(url), {})
            self.assertEqual(self.engine._url_audio_properties(url), {})
        self.assertEqual(probe.call_count, 2)

    # ── Manual gapless (SetNextAVTransportURI) ───────────────────────────

    def _gapless_setup(self, tmp, names=("one.flac", "two.flac", "three.flac")):
        """Start a manual cast of names[0] with the rest queued, using
        fake FileServers with distinct ports/URLs per track."""
        paths = []
        for name in names:
            path = Path(tmp) / name
            path.write_bytes(b"audio")
            paths.append(str(path))
        servers = {}

        def make_server(path, mime, port):
            server = Mock()
            server.port = 20000 + len(servers)
            server.track_path = f"/track/{path.name}"
            servers[path.name] = server
            return server

        metadata = {
            "title": "Track", "artist": "Artist", "album": "Album",
            "duration_ms": 1000, "codec": "FLAC", "sample_rate": 44100,
            "bit_depth": 16, "bitrate_kbps": 1411,
        }
        self.engine._ensure_volume = Mock()
        self.engine._call = Mock(return_value="")
        self.engine.manual_queue = list(paths[1:])
        patchers = (
            patch.object(direct, "FileServer", side_effect=make_server),
            patch.object(direct, "probe_metadata", return_value=metadata),
            patch.object(core, "local_ip_for", return_value="127.0.0.1"),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.engine._start_manual(renderer(), paths[0])
        return paths, servers

    def _calls(self, action):
        return [
            call for call in self.engine._call.call_args_list
            if call.args[1] == action
        ]

    def test_gapless_next_is_queued_after_play(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths, servers = self._gapless_setup(tmp)
            actions = [call.args[1] for call in self.engine._call.call_args_list]
            self.assertEqual(
                actions,
                ["SetAVTransportURI", "Play", "SetNextAVTransportURI"],
            )
            next_args = self._calls("SetNextAVTransportURI")[0].args[2]
            self.assertEqual(
                next_args["NextURI"], "http://127.0.0.1:20001/track/two.flac"
            )
            self.assertIn("two.flac", next_args["NextURIMetaData"])
            # Next stays queued locally until the boundary.
            self.assertEqual(self.engine.manual_queue, paths[1:])
            self.assertIsNotNone(self.engine.manual_next)
            servers["two.flac"].start.assert_called_once()
            servers["two.flac"].shutdown.assert_not_called()

    def test_gapless_transition_promotes_and_queues_following(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths, servers = self._gapless_setup(tmp)
            self.engine.manual_seen_active = True
            self.engine._call.reset_mock()
            self.engine._state_and_uri = Mock(return_value=(
                "PLAYING", "http://127.0.0.1:20001/track/two.flac",
            ))
            self.engine._poll_manual(renderer())
            # Promoted without SetAV/Play; following track queued.
            actions = [call.args[1] for call in self.engine._call.call_args_list]
            self.assertEqual(actions, ["SetNextAVTransportURI"])
            next_args = self._calls("SetNextAVTransportURI")[0].args[2]
            self.assertEqual(
                next_args["NextURI"], "http://127.0.0.1:20002/track/three.flac"
            )
            self.assertEqual(self.engine.manual_source, paths[1])
            self.assertEqual(self.engine.manual_history, [paths[0]])
            self.assertEqual(self.engine.manual_queue, [paths[2]])
            self.assertEqual(self.engine.manual_title, "two.flac")
            servers["one.flac"].shutdown.assert_called_once()
            servers["two.flac"].shutdown.assert_not_called()

    def test_gapless_last_track_queues_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._gapless_setup(tmp, names=("only.flac",))
            self.assertEqual(self._calls("SetNextAVTransportURI"), [])
            self.assertIsNone(self.engine.manual_next)

    def test_gapless_setnext_failure_falls_back_to_stopped_advance(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths, servers = self._gapless_setup(tmp, names=("one.flac", "two.flac"))
            # Rewind: simulate SetNext having failed during start.
            self.engine._drop_manual_next()
            self.engine.manual_next_unsupported = True
            self.engine.manual_seen_active = True
            self.engine._call.reset_mock()
            self.engine._state_and_uri = Mock(return_value=(
                "STOPPED", "http://127.0.0.1:20000/track/one.flac",
            ))
            self.engine._poll_manual(renderer())
            actions = [call.args[1] for call in self.engine._call.call_args_list]
            self.assertEqual(actions, ["SetAVTransportURI", "Play"])
            self.assertEqual(self.engine.manual_source, paths[1])
            self.assertEqual(self.engine.manual_queue, [])
            # Unsupported latch: no further SetNext attempts this session.
            self.assertEqual(self._calls("SetNextAVTransportURI"), [])

    def test_gapless_setnext_error_latches_unsupported(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for name in ("one.flac", "two.flac"):
                path = Path(tmp) / name
                path.write_bytes(b"audio")
                paths.append(str(path))
            # Distinct server (port/path) per track: with one shared mock
            # the next URL equals the current URL, the same-URI guard
            # skips SetNext entirely, and unsupported never latches.
            servers = {}

            def make_server(path, mime, port):
                server = Mock()
                server.port = 20000 + len(servers)
                server.track_path = f"/track/{path.name}"
                servers[path.name] = server
                return server

            metadata = {
                "title": "Track", "artist": "", "album": "",
                "duration_ms": 1000, "codec": "FLAC", "sample_rate": 44100,
                "bit_depth": 16, "bitrate_kbps": 1411,
            }
            self.engine._ensure_volume = Mock()

            def call(_renderer, action, _args, timeout=3.0):
                if action == "SetNextAVTransportURI":
                    raise RuntimeError("UPnP error 401")
                return ""

            self.engine._call = Mock(side_effect=call)
            self.engine.manual_queue = [paths[1]]
            with patch.object(direct, "FileServer", side_effect=make_server), \
                    patch.object(direct, "probe_metadata", return_value=metadata), \
                    patch.object(core, "local_ip_for", return_value="127.0.0.1"):
                self.engine._start_manual(renderer(), paths[0])
            # Playback started despite the SetNext failure.
            self.assertTrue(self.engine.manual_active)
            self.assertIsNone(self.engine.manual_next)
            self.assertTrue(self.engine.manual_next_unsupported)
            self.assertEqual(self.engine.manual_queue, [paths[1]])

    def test_gapless_queue_edit_replaces_and_clears_next(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths, servers = self._gapless_setup(tmp)
            self.engine.manual_seen_active = True
            self.engine._call.reset_mock()
            self.engine._state_and_uri = Mock(return_value=(
                "PLAYING", "http://127.0.0.1:20000/track/one.flac",
            ))
            # Head replaced: old next withdrawn (empty NextURI), new queued.
            self.engine.manual_queue = [paths[2]]
            self.engine._poll_manual(renderer())
            next_calls = self._calls("SetNextAVTransportURI")
            self.assertEqual(len(next_calls), 2)
            self.assertEqual(next_calls[0].args[2]["NextURI"], "")
            self.assertEqual(
                next_calls[1].args[2]["NextURI"],
                "http://127.0.0.1:20002/track/three.flac",
            )
            servers["two.flac"].shutdown.assert_called_once()
            # Queue emptied: next withdrawn, nothing re-queued.
            self.engine._call.reset_mock()
            self.engine.manual_queue = []
            self.engine._poll_manual(renderer())
            next_calls = self._calls("SetNextAVTransportURI")
            self.assertEqual(len(next_calls), 1)
            self.assertEqual(next_calls[0].args[2]["NextURI"], "")
            self.assertIsNone(self.engine.manual_next)
            servers["three.flac"].shutdown.assert_called_once()

    def test_gapless_release_shuts_down_next_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            _paths, servers = self._gapless_setup(tmp)
            self.engine._release_manual(renderer(), stop=True)
            servers["one.flac"].shutdown.assert_called_once()
            servers["two.flac"].shutdown.assert_called_once()
            self.assertIsNone(self.engine.manual_next)
            self.assertFalse(self.engine.manual_active)

    def test_compatibility_stream_properties_follow_settings(self):
        self.engine.compat_active = True
        self.settings["compat_codec"] = "flac"
        self.engine._publish()
        self.assertEqual(self.states[-1].audio_properties, "FLAC · 48 kHz · 16-bit")
        self.settings["compat_codec"] = "opus"
        self.settings["compat_bitrate"] = "192k"
        self.engine._publish()
        self.assertEqual(self.states[-1].audio_properties, "Opus · 48 kHz · 192 kbps")


class DescriptionTests(unittest.TestCase):
    def test_control_urls_respect_device_urlbase(self):
        for base, expected in (
            ("http://renderer.test:9876/services/", "http://renderer.test:9876/services/av"),
            ("", "http://renderer.test/descriptions/av"),
        ):
            with self.subTest(base=base):
                xml = f"""<root xmlns="urn:schemas-upnp-org:device-1-0">
                  <URLBase>{base}</URLBase>
                  <device>
                    <deviceType>urn:schemas-upnp-org:device:MediaRenderer:1</deviceType>
                    <serviceList><service>
                      <serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>
                      <controlURL>av</controlURL>
                    </service></serviceList>
                  </device>
                </root>"""
                with patch.object(core.urllib.request, "urlopen", return_value=io.BytesIO(xml.encode())):
                    device = core.fetch_renderer("http://renderer.test/descriptions/device.xml")
                self.assertEqual(device.avtransport_control, expected)

class PulseOutputsTests(unittest.TestCase):
    def test_pulse_snapshot_reused_within_tick(self):
        outputs = app.PulseOutputs()
        sink_inputs = (
            "Sink Input #10\n"
            "\tSink: 7\n"
            "\tapplication.name = \"firefox\"\n"
            "Sink Input #11\n"
            "\tSink: 0\n"
            "\tapplication.name = \"rustradio\"\n"
        )

        def fake_pactl(*args):
            if args == ("list", "short", "sinks"):
                return subprocess.CompletedProcess(
                    ["pactl"], 0,
                    "0\talsa_out\n7\tbitperfect_dlna\n8\tbitperfect_dlna_silent\n",
                    "",
                )
            if args == ("list", "sink-inputs"):
                return subprocess.CompletedProcess(["pactl"], 0, sink_inputs, "")
            if args[:1] == ("move-sink-input",):
                return subprocess.CompletedProcess(["pactl"], 0, "", "")
            return subprocess.CompletedProcess(["pactl"], 1, "", "unexpected")

        with patch.object(outputs, "pactl", side_effect=fake_pactl) as pactl:
            indices = outputs.ensure_sinks()
            snapshot = outputs.route_mpris_inputs({"rustradio"}, "auto", indices)
            compat = outputs.compat_inputs({"rustradio"}, indices, snapshot)
        self.assertEqual(indices, {
            "alsa_out": 0, "bitperfect_dlna": 7, "bitperfect_dlna_silent": 8,
        })
        self.assertEqual([inp["id"] for inp in compat], [10])
        self.assertEqual([inp["sink_index"] for inp in snapshot], [7, 8])
        commands = [call.args for call in pactl.call_args_list]
        self.assertEqual(commands.count(("list", "short", "sinks")), 1)
        self.assertEqual(commands.count(("list", "sink-inputs")), 1)
        self.assertIn(("move-sink-input", "11", "bitperfect_dlna_silent"), commands)
        self.assertEqual(len(commands), 3)

    def test_mpris_poll_uses_get_all_for_player_properties(self):
        monitor = app.MprisMonitor.__new__(app.MprisMonitor)
        monitor.identity_cache = {}
        calls = []

        class Result:
            def __init__(self, value):
                self.value = value

            def unpack(self):
                return (self.value,)

        class Bus:
            def call_sync(self, bus_name, _path, _iface, method, params,
                          _reply_type, _flags, _timeout, _cancellable):
                unpacked = params.unpack() if params is not None else None
                calls.append((bus_name, method, unpacked))
                if method == "ListNames":
                    return Result(["org.freedesktop.DBus", "org.mpris.MediaPlayer2.test"])
                if method == "Get" and unpacked[1] == "Identity":
                    return Result("Test Player")
                if method == "GetAll":
                    return Result({
                        "PlaybackStatus": "Playing",
                        "Metadata": {"xesam:title": "Track"},
                        "Position": 123,
                    })
                raise AssertionError((method, unpacked))

        monitor.bus = Bus()
        players = monitor.poll()
        self.assertEqual(len(players), 1)
        self.assertEqual(players[0]["status"], "Playing")
        self.assertEqual(players[0]["position_us"], 123)
        self.assertEqual(players[0]["meta"], {"xesam:title": "Track"})
        methods = [call[1] for call in calls]
        self.assertEqual(methods.count("GetAll"), 1)
        self.assertEqual(methods.count("Get"), 1)


class MetadataTests(unittest.TestCase):
    def test_ffprobe_tags_duration_and_audio_properties_are_used(self):
        result = subprocess.CompletedProcess([], 0, json.dumps({
            "format": {"duration": "2.5", "bit_rate": "1411200", "tags": {
                "TITLE": "Tagged title", "ARTIST": "Artist", "ALBUM": "Album",
            }},
            "streams": [{
                "codec_name": "flac", "sample_rate": "44100",
                "bits_per_raw_sample": "16", "bits_per_sample": "0",
                "sample_fmt": "s16", "bit_rate": "956000",
            }],
        }))
        with patch.object(direct.shutil, "which", return_value="/usr/bin/ffprobe"), \
                patch.object(direct.subprocess, "run", return_value=result):
            self.assertEqual(direct.probe_metadata(Path("filename.flac")), {
                "title": "Tagged title", "artist": "Artist",
                "album": "Album", "duration_ms": 2500,
                "codec": "FLAC", "sample_rate": 44100,
                "bit_depth": 16, "bitrate_kbps": 956,
            })

    def test_ffprobe_stream_properties_are_read_from_headers(self):
        result = subprocess.CompletedProcess([], 0, json.dumps({
            "format": {"bit_rate": "320000", "tags": {}},
            "streams": [{
                "codec_name": "mp3", "sample_fmt": "fltp",
                "sample_rate": "44100", "bits_per_sample": 0,
            }],
        }))
        url = "https://radio.test/stream"
        with patch.object(direct.shutil, "which", return_value="/usr/bin/ffprobe"), \
                patch.object(direct.subprocess, "run", return_value=result) as run:
            meta = direct.probe_stream_metadata(url)
        self.assertEqual(direct.audio_properties(meta), {
            "codec": "MP3", "sample_rate": 44100, "bitrate_kbps": 320,
        })
        command = run.call_args.args[0]
        self.assertEqual(command[-1], url)
        self.assertIn("-analyzeduration", command)
        self.assertEqual(run.call_args.kwargs["timeout"], 6.0)

    def test_audio_properties_formatting(self):
        self.assertEqual(
            app.format_audio_properties({
                "codec": "FLAC", "sample_rate": 44100,
                "bit_depth": 24, "bitrate_kbps": 1411,
            }),
            "FLAC · 44.1 kHz · 24-bit · 1,411 kbps",
        )
        self.assertEqual(
            app.format_audio_properties({"codec": "Opus", "sample_rate": 48000, "bitrate_kbps": 192}),
            "Opus · 48 kHz · 192 kbps",
        )
        self.assertEqual(app.format_audio_properties({}), "")

    def test_compatibility_stream_audio_properties(self):
        server = core.StreamServer.__new__(core.StreamServer)
        server.monitor_source = "test.monitor"
        server.verbose = False
        server.codec = "flac"
        server.bitrate = "192k"
        self.assertIn("s16", server._encoder_command())
        self.assertEqual(
            app.format_audio_properties({
                "codec": "FLAC", "sample_rate": 48000, "bit_depth": 16,
            }),
            "FLAC · 48 kHz · 16-bit",
        )
        self.assertEqual(
            app.format_audio_properties({
                "codec": "Opus", "sample_rate": 48000, "bitrate_kbps": 192,
            }),
            "Opus · 48 kHz · 192 kbps",
        )


class RendererMenuTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        initialized, _ = app.Gtk.init_check([])
        if not initialized:
            raise unittest.SkipTest("GTK display unavailable")

    def setUp(self):
        # Build only the widgets under review: no tray registration or engine I/O.
        self.tray = app.TrayApp.__new__(app.TrayApp)
        self.tray.engine = Mock()
        self.tray._updating = True
        self.tray.menu = app.Gtk.Menu()
        self.tray.renderer_item = app.Gtk.MenuItem(label="Renderer")
        self.tray.menu.append(self.tray.renderer_item)
        self.tray.renderer_menu = app.Gtk.Menu()
        self.tray.renderer_item.set_submenu(self.tray.renderer_menu)
        self.tray._queue_menu_resize = Mock()
        self.addCleanup(self.tray.menu.destroy)

    def test_disconnected_renderer_has_no_checked_device(self):
        entries = (("Renderer A", "http://a.test"), ("Renderer B", "http://b.test"))
        self.tray._rebuild_renderer_menu(entries, "http://a.test", False)
        # Exercise state application without constructing unrelated menu sections.
        self.tray._select_renderer_menu_location("")
        self.assertFalse(any(item.get_active() for item in self.tray.renderer_radio_items.values()))
        self.tray._updating = False
        self.tray.renderer_radio_items["http://a.test"].activate()
        self.tray.engine.select_renderer.assert_called_once_with("http://a.test")

    def test_replacing_submenu_destroys_detached_menu(self):
        old = self.tray.renderer_menu
        destroyed = Mock()
        old.connect("destroy", destroyed)
        with patch.object(self.tray.menu, "get_mapped", return_value=True):
            self.tray._rebuild_renderer_menu((("Renderer", "http://a.test"),), "", False)
        self.assertIsNot(old, self.tray.renderer_menu)
        destroyed.assert_called_once()

    def test_add_renderer_fetches_off_ui_thread(self):
        self.tray._state = None
        self.tray._quitting = False
        self.tray.add_renderer_item = app.Gtk.MenuItem()
        self.addCleanup(self.tray.add_renderer_item.destroy)
        self.tray._prompt_url = Mock(return_value="http://renderer.test/device.xml")
        ui_thread = threading.get_ident()
        fetched = threading.Event()
        device = renderer()
        threads = []

        def fetch(*args, **kwargs):
            threads.append(threading.get_ident())
            fetched.set()
            return device

        with patch.object(core, "fetch_renderer", side_effect=fetch):
            self.tray._on_add_renderer_url()
            self.assertTrue(fetched.wait(2))
            self.assertNotEqual(threads, [ui_thread])
            self.assertFalse(self.tray.add_renderer_item.get_sensitive())
            self.settle_layout()
        self.tray.engine.add_remembered_renderer.assert_called_once_with(device)
        self.assertTrue(self.tray.add_renderer_item.get_sensitive())

    @staticmethod
    def settle_layout():
        loop = app.GLib.MainLoop()
        app.GLib.timeout_add(100, lambda: (loop.quit(), False)[1])
        loop.run()

    def test_discovery_updates_open_and_closed_submenus(self):
        if app.Gdk.Display.get_default().__gtype__.name == "GdkWaylandDisplay":
            self.skipTest("Synthetic popup events require X11; run with GDK_BACKEND=x11")
        window = app.Gtk.Window(title="Renderer menu regression check")
        button = app.Gtk.Button(label="Menu")
        window.add(button)
        self.addCleanup(window.destroy)
        window.show_all()
        self.settle_layout()
        event = app.Gdk.Event.new(app.Gdk.EventType.BUTTON_PRESS)
        event.window = button.get_window()
        event.button = 3
        event.time = app.Gdk.CURRENT_TIME
        event.set_device(window.get_display().get_default_seat().get_pointer())

        def open_main():
            self.tray.menu.show_all()
            self.tray.menu.popup_at_widget(
                button, app.Gdk.Gravity.SOUTH_WEST, app.Gdk.Gravity.NORTH_WEST, event
            )
            self.settle_layout()
            self.assertTrue(self.tray.menu.get_mapped())

        def open_submenu():
            self.tray.renderer_menu.popup_at_widget(
                self.tray.renderer_item,
                app.Gdk.Gravity.EAST, app.Gdk.Gravity.NORTH_WEST, event,
            )
            self.settle_layout()
            self.assertTrue(self.tray.renderer_menu.get_mapped())

        def assert_rows_visible(expected):
            self.settle_layout()
            menu = self.tray.renderer_menu
            rows = [item for item in menu.get_children() if item.get_visible()]
            self.assertEqual([item.get_label() for item in rows], expected)
            allocated = menu.get_allocation()
            self.assertGreaterEqual(allocated.height, sum(
                item.get_preferred_height().natural_height for item in rows
            ))
            for item in rows:
                self.assertTrue(item.get_mapped())
                row = item.get_allocation()
                self.assertGreater(row.height, 1)
                self.assertGreaterEqual(allocated.height, row.y + row.height)
                self.assertGreaterEqual(row.width, item.get_preferred_width().minimum_width)

        self.tray._rebuild_renderer_menu((), "", True)
        open_main()
        open_submenu()
        assert_rows_visible(["Searching for DLNA devices..."])
        entries = (
            ("Living room renderer with a longer device name", "http://a.test"),
            ("Bedroom renderer", "http://b.test"),
        )
        self.tray._rebuild_renderer_menu(entries, "http://b.test", False)
        assert_rows_visible([name for name, _ in entries])
        self.tray._rebuild_renderer_menu((), "", False)
        assert_rows_visible(["No DLNA devices found"])
        self.tray.renderer_menu.popdown()
        self.tray.menu.popdown()
        self.settle_layout()
        self.tray._rebuild_renderer_menu(entries, "", False)
        open_main()
        open_submenu()
        assert_rows_visible([name for name, _ in entries])
        self.tray.renderer_menu.popdown()
        self.tray.menu.popdown()
        self.tray.engine.select_renderer.assert_not_called()


class TrayUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        initialized, _ = app.Gtk.init_check([])
        if not initialized:
            raise unittest.SkipTest("GTK display unavailable")

    def setUp(self):
        # Real menu widgets with isolated tray backends and no running engine.
        for patcher in (
            patch.object(app, "Engine"),
            patch.object(app, "XApp"),
            patch.object(app.AyatanaAppIndicator3.Indicator, "new"),
            patch.object(app.GLibUnix, "signal_add"),
            patch.object(app, "autostart_enabled", return_value=False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.tray = app.TrayApp()
        self.addCleanup(self.tray.menu.destroy)
        self.addCleanup(self.tray.control_menu.destroy)
        self.tray.engine.reset_mock()
        self.state = app.UiState(
            mode="auto", use_default_sink=True, renderer="Living room",
            status="Idle", renderer_location="http://renderer.test",
            renderers=(("Living room", "http://renderer.test"),),
        )

    def test_force_unity_gain_menu_updates_and_toggles(self):
        self.tray._apply_state(self.state)
        item = self.tray.force_unity_item
        self.assertIn(item, self.tray.settings_menu_item.get_submenu().get_children())
        self.assertFalse(item.get_active())
        self.tray.engine.set_force_unity_gain.assert_not_called()
        item.set_active(True)
        self.tray.engine.set_force_unity_gain.assert_called_once_with(True)
        self.tray.engine.reset_mock()
        self.tray._apply_state(replace(self.state, force_unity_gain=True))
        self.assertTrue(item.get_active())
        self.tray._apply_state(self.state)
        self.assertFalse(item.get_active())
        self.tray.engine.set_force_unity_gain.assert_not_called()

    def test_state_burst_applies_only_latest_snapshot(self):
        with patch.object(app.GLib, "idle_add", wraps=app.GLib.idle_add) as idle, \
                patch.object(self.tray, "_apply_state", wraps=self.tray._apply_state) as apply:
            for index in range(100):
                latest = replace(self.state, detail=f"Track {index}")
                self.tray._on_engine_state_threadsafe(latest)
            self.assertEqual(idle.call_count, 1)
            RendererMenuTests.settle_layout()
            apply.assert_called_once_with(latest)
        self.assertEqual(self.tray.compact_detail_item.get_label(), "Track 99")

    def test_search_status_does_not_rebuild_populated_menu(self):
        self.tray._apply_state(self.state)
        menu = self.tray.renderer_menu
        changed_label = Mock()
        self.tray.detail_item.connect("notify::label", changed_label)
        self.tray._apply_state(replace(self.state, searching=True))
        self.assertIs(self.tray.renderer_menu, menu)
        self.assertFalse(self.tray.rediscover_item.get_sensitive())
        changed_label.assert_not_called()
        self.tray.engine.select_renderer.assert_not_called()

    def test_duplicate_state_does_not_touch_widgets(self):
        self.tray._apply_state(self.state)
        changed = Mock()
        self.tray.status_item.connect("notify", changed)
        self.tray.detail_item.connect("notify", changed)
        self.tray.properties_item.connect("notify", changed)
        self.tray.indicator.reset_mock()
        self.tray._apply_state(self.state)
        changed.assert_not_called()
        self.tray.indicator.set_title.assert_not_called()

    def test_audio_properties_row_and_clean_auto_stop_item(self):
        self.tray._apply_state(replace(
            self.state, detail="Track — Artist", audio_properties="FLAC · 44.1 kHz · 16-bit · 956 kbps",
        ))
        expected = "FLAC · 44.1 kHz · 16-bit · 956 kbps"
        self.assertEqual(self.tray.properties_item.get_label(), expected)
        self.assertEqual(self.tray.compact_properties_item.get_label(), expected)
        self.assertEqual(self.tray.properties_item.get_tooltip_text(), expected)
        self.assertEqual(self.tray.compact_properties_item.get_tooltip_text(), expected)
        self.assertIn(expected, self.tray._tooltip)
        children = self.tray.manual_auto_item.get_child().get_children()
        self.assertEqual(len(children), 1)
        self.assertIsInstance(children[0], app.Gtk.Label)
        self.assertEqual(children[0].get_label(), "Auto-stop manual cast")

    def test_legacy_first_click_opens_unmapped_controls(self):
        self.assertFalse(self.tray.control_menu.get_mapped())
        with patch.object(self.tray.control_menu, "get_visible", return_value=True), \
                patch.object(self.tray.control_menu, "popup") as popup:
            self.tray._on_status_activate(Mock())
        popup.assert_called_once()

    def test_close_submenus_closes_nested_menus(self):
        settings_menu = self.tray.settings_menu_item.get_submenu()
        system_menu = self.tray.system_menu_item.get_submenu()
        icon_menu = None
        for child in system_menu.get_children():
            if (isinstance(child, app.Gtk.MenuItem) and child.get_submenu() is not None
                    and self.tray.tray_icon_items["audio-speakers"] in child.get_submenu().get_children()):
                icon_menu = child.get_submenu()
                break
        self.assertIsNotNone(icon_menu)
        with patch.object(self.tray.renderer_menu, "get_mapped", return_value=True), \
                patch.object(self.tray.renderer_menu, "popdown") as renderer_popdown, \
                patch.object(settings_menu, "get_mapped", return_value=True), \
                patch.object(settings_menu, "popdown") as settings_popdown, \
                patch.object(system_menu, "get_mapped", return_value=True), \
                patch.object(system_menu, "popdown") as system_popdown, \
                patch.object(icon_menu, "get_mapped", return_value=True), \
                patch.object(icon_menu, "popdown") as icon_popdown:
            self.tray._close_submenus(self.tray.menu)
        renderer_popdown.assert_called_once()
        settings_popdown.assert_called_once()
        system_popdown.assert_called_once()
        icon_popdown.assert_called_once()

    def test_xapp_press_closes_menus_before_default_handler(self):
        with patch.object(self.tray, "_close_submenus") as close_submenus, \
                patch.object(self.tray.menu, "get_mapped", return_value=True), \
                patch.object(self.tray.menu, "popdown") as full_popdown, \
                patch.object(self.tray.control_menu, "get_mapped", return_value=False), \
                patch.object(self.tray.control_menu, "popdown") as compact_popdown:
            self.tray._on_xapp_button_press(None, 0, 0, 1, 0, 0)
            full_popdown.assert_called_once()
            compact_popdown.assert_not_called()
            self.assertFalse(self.tray._xapp_was_open)
            self.assertEqual(
                {id(call.args[0]) for call in close_submenus.call_args_list},
                {id(self.tray.menu), id(self.tray.control_menu)},
            )
            self.tray._on_xapp_button_release(None, 0, 0, 1, 0, 0)
            full_popdown.assert_called_once()
            compact_popdown.assert_not_called()
        with patch.object(self.tray, "_close_submenus") as close_submenus, \
                patch.object(self.tray.menu, "get_mapped", return_value=False), \
                patch.object(self.tray.control_menu, "get_mapped", return_value=True), \
                patch.object(self.tray.menu, "popdown") as full_popdown, \
                patch.object(self.tray.control_menu, "popdown") as compact_popdown:
            self.tray._on_xapp_button_press(None, 0, 0, 3, 0, 0)
            compact_popdown.assert_called_once()
            full_popdown.assert_not_called()
            self.assertFalse(self.tray._xapp_was_open)
            self.assertEqual(
                {id(call.args[0]) for call in close_submenus.call_args_list},
                {id(self.tray.menu), id(self.tray.control_menu)},
            )
            self.tray._on_xapp_button_release(None, 0, 0, 3, 0, 0)
            compact_popdown.assert_called_once()
            full_popdown.assert_not_called()
        with patch.object(self.tray.menu, "get_mapped", return_value=False), \
                patch.object(self.tray.control_menu, "get_mapped", return_value=False), \
                patch.object(self.tray.control_menu, "popdown") as compact_popdown, \
                patch.object(self.tray.menu, "popdown") as full_popdown:
            self.tray._on_xapp_button_press(None, 0, 0, 1, 0, 0)
            self.tray._on_xapp_button_press(None, 0, 0, 3, 0, 0)
            self.tray._on_xapp_button_press(None, 0, 0, 2, 0, 0)
            self.tray._on_xapp_button_release(None, 0, 0, 2, 0, 0)
            compact_popdown.assert_not_called()
            full_popdown.assert_not_called()

    def test_xapp_same_button_click_toggles_menu_off(self):
        for button, target, prefix in (
            (1, "control", "compact"),
            (3, "menu", "full"),
        ):
            with self.subTest(button=button):
                mapped = {"menu": False, "control": False}
                mapped[target] = True
                with patch.object(self.tray.menu, "get_mapped", side_effect=lambda: mapped["menu"]), \
                        patch.object(self.tray.control_menu, "get_mapped", side_effect=lambda: mapped["control"]), \
                        patch.object(self.tray.menu, "popdown") as full_popdown, \
                        patch.object(self.tray.control_menu, "popdown") as compact_popdown:
                    # A second press on the button whose menu is open closes
                    # that menu before XApp's release handler runs.
                    self.tray._on_xapp_button_press(None, 0, 0, button, 0, 0)
                    self.assertTrue(self.tray._xapp_was_open)
                    self.assertEqual(
                        (compact_popdown.call_count, full_popdown.call_count),
                        (1, 0) if prefix == "compact" else (0, 1),
                    )
                    # XApp re-opened the same menu on release; close it again
                    # so the click toggles the menu off.
                    self.tray._on_xapp_button_release(None, 0, 0, button, 0, 0)
                    self.assertFalse(self.tray._xapp_was_open)
                    self.assertEqual(
                        (compact_popdown.call_count, full_popdown.call_count),
                        (2, 0) if prefix == "compact" else (0, 2),
                    )

    def test_wayland_uses_appindicator_instead_of_gtk_popups(self):
        with patch.object(app, "XApp", None), \
                patch.object(app, "_is_wayland_display", return_value=True), \
                patch.object(app.Gtk, "StatusIcon") as status_icon:
            tray = app.TrayApp()
            self.addCleanup(tray.menu.destroy)
            self.addCleanup(tray.control_menu.destroy)
            self.assertTrue(tray._wayland_backend)
            self.assertIsNone(tray.xapp_icon)
            self.assertIsNone(tray.status_icon)
            status_icon.assert_not_called()
            tray.indicator.set_menu.assert_called_once_with(tray.menu)
            tray.indicator.set_status.assert_called_with(
                app.AyatanaAppIndicator3.IndicatorStatus.ACTIVE
            )

    def test_about_dialog_includes_description_and_project_info(self):
        dialog = Mock()
        with patch.object(app.Gtk, "AboutDialog", return_value=dialog):
            self.tray._on_about()
        dialog.set_program_name.assert_called_once_with(app.APP_NAME)
        dialog.set_version.assert_called_once_with(app.APP_VERSION)
        dialog.set_comments.assert_called_once_with(app.APP_DESCRIPTION)
        dialog.set_website.assert_called_once_with(app.APP_WEBSITE)
        dialog.set_website_label.assert_called_once_with(f"GitHub page: {app.APP_WEBSITE}")
        dialog.set_authors.assert_called_once_with([f"Created by {app.APP_AUTHOR}"])
        dialog.set_copyright.assert_called_once()
        self.assertIn("Created by Antoxa78", app.APP_DESCRIPTION)
        dialog.set_license_type.assert_called_once_with(app.Gtk.License.GPL_3_0)
        dialog.set_wrap_license.assert_called_once_with(True)
        dialog.show_all.assert_called_once()
        dialog.present.assert_called_once()

    def test_menu_task_failure_restores_action(self):
        dialog = Mock()
        with patch.object(app.Gtk, "MessageDialog", return_value=dialog):
            self.tray._run_menu_task(
                self.tray.cast_folder_item, "Scanning folder…",
                Mock(side_effect=OSError("Folder unavailable")), Mock(), "Could not read folder",
            )
            self.assertFalse(self.tray.cast_folder_item.get_sensitive())
            RendererMenuTests.settle_layout()
        self.assertTrue(self.tray.cast_folder_item.get_sensitive())
        self.assertEqual(self.tray.cast_folder_item.get_label(), "Cast audio folder…")
        dialog.format_secondary_text.assert_called_once_with("Folder unavailable")

    def test_open_playback_headers_keep_their_geometry(self):
        if app.Gdk.Display.get_default().__gtype__.name == "GdkWaylandDisplay":
            self.skipTest("Synthetic popup events require X11; run with GDK_BACKEND=x11")
        window = app.Gtk.Window(title="Playback menu regression check")
        button = app.Gtk.Button(label="Menu")
        window.add(button)
        self.addCleanup(window.destroy)
        window.show_all()
        RendererMenuTests.settle_layout()
        event = app.Gdk.Event.new(app.Gdk.EventType.BUTTON_PRESS)
        event.window = button.get_window()
        event.button = 3
        event.time = app.Gdk.CURRENT_TIME
        event.set_device(window.get_display().get_default_seat().get_pointer())
        for menu in (self.tray.control_menu, self.tray.menu):
            with self.subTest(menu=menu):
                self.tray._apply_state(self.state)
                menu.popup_at_widget(
                    button, app.Gdk.Gravity.SOUTH_WEST, app.Gdk.Gravity.NORTH_WEST, event
                )
                RendererMenuTests.settle_layout()
                self.assertTrue(menu.get_mapped())
                before = menu.get_allocation()
                detail = ("Very long title — artist " * 20) + "\nAlbum"
                self.tray._apply_state(replace(
                    self.state, detail=detail, manual_playing=True,
                    manual_active=True, manual_paused=True,
                ))
                RendererMenuTests.settle_layout()
                after = menu.get_allocation()
                self.assertEqual((before.width, before.height), (after.width, after.height))
                self.assertEqual(self.tray.compact_detail_item.get_tooltip_text(), detail)
                self.assertNotIn("\n", self.tray.compact_detail_item.get_label())
                self.assertEqual(self.tray.compact_status_item.get_label(), "Paused · Direct playback")
                for item in menu.get_children():
                    if item.get_visible():
                        row = item.get_allocation()
                        self.assertTrue(item.get_mapped())
                        self.assertLessEqual(row.y + row.height, after.height)
                menu.popdown()
        self.tray.engine.select_renderer.assert_not_called()


class XAppIntegrationTests(unittest.TestCase):
    def test_native_left_right_menu_handoff(self):
        if (app.XApp is None or not os.environ.get("DBUS_SESSION_BUS_ADDRESS")
                or os.environ.get("BITPERFECT_XAPP_INTEGRATION") != "1"):
            self.skipTest(
                "Set BITPERFECT_XAPP_INTEGRATION=1 with a desktop session "
                "to run the native XApp popup probe"
            )
        if app._is_wayland_display():
            self.skipTest("Wayland uses the AppIndicator menu backend, not GTK/XApp popups")
        environment = dict(os.environ)
        try:
            result = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("xapp_menu_probe.py"))],
                env=environment, capture_output=True, text=True, timeout=8,
            )
        except subprocess.TimeoutExpired as exc:
            self.fail(f"XApp popup froze:\n{exc.stdout!r}\n{exc.stderr!r}")
        if result.returncode == 77:
            self.skipTest("A display and native XApp tray host are required")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
