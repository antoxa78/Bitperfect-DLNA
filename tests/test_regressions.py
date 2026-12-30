import copy
import http.client
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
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
                stream.return_value.stream_path = "/stream.ogg"
                stream.return_value.mime = "audio/ogg"
                event.return_value.wait.return_value = True
                soap.return_value = "<CurrentURI>http://127.0.0.1:12345/stream.ogg</CurrentURI>"
                self.assertEqual(core.main(), 0)
                self.assertEqual(
                    [c.args[2] for c in soap.call_args_list],
                    (["SetVolume"] if enabled else []) + ["SetAVTransportURI", "Play", "GetMediaInfo", "Stop"],
                )
                self.assertEqual(stream.call_args.kwargs["allowed_host"], "renderer.test")


class CastOwnershipTests(unittest.TestCase):
    def test_stop_only_when_current_uri_matches(self):
        device = renderer()
        ours = "http://source/track?a=1&b=2"
        for response, should_stop in (
            ("<CurrentURI>http://source/track?a=1&amp;b=2</CurrentURI>", True),
            ("<CurrentURI>file:///other.flac</CurrentURI>", False),
            ("<CurrentURI></CurrentURI>", False), ("", False),
        ):
            with self.subTest(response=response), patch.object(core, "soap_call", return_value=response) as soap:
                core.stop_renderer_playback(device, ours)
                self.assertEqual(any(c.args[2] == "Stop" for c in soap.call_args_list), should_stop)

    def test_direct_file_cli_releases_other_playback_without_stop(self):
        device = renderer()
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "test.flac"
            source.write_bytes(b"fixture")
            server = Mock(port=1234, track_path="/track/test.flac", size=7)
            ours = "http://127.0.0.1:1234/track/test.flac"
            for no_wait in (False, True):
                args = ["cast-file", str(source)] + (["--no-wait"] if no_wait else [])
                with self.subTest(no_wait=no_wait), \
                        patch.object(sys, "argv", args), \
                        patch.object(direct, "FileServer", return_value=server), \
                        patch.object(direct, "probe_metadata", return_value={
                            "title": "T", "artist": "", "album": "", "duration_ms": 10000,
                        }), patch.object(core, "resolve_renderer", return_value=device), \
                        patch.object(core, "local_ip_for", return_value="127.0.0.1"), \
                        patch.object(direct.signal, "signal"), \
                        patch.object(direct.cast_state, "write_override"), \
                        patch.object(direct.cast_state, "clear_override") as clear, \
                        patch.object(direct.time, "sleep"), \
                        patch.object(direct.threading, "Event") as event, \
                        patch.object(core, "renderer_current_uri", side_effect=[ours, "file:///other.flac"]), \
                        patch.object(direct, "transport_state", return_value="PLAYING"), \
                        patch.object(core, "soap_call") as soap, patch("sys.stdout", new=io.StringIO()):
                    event.return_value.wait.side_effect = [False, False, True]
                    self.assertEqual(direct.main(), 0)
                    self.assertEqual([c.args[2] for c in soap.call_args_list], ["SetAVTransportURI", "Play"])
                    clear.assert_called_once()
                    server.shutdown.assert_called()

    def test_direct_file_cli_interrupt_does_not_stop_unrelated_uri(self):
        device = renderer()
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "test.flac"
            source.write_bytes(b"fixture")
            server = Mock(port=1234, track_path="/track/test.flac", size=7)
            with patch.object(sys, "argv", ["cast-file", str(source)]), \
                    patch.object(direct, "FileServer", return_value=server), \
                    patch.object(direct, "probe_metadata", return_value={
                        "title": "T", "artist": "", "album": "", "duration_ms": 10000,
                    }), patch.object(core, "resolve_renderer", return_value=device), \
                    patch.object(core, "local_ip_for", return_value="127.0.0.1"), \
                    patch.object(direct.signal, "signal"), \
                    patch.object(direct.cast_state, "write_override"), \
                    patch.object(direct.cast_state, "clear_override"), \
                    patch.object(direct.time, "sleep"), \
                    patch.object(direct.threading, "Event") as event, \
                    patch.object(core, "renderer_current_uri", return_value="file:///other.flac"), \
                    patch.object(core, "soap_call") as soap, patch("sys.stdout", new=io.StringIO()):
                event.return_value.wait.return_value = True
                self.assertEqual(direct.main(), 0)
                self.assertEqual([c.args[2] for c in soap.call_args_list], ["SetAVTransportURI", "Play"])


    def test_pulse_cli_does_not_stop_new_renderer_source(self):
        device = renderer()
        ours = "http://127.0.0.1:1234/session.flac"
        with patch.object(sys, "argv", ["pulse-cast"]), \
                patch.object(core.shutil, "which", return_value="/usr/bin/tool"), \
                patch.object(core, "resolve_renderer", return_value=device), \
                patch.object(core, "PulseRouter") as pulse, \
                patch.object(core, "StreamServer") as stream, \
                patch.object(core, "local_ip_for", return_value="127.0.0.1"), \
                patch.object(core.signal, "signal"), \
                patch.object(core.threading, "Event") as event, \
                patch.object(core, "renderer_current_uri", side_effect=[
                    ours, "file:///other.flac", "file:///other.flac"
                ]), patch.object(core, "soap_call") as soap, patch.object(core, "log"):
            stream.return_value.port = 1234
            stream.return_value.stream_path = "/session.flac"
            stream.return_value.mime = "audio/flac"
            event.return_value.wait.side_effect = [False, False, True]
            self.assertEqual(core.main(), 0)
            self.assertEqual([c.args[2] for c in soap.call_args_list], ["SetAVTransportURI", "Play"])
            pulse.return_value.cleanup.assert_called_once()
            stream.return_value.shutdown.assert_called_once()


class StreamAccessTests(unittest.TestCase):
    def test_stream_rejects_wrong_peer_and_path_without_starting_encoder(self):
        with patch.object(core.socket, "getaddrinfo", return_value=[
            (core.socket.AF_INET, core.socket.SOCK_STREAM, 6, "", ("192.0.2.1", 0)),
        ]), patch.object(core.socket, "socket") as sock:
            sock.return_value.getsockname.return_value = ("0.0.0.0", 1234)
            server = core.StreamServer(0, "test.monitor", "flac", "192k", False, allowed_host="renderer.test")
            second = core.StreamServer(0, "test.monitor", "flac", "192k", False, allowed_host="renderer.test")
        self.assertNotEqual(server.stream_path, second.stream_path)
        self.assertTrue(server.stream_path.endswith(".ogg"))
        self.assertEqual(server.mime, "audio/ogg")
        server._spawn_encoder = Mock(return_value=Mock())
        server._spawn_encoder.return_value.stdout.fileno.return_value = 9
        server._terminate = Mock()
        def request(method, path, ip):
            conn = Mock()
            conn.recv.return_value = f"{method} {path} HTTP/1.1\r\nHost: test\r\n\r\n".encode()
            with patch.object(core.os, "read", return_value=b""), patch.object(core, "log"):
                server._handle_client(conn, (ip, 55555))
            return conn.sendall.call_args_list[0].args[0]

        for method in ("GET", "HEAD"):
            self.assertIn(b"403 Forbidden", request(method, server.stream_path, "192.0.2.99"))
            self.assertIn(b"404 Not Found", request(method, "/", "192.0.2.1"))
            self.assertIn(b"404 Not Found", request(method, second.stream_path, "192.0.2.1"))
        server._spawn_encoder.assert_not_called()
        self.assertIsNone(server.client_conn)
        head = request("HEAD", server.stream_path, "192.0.2.1")
        self.assertIn(b"200 OK", head)
        self.assertIn(b"Content-Type: audio/ogg", head)
        self.assertNotIn(b"audio/flac", head)
        server._spawn_encoder.assert_not_called()
        self.assertIn(b"200 OK", request("GET", server.stream_path, "192.0.2.1"))
        server._spawn_encoder.assert_called_once()
        self.assertIsNone(server.client_conn)

    def test_stream_does_not_open_socket_if_renderer_cannot_be_resolved(self):
        with patch.object(core.socket, "getaddrinfo", return_value=[]), \
                patch.object(core.socket, "socket") as sock:
            with self.assertRaises(ValueError):
                core.StreamServer(0, "test.monitor", "flac", "192k", False, allowed_host="renderer.test")
            sock.assert_not_called()


class StreamRelayTests(unittest.TestCase):
    def test_relay_forwards_stream_bytes_and_rejects_wrong_path(self):
        upstream = "https://radio.test/live"
        response = Mock()
        response.headers = {"Content-Type": "audio/mpeg"}
        response.read1.side_effect = [b"abc", b"def", b""]
        server = direct.StreamRelayServer(upstream, "audio/mpeg", 0)
        server.start()
        try:
            with patch.object(
                direct.urllib.request, "urlopen", return_value=response
            ) as open_url:
                conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
                conn.request("GET", server.stream_path)
                reply = conn.getresponse()
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.getheader("Content-Type"), "audio/mpeg")
                self.assertEqual(reply.read(), b"abcdef")
                conn.close()
                request = open_url.call_args.args[0]
                self.assertEqual(request.full_url, upstream)
                self.assertEqual(
                    request.get_header("Icy-metadata"), "0"
                )
                self.assertEqual(open_url.call_args.kwargs["timeout"], 15.0)

                conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
                conn.request("GET", "/wrong")
                reply = conn.getresponse()
                self.assertEqual(reply.status, 404)
                reply.read()
                conn.close()

                conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
                conn.request("HEAD", server.stream_path)
                reply = conn.getresponse()
                self.assertEqual(reply.status, 200)
                self.assertEqual(reply.getheader("Content-Type"), "audio/mpeg")
                reply.read()
                conn.close()
                self.assertEqual(open_url.call_count, 1)
        finally:
            server.shutdown()
        response.close.assert_called()


    def test_relay_lg_range_request_gets_finite_206_and_canonical_mime(self):
        response = Mock()
        response.headers = {"Content-Type": "audio/aacp"}
        response.read1.side_effect = [b"abc", b"def", b""]
        server = direct.StreamRelayServer("https://radio.test/live", "audio/aacp", 0)
        self.assertEqual(server.mime, "audio/aac")
        self.assertTrue(server.stream_path.endswith(".aac"))
        server.start()
        try:
            with patch.object(
                direct.urllib.request, "urlopen", return_value=response
            ):
                conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
                conn.request("HEAD", server.stream_path)
                head = conn.getresponse()
                self.assertEqual(head.status, 200)
                self.assertEqual(head.getheader("Content-Type"), "audio/aac")
                self.assertEqual(head.getheader("Accept-Ranges"), "bytes")
                size = int(head.getheader("Content-Length"))
                self.assertGreater(size, 0)
                head.read()
                conn.close()

                conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
                conn.request(
                    "GET", server.stream_path, headers={"Range": "bytes=0-"}
                )
                reply = conn.getresponse()
                self.assertEqual(reply.status, 206)
                self.assertEqual(reply.getheader("Content-Type"), "audio/aac")
                self.assertEqual(
                    reply.getheader("Content-Length"), str(size)
                )
                self.assertEqual(
                    reply.getheader("Content-Range"),
                    f"bytes 0-{size - 1}/{size}",
                )
                self.assertEqual(reply.read(6), b"abcdef")
                conn.close()
        finally:
            server.shutdown()

    def test_relay_uses_upstream_length_when_present(self):
        response = Mock()
        response.headers = {
            "Content-Type": "audio/mpeg", "Content-Length": "6",
        }
        response.read1.side_effect = [b"abc", b"def", b""]
        server = direct.StreamRelayServer(
            "https://radio.test/clip.mp3", "audio/mpeg", 0
        )
        server.start()
        try:
            with patch.object(
                direct.urllib.request, "urlopen", return_value=response
            ):
                conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=3)
                conn.request(
                    "GET", server.stream_path, headers={"Range": "bytes=0-"}
                )
                reply = conn.getresponse()
                self.assertEqual(reply.status, 206)
                self.assertEqual(reply.getheader("Content-Length"), "6")
                self.assertEqual(reply.getheader("Content-Range"), "bytes 0-5/6")
                self.assertEqual(reply.read(), b"abcdef")
                conn.close()
        finally:
            server.shutdown()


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

    def test_lg_vendor_transitioning_state_is_normalized(self):
        device = renderer()
        self.engine._call = Mock(side_effect=[
            "<CurrentTransportState>LG_TRANSITIONING</CurrentTransportState>",
            "<CurrentURI>http://renderer.test/stream</CurrentURI>",
        ])
        state, uri = self.engine._state_and_uri(device)
        self.assertEqual(state, "TRANSITIONING")
        self.assertEqual(uri, "http://renderer.test/stream")
        with patch.object(
            core, "soap_call",
            return_value="<CurrentTransportState>LG_TRANSITIONING</CurrentTransportState>",
        ):
            self.assertEqual(direct.transport_state(device), "TRANSITIONING")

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
        relay = Mock(port=12346, stream_path="/stream/relay.mp3")
        for enabled in (False, True):
            self.settings["force_unity_gain"] = enabled
            with patch.object(core, "soap_call") as soap, \
                    patch.object(direct, "probe_stream_metadata", return_value={}), \
                    patch.object(direct, "StreamRelayServer", return_value=relay), \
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

    def test_auto_unsupported_mpris_uses_compatibility_stream(self):
        device = renderer()
        self.settings["mode"] = "auto"
        self.engine.monitor.poll.return_value = [{
            "bus": "org.mpris.MediaPlayer2.spotify", "suffix": "spotify",
            "identity": "Spotify", "status": "Playing",
            "meta": {"xesam:url": "spotify:track:test", "xesam:title": "Track"},
        }]
        self.engine.renderer = device
        self.engine.pulse = outputs = app.PulseOutputs()
        indices = {app.COMPAT_SINK: 10, app.SILENT_SINK: 11}
        self.engine._default_initialized = True
        self.engine._default_dirty = False
        self.engine._legacy_checked = True
        self.engine._get_renderer = Mock(return_value=device)
        self.engine._external_override_active = Mock(return_value=False)
        self.engine._state_and_uri = Mock(return_value=("STOPPED", ""))
        self.engine._start_compat = Mock()
        for initial_sink in (10, 11, 0):
            with self.subTest(initial_sink=initial_sink):
                inputs = [{"id": 7, "sink_index": initial_sink, "app": "Spotify", "media": "Track"}]
                with patch.object(outputs, "ensure_sinks", return_value=indices), \
                        patch.object(outputs, "_sink_inputs_locked", return_value=inputs), \
                        patch.object(outputs, "pactl", return_value=subprocess.CompletedProcess([], 0, "", "")):
                    self.engine._tick()
                self.assertEqual(inputs[0]["sink_index"], 10)
                self.assertEqual(self.engine.status_text, "System audio (compatibility)")
        self.assertEqual(self.engine._start_compat.call_count, 3)

    def test_bitperfect_mode_does_not_route_other_apps_to_compat_sink(self):
        device = renderer()
        self.settings["mode"] = "bitperfect"
        self.settings["use_default_sink"] = True
        self.settings["previous_default_sink"] = "speaker"
        self.engine.renderer = device
        self.engine._default_initialized = False
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._external_override_active = Mock(return_value=False)
        sink_indices = {
            app.COMPAT_SINK: 10, app.SILENT_SINK: 11, "speaker": 12,
        }
        self.engine.pulse.ensure_sinks.return_value = sink_indices
        self.engine.pulse.get_default_sink.return_value = "speaker"
        self.engine.pulse.sink_index.return_value = 12
        self.engine.pulse.route_mpris_inputs.return_value = []
        self.engine.pulse.compat_inputs.return_value = []
        self.engine._state_and_uri = Mock(return_value=("STOPPED", ""))
        self.engine._tick()
        self.engine.pulse.set_default_sink.assert_not_called()
        self.engine.pulse.move_other_inputs_to_compat.assert_not_called()
        self.engine.pulse.move_inputs_off_sinks.assert_called_once()
        args = self.engine.pulse.move_inputs_off_sinks.call_args.args
        self.assertEqual(args[0], {app.COMPAT_SINK})
        self.assertEqual(args[1], "speaker")
        self.assertFalse(self.engine._wants_compat_default())

    def test_switch_to_bitperfect_restores_default_and_moves_compat_inputs(self):
        device = renderer()
        self.settings["mode"] = "auto"
        self.settings["use_default_sink"] = True
        self.settings["previous_default_sink"] = "speaker"
        self.engine.renderer = device
        self.engine._default_initialized = True
        self.engine._default_wanted = True
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._external_override_active = Mock(return_value=False)
        sink_indices = {
            app.COMPAT_SINK: 10, app.SILENT_SINK: 11, "speaker": 12,
        }
        self.engine.pulse.ensure_sinks.return_value = sink_indices
        self.engine.pulse.get_default_sink.return_value = app.COMPAT_SINK
        self.engine.pulse.sink_index.return_value = 12
        self.engine.pulse.route_mpris_inputs.return_value = []
        self.engine.pulse.compat_inputs.return_value = []
        self.engine._state_and_uri = Mock(return_value=("STOPPED", ""))
        self.engine.set_mode("bitperfect")
        self.engine._tick()
        self.engine.pulse.set_default_sink.assert_called_once_with("speaker")
        self.engine.pulse.move_other_inputs_to_compat.assert_not_called()
        self.engine.pulse.move_inputs_off_sinks.assert_called_once()
        args = self.engine.pulse.move_inputs_off_sinks.call_args.args
        self.assertEqual(args[0], {app.COMPAT_SINK})
        self.assertEqual(args[1], "speaker")

    def test_external_renderer_playback_restores_local_default(self):
        device = renderer()
        self.settings["mode"] = "auto"
        self.settings["use_default_sink"] = True
        self.settings["previous_default_sink"] = "speaker"
        self.engine.renderer = device
        self.engine._default_initialized = True
        self.engine._default_wanted = True
        self.engine.compat_suppressed = True
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._external_override_active = Mock(return_value=False)
        sink_indices = {
            app.COMPAT_SINK: 10, app.SILENT_SINK: 11, "speaker": 12,
        }
        self.engine.pulse.ensure_sinks.return_value = sink_indices
        self.engine.pulse.get_default_sink.return_value = app.COMPAT_SINK
        self.engine.pulse.sink_index.return_value = 12
        self.engine.pulse.route_mpris_inputs.return_value = []
        self.engine.pulse.compat_inputs.return_value = []
        self.engine.monitor.poll.return_value = []
        self.engine._tick()
        self.engine.pulse.set_default_sink.assert_called_once_with("speaker")
        self.engine.pulse.move_inputs_off_sinks.assert_called_once()
        args = self.engine.pulse.move_inputs_off_sinks.call_args.args
        self.assertEqual(args[0], {app.COMPAT_SINK})
        self.assertEqual(args[1], "speaker")
        self.assertFalse(self.engine._wants_compat_default())

    def test_offline_renderer_restores_local_default_and_moves_virtual_inputs(self):
        self.settings["mode"] = "auto"
        self.settings["use_default_sink"] = True
        self.settings["previous_default_sink"] = "speaker"
        self.engine.renderer = None
        self.engine._default_initialized = False
        self.engine._publish = Mock()
        self.engine._get_renderer = Mock(return_value=None)
        self.engine.monitor.poll.return_value = []
        sink_indices = {
            app.COMPAT_SINK: 10, app.SILENT_SINK: 11, "speaker": 12,
        }
        self.engine.pulse.ensure_sinks.return_value = sink_indices
        self.engine.pulse.get_default_sink.return_value = app.COMPAT_SINK
        self.engine.pulse.sink_index.return_value = 12
        self.engine.pulse.sink_inputs.return_value = []
        self.engine.pulse.compat_inputs.return_value = []
        self.engine._tick()
        self.engine.pulse.set_default_sink.assert_called_once_with("speaker")
        self.engine.pulse.move_inputs_off_sinks.assert_called_once()
        call = self.engine.pulse.move_inputs_off_sinks.call_args
        self.assertEqual(call.args[0], {app.COMPAT_SINK, app.SILENT_SINK})
        self.assertEqual(call.args[1], "speaker")
        self.assertEqual(call.kwargs["sink_indices"], sink_indices)
        self.engine.pulse.route_mpris_inputs.assert_not_called()
        self.assertEqual(self.engine.status_text, "Renderer not found — retrying…")

    def test_renderer_dhcp_reassignment_prefers_udn_and_updates_address(self):
        original = renderer("http://192.0.2.12/device.xml", "uuid:old")
        moved = renderer("http://192.0.2.33/device.xml", "uuid:old")
        wrong = renderer(original.location, "uuid:different")
        self.remember_selection(original)
        with patch.object(core, "discover_renderers", return_value=[wrong, moved]):
            self.assertEqual(self.engine._get_renderer(), moved)
        self.assertEqual(self.settings["renderer_location"], moved.location)
        self.assertEqual(self.settings["renderer_udn"], original.udn)

    def test_renderer_direct_recovery_rejects_wrong_udn(self):
        original = renderer("http://192.0.2.12/device.xml", "uuid:old")
        wrong = renderer(original.location, "uuid:different")
        self.remember_selection(original)
        with patch.object(core, "discover_renderers", return_value=[wrong]), \
                patch.object(core, "fetch_renderer", return_value=wrong):
            self.assertIsNone(self.engine._get_renderer())
        self.assertEqual(self.settings["renderer_udn"], original.udn)

    def test_manual_discovery_rejects_changed_identity_until_reselected(self):
        original = renderer("http://192.0.2.12/device.xml", "uuid:old")
        wrong = renderer(original.location, "uuid:different")
        self.remember_selection(original)
        self.settings["discovery_method"] = "manual"
        self.settings["manual_renderer_url"] = original.location
        with patch.object(core, "fetch_renderer", return_value=wrong):
            self.assertIsNone(self.engine._get_renderer())
            self.assertEqual(self.settings["renderer_udn"], original.udn)
            self.engine.set_manual_renderer_url(original.location)
            self.engine.renderer_last_try = 0.0
            self.assertEqual(self.engine._get_renderer(), wrong)
            self.assertEqual(self.settings["renderer_udn"], wrong.udn)

    def test_external_file_override_releases_when_other_uri_takes_over(self):
        url = "http://source/track.flac"
        self.engine._state_and_uri = Mock(return_value=("PLAYING", url))
        with patch.object(app.cast_state, "read_override", return_value={
            "mode": "file", "pid": 123, "url": url, "created": 0,
        }), patch.object(app.cast_state, "pid_alive", return_value=True), \
                patch.object(app.cast_state, "clear_override") as clear:
            self.assertTrue(self.engine._external_override_active(renderer()))
            clear.assert_not_called()
            self.engine._state_and_uri.return_value = ("PLAYING", "file:///other.flac")
            self.assertFalse(self.engine._external_override_active(renderer()))
            clear.assert_called_once_with(123)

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

    def test_direct_alsa_mpris_player_is_muted_via_mpris_volume(self):
        self.engine.monitor.set_volume.return_value = True
        info = {
            "bus": "org.mpris.MediaPlayer2.rustradio",
            "suffix": "rustradio",
            "identity": "Rust Radio",
            "volume": 1.0,
        }
        self.engine._mute_mpris_local_output(info)
        self.engine.monitor.set_volume.assert_called_once_with(
            "org.mpris.MediaPlayer2.rustradio", 0.0
        )
        self.assertEqual(
            self.engine.mpris_muted_bus, "org.mpris.MediaPlayer2.rustradio"
        )
        self.assertEqual(self.engine.mpris_muted_volume, 1.0)
        # Polling the now-muted player must not overwrite the saved volume.
        self.engine._mute_mpris_local_output({**info, "volume": 0.0})
        self.assertEqual(self.engine.monitor.set_volume.call_count, 1)
        self.engine._restore_mpris_local_mute()
        self.engine.monitor.set_volume.assert_called_with(
            "org.mpris.MediaPlayer2.rustradio", 1.0
        )
        self.assertIsNone(self.engine.mpris_muted_bus)

    def test_local_mpris_mute_leaves_zero_and_unknown_untouched(self):
        bus = "org.mpris.MediaPlayer2.rustradio"
        self.engine.monitor.set_volume.return_value = True
        for info in (
            {"bus": bus},
            *({"bus": bus, "volume": value} for value in (
                0.0, None, "invalid", -0.2, float("nan"), float("inf"), True
            )),
        ):
            with self.subTest(info=info):
                self.engine._mute_mpris_local_output(info)
                self.engine._restore_mpris_local_mute()
                self.assertIsNone(self.engine.mpris_muted_bus)
                self.assertIsNone(self.engine.mpris_muted_volume)
                self.engine.monitor.set_volume.assert_not_called()

    def test_local_mpris_mute_restores_exact_positive_volume(self):
        bus = "org.mpris.MediaPlayer2.test"
        self.engine.monitor.set_volume.return_value = True
        for initial in (0.35, 1.0, 1.25):
            with self.subTest(initial=initial):
                self.engine.monitor.set_volume.reset_mock()
                self.engine._mute_mpris_local_output({"bus": bus, "volume": initial})
                self.engine._mute_mpris_local_output({"bus": bus, "volume": 0.0})
                self.assertEqual(self.engine.mpris_muted_volume, initial)
                self.engine._restore_mpris_local_mute()
                self.engine._restore_mpris_local_mute()
                self.assertEqual(
                    [c.args for c in self.engine.monitor.set_volume.call_args_list],
                    [(bus, 0.0), (bus, initial)],
                )
                self.assertIsNone(self.engine.mpris_muted_volume)

    def test_local_mpris_mute_failure_does_not_restore_guessed_volume(self):
        bus = "org.mpris.MediaPlayer2.test"
        self.engine.monitor.set_volume.return_value = False
        self.engine._mute_mpris_local_output({"bus": bus, "volume": 0.35})
        self.engine._restore_mpris_local_mute()
        self.engine.monitor.set_volume.assert_called_once_with(bus, 0.0)
        self.assertIsNone(self.engine.mpris_muted_bus)

    def test_local_mpris_switch_to_unknown_player_restores_only_previous(self):
        bus = "org.mpris.MediaPlayer2.first"
        self.engine.monitor.set_volume.return_value = True
        self.engine._mute_mpris_local_output({"bus": bus, "volume": 0.35})
        self.engine._mute_mpris_local_output({"bus": "org.mpris.MediaPlayer2.next"})
        self.engine._restore_mpris_local_mute()
        self.assertEqual(
            [c.args for c in self.engine.monitor.set_volume.call_args_list],
            [(bus, 0.0), (bus, 0.35)],
        )

    def test_mpris_pulse_input_detection(self):
        info = {"suffix": "rustradio", "identity": "Rust Radio"}
        self.assertTrue(app.Engine._mpris_has_pulse_input(
            info, [{"app": "rust-radio"}]
        ))
        self.assertFalse(app.Engine._mpris_has_pulse_input(
            info, [{"app": "firefox"}]
        ))
        self.assertFalse(app.Engine._mpris_has_pulse_input(info, []))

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

    CUE_TEXT = """\
PERFORMER "Swing Out Sister"
TITLE "Where Our Love Grows"
FILE "album.flac" WAVE
  TRACK 01 AUDIO
    TITLE "Love Won't Let You Down"
    PERFORMER "Swing Out Sister"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "Where Our Love Grows"
    PERFORMER "Swing Out Sister"
    INDEX 01 04:20:03
  TRACK 03 AUDIO
    TITLE "When The Laughter is Over"
    PERFORMER "Swing Out Sister"
    INDEX 01 08:15:41
  TRACK 10 AUDIO
    TITLE "Happy Ending"
    PERFORMER "Swing Out Sister"
    INDEX 01 35:22:68
  TRACK 11 AUDIO
    TITLE "La Source"
    PERFORMER "Swing Out Sister"
    INDEX 01 39:37:70
"""

    @staticmethod
    def _cue_file_meta():
        return {
            "title": "Where Our Love Grows", "artist": "Swing Out Sister",
            "album": "Where Our Love Grows", "duration_ms": 2843520,
            "codec": "FLAC", "sample_rate": 44100, "bit_depth": 16,
            "bitrate_kbps": 1411,
        }

    def _cue_media(self, tmp):
        path = Path(tmp) / "album.flac"
        path.write_bytes(b"audio")
        cue_path = Path(tmp) / "album.cue"
        cue_path.write_text(self.CUE_TEXT, encoding="utf-8")

        def make_info(trackid, title, length_us, track_number):
            metadata = {
                "title": title,
                "artist": "Swing Out Sister",
                "album": "Where Our Love Grows",
                "length_us": length_us,
            }
            return {
                "kind": "file", "source": str(path),
                "key": f"file:{trackid}|{path}", "trackid": trackid,
                "normalized": ("file", str(path)),
                "bus": "org.mpris.MediaPlayer2.DeaDBeeF",
                "identity": "DeaDBeeF", "suffix": "deadbeef",
                "status": "Playing", "position_us": 0,
                "metadata": metadata, "track_number": track_number,
            }

        return (
            path,
            cue_path,
            make_info("10", "Happy Ending", 255026768, 10),
            make_info("11", "La Source", 465587000, 11),
            make_info("2", "Where Our Love Grows", 235507000, 2),
            make_info("full", "Where Our Love Grows", 2843520000, 2),
        )

    def test_mpris_cue_start_and_restore_obey_volume_policy(self):
        device = volume_capable_renderer()
        for enabled in (False, True):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as tmp:
                self.settings["force_unity_gain"] = enabled
                _path, _cue, info, _next, _other, _full = self._cue_media(tmp)
                server = Mock(port=12346, track_path="/track/album.flac")
                self.engine._call = Mock(return_value="")
                self.engine._try_seek = Mock()
                with patch.object(direct, "FileServer", return_value=server), \
                        patch.object(direct, "probe_metadata", return_value=self._cue_file_meta()), \
                        patch.object(core, "local_ip_for", return_value="127.0.0.1"), \
                        patch.object(core, "soap_call") as soap:
                    self.engine._mpris_start(device, info, 0)
                    expected = ["SetVolume"] if enabled else []
                    self.assertEqual([c.args[2] for c in soap.call_args_list], expected)
                    self.assertEqual(self.engine.mpris_cue["start_ms"], 2122907)
                    soap.reset_mock()
                    self.engine._mpris_restore(device, info["metadata"], 5_000_000)
                    self.assertEqual([c.args[2] for c in soap.call_args_list], expected)
                    self.engine._try_seek.assert_called_with(device, 2127907000)
                self.engine._release_mpris(None, stop=False)

    def test_mpris_cue_track_seeks_to_cue_offset(self):
        device = renderer()
        with tempfile.TemporaryDirectory() as tmp:
            path, _cue, info10, _info11, _info2, _full = self._cue_media(tmp)
            server = Mock()
            server.port = 12346
            server.track_path = "/track/album.flac"
            self.engine._ensure_volume = Mock()
            self.engine._call = Mock(return_value="")
            self.engine._try_seek = Mock()
            with patch.object(direct, "FileServer", return_value=server), \
                    patch.object(direct, "probe_metadata", return_value=self._cue_file_meta()), \
                    patch.object(core, "local_ip_for", return_value="127.0.0.1"):
                self.engine._mpris_start(device, info10, 0)

                self.assertEqual(self.engine.mpris_source, str(path.resolve()))
                self.assertEqual(self.engine.mpris_cue["start_ms"], 2122907)
                self.assertEqual(self.engine.mpris_cue["end_ms"], 2377933)
                self.assertEqual(self.engine.mpris_cue["title"], "Happy Ending")
                self.assertEqual(self.engine.mpris_resource_duration_us, 2843520000)
                self.engine._try_seek.assert_called_once_with(device, 2122907000)
                actions = [call.args[1] for call in self.engine._call.call_args_list]
                self.assertEqual(actions, ["SetAVTransportURI", "Play"])
                didl = self.engine._call.call_args_list[0].args[2]["CurrentURIMetaData"]
                self.assertIn("Happy Ending", didl)
                # Advertise the full image duration so the renderer accepts
                # the CUE-offset seek before ExoPlayer knows the real length.
                self.assertIn('duration="00:47:23"', didl)
                self.assertTrue(self.engine._mpris_needs_seek(0))
                self.assertEqual(
                    self.engine._mpris_seek_target_us(5_000_000),
                    2122907000 + 5_000_000,
                )
            self.engine._release_mpris(None, stop=False)

    def test_mpris_contiguous_cue_track_continues_without_recat(self):
        device = renderer()
        with tempfile.TemporaryDirectory() as tmp:
            _path, _cue, info10, info11, _info2, _full = self._cue_media(tmp)
            server = Mock()
            server.port = 12346
            server.track_path = "/track/album.flac"
            self.engine._ensure_volume = Mock()
            self.engine._call = Mock(return_value="")
            self.engine._try_seek = Mock()
            with patch.object(direct, "FileServer", return_value=server) as file_server, \
                    patch.object(direct, "probe_metadata", return_value=self._cue_file_meta()), \
                    patch.object(core, "local_ip_for", return_value="127.0.0.1"):
                self.engine._mpris_start(device, info10, 0)
                self.engine._call.reset_mock()
                self.engine._try_seek.reset_mock()
                self.engine._handle_mpris(device, info11, "playing")

                self.assertEqual(self.engine.mpris_key, info11["key"])
                self.assertEqual(self.engine.mpris_cue["title"], "La Source")
                self.assertEqual(self.engine.mpris_cue["start_ms"], 2377933)
                self.assertEqual(self.engine.mpris_cue["end_ms"], 2843520)
                self.assertEqual(
                    self.engine.mpris_meta_key,
                    ("La Source", "Swing Out Sister", "Where Our Love Grows", 465587000),
                )
                self.assertEqual(file_server.call_count, 1)
                server.shutdown.assert_not_called()
                self.engine._call.assert_not_called()
                self.engine._try_seek.assert_not_called()

    def test_mpris_contiguous_cue_transition_resyncs_lagging_renderer(self):
        device = renderer()
        with tempfile.TemporaryDirectory() as tmp:
            _path, _cue, info10, info11, _info2, _full = self._cue_media(tmp)
            server = Mock(port=12346, track_path="/track/album.flac")
            self.engine._ensure_volume = Mock()
            self.engine._call = Mock(return_value="")
            self.engine._try_seek = Mock()
            with patch.object(direct, "FileServer", return_value=server), \
                    patch.object(direct, "probe_metadata", return_value=self._cue_file_meta()), \
                    patch.object(core, "local_ip_for", return_value="127.0.0.1"):
                self.engine._mpris_start(device, info10, 0)
            self.engine._call = Mock(return_value="")
            self.engine._try_seek.reset_mock()

            # Same-file contiguous CUE transition keeps the renderer running.
            self.engine._handle_mpris(device, info11, "playing")
            self.engine._call.assert_not_called()
            self.assertTrue(self.engine._mpris_cue_resync_pending)
            self.assertTrue(self.engine._mpris_renderer_metadata_dirty)

            # The next PLAYING poll sees the renderer still lagging behind
            # the source at the new CUE track boundary.
            self.engine._state_and_uri = Mock(return_value=(
                "PLAYING", self.engine.mpris_url,
            ))
            live_info = dict(info11, position_us=1_000_000)

            def fake_call(_renderer, action, _args, timeout=3.0):
                if action == "GetPositionInfo":
                    return (
                        "<TrackDuration>00:47:23</TrackDuration>"
                        "<RelTime>00:39:37</RelTime>"
                    )
                return ""

            self.engine._call = Mock(side_effect=fake_call)
            self.engine._handle_mpris(device, live_info, "playing")
            actions = [call.args[1] for call in self.engine._call.call_args_list]
            self.assertIn("SetNextAVTransportURI", actions)
            self.assertIn("GetPositionInfo", actions)
            metadata_call = next(
                call for call in self.engine._call.call_args_list
                if call.args[1] == "SetNextAVTransportURI"
            )
            self.assertIn("La Source", metadata_call.args[2]["NextURIMetaData"])
            self.engine._try_seek.assert_called_once_with(
                device, 2_377_933_000 + 1_000_000
            )
            self.assertFalse(self.engine._mpris_cue_resync_pending)
            self.assertFalse(self.engine._mpris_renderer_metadata_dirty)

    def test_mpris_pending_cue_seek_is_retried_when_renderer_ignores_initial_seek(self):
        device = renderer()
        with tempfile.TemporaryDirectory() as tmp:
            _path, _cue, info10, _info11, _info2, _full = self._cue_media(tmp)
            server = Mock()
            server.port = 12346
            server.track_path = "/track/album.flac"
            self.engine._ensure_volume = Mock()
            self.engine._call = Mock(return_value="")
            self.engine._try_seek = Mock()
            with patch.object(direct, "FileServer", return_value=server), \
                    patch.object(direct, "probe_metadata", return_value=self._cue_file_meta()), \
                    patch.object(core, "local_ip_for", return_value="127.0.0.1"):
                self.engine._mpris_start(device, info10, 0)
            self.assertGreater(self.engine.mpris_pending_seek_us, 0)
            self.engine._try_seek.reset_mock()
            meta_key = (
                "Happy Ending", "Swing Out Sister",
                "Where Our Love Grows", 255026768,
            )
            self.engine._state_and_uri = Mock(return_value=(
                "PLAYING", self.engine.mpris_url,
            ))
            # First PLAYING poll: renderer is still near byte zero, so the
            # initial seek (sent while TRANSITIONING) must be retried.
            self.engine._call = Mock(return_value="<RelTime>00:00:10</RelTime>")
            self.engine._mpris_ensure_playing(
                device, info10, meta_key, 10_000_000,
            )
            expected_us = 2122907000 + 10_000_000
            self.engine._try_seek.assert_called_once_with(device, expected_us)
            self.assertGreater(self.engine.mpris_pending_seek_us, 0)
            # Next poll: renderer now reports the expected file position.
            self.engine._call = Mock(return_value="<RelTime>00:35:33</RelTime>")
            self.engine._mpris_ensure_playing(
                device, info10, meta_key, 11_000_000,
            )
            self.assertEqual(self.engine._try_seek.call_count, 1)
            self.assertEqual(self.engine.mpris_pending_seek_us, 0)
            self.engine._release_mpris(None, stop=False)

    def test_mpris_non_contiguous_cue_jump_recats_at_new_offset(self):
        device = renderer()
        with tempfile.TemporaryDirectory() as tmp:
            _path, _cue, info10, _info11, info2, _full = self._cue_media(tmp)
            server1 = Mock()
            server1.port = 12346
            server1.track_path = "/track/album.flac"
            server2 = Mock()
            server2.port = 12347
            server2.track_path = "/track/album.flac"
            self.engine._ensure_volume = Mock()
            self.engine._call = Mock(return_value="")
            self.engine._try_seek = Mock()
            with patch.object(direct, "FileServer", side_effect=[server1, server2]), \
                    patch.object(direct, "probe_metadata", return_value=self._cue_file_meta()), \
                    patch.object(core, "local_ip_for", return_value="127.0.0.1"):
                self.engine._mpris_start(device, info10, 0)
                self.engine._call.reset_mock()
                self.engine._try_seek.reset_mock()
                self.engine._handle_mpris(device, info2, "playing")

                actions = [call.args[1] for call in self.engine._call.call_args_list]
                self.assertEqual(actions, ["SetAVTransportURI", "Play"])
                self.engine._try_seek.assert_called_once_with(device, 260040000)
                self.assertEqual(self.engine.mpris_cue["title"], "Where Our Love Grows")
                self.assertEqual(self.engine.mpris_cue["start_ms"], 260040)
                self.assertEqual(self.engine.mpris_cue["end_ms"], 495547)
                server1.shutdown.assert_called_once()
                server2.start.assert_called_once()

    def test_mpris_full_album_file_is_not_treated_as_cue_track(self):
        device = renderer()
        with tempfile.TemporaryDirectory() as tmp:
            _path, _cue, _info10, _info11, _info2, full = self._cue_media(tmp)
            server = Mock()
            server.port = 12346
            server.track_path = "/track/album.flac"
            self.engine._ensure_volume = Mock()
            self.engine._call = Mock(return_value="")
            self.engine._try_seek = Mock()
            with patch.object(direct, "FileServer", return_value=server), \
                    patch.object(direct, "probe_metadata", return_value=self._cue_file_meta()), \
                    patch.object(core, "local_ip_for", return_value="127.0.0.1"):
                self.engine._mpris_start(device, full, 0)
            self.assertIsNone(self.engine.mpris_cue)
            self.engine._try_seek.assert_not_called()
            self.engine._release_mpris(None, stop=False)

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
        relay = Mock(port=12346, stream_path="/stream/relay.mp3")
        with patch.object(direct, "probe_stream_metadata", return_value=metadata) as probe, \
                patch.object(direct, "StreamRelayServer", return_value=relay), \
                patch.object(core, "local_ip_for", return_value="127.0.0.1"):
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
            self.engine._release_mpris(None, stop=False)
        probe.assert_called_once_with(url)

    def test_mpris_https_stream_is_relayed_over_local_http(self):
        device = renderer()
        url = "https://stream3.megarockradio.net:80/"
        info = {
            "kind": "url", "source": url, "key": f"url:{url}",
            "bus": "org.mpris.MediaPlayer2.fooyin",
            "identity": "fooyin",
            "metadata": {
                "title": "Crazy for Nothing", "artist": "Dee Snider",
                "album": "", "length_us": 0,
            },
        }
        relay = Mock(port=23456, stream_path="/stream/token.mp3")
        metadata = {
            "codec": "MP3", "sample_rate": 44100, "bitrate_kbps": 320,
        }
        self.engine._ensure_volume = Mock()
        self.engine._call = Mock()
        self.engine._try_seek = Mock()
        with patch.object(direct, "StreamRelayServer", return_value=relay) as relay_cls, \
                patch.object(direct, "probe_stream_metadata", return_value=metadata) as probe, \
                patch.object(core, "local_ip_for", return_value="192.168.1.50"):
            self.engine._mpris_start(device, info, 0)
            relay_cls.assert_called_once_with(url, "audio/mpeg", 0)
            relay.start.assert_called_once()
            local_url = "http://192.168.1.50:23456/stream/token.mp3"
            args = self.engine._call.call_args_list[0].args[2]
            self.assertEqual(args["CurrentURI"], local_url)
            self.assertIn(local_url, args["CurrentURIMetaData"])
            self.assertEqual(
                [call.args[1] for call in self.engine._call.call_args_list],
                ["SetAVTransportURI", "Play"],
            )
            self.assertEqual(self.engine.mpris_url, local_url)
            self.assertEqual(self.engine.mpris_source, url)
            self.assertEqual(self.engine.mpris_mime, "audio/mpeg")
            self.assertIs(self.engine.mpris_server, relay)
            self.assertFalse(self.engine.mpris_seekable)
            self.engine._try_seek.assert_not_called()
            probe.assert_called_once_with(url)
            self.engine._publish()
            self.assertEqual(
                self.states[-1].audio_properties,
                "MP3 · 44.1 kHz · 320 kbps",
            )
        self.engine._release_mpris(None, stop=False)
        relay.shutdown.assert_called_once()

    def test_mpris_https_aac_stream_relays_with_aac_mime(self):
        device = renderer()
        url = "https://listen.soulradio.us/us"
        info = {
            "kind": "url", "source": url, "key": f"url:{url}",
            "bus": "org.mpris.MediaPlayer2.fooyin",
            "identity": "fooyin",
            "metadata": {"title": "Station", "artist": "", "album": "",
                         "length_us": 0},
        }
        relay = Mock(port=23456, stream_path="/stream/token.aac")
        metadata = {"codec": "AAC", "sample_rate": 44100, "bitrate_kbps": 190}
        self.engine._ensure_volume = Mock()
        self.engine._call = Mock()
        with patch.object(direct, "StreamRelayServer", return_value=relay) as relay_cls, \
                patch.object(direct, "probe_stream_metadata", return_value=metadata), \
                patch.object(core, "local_ip_for", return_value="192.168.1.50"):
            self.engine._mpris_start(device, info, 0)
            relay_cls.assert_called_once_with(url, "audio/aac", 0)
            args = self.engine._call.call_args_list[0].args[2]
            self.assertIn("http-get:*:audio/aac:*", args["CurrentURIMetaData"])
        self.engine._release_mpris(None, stop=False)
        relay.shutdown.assert_called_once()

    def test_lg_http_stream_is_relayed_with_resolved_mime(self):
        device = replace(renderer(), friendly_name="[LG] webOS TV OLED65C9PVA")
        url = "http://listen.soulradio.us/us"
        info = {
            "kind": "url", "source": url, "key": f"url:{url}",
            "bus": "org.mpris.MediaPlayer2.rustradio",
            "identity": "Rust Radio",
            "metadata": {"title": "Station", "artist": "", "album": "",
                         "length_us": 0},
        }
        relay = Mock(port=23458, stream_path="/stream/token.aac")
        metadata = {"codec": "AAC", "sample_rate": 44100, "bitrate_kbps": 193}
        self.engine._ensure_volume = Mock()
        self.engine._call = Mock()
        with patch.object(direct, "StreamRelayServer", return_value=relay) as relay_cls, \
                patch.object(direct, "probe_stream_metadata", return_value=metadata), \
                patch.object(core, "local_ip_for", return_value="192.168.1.50"):
            self.engine._mpris_start(device, info, 0)
            relay_cls.assert_called_once_with(url, "audio/aac", 0)
            args = self.engine._call.call_args_list[0].args[2]
            self.assertIn("http-get:*:audio/aac:*", args["CurrentURIMetaData"])
        self.engine._release_mpris(None, stop=False)
        relay.shutdown.assert_called_once()

    def test_mpris_http_stream_is_not_relayed(self):
        device = renderer()
        url = "http://radio.test/live.mp3"
        info = {
            "kind": "url", "source": url, "key": f"url:{url}",
            "bus": "org.mpris.MediaPlayer2.rustradio",
            "identity": "Rust Radio",
            "metadata": {
                "title": "Station", "artist": "", "album": "", "length_us": 0,
            },
        }
        self.engine._ensure_volume = Mock()
        self.engine._call = Mock()
        with patch.object(direct, "StreamRelayServer") as relay_cls, \
                patch.object(direct, "probe_stream_metadata", return_value={}):
            self.engine._mpris_start(device, info, 0)
            relay_cls.assert_not_called()
            self.assertEqual(
                self.engine._call.call_args_list[0].args[2]["CurrentURI"], url
            )
            self.assertIsNone(self.engine.mpris_server)
            self.assertEqual(self.engine.mpris_source, url)
            self.assertFalse(self.engine.mpris_seekable)
            self.engine._release_mpris(None, stop=False)

    def test_manual_https_stream_is_relayed_over_local_http(self):
        device = renderer()
        url = "https://stream3.megarockradio.net:80/"
        relay = Mock(port=23457, stream_path="/stream/manual.mp3")
        self.engine._ensure_volume = Mock()
        self.engine._call = Mock()
        with patch.object(direct, "StreamRelayServer", return_value=relay) as relay_cls, \
                patch.object(direct, "probe_stream_metadata", return_value={}) as probe, \
                patch.object(core, "local_ip_for", return_value="192.168.1.50"):
            self.engine._start_manual(device, url)
            relay_cls.assert_called_once_with(url, "audio/mpeg", 0)
            relay.start.assert_called_once()
            local_url = "http://192.168.1.50:23457/stream/manual.mp3"
            args = self.engine._call.call_args_list[0].args[2]
            self.assertEqual(args["CurrentURI"], local_url)
            self.assertIn(local_url, args["CurrentURIMetaData"])
            self.assertEqual(
                [call.args[1] for call in self.engine._call.call_args_list],
                ["SetAVTransportURI", "Play"],
            )
            self.assertEqual(self.engine.manual_url, local_url)
            self.assertEqual(self.engine.manual_source, url)
            self.assertIs(self.engine.manual_server, relay)
            self.assertEqual(self.engine.manual_title, url)
            probe.assert_called_once_with(url)
        self.engine._release_manual(None, stop=False)
        relay.shutdown.assert_called_once()

    def test_manual_http_stream_is_not_relayed(self):
        device = renderer()
        url = "http://radio.test/live.mp3"
        self.engine._ensure_volume = Mock()
        self.engine._call = Mock()
        with patch.object(direct, "StreamRelayServer") as relay_cls, \
                patch.object(direct, "probe_stream_metadata", return_value={}):
            self.engine._start_manual(device, url)
            relay_cls.assert_not_called()
            self.assertEqual(
                self.engine._call.call_args_list[0].args[2]["CurrentURI"], url
            )
            self.assertIsNone(self.engine.manual_server)
            self.assertEqual(self.engine.manual_source, url)
        self.engine._release_manual(None, stop=False)

    def test_mpris_https_relay_cleanup_when_renderer_rejects_start(self):
        device = renderer()
        url = "https://radio.test/stream"
        info = {
            "kind": "url", "source": url, "key": f"url:{url}",
            "bus": "org.mpris.MediaPlayer2.fooyin",
            "identity": "fooyin",
            "metadata": {"title": "Station"},
        }
        relay = Mock(port=23458, stream_path="/stream/fail.mp3")
        self.engine._ensure_volume = Mock()
        self.engine._call = Mock(side_effect=RuntimeError("renderer offline"))
        with patch.object(direct, "StreamRelayServer", return_value=relay), \
                patch.object(core, "local_ip_for", return_value="192.168.1.50"):
            with self.assertRaises(RuntimeError):
                self.engine._mpris_start(device, info, 0)
        relay.shutdown.assert_called_once()
        self.assertIsNone(self.engine.mpris_key)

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

    def test_release_clears_renderer_queued_next(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._gapless_setup(tmp)
            self.engine._release_manual(renderer(), stop=False)
            last = self.engine._call.call_args_list[-1]
            self.assertEqual(last.args[1], "SetNextAVTransportURI")
            self.assertEqual(last.args[2]["NextURI"], "")
            self.assertEqual(last.args[2]["NextURIMetaData"], "")
            self.assertIsNone(self.engine.manual_next)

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
            self.engine._call = Mock(return_value=(
                "<TrackDuration>00:01:00</TrackDuration>"
                "<RelTime>00:01:00</RelTime>"
            ))
            self.engine._poll_manual(renderer())
            actions = [call.args[1] for call in self.engine._call.call_args_list]
            self.assertEqual(
                actions, ["GetPositionInfo", "SetAVTransportURI", "Play"]
            )
            self.assertEqual(self.engine.manual_source, paths[1])
            self.assertEqual(self.engine.manual_queue, [])
            # Unsupported latch: no further SetNext attempts this session.
            self.assertEqual(self._calls("SetNextAVTransportURI"), [])

    def test_manual_renderer_stop_does_not_advance_queued_track(self):
        with tempfile.TemporaryDirectory() as tmp:
            _paths, servers = self._gapless_setup(tmp, names=("one.flac", "two.flac"))
            self.engine.manual_seen_active = True
            self.engine._state_and_uri = Mock(return_value=(
                "STOPPED", "http://127.0.0.1:20000/track/one.flac",
            ))
            self.engine._call.reset_mock()
            self.engine._call.return_value = (
                "<TrackDuration>00:01:00</TrackDuration>"
                "<RelTime>00:00:20</RelTime>"
            )
            self.engine._poll_manual(renderer())
            self.assertFalse(self.engine.manual_active)
            self.assertEqual(self.engine.manual_queue, [])
            self.assertEqual(self._calls("SetAVTransportURI"), [])
            self.assertEqual(self._calls("Play"), [])
            servers["two.flac"].shutdown.assert_called_once()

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

    def test_manual_next_skips_missing_queued_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths, servers = self._gapless_setup(tmp)
            Path(paths[1]).unlink()
            self.engine.cast_next()
            self.engine._poll_manual(renderer())
            self.assertTrue(self.engine.manual_active)
            self.assertEqual(self.engine.manual_source, paths[2])
            self.assertEqual(self.engine.manual_title, "three.flac")
            self.assertEqual(self.engine.manual_queue, [])
            self.assertEqual(self.engine.manual_history, [paths[0]])
            servers["three.flac"].start.assert_called_once()
            set_uri = self._calls("SetAVTransportURI")
            self.assertEqual(
                set_uri[-1].args[2]["CurrentURI"],
                "http://127.0.0.1:20002/track/three.flac",
            )

    def test_manual_auto_advance_skips_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths, servers = self._gapless_setup(tmp)
            Path(paths[1]).unlink()
            self.engine.manual_seen_active = True
            self.engine._state_and_uri = Mock(return_value=(
                "STOPPED", self.engine.manual_url,
            ))
            self.engine._call = Mock(return_value=(
                "<TrackDuration>00:01:00</TrackDuration>"
                "<RelTime>00:01:00</RelTime>"
            ))
            self.engine._poll_manual(renderer())
            self.assertTrue(self.engine.manual_active)
            self.assertEqual(self.engine.manual_source, paths[2])
            self.assertEqual(self.engine.manual_title, "three.flac")
            self.assertEqual(self.engine.manual_queue, [])
            self.assertEqual(self.engine.manual_history, [paths[0]])
            self.assertTrue(any(
                call.args[1] == "SetAVTransportURI"
                and call.args[2]["CurrentURI"].endswith("/track/three.flac")
                for call in self.engine._call.call_args_list
            ))

    def test_initial_manual_cast_skips_missing_first_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.flac"
            good.write_bytes(b"audio")
            missing = Path(tmp) / "missing.flac"
            servers = {}

            def make_server(path, mime, port):
                server = Mock()
                server.port = 20000 + len(servers)
                server.track_path = f"/track/{path.name}"
                servers[path.name] = server
                return server

            metadata = {
                "title": "Good Track", "artist": "", "album": "",
                "duration_ms": 1000, "codec": "FLAC", "sample_rate": 44100,
                "bit_depth": 16, "bitrate_kbps": 1411,
            }
            self.engine._ensure_volume = Mock()
            self.engine._call = Mock(return_value="")
            self.engine.manual_queue = [str(good)]
            with patch.object(direct, "FileServer", side_effect=make_server), \
                    patch.object(direct, "probe_metadata", return_value=metadata), \
                    patch.object(core, "local_ip_for", return_value="127.0.0.1"):
                error = self.engine._start_manual_skipping(
                    renderer(), str(missing)
                )
            self.assertIsNone(error)
            self.assertTrue(self.engine.manual_active)
            self.assertEqual(self.engine.manual_source, str(good))
            self.assertEqual(self.engine.manual_title, "good.flac")
            self.assertEqual(self.engine.manual_queue, [])
            servers["good.flac"].start.assert_called_once()

    def test_compatibility_stream_properties_follow_settings(self):
        self.engine.compat_active = True
        self.settings["compat_codec"] = "flac"
        self.engine._publish()
        self.assertEqual(self.states[-1].audio_properties, "FLAC · 48 kHz · 16-bit")
        self.settings["compat_codec"] = "opus"
        self.settings["compat_bitrate"] = "192k"
        self.engine._publish()
        self.assertEqual(self.states[-1].audio_properties, "Opus · 48 kHz · 192 kbps")

    def test_mpris_cast_yields_when_renderer_switches_to_local_file(self):
        device = renderer()
        url = "https://radio.test/stream"
        info = {
            "kind": "url", "source": url, "key": f"url:{url}",
            "suffix": "rustradio",
            "bus": "org.mpris.MediaPlayer2.rustradio",
            "identity": "Rust Radio", "status": "Playing",
            "normalized": ("url", url), "trackid": "",
            "metadata": {
                "title": "Station", "artist": "", "album": "", "length_us": 0,
            },
        }
        meta_key = ("Station", "", "", 0)
        self.engine.mpris_key = info["key"]
        self.engine.mpris_url = url
        self.engine.mpris_mime = "audio/mpeg"
        self.engine.mpris_meta_key = meta_key
        self.engine.mpris_seen_active = True
        self.engine._state_and_uri = Mock(return_value=(
            "PLAYING", "file:///storage/emulated/0/Music/local.flac",
        ))
        self.engine._call = Mock()
        self.engine._handle_mpris(device, info, "playing")
        self.engine._call.assert_not_called()
        self.assertIsNone(self.engine.mpris_key)
        self.assertEqual(self.engine.mpris_suppressed_key, info["key"])
        # An explicit new MPRIS source/track from the PC must be able to take
        # the renderer back from local playback.
        next_info = dict(info)
        next_info["key"] = "url:https://radio.test/next"
        next_info["source"] = "https://radio.test/next"
        next_info["normalized"] = ("url", next_info["source"])
        self.engine._mpris_start = Mock()
        self.engine._handle_mpris(device, next_info, "playing")
        self.engine._mpris_start.assert_called_once_with(device, next_info, 0)

    def test_compat_stream_yields_when_renderer_switches_to_local_file(self):
        device = renderer()
        server = Mock()
        self.engine.compat_active = True
        self.engine.compat_url = "http://stream.test/stream.flac"
        self.engine.compat_server = server
        self.engine.compat_seen_active = True
        self.engine.compat_grace_until = 0.0
        self.engine.compat_inputs_signature = ((1, "firefox", "audio"),)
        self.engine._state_and_uri = Mock(return_value=(
            "PLAYING", "file:///storage/emulated/0/Music/local.flac",
        ))
        self.engine._call = Mock()
        self.assertTrue(self.engine._handle_compat(device))
        self.engine._call.assert_not_called()
        self.assertFalse(self.engine.compat_active)
        self.assertTrue(self.engine.compat_suppressed)
        server.shutdown.assert_called_once()
        # Before starting a new compatibility cast, local renderer playback
        # is respected too.
        self.engine.compat_active = False
        self.engine.compat_suppressed = False
        self.engine._start_compat = Mock()
        self.assertTrue(self.engine._handle_compat(device))
        self.engine._start_compat.assert_not_called()
        self.engine._call.assert_not_called()
        self.assertTrue(self.engine.compat_suppressed)

    def test_manual_cast_yields_when_renderer_switches_to_local_file(self):
        device = renderer()
        server = Mock()
        self.engine.manual_active = True
        self.engine.manual_url = "http://127.0.0.1:20000/track/one.flac"
        self.engine.manual_source = "/tmp/one.flac"
        self.engine.manual_server = server
        self.engine.manual_title = "one.flac"
        self.engine.manual_queue = ["/tmp/two.flac"]
        self.engine.manual_history = []
        self.engine._state_and_uri = Mock(return_value=(
            "PLAYING", "file:///storage/emulated/0/Music/local.flac",
        ))
        self.engine._call = Mock()
        self.assertTrue(self.engine._poll_manual(device))
        self.engine._call.assert_not_called()
        self.assertFalse(self.engine.manual_active)
        self.assertEqual(self.engine.manual_queue, [])
        self.assertEqual(self.engine.manual_history, [])
        server.shutdown.assert_called_once()

    def test_renderer_pause_is_not_restored_for_compat_stream(self):
        device = renderer()
        self.engine.compat_active = True
        self.engine.compat_url = "http://stream.test/stream.flac"
        self.engine.compat_server = Mock()
        self.engine.compat_seen_active = True
        self.engine.compat_grace_until = 0.0
        self.engine._state_and_uri = Mock(return_value=(
            "PAUSED_PLAYBACK", self.engine.compat_url,
        ))
        self.engine._call = Mock()
        self.engine._handle_compat(device)
        self.engine._call.assert_not_called()
        self.assertTrue(self.engine.compat_active)
        self.assertFalse(self.engine.compat_suppressed)

    def test_renderer_stop_releases_compat_cast_without_restart(self):
        device = renderer()
        self.engine.compat_active = True
        self.engine.compat_url = "http://stream.test/stream.flac"
        self.engine.compat_server = Mock()
        self.engine.compat_inputs_signature = ((1, "firefox", "audio"),)
        self.engine._state_and_uri = Mock(return_value=(
            "STOPPED", self.engine.compat_url,
        ))
        self.engine._call = Mock()
        self.engine._handle_compat(device)
        self.assertFalse(self.engine.compat_active)
        self.assertTrue(self.engine.compat_suppressed)
        self.engine._call.assert_not_called()
        # A second poll must not restart the same stream either.
        self.engine._handle_compat(device)
        self.engine._call.assert_not_called()

    def test_renderer_stop_suppresses_compat_until_audio_inputs_change(self):
        device = renderer()
        self.engine.renderer = device
        self.engine._default_initialized = True
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._get_renderer = Mock(return_value=device)
        self.engine.pulse.ensure_sinks.return_value = {}
        self.engine.pulse.route_mpris_inputs.return_value = []
        first_inputs = [{"id": 10, "sink_index": 1, "app": "firefox", "media": "audio"}]
        self.engine.pulse.compat_inputs.return_value = first_inputs
        self.engine.compat_active = True
        self.engine.compat_url = "http://stream.test/stream.flac"
        self.engine.compat_server = Mock()
        self.engine._state_and_uri = Mock(return_value=(
            "STOPPED", self.engine.compat_url,
        ))
        self.engine._call = Mock()
        self.engine._tick()
        self.assertEqual(self.engine.status_text, "Idle")
        self.assertFalse(self.engine.compat_active)
        self.assertTrue(self.engine.compat_suppressed)
        self.engine._call.assert_not_called()
        self.engine._state_and_uri.reset_mock()
        # Same still-playing input: stay stopped on later polls.
        self.engine._tick()
        self.engine._state_and_uri.assert_not_called()
        # New audio input: allow casting again.
        self.engine._start_compat = Mock()
        self.engine.pulse.compat_inputs.return_value = [
            {"id": 11, "sink_index": 1, "app": "firefox", "media": "audio"},
        ]
        self.engine._tick()
        self.engine._start_compat.assert_called_once_with(device)

    def test_renderer_pause_is_not_auto_resumed_for_mpris_stream(self):
        device = renderer()
        url = "https://radio.test/stream"
        info = {
            "kind": "url", "source": url, "key": f"url:{url}",
            "suffix": "rustradio",
            "bus": "org.mpris.MediaPlayer2.rustradio",
            "identity": "Rust Radio", "status": "Playing",
            "normalized": ("url", url), "trackid": "",
            "metadata": {
                "title": "Station", "artist": "", "album": "", "length_us": 0,
            },
        }
        meta_key = ("Station", "", "", 0)
        self.engine.mpris_key = info["key"]
        self.engine.mpris_url = url
        self.engine.mpris_mime = "audio/mpeg"
        self.engine.mpris_meta_key = meta_key
        self.engine.mpris_seen_active = True
        self.engine.mpris_grace_until = 0.0
        self.engine.mpris_paused_by_source = False
        self.engine._state_and_uri = Mock(return_value=(
            "PAUSED_PLAYBACK", url,
        ))
        self.engine._call = Mock()
        self.engine._mpris_ensure_playing(device, info, meta_key, 0)
        self.engine._call.assert_not_called()
        self.assertEqual(self.engine.mpris_key, info["key"])
        self.assertFalse(self.engine.mpris_paused_by_source)

    def test_mpris_source_pause_then_resume_controls_renderer(self):
        device = renderer()
        url = "https://radio.test/stream"
        info = {
            "kind": "url", "source": url, "key": f"url:{url}",
            "suffix": "rustradio",
            "bus": "org.mpris.MediaPlayer2.rustradio",
            "identity": "Rust Radio", "status": "Paused",
            "normalized": ("url", url), "trackid": "",
            "metadata": {
                "title": "Station", "artist": "", "album": "", "length_us": 0,
            },
        }
        meta_key = ("Station", "", "", 0)
        self.engine.mpris_key = info["key"]
        self.engine.mpris_url = url
        self.engine.mpris_mime = "audio/mpeg"
        self.engine.mpris_meta_key = meta_key
        self.engine.mpris_seen_active = True
        self.engine.mpris_grace_until = 0.0
        self.engine._state_and_uri = Mock(return_value=("PLAYING", url))
        self.engine._call = Mock(return_value="")
        self.engine._mpris_ensure_paused(device, info, meta_key)
        self.assertEqual(
            self.engine._call.call_args.args[1], "Pause",
        )
        self.assertTrue(self.engine.mpris_paused_by_source)
        # Source still paused while renderer reports paused: stay paused.
        self.engine._call.reset_mock()
        self.engine._state_and_uri.return_value = ("PAUSED_PLAYBACK", url)
        self.engine._mpris_ensure_paused(device, info, meta_key)
        self.engine._call.assert_not_called()
        # Source resumes: renderer paused by the source is played again.
        self.engine._mpris_ensure_playing(device, info, meta_key, 0)
        self.assertEqual(
            self.engine._call.call_args.args[1], "Play",
        )
        self.assertFalse(self.engine.mpris_paused_by_source)

    def test_renderer_stop_releases_mpris_cast_without_restart(self):
        device = renderer()
        url = "https://radio.test/stream"
        info = {
            "kind": "url", "source": url, "key": f"url:{url}",
            "suffix": "rustradio",
            "bus": "org.mpris.MediaPlayer2.rustradio",
            "identity": "Rust Radio", "status": "Playing",
            "normalized": ("url", url), "trackid": "",
            "metadata": {
                "title": "Station", "artist": "", "album": "", "length_us": 0,
            },
        }
        meta_key = ("Station", "", "", 0)
        self.engine.mpris_key = info["key"]
        self.engine.mpris_url = url
        self.engine.mpris_mime = "audio/mpeg"
        self.engine._state_and_uri = Mock(return_value=("STOPPED", url))
        self.engine._call = Mock()
        self.engine._mpris_ensure_playing(device, info, meta_key, 0)
        self.assertIsNone(self.engine.mpris_key)
        self.assertEqual(self.engine.mpris_suppressed_key, info["key"])
        self.engine._call.assert_not_called()
        # Polling the same still-playing player must not start the cast again.
        self.engine._handle_mpris(device, info, "playing")
        self.engine._call.assert_not_called()

    def test_mpris_metadata_gap_keeps_active_cast_and_silent_routing(self):
        device = renderer()
        bus = "org.mpris.MediaPlayer2.fooyin"
        self.settings["mode"] = "auto"
        self.settings["use_default_sink"] = True
        self.settings["previous_default_sink"] = "speaker"
        self.engine.renderer = device
        self.engine._default_initialized = True
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._get_renderer = Mock(return_value=device)
        self.engine._external_override_active = Mock(return_value=False)
        sink_indices = {
            app.COMPAT_SINK: 10, app.SILENT_SINK: 11, "speaker": 12,
        }
        self.engine.pulse.ensure_sinks.return_value = sink_indices
        self.engine.pulse.route_mpris_inputs.return_value = []
        self.engine.pulse.compat_inputs.return_value = []
        raw = {
            "suffix": "fooyin", "identity": "Fooyin", "bus": bus,
            "status": "Playing", "meta": {},
        }
        gap_info = {
            "bus": bus, "suffix": "fooyin", "identity": "Fooyin",
            "status": "Playing", "position_us": 0,
            "volume": 1.0, "normalized": None,
            "metadata": {
                "title": "", "artist": "", "album": "", "length_us": 0,
            },
        }
        self.engine.monitor.poll.return_value = [raw]
        self.engine._parse_player = Mock(return_value=gap_info)
        self.engine.mpris_key = "file:trackid|/music/one.flac"
        self.engine.mpris_url = "http://127.0.0.1:20000/track/one.flac"
        self.engine.mpris_mime = "audio/flac"
        self.engine.mpris_kind = "file"
        self.engine.mpris_source = "/music/one.flac"
        self.engine.mpris_player_bus = bus
        self.engine.mpris_seen_active = True
        self.engine.mpris_meta_key = ("Old", "Artist", "Album", 1000000)
        self.engine._mpris_castable_bus_seen = {bus: time.monotonic()}
        self.engine._state_and_uri = Mock(return_value=(
            "PLAYING", self.engine.mpris_url,
        ))
        self.engine._call = Mock(return_value="")
        self.engine.monitor.set_volume = Mock(return_value=True)

        self.engine._tick()

        self.assertIsNotNone(self.engine.mpris_key)
        self.assertEqual(self.engine.mpris_key, "file:trackid|/music/one.flac")
        self.assertNotIn(
            "Stop",
            [call.args[1] for call in self.engine._call.call_args_list],
        )
        routed_names = self.engine.pulse.route_mpris_inputs.call_args.args[0]
        self.assertIn("fooyin", routed_names)
        ignored_names = self.engine.pulse.compat_inputs.call_args.args[0]
        self.assertIn("fooyin", ignored_names)
        self.engine.pulse.move_inputs_off_sinks.assert_not_called()

    def test_mpris_next_file_waits_for_renderer_tail(self):
        device = renderer()
        old_key = "file:trackid|/music/one.flac"
        old_url = "http://127.0.0.1:20000/track/one.flac"
        self.engine.mpris_key = old_key
        self.engine.mpris_url = old_url
        self.engine.mpris_mime = "audio/flac"
        self.engine.mpris_kind = "file"
        self.engine.mpris_resource_duration_us = 100_000_000
        self.engine.mpris_seekable = False
        new_info = {
            "bus": "org.mpris.MediaPlayer2.fooyin",
            "suffix": "fooyin", "identity": "Fooyin", "status": "Playing",
            "key": "file:trackid|/music/two.flac",
            "kind": "file", "source": "/music/two.flac",
            "normalized": ("file", "/music/two.flac"),
            "position_us": 0, "volume": 1.0,
            "metadata": {
                "title": "Two", "artist": "Artist", "album": "Album",
                "length_us": 60_000_000,
            },
        }
        self.engine._state_and_uri = Mock(return_value=("PLAYING", old_url))
        self.engine._call = Mock(return_value=(
            "<TrackDuration>00:01:40</TrackDuration>"
            "<RelTime>00:01:38</RelTime>"
        ))
        self.engine._mpris_start = Mock()
        self.engine._handle_mpris(device, new_info, "playing")
        self.engine._mpris_start.assert_not_called()
        self.assertEqual(self.engine.mpris_key, old_key)
        self.assertTrue(self.engine._mpris_deferred_transition)

        # Once the renderer finishes the old file, the next cast starts.
        self.engine._state_and_uri.return_value = ("STOPPED", old_url)
        self.engine._handle_mpris(device, new_info, "playing")
        self.engine._mpris_start.assert_called_once_with(device, new_info, 0)

    def test_mpris_unknown_transport_state_restores_playback(self):
        device = renderer()
        url = "https://radio.test/stream"
        info = {
            "kind": "url", "source": url, "key": f"url:{url}",
            "suffix": "rustradio",
            "bus": "org.mpris.MediaPlayer2.rustradio",
            "identity": "Rust Radio", "status": "Playing",
            "normalized": ("url", url), "trackid": "",
            "metadata": {
                "title": "Station", "artist": "", "album": "", "length_us": 0,
            },
        }
        meta_key = ("Station", "", "", 0)
        self.engine.mpris_key = info["key"]
        self.engine.mpris_url = url
        self.engine.mpris_mime = "audio/mpeg"
        self.engine.mpris_meta_key = meta_key
        self.engine.mpris_seekable = False
        self.engine.mpris_grace_until = 0.0
        self.engine._state_and_uri = Mock(return_value=("UNKNOWN", url))
        self.engine._call = Mock(return_value="")
        self.engine._ensure_volume = Mock()
        self.assertFalse(
            self.engine._mpris_ensure_playing(device, info, meta_key, 0)
        )
        self.engine._ensure_volume.assert_called_once_with(device)
        self.assertEqual(
            [call.args[1] for call in self.engine._call.call_args_list],
            ["SetAVTransportURI", "Play"],
        )

    def test_mpris_cast_control_buttons_pause_resume_next_prev_and_stop(self):
        device = renderer()
        url = "https://radio.test/stream"
        bus = "org.mpris.MediaPlayer2.rustradio"
        info = {
            "kind": "url", "source": url, "key": f"url:{url}",
            "suffix": "rustradio", "bus": bus,
            "identity": "Rust Radio", "status": "Playing",
            "can_next": True, "can_previous": True,
            "normalized": ("url", url), "trackid": "",
            "metadata": {
                "title": "Station", "artist": "", "album": "", "length_us": 0,
            },
        }
        meta_key = ("Station", "", "", 0)
        self.engine.renderer = device
        self.engine._default_initialized = True
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._get_renderer = Mock(return_value=device)
        self.engine.pulse.ensure_sinks.return_value = {}
        self.engine.pulse.route_mpris_inputs.return_value = []
        self.engine.pulse.compat_inputs.return_value = []
        self.engine.monitor.poll.return_value = [{
            "suffix": "rustradio", "identity": "Rust Radio",
        }]
        self.engine._parse_player = Mock(return_value=info)
        self.engine.mpris_key = info["key"]
        self.engine.mpris_url = url
        self.engine.mpris_mime = "audio/mpeg"
        self.engine.mpris_meta_key = meta_key
        self.engine.mpris_seen_active = True
        self.engine.mpris_grace_until = 0.0
        self.engine.monitor.command = Mock(return_value=True)
        self.engine.monitor.set_volume = Mock(return_value=True)
        self.engine._state_and_uri = Mock(return_value=("PLAYING", url))
        self.engine._call = Mock(return_value="")

        self.engine._tick()
        self.assertTrue(self.engine._cast_control_active)
        self.assertFalse(self.engine._cast_control_paused)
        self.assertTrue(self.engine._cast_control_has_prev)
        self.assertTrue(self.engine._cast_control_has_next)

        self.engine.cast_next()
        self.engine._tick()
        self.engine.monitor.command.assert_called_with(bus, "Next")
        self.engine.cast_previous()
        self.engine._tick()
        self.engine.monitor.command.assert_called_with(bus, "Previous")

        self.engine.toggle_cast_pause()
        self.engine._tick()
        self.engine.monitor.command.assert_called_with(bus, "PlayPause")

        # The source now paused; the renderer is paused and Resume is offered.
        paused_info = dict(info, status="Paused")
        self.engine._parse_player = Mock(return_value=paused_info)
        self.engine._call.reset_mock()
        self.engine._tick()
        self.assertEqual(self.engine._call.call_args.args[1], "Pause")
        self.assertTrue(self.engine._cast_control_active)
        self.assertTrue(self.engine._cast_control_paused)
        self.assertIn("Bit-perfect paused", self.engine.status_text)

        self.engine._state_and_uri.return_value = ("PAUSED_PLAYBACK", url)
        self.engine.monitor.command.reset_mock()
        self.engine.toggle_cast_pause()
        self.engine._tick()
        self.engine.monitor.command.assert_called_with(bus, "Play")

        # Renderer-initiated pause is reflected and Resume plays the renderer.
        self.engine._parse_player = Mock(return_value=info)
        self.engine.mpris_paused_by_source = False
        self.engine._state_and_uri.return_value = ("PAUSED_PLAYBACK", url)
        self.engine._call.reset_mock()
        self.engine._tick()
        self.assertTrue(self.engine.mpris_paused_by_renderer)
        self.assertTrue(self.engine._cast_control_paused)
        self.engine.toggle_cast_pause()
        self.engine._tick()
        self.assertEqual(self.engine._call.call_args.args[1], "Play")
        self.assertFalse(self.engine.mpris_paused_by_renderer)

        # Stop cast stops the renderer, restores local MPRIS output and
        # suppresses the still-playing source until it changes.
        self.engine._state_and_uri.return_value = ("PLAYING", url)
        self.engine._call.reset_mock()
        self.engine.stop_cast()
        self.engine._tick()
        self.assertIn("Stop", [c.args[1] for c in self.engine._call.call_args_list])
        self.assertIsNone(self.engine.mpris_key)
        self.assertEqual(self.engine.mpris_suppressed_key, info["key"])
        self.assertFalse(self.engine._cast_control_active)
        self.assertEqual(self.engine.status_text, "Idle")

    def test_compat_cast_control_buttons_pause_resume_and_stop(self):
        device = renderer()
        self.engine.renderer = device
        self.engine._default_initialized = True
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._get_renderer = Mock(return_value=device)
        self.engine.pulse.ensure_sinks.return_value = {}
        self.engine.pulse.route_mpris_inputs.return_value = []
        self.engine.pulse.compat_inputs.return_value = [
            {"id": 10, "sink_index": 1, "app": "firefox", "media": "music"},
        ]
        self.engine.compat_active = True
        self.engine.compat_url = "http://stream.test/stream.flac"
        compat_server = self.engine.compat_server = Mock()
        self.engine.compat_seen_active = True
        self.engine.compat_grace_until = 0.0
        self.engine._state_and_uri = Mock(return_value=("PLAYING", self.engine.compat_url))
        self.engine._call = Mock()

        self.engine._tick()
        self.assertTrue(self.engine._cast_control_active)
        self.assertFalse(self.engine._cast_control_paused)
        self.assertEqual(self.engine.status_text, "System audio (compatibility)")

        self.engine.toggle_cast_pause()
        self.engine._tick()
        self.assertEqual(self.engine._call.call_args.args[1], "Pause")
        self.assertTrue(self.engine._cast_control_paused)
        self.assertIn("paused", self.engine.status_text.lower())

        self.engine._state_and_uri.return_value = (
            "PAUSED_PLAYBACK", self.engine.compat_url,
        )
        self.engine._call.reset_mock()
        self.engine._tick()
        self.engine._call.assert_not_called()
        self.assertTrue(self.engine._cast_control_paused)

        self.engine.toggle_cast_pause()
        self.engine._tick()
        self.assertEqual(self.engine._call.call_args.args[1], "Play")
        self.assertFalse(self.engine._cast_control_paused)
        self.assertFalse(self.engine.compat_paused)

        self.engine._state_and_uri.return_value = (
            "PLAYING", self.engine.compat_url,
        )
        self.engine._call.reset_mock()
        self.engine.stop_cast()
        self.engine._tick()
        self.assertEqual(self.engine._call.call_args.args[1], "Stop")
        self.assertFalse(self.engine.compat_active)
        self.assertTrue(self.engine.compat_suppressed)
        self.assertFalse(self.engine._cast_control_active)
        self.assertEqual(self.engine.status_text, "Idle")
        compat_server.shutdown.assert_called_once()

    def test_stop_cast_returns_mpris_source_to_laptop_speakers(self):
        device = renderer()
        speaker = "alsa_output.speaker"
        silent_idx = 11
        sink_indices = {
            app.COMPAT_SINK: 10, app.SILENT_SINK: silent_idx, speaker: 12,
        }
        inputs = [{
            "id": 7, "sink_index": silent_idx,
            "app": "rust-radio", "media": "Station",
        }]
        info = {
            "kind": "url", "source": "https://radio.test/stream",
            "key": "url:https://radio.test/stream",
            "suffix": "rustradio", "identity": "Rust Radio",
            "bus": "org.mpris.MediaPlayer2.rustradio",
            "status": "Playing", "normalized": ("url", "https://radio.test/stream"),
            "metadata": {
                "title": "Station", "artist": "", "album": "", "length_us": 0,
            },
        }
        self.settings["previous_default_sink"] = speaker
        self.engine.renderer = device
        self.engine._default_initialized = True
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._get_renderer = Mock(return_value=device)
        self.engine.pulse.ensure_sinks.return_value = sink_indices
        self.engine.pulse.route_mpris_inputs.return_value = inputs
        self.engine.pulse.compat_inputs.return_value = []
        self.engine.pulse.move_mpris_inputs_to_sink = Mock()
        self.engine.monitor.poll.return_value = [{
            "suffix": "rustradio", "identity": "Rust Radio",
        }]
        self.engine._parse_player = Mock(return_value=info)
        self.engine.mpris_key = info["key"]
        self.engine.mpris_url = info["source"]
        self.engine.mpris_mime = "audio/mpeg"
        self.engine.mpris_meta_key = ("Station", "", "", 0)
        self.engine.mpris_seen_active = True
        self.engine._state_and_uri = Mock(return_value=("PLAYING", info["source"]))
        self.engine._call = Mock(return_value="")
        self.engine.monitor.command = Mock(return_value=True)
        self.engine.monitor.set_volume = Mock(return_value=True)

        self.engine.stop_cast()
        self.engine._tick()
        self.engine.pulse.move_mpris_inputs_to_sink.assert_called_once()
        args, kwargs = self.engine.pulse.move_mpris_inputs_to_sink.call_args
        self.assertIn("rustradio", args[0])
        self.assertEqual(args[1], speaker)
        self.assertEqual(kwargs["sink_indices"], sink_indices)
        self.assertEqual(kwargs["inputs"], inputs)
        self.assertIsNone(self.engine.mpris_key)
        self.assertEqual(self.engine.status_text, "Idle")

        # The still-playing source stays routed to the laptop sink on later
        # polls instead of being moved back to the silent cast sink.
        self.engine.pulse.route_mpris_inputs.reset_mock()
        self.engine._tick()
        route_kwargs = self.engine.pulse.route_mpris_inputs.call_args.kwargs
        self.assertEqual(route_kwargs["local_sink"], speaker)
        self.assertIn("rustradio", route_kwargs["local_names"])
        self.assertTrue(self.engine._cast_restart_available)

        # Start cast clears the suppression and casts the source again.
        self.engine.start_cast()
        self.engine._tick()
        self.assertEqual(self.engine.mpris_key, info["key"])
        self.assertTrue(self.engine._cast_control_active)
        self.assertFalse(self.engine._cast_restart_available)
        self.assertEqual(
            self.engine._call.call_args_list[-2].args[1], "SetAVTransportURI"
        )
        self.assertEqual(self.engine._call.call_args_list[-1].args[1], "Play")

    def test_stop_compat_cast_returns_system_audio_to_laptop_speakers(self):
        device = renderer()
        speaker = "alsa_output.speaker"
        sink_indices = {app.COMPAT_SINK: 10, app.SILENT_SINK: 11, speaker: 12}
        inputs = [{
            "id": 10, "sink_index": 10,
            "app": "firefox", "media": "music",
        }]
        self.settings["previous_default_sink"] = speaker
        self.engine.renderer = device
        self.engine._default_initialized = True
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._get_renderer = Mock(return_value=device)
        self.engine.pulse.ensure_sinks.return_value = sink_indices
        self.engine.pulse.route_mpris_inputs.return_value = inputs
        self.engine.pulse.compat_inputs.return_value = inputs
        self.engine.pulse.set_default_sink = Mock()
        self.engine.pulse.move_inputs_off_sinks = Mock()
        self.engine.compat_active = True
        self.engine.compat_url = "http://stream.test/stream.flac"
        server = self.engine.compat_server = Mock()
        self.engine.compat_seen_active = True
        self.engine.compat_grace_until = 0.0
        self.engine._state_and_uri = Mock(return_value=(
            "PLAYING", self.engine.compat_url,
        ))
        self.engine._call = Mock()

        self.engine.stop_cast()
        self.engine._tick()
        self.engine.pulse.set_default_sink.assert_called_once_with(speaker)
        self.engine.pulse.move_inputs_off_sinks.assert_called_once_with(
            {app.COMPAT_SINK}, speaker,
            sink_indices=sink_indices, inputs=inputs,
        )
        self.assertEqual(self.engine._call.call_args.args[1], "Stop")
        self.assertFalse(self.engine.compat_active)
        self.assertEqual(self.engine.status_text, "Idle")
        server.shutdown.assert_called_once()

        # The Start cast button re-arms system audio casting.
        self.engine.pulse.get_default_sink.return_value = speaker
        self.engine.pulse.set_default_sink.reset_mock()
        self.engine.pulse.move_other_inputs_to_compat.reset_mock()
        self.engine._start_compat = Mock(side_effect=lambda _renderer: setattr(
            self.engine, "compat_active", True
        ))
        self.engine._state_and_uri.return_value = ("STOPPED", "")
        self.engine._tick()
        self.assertTrue(self.engine._cast_restart_available)
        self.engine.start_cast()
        self.engine._tick()
        self.assertFalse(self.engine.compat_stopped)
        self.engine.pulse.move_other_inputs_to_compat.assert_called_once()
        self.engine.pulse.set_default_sink.assert_any_call(app.COMPAT_SINK)
        self.engine._start_compat.assert_called_once_with(device)
        self.assertTrue(self.engine._cast_control_active)
        self.assertFalse(self.engine._cast_restart_available)

    def test_multi_renderer_remember_and_selection_use_udn(self):
        location = "http://192.0.2.50:49494/device.xml"
        living = replace(renderer(location, "uuid:living"), friendly_name="Living")
        bedroom = replace(renderer(location, "uuid:bedroom"), friendly_name="Bedroom")
        self.engine._remember_renderer(living)
        self.engine._remember_renderer(bedroom)
        remembered = self.engine._remembered_renderers()
        self.assertEqual(
            {item.udn for item in remembered},
            {"uuid:living", "uuid:bedroom"},
        )
        self.engine.renderers = [living, bedroom]
        self.engine.renderer = living
        self.engine._publish()
        state = self.states[-1]
        self.assertEqual(state.renderers, (("Living", location), ("Bedroom", location)))
        self.assertEqual(state.renderer_udns, ("uuid:living", "uuid:bedroom"))
        self.assertEqual(state.renderer_udn, "uuid:living")
        self.engine._default_initialized = True
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._external_override_active = Mock(return_value=False)
        self.engine.pulse.ensure_sinks.return_value = {}
        self.engine.pulse.route_mpris_inputs.return_value = []
        self.engine.pulse.compat_inputs.return_value = []
        self.engine.select_renderer(location, bedroom.udn)
        self.engine._tick()
        self.assertIs(self.engine.renderer, bedroom)
        self.assertEqual(self.settings["renderer_udn"], bedroom.udn)

    def test_direct_recovery_requests_selected_udn_from_description(self):
        location = "http://192.0.2.50:49494/device.xml"
        bedroom = replace(renderer(location, "uuid:bedroom"), friendly_name="Bedroom")
        self.settings["renderer_location"] = location
        self.settings["renderer_udn"] = bedroom.udn
        with patch.object(core, "discover_renderers", return_value=[]), \
                patch.object(core, "fetch_renderer", return_value=bedroom) as fetch:
            self.assertEqual(self.engine._get_renderer(), bedroom)
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.kwargs.get("udn"), bedroom.udn)

    def test_stop_mpris_cast_while_paused_keeps_local_output_and_explicit_restart(self):
        device = renderer()
        url = "https://radio.test/stream"
        bus = "org.mpris.MediaPlayer2.rustradio"
        paused_info = {
            "kind": "url", "source": url, "key": f"url:{url}",
            "suffix": "rustradio", "bus": bus,
            "identity": "Rust Radio", "status": "Paused",
            "can_next": True, "can_previous": True,
            "normalized": ("url", url), "trackid": "",
            "metadata": {
                "title": "Station", "artist": "", "album": "", "length_us": 0,
            },
        }
        playing_info = dict(paused_info, status="Playing")
        self.settings["previous_default_sink"] = "speaker"
        self.engine.renderer = device
        self.engine._default_initialized = True
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._external_override_active = Mock(return_value=False)
        sink_indices = {
            app.COMPAT_SINK: 10, app.SILENT_SINK: 11, "speaker": 12,
        }
        inputs = [{
            "id": 7, "sink_index": 11,
            "app": "rustradio", "media": "Station",
        }]
        self.engine.pulse.ensure_sinks.return_value = sink_indices
        self.engine.pulse.route_mpris_inputs = route = Mock(return_value=inputs)
        self.engine.pulse.move_mpris_inputs_to_sink = Mock()
        self.engine.pulse.compat_inputs.return_value = []
        self.engine.monitor.poll.return_value = [{
            "suffix": "rustradio", "identity": "Rust Radio",
        }]
        self.engine._parse_player = Mock(return_value=paused_info)
        self.engine.mpris_key = paused_info["key"]
        self.engine.mpris_url = url
        self.engine.mpris_mime = "audio/mpeg"
        self.engine.mpris_player_bus = bus
        self.engine.mpris_paused_by_source = True
        self.engine.monitor.command = Mock(return_value=True)
        self.engine.monitor.set_volume = Mock(return_value=True)
        self.engine._state_and_uri = Mock(return_value=("PAUSED_PLAYBACK", url))
        self.engine._call = Mock(return_value="")

        self.engine.stop_cast()
        self.engine._tick()
        self.assertEqual(self.engine.mpris_suppressed_key, paused_info["key"])
        self.assertEqual(self.engine.mpris_stopped_bus, bus)
        self.engine.pulse.move_mpris_inputs_to_sink.assert_called_once()
        args, _kwargs = self.engine.pulse.move_mpris_inputs_to_sink.call_args
        self.assertEqual(args[1], "speaker")

        route.reset_mock()
        self.engine._tick()
        self.assertEqual(self.engine.mpris_suppressed_key, paused_info["key"])
        self.assertEqual(self.engine.mpris_stopped_bus, bus)
        self.assertFalse(self.engine._cast_restart_available)
        route.assert_called_once()
        self.assertEqual(route.call_args.kwargs["local_sink"], "speaker")
        self.assertIn("rustradio", route.call_args.kwargs["local_names"])

        self.engine._parse_player = Mock(return_value=playing_info)
        self.engine._tick()
        self.assertEqual(self.engine.mpris_suppressed_key, playing_info["key"])
        self.assertTrue(self.engine._cast_restart_available)
        self.assertIsNone(self.engine.mpris_key)
        self.engine._mpris_start = Mock()
        self.engine.start_cast()
        self.engine._tick()
        self.engine._mpris_start.assert_called_once_with(device, playing_info, 0)

    def test_start_compat_cast_starts_on_first_tick_after_stop(self):
        device = renderer()
        self.settings["previous_default_sink"] = "speaker"
        outputs = app.PulseOutputs()
        self.engine.pulse = outputs
        sinks = {10: app.COMPAT_SINK, 11: app.SILENT_SINK, 12: "speaker"}
        name_to_index = {name: index for index, name in sinks.items()}
        state = {
            "default": "speaker",
            "inputs": [{
                "id": 5, "sink": 10,
                "app": "firefox", "media": "music",
            }],
        }

        def fake_pactl(*args):
            if args == ("list", "short", "sinks"):
                text = "".join(
                    f"{index}\t{name}\n" for index, name in sinks.items()
                )
                return subprocess.CompletedProcess(["pactl"], 0, text, "")
            if args == ("list", "sink-inputs"):
                text = "".join(
                    f"Sink Input #{item['id']}\n"
                    f"\tSink: {item['sink']}\n"
                    f"\tapplication.name = \"{item['app']}\"\n"
                    f"\tmedia.name = \"{item['media']}\"\n"
                    for item in state["inputs"]
                )
                return subprocess.CompletedProcess(["pactl"], 0, text, "")
            if args == ("get-default-sink",):
                return subprocess.CompletedProcess(
                    ["pactl"], 0, state["default"] + "\n", ""
                )
            if args[:1] == ("set-default-sink",):
                state["default"] = args[1]
                return subprocess.CompletedProcess(["pactl"], 0, "", "")
            if args[:1] == ("move-sink-input",):
                target = args[2]
                target_index = (
                    int(target) if str(target).isdigit()
                    else name_to_index[target]
                )
                for item in state["inputs"]:
                    if item["id"] == int(args[1]):
                        item["sink"] = target_index
                return subprocess.CompletedProcess(["pactl"], 0, "", "")
            return subprocess.CompletedProcess(["pactl"], 0, "", "")

        outputs.pactl = fake_pactl
        self.engine.renderer = device
        self.engine._default_initialized = True
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._external_override_active = Mock(return_value=False)
        self.engine.monitor.poll.return_value = []
        self.engine.compat_active = True
        self.engine.compat_url = "http://stream.test/stream.flac"
        self.engine.compat_server = Mock()
        self.engine.compat_seen_active = True
        self.engine.compat_grace_until = 0.0
        self.engine._state_and_uri = Mock(return_value=(
            "PLAYING", self.engine.compat_url,
        ))
        self.engine._call = Mock()

        self.engine.stop_cast()
        self.engine._tick()
        self.assertTrue(self.engine.compat_stopped)
        self.assertEqual(state["default"], "speaker")
        self.assertEqual(state["inputs"][0]["sink"], 12)
        self.engine._start_compat = Mock(side_effect=lambda _renderer: setattr(
            self.engine, "compat_active", True
        ))
        self.engine._state_and_uri.return_value = ("STOPPED", "")
        self.engine.start_cast()
        self.engine._tick()
        self.engine._start_compat.assert_called_once_with(device)
        self.assertFalse(self.engine.compat_stopped)
        self.assertEqual(state["default"], app.COMPAT_SINK)

    def test_compat_renderer_stop_offers_start_cast(self):
        device = renderer()
        self.engine.renderer = device
        self.engine._default_initialized = True
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._external_override_active = Mock(return_value=False)
        self.engine.pulse.ensure_sinks.return_value = {}
        self.engine.pulse.route_mpris_inputs.return_value = []
        inputs = [{
            "id": 10, "sink_index": 1,
            "app": "firefox", "media": "audio",
        }]
        self.engine.pulse.compat_inputs.return_value = inputs
        self.engine.compat_active = True
        self.engine.compat_url = "http://stream.test/stream.flac"
        self.engine.compat_server = Mock()
        self.engine.compat_seen_active = True
        self.engine.compat_grace_until = 0.0
        self.engine._state_and_uri = Mock(return_value=(
            "STOPPED", self.engine.compat_url,
        ))
        self.engine._call = Mock()

        self.engine._tick()
        self.assertTrue(self.engine.compat_suppressed)
        self.assertTrue(self.engine._cast_restart_available)
        self.engine._start_compat = Mock(side_effect=lambda _renderer: setattr(
            self.engine, "compat_active", True
        ))
        self.engine._state_and_uri.return_value = ("STOPPED", "")
        self.engine.start_cast()
        self.engine._tick()
        self.engine._start_compat.assert_called_once_with(device)
        self.assertFalse(self.engine.compat_suppressed)
        self.assertEqual(self.engine.status_text, "System audio (compatibility)")

    def test_manual_control_methods_route_to_manual_requests(self):
        self.engine.manual_active = True
        self.engine.toggle_cast_pause()
        self.engine.cast_next()
        self.engine.cast_previous()
        self.engine.stop_cast()
        self.assertTrue(self.engine._manual_pause_toggle)
        self.assertTrue(self.engine._manual_next_request)
        self.assertTrue(self.engine._manual_prev_request)
        self.assertTrue(self.engine._cancel_manual_request)
        self.assertFalse(self.engine._cast_pause_toggle)
        self.assertFalse(self.engine._cast_next_request)
        self.assertFalse(self.engine._cast_prev_request)
        self.assertFalse(self.engine._cast_stop_request)

    def test_mpris_command_uses_player_interface(self):
        monitor = app.MprisMonitor.__new__(app.MprisMonitor)
        monitor.bus = Mock()
        self.assertTrue(monitor.command(
            "org.mpris.MediaPlayer2.rustradio", "Next"
        ))
        args = monitor.bus.call_sync.call_args.args
        self.assertEqual(args[0], "org.mpris.MediaPlayer2.rustradio")
        self.assertEqual(args[1], app.MPRIS_PATH)
        self.assertEqual(args[2], app.PLAYER_IFACE)
        self.assertEqual(args[3], "Next")

    def test_renderer_stop_suppresses_mpris_until_track_changes(self):
        device = renderer()
        self.engine.renderer = device
        self.engine._default_initialized = True
        self.engine._legacy_checked = True
        self.engine._publish = Mock()
        self.engine._get_renderer = Mock(return_value=device)
        self.engine.pulse.ensure_sinks.return_value = {}
        self.engine.pulse.route_mpris_inputs.return_value = []
        self.engine.pulse.compat_inputs.return_value = []
        url = "https://radio.test/stream"
        info = {
            "kind": "url", "source": url, "key": f"url:{url}",
            "suffix": "rustradio",
            "bus": "org.mpris.MediaPlayer2.rustradio",
            "identity": "Rust Radio", "status": "Playing",
            "normalized": ("url", url), "trackid": "",
            "metadata": {
                "title": "Station", "artist": "", "album": "", "length_us": 0,
            },
        }
        raw_player = {"suffix": "rustradio", "identity": "Rust Radio"}
        self.engine.monitor.poll.return_value = [raw_player]
        self.engine._parse_player = Mock(return_value=info)
        self.engine.mpris_key = info["key"]
        self.engine.mpris_url = url
        self.engine.mpris_mime = "audio/mpeg"
        self.engine._state_and_uri = Mock(return_value=("STOPPED", url))
        self.engine._call = Mock()
        self.engine._tick()
        self.assertEqual(self.engine.status_text, "Idle")
        self.assertIsNone(self.engine.mpris_key)
        self.assertEqual(self.engine.mpris_suppressed_key, info["key"])
        self.engine._call.assert_not_called()
        self.engine._state_and_uri.reset_mock()
        # Same still-playing source stays suppressed.
        self.engine._tick()
        self.engine._state_and_uri.assert_not_called()
        self.engine._call.assert_not_called()
        # A new track is allowed to cast again.
        next_info = dict(info)
        next_info["key"] = "url:https://radio.test/next"
        next_info["source"] = "https://radio.test/next"
        next_info["normalized"] = ("url", next_info["source"])
        self.engine._parse_player = Mock(return_value=next_info)
        self.engine._mpris_start = Mock()
        self.engine._tick()
        self.engine._mpris_start.assert_called_once()

    def test_log_file_toggle_persists_and_updates_handler(self):
        with patch.object(app, "set_file_logging") as set_file_logging, \
                patch.object(app, "save_settings") as save_settings:
            self.engine.set_log_file_enabled(False)
            self.assertFalse(self.settings["log_file_enabled"])
            save_settings.assert_called_once_with(self.settings)
            set_file_logging.assert_called_once_with(False)

            save_settings.reset_mock()
            set_file_logging.reset_mock()
            self.engine.set_log_file_enabled(True)
            self.assertTrue(self.settings["log_file_enabled"])
            save_settings.assert_called_once_with(self.settings)
            set_file_logging.assert_called_once_with(True)

            save_settings.reset_mock()
            set_file_logging.reset_mock()
            self.engine.set_log_file_enabled(True)
            save_settings.assert_not_called()
            set_file_logging.assert_not_called()


class LoggingTests(unittest.TestCase):
    def setUp(self):
        self.saved_log_state = (
            list(app.LOG.handlers),
            app.LOG.level,
            app.LOG.propagate,
            app._FILE_LOG_HANDLER,
        )
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.addCleanup(self.restore_logging)
        self.state_dir = Path(tempdir.name)
        self.log_file = self.state_dir / "app.log"
        for attribute, value in (("LOG_FILE", self.log_file), ("STATE_DIR", self.state_dir)):
            patcher = patch.object(app, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def restore_logging(self):
        handlers, level, propagate, file_handler = self.saved_log_state
        with app._LOG_HANDLER_LOCK:
            for handler in list(app.LOG.handlers):
                app.LOG.removeHandler(handler)
                if handler is app._NULL_LOG_HANDLER:
                    continue
                try:
                    handler.close()
                except Exception:
                    pass
            app._FILE_LOG_HANDLER = file_handler
            for handler in handlers:
                app.LOG.addHandler(handler)
            app.LOG.setLevel(level)
            app.LOG.propagate = propagate

    def test_disabled_log_file_suppresses_writes_and_toggles_at_runtime(self):
        app.setup_logging(False, log_to_file=False)
        app.LOG.info("hidden before enable")
        self.assertFalse(self.log_file.exists())

        self.assertTrue(app.set_file_logging(True))
        app.LOG.info("visible after enable")
        content = self.log_file.read_text(encoding="utf-8")
        self.assertIn("visible after enable", content)
        self.assertNotIn("hidden before enable", content)

        self.assertFalse(app.set_file_logging(False))
        app.LOG.info("hidden after disable")
        content = self.log_file.read_text(encoding="utf-8")
        self.assertNotIn("hidden after disable", content)

    def test_clear_log_file_removes_logs_and_keeps_enabled_logging_working(self):
        app.setup_logging(False, log_to_file=True)
        app.LOG.info("entry before clear")
        backup = Path(f"{self.log_file}.1")
        backup.write_text("rotated archive", encoding="utf-8")

        self.assertTrue(app.clear_log_files())
        self.assertEqual(self.log_file.read_text(encoding="utf-8"), "")
        self.assertFalse(backup.exists())

        app.LOG.info("entry after clear")
        content = self.log_file.read_text(encoding="utf-8")
        self.assertIn("entry after clear", content)
        self.assertNotIn("entry before clear", content)

        app.set_file_logging(False)
        self.log_file.write_text("stale disabled log", encoding="utf-8")
        self.assertTrue(app.clear_log_files())
        self.assertFalse(self.log_file.exists())

    def test_main_honors_disabled_log_file_setting(self):
        with patch.object(app, "load_settings", return_value={"log_file_enabled": False}), \
                patch.object(app, "setup_logging") as setup_logging, \
                patch.object(app, "run_headless", return_value=0), \
                patch.object(sys, "argv", ["bitperfect-dlna", "--no-tray"]):
            self.assertEqual(app.main(), 0)
        setup_logging.assert_called_once_with(False, log_to_file=False)


class TrayIconTests(unittest.TestCase):
    def test_app_and_tray_icon_sets_are_bundled(self):
        icon_name = app.APP_ICON_NAME
        expected = []
        for pixels in app.APP_ICON_SIZES:
            icon_path = app._app_icon_file(pixels)
            self.assertTrue(icon_path.is_file(), icon_path)
            pixbuf = app.GdkPixbuf.Pixbuf.new_from_file(str(icon_path))
            self.assertEqual((pixbuf.get_width(), pixbuf.get_height()), (pixels, pixels))
            expected.append(icon_path.relative_to(app.ICON_DIR).as_posix())
        vector = app._app_icon_vector_file()
        self.assertTrue(vector.is_file(), vector)
        self.assertIn("<svg", vector.read_text(encoding="utf-8"))
        expected.append(vector.relative_to(app.ICON_DIR).as_posix())
        for state in app.TRAY_ICON_STATES:
            symbolic = app._tray_icon_symbolic_file(state)
            self.assertTrue(symbolic.is_file(), symbolic)
            self.assertIn("<svg", symbolic.read_text(encoding="utf-8"))
            expected.append(symbolic.relative_to(app.ICON_DIR).as_posix())
            for dark_panel in (False, True):
                for pixels in app.TRAY_ICON_SIZES:
                    png_path = app._tray_icon_png_file(state, pixels, dark_panel)
                    self.assertTrue(png_path.is_file(), png_path)
                    pixbuf = app.GdkPixbuf.Pixbuf.new_from_file(str(png_path))
                    self.assertEqual(
                        (pixbuf.get_width(), pixbuf.get_height()), (pixels, pixels)
                    )
                    expected.append(png_path.relative_to(app.ICON_DIR).as_posix())
        bundled = sorted(
            path.relative_to(app.ICON_DIR).as_posix()
            for path in app.ICON_DIR.rglob("*")
            if path.is_file()
        )
        self.assertEqual(bundled, sorted(expected))
        desktop_entry = (app.ICON_DIR.parent / "debian" / "bitperfect-dlna.desktop").read_text()
        self.assertIn(f"Icon={icon_name}", desktop_entry)

        largest = app.GdkPixbuf.Pixbuf.new_from_file(
            str(app._app_icon_file(max(app.APP_ICON_SIZES)))
        )
        self.assertTrue(largest.get_has_alpha())
        pixels = largest.get_pixels()
        channels = largest.get_n_channels()
        stride = largest.get_rowstride()
        self.assertEqual(pixels[3], 0)
        alphas = [
            pixels[y * stride + x * channels + 3]
            for y in range(largest.get_height())
            for x in range(largest.get_width())
        ]
        self.assertEqual(min(alphas), 0)
        self.assertEqual(max(alphas), 255)
        self.assertGreater(sum(1 for alpha in alphas if alpha >= 200), 2000)

    def test_tray_state_icon_mapping(self):
        base = app.UiState(
            mode="auto", use_default_sink=True, renderer="Living room", status="Idle",
        )
        cases = (
            ("idle", base),
            ("connecting", replace(base, status="Starting…")),
            ("connecting", replace(base, status="Waiting for renderer…")),
            ("connecting", replace(base, status="Renderer busy — retrying…")),
            ("connecting", replace(base, status="Renderer not found — retrying…")),
            ("connecting", replace(base, searching=True)),
            ("casting", replace(base, status="Playing on renderer")),
            ("casting", replace(base, status="Direct playback")),
            ("casting", replace(base, status="Bit-perfect — VLC")),
            ("casting", replace(base, status="System audio (compatibility)")),
            ("casting", replace(base, status="External cast active")),
            ("paused", replace(base, status="Bit-perfect paused — VLC")),
            ("paused", replace(
                base, status="Direct playback", manual_active=True,
                manual_playing=True, manual_paused=True,
            )),
            ("error", replace(base, status="Cast failed: renderer refused")),
            ("error", replace(base, status="Error — retrying…")),
            ("error", replace(base, status="Renderer unavailable — retrying…")),
        )
        for expected, state in cases:
            with self.subTest(expected=expected, status=state.status, searching=state.searching):
                self.assertEqual(app._tray_state_icon(state), expected)

    def test_install_user_icons_installs_app_and_symbolic_icons(self):
        with tempfile.TemporaryDirectory() as tmp:
            hicolor = Path(tmp) / "icons" / "hicolor"
            stale_svg = hicolor / "scalable" / "apps" / f"{app.APP_ICON_NAME}.svg"
            stale_svg.parent.mkdir(parents=True)
            stale_svg.write_text("<svg/>", encoding="utf-8")
            with patch.dict(os.environ, {"XDG_DATA_HOME": tmp}), \
                    patch.object(app.shutil, "which", return_value=None):
                app.install_user_icons()
            for pixels in app.APP_ICON_SIZES:
                installed = (
                    hicolor / f"{pixels}x{pixels}" / "apps"
                    / f"{app.APP_ICON_NAME}.png"
                )
                self.assertEqual(
                    installed.read_bytes(), app._app_icon_file(pixels).read_bytes()
                )
            vector = app._app_icon_vector_file()
            self.assertEqual(stale_svg.read_bytes(), vector.read_bytes())
            for state in app.TRAY_ICON_STATES:
                symbolic = app._tray_icon_symbolic_file(state)
                installed = hicolor / "symbolic" / "apps" / symbolic.name
                self.assertEqual(installed.read_bytes(), symbolic.read_bytes())

    def test_legacy_tray_icon_setting_is_removed_on_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings_file = Path(tmp) / "settings.json"
            settings_file.write_text(
                json.dumps({"tray_icon": "video-display", "notifications": False}),
                encoding="utf-8",
            )
            with patch.object(app, "SETTINGS_FILE", settings_file):
                settings = app.load_settings()
        self.assertNotIn("tray_icon", settings)
        self.assertFalse(settings["notifications"])


class PackagingDependencyTests(unittest.TestCase):
    def test_deb_declares_all_runtime_dependencies_for_auto_install(self):
        root = Path(__file__).resolve().parent.parent
        control = (root / "debian" / "control").read_text(encoding="utf-8")
        package = next(
            stanza for stanza in control.split("\n\n") if stanza.startswith("Package:")
        )
        fields = {}
        current = None
        for line in package.splitlines():
            if line[:1].isspace() and current:
                fields[current] += " " + line.strip()
            elif ":" in line:
                current, value = line.split(":", 1)
                fields[current] = value.strip()
        depends = fields["Depends"]
        recommends = fields.get("Recommends", "")
        for package_name in (
            "python3",
            "python3-gi",
            "gir1.2-glib-2.0",
            "gir1.2-gtk-3.0",
            "gir1.2-gdkpixbuf-2.0",
            "gir1.2-pango-1.0",
            "gir1.2-ayatanaappindicator3-0.1",
            "pulseaudio-utils",
            "librsvg2-common",
            "ffmpeg",
            "libnotify-bin",
        ):
            with self.subTest(package=package_name):
                self.assertRegex(
                    depends,
                    rf"(?:^|[, ]){re.escape(package_name)}(?:[ ,(]|$)",
                )
        self.assertIn("pipewire-pulse | pulseaudio", depends)
        # XApp support is optional at runtime and must not block installs on
        # distros that do not ship the typelib package.
        self.assertNotRegex(
            depends,
            r"(?:^|[, ])gir1\.2-xapp-1\.0(?:[ ,(]|$)",
        )
        self.assertRegex(
            recommends,
            r"(?:^|[, ])gir1\.2-xapp-1\.0(?:[ ,(]|$)",
        )

    def test_import_works_without_xapp_typelib(self):
        root = Path(__file__).resolve().parent.parent
        script = (
            "import gi\n"
            "original = gi.require_version\n"
            "def require_version(name, version):\n"
            "    if name == 'XApp':\n"
            "        raise ValueError('Namespace XApp not available')\n"
            "    return original(name, version)\n"
            "gi.require_version = require_version\n"
            "import bitperfect_dlna as app\n"
            "assert app.XApp is None\n"
            "print('import-ok')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=root,
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("import-ok", result.stdout)

    def test_debian_prerelease_version_sorts_before_release(self):
        root = Path(__file__).resolve().parent.parent
        changelog = (root / "debian" / "changelog").read_text(encoding="utf-8")
        match = re.match(r"^bitperfect-dlna \(([^)]+)\)", changelog)
        self.assertIsNotNone(match)
        version = match.group(1)
        self.assertEqual(version, app.APP_VERSION)
        self.assertEqual(version, "1.1.0~beta9")
        self.assertIn("~beta", version)
        self.assertNotIn("1.1.0beta", version)


class DiscoveryFallbackTests(unittest.TestCase):
    def test_unicast_probe_hosts_cover_local_subnet_and_skip_self(self):
        hosts = core._unicast_probe_hosts([("192.0.2.10", 24)])
        self.assertEqual(len(hosts), 253)
        self.assertEqual(hosts[0], "192.0.2.1")
        self.assertEqual(hosts[-1], "192.0.2.254")
        self.assertNotIn("192.0.2.10", hosts)
        self.assertEqual(
            core._unicast_probe_hosts([("192.0.2.10", 30)]),
            ["192.0.2.9"],
        )
        # Wider-than-/22 links are probed only on the local /22 block.
        wide = core._unicast_probe_hosts([("10.20.30.40", 16)])
        self.assertEqual(len(wide), 1021)
        self.assertIn("10.20.28.1", wide)
        self.assertIn("10.20.31.254", wide)
        self.assertNotIn("10.20.32.1", wide)
        self.assertNotIn("10.20.30.40", wide)
        medium = core._unicast_probe_hosts([("192.168.0.10", 23)])
        self.assertEqual(len(medium), 509)
        self.assertIn("192.168.1.212", medium)

    def test_discover_locations_sends_unicast_probes_and_reads_location(self):
        class FakeSocket:
            def __init__(self):
                self.sent = []
                self.responses = [
                    b"HTTP/1.1 200 OK\r\n"
                    b"LOCATION: http://192.0.2.50:49494/device.xml\r\n"
                    b"ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n",
                ]
                self.closed = False

            def setblocking(self, flag):
                pass

            def setsockopt(self, *args):
                pass

            def sendto(self, data, addr):
                self.sent.append((data, addr))
                return len(data)

            def recvfrom(self, size):
                if self.responses:
                    return self.responses.pop(0), ("192.0.2.50", 1900)
                raise BlockingIOError()

            def close(self):
                self.closed = True

        fake = FakeSocket()
        with patch.object(core, "_ipv4_networks", return_value=[("192.0.2.10", 30)]), \
                patch.object(core.socket, "socket", return_value=fake), \
                patch.object(core.select, "select", side_effect=lambda r, w, x, t: (r, [], [])):
            locations = core.discover_locations(timeout=0.05)
        self.assertEqual(locations, ["http://192.0.2.50:49494/device.xml"])
        destinations = {addr for _data, addr in fake.sent}
        self.assertIn(("239.255.255.250", 1900), destinations)
        self.assertIn(("192.0.2.9", 1900), destinations)
        self.assertNotIn(("192.0.2.10", 1900), destinations)
        self.assertNotIn(("192.0.2.11", 1900), destinations)
        search_targets = {
            line
            for data, addr in fake.sent
            if addr == ("192.0.2.9", 1900)
            for line in data.decode("ascii").split("\r\n")
            if line.startswith("ST: ")
        }
        self.assertIn("ST: urn:schemas-upnp-org:service:AVTransport:1", search_targets)
        self.assertIn("ST: urn:lge-com:service:webos-second-screen:1", search_targets)
        self.assertTrue(fake.closed)

    def test_unicast_probe_hosts_cover_multiple_wide_networks(self):
        hosts = core._unicast_probe_hosts([
            ("10.0.0.10", 22), ("172.16.0.10", 22),
        ])
        first = [host for host in hosts if host.startswith("10.0.")]
        second = [host for host in hosts if host.startswith("172.16.")]
        self.assertGreater(len(first), 1000)
        self.assertGreater(len(second), 1000)

    def test_http_probe_uses_bounded_pending_sockets(self):
        hosts = [f"192.0.2.{index}" for index in range(1, 1001)]
        with patch.object(core, "_ipv4_networks", return_value=[("192.0.2.1", 22)]), \
                patch.object(core, "_unicast_probe_hosts", return_value=hosts), \
                patch.object(
                    core, "_probe_tcp_endpoints",
                    return_value=[("192.0.2.50", 49494)],
                ) as probe:
            locations = core._probe_http_renderer_locations(timeout=0.2)
        self.assertEqual(locations, ["http://192.0.2.50:49494/device.xml"])
        self.assertEqual(probe.call_args.kwargs["max_pending"], 800)
        self.assertLessEqual(probe.call_args.kwargs["connect_timeout"], 0.1)

    def test_discover_renderers_falls_back_to_http_probe(self):
        device = renderer("http://192.0.2.50:49494/device.xml", "uuid:bitperfect")
        with patch.object(core, "discover_locations", return_value=[]), \
                patch.object(
                    core, "_probe_http_renderer_locations",
                    return_value=[device.location],
                ) as probe, \
                patch.object(core, "_probe_lg_renderer_locations", return_value=[]), \
                patch.object(core, "fetch_renderers", return_value=[device]) as fetch:
            self.assertEqual(
                core.discover_renderers(timeout=0.01, fetch_timeout=1),
                [device],
            )
        probe.assert_called_once_with(timeout=0.2)
        fetch.assert_called_once_with(device.location, 1)

    def test_discover_renderers_merges_http_and_ssdp_results(self):
        ssdp_device = replace(
            renderer("http://192.0.2.10:8008/device.xml", "uuid:ssdp"),
            friendly_name="SSDP renderer",
        )
        http_device = replace(
            renderer("http://192.0.2.50:49494/device.xml", "uuid:http"),
            friendly_name="HTTP renderer",
        )

        def fetch(location, _timeout):
            if location == ssdp_device.location:
                return [ssdp_device]
            if location == http_device.location:
                return [http_device]
            raise AssertionError(location)

        with patch.object(
                core, "discover_locations", return_value=[ssdp_device.location]), \
                patch.object(
                    core, "_probe_http_renderer_locations",
                    return_value=[http_device.location],
                ) as probe, \
                patch.object(core, "_probe_lg_renderer_locations", return_value=[]), \
                patch.object(core, "fetch_renderers", side_effect=fetch):
            found = core.discover_renderers(timeout=0.01, fetch_timeout=1)
        probe.assert_called_once_with(timeout=0.2)
        self.assertEqual(
            [r.udn for r in found], ["uuid:http", "uuid:ssdp"]
        )

    def test_discover_renderers_merges_lg_random_port_probe(self):
        lg = replace(
            renderer("http://192.0.2.80:41123/", "uuid:lg"),
            friendly_name="LG webOS TV",
        )
        with patch.object(core, "discover_locations", return_value=[]), \
                patch.object(core, "_probe_http_renderer_locations", return_value=[]), \
                patch.object(
                    core, "_probe_lg_renderer_locations",
                    return_value=[lg.location],
                ) as lg_probe, \
                patch.object(core, "fetch_renderers", return_value=[lg]):
            found = core.discover_renderers(timeout=0.01, fetch_timeout=1)
        self.assertEqual([r.udn for r in found], ["uuid:lg"])
        lg_probe.assert_called_once_with(skip_hosts=set())

    def test_lg_probe_runs_when_ssdp_only_returns_basic_device(self):
        basic = "http://192.0.2.80:1088/"
        lg = replace(
            renderer("http://192.0.2.80:41123/", "uuid:lg"),
            friendly_name="LG webOS TV",
        )

        def fetch(location, _timeout):
            if location == basic:
                raise RuntimeError(f"{location}: not a MediaRenderer (Basic:1)")
            if location == lg.location:
                return [lg]
            raise AssertionError(location)

        with patch.object(core, "discover_locations", return_value=[basic]), \
                patch.object(core, "_probe_http_renderer_locations", return_value=[]), \
                patch.object(
                    core, "_probe_lg_renderer_locations",
                    return_value=[lg.location],
                ) as lg_probe, \
                patch.object(core, "fetch_renderers", side_effect=fetch):
            found = core.discover_renderers(timeout=0.01, fetch_timeout=1)
        self.assertEqual([r.udn for r in found], ["uuid:lg"])
        lg_probe.assert_called_once_with(skip_hosts=set())

    def test_lg_probe_deep_scans_hint_hosts_only(self):
        with patch.object(core, "_neighbor_hosts", return_value=["192.0.2.80"]), \
                patch.object(
                    core, "_probe_tcp_endpoints",
                    return_value=[("192.0.2.80", 7000)],
                ) as endpoint_probe, \
                patch.object(
                    core, "_deep_probe_lg_renderer",
                    return_value="http://192.0.2.80:41123/",
                ) as deep:
            locations = core._probe_lg_renderer_locations()
        self.assertEqual(locations, ["http://192.0.2.80:41123/"])
        deep.assert_called_once_with("192.0.2.80")
        endpoints = endpoint_probe.call_args.args[0]
        self.assertIn(("192.0.2.80", 7000), endpoints)
        self.assertIn(("192.0.2.80", 3001), endpoints)

    def test_lg_probe_shares_budget_across_candidates(self):
        with patch.object(core, "_neighbor_hosts", return_value=["192.0.2.80", "192.0.2.81"]), \
                patch.object(
                    core, "_probe_tcp_endpoints",
                    return_value=[("192.0.2.80", 3000), ("192.0.2.81", 3000)],
                ), \
                patch.object(core, "_deep_probe_lg_renderer", return_value=None) as deep, \
                patch.object(core.time, "monotonic", side_effect=[0.0, 0.0, 2.5]):
            self.assertEqual(core._probe_lg_renderer_locations(), [])
        self.assertEqual(deep.call_count, 2)
        self.assertEqual(deep.call_args_list[0].kwargs["budget"], 2.0)
        self.assertEqual(deep.call_args_list[1].kwargs["budget"], 1.5)

    def test_lg_deep_scan_uses_short_connect_timeout_and_bounded_probe(self):
        with patch.dict(core._DEEP_SCAN_CACHE, {}, clear=True), \
                patch.object(
                    core, "_probe_tcp_endpoints",
                    return_value=[("192.0.2.80", 3000)],
                ) as probe, \
                patch.object(core, "_probe_renderer_paths", return_value=None) as paths:
            self.assertIsNone(core._deep_probe_lg_renderer("192.0.2.80", budget=1.5))
        self.assertEqual(probe.call_args.kwargs["timeout"], 1.5)
        self.assertLessEqual(probe.call_args.kwargs["connect_timeout"], 0.03)
        self.assertEqual(probe.call_args.kwargs["max_pending"], 800)
        self.assertLessEqual(paths.call_args.kwargs["budget"], 2.0)

    def test_lg_description_probe_finds_random_port_root(self):
        def fake_check(url, timeout):
            return url == "http://192.0.2.80:41123/"

        with patch.object(core, "_is_renderer_description", side_effect=fake_check) as check:
            url = core._probe_renderer_paths(
                "192.0.2.80", [3000, 41123], timeout=0.1, budget=0.5
            )
        self.assertEqual(url, "http://192.0.2.80:41123/")
        self.assertTrue(check.called)

    def test_discover_renderers_expands_multi_renderer_descriptions(self):
        first = renderer("http://192.0.2.50:49494/device.xml", "uuid:first")
        second = renderer("http://192.0.2.50:49494/device.xml", "uuid:second")
        with patch.object(core, "discover_locations", return_value=[first.location]), \
                patch.object(core, "_probe_http_renderer_locations", return_value=[]), \
                patch.object(core, "_probe_lg_renderer_locations", return_value=[]), \
                patch.object(core, "fetch_renderers", return_value=[first, second]):
            found = core.discover_renderers(timeout=0.01, fetch_timeout=1)
        self.assertEqual([r.udn for r in found], ["uuid:first", "uuid:second"])

    def test_no_renderer_still_reports_discovery_failure(self):
        with patch.object(core, "discover_locations", return_value=[]), \
                patch.object(core, "_probe_http_renderer_locations", return_value=[]), \
                patch.object(core, "_probe_lg_renderer_locations", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "No DLNA renderer found"):
                core.discover_renderers(timeout=0.01, fetch_timeout=1)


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

    def test_fetch_renderers_reads_all_embedded_mediarenderers(self):
        xml = """<root xmlns="urn:schemas-upnp-org:device-1-0">
          <URLBase>http://192.0.2.60:9000/upnp/</URLBase>
          <device>
            <deviceType>urn:schemas-upnp-org:device:Basic:1</deviceType>
            <friendlyName>Combined media box</friendlyName>
            <UDN>uuid:root</UDN>
            <deviceList>
              <device>
                <deviceType>urn:schemas-upnp-org:device:MediaRenderer:1</deviceType>
                <friendlyName>Living room player</friendlyName>
                <UDN>uuid:living</UDN>
                <serviceList><service>
                  <serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>
                  <controlURL>living/av</controlURL>
                </service></serviceList>
              </device>
              <device>
                <deviceType>urn:schemas-upnp-org:device:MediaRenderer:1</deviceType>
                <friendlyName>Bedroom player</friendlyName>
                <UDN>uuid:bedroom</UDN>
                <serviceList><service>
                  <serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>
                  <controlURL>bedroom/av</controlURL>
                </service></serviceList>
              </device>
            </deviceList>
          </device>
        </root>"""
        def open_xml(_url, timeout=None):
            return io.BytesIO(xml.encode())

        with patch.object(core.urllib.request, "urlopen", side_effect=open_xml):
            renderers = core.fetch_renderers("http://192.0.2.60/device.xml")
            first = core.fetch_renderer("http://192.0.2.60/device.xml")
            second = core.fetch_renderer(
                "http://192.0.2.60/device.xml", udn="uuid:bedroom"
            )
            with self.assertRaisesRegex(RuntimeError, "uuid:missing"):
                core.fetch_renderer(
                    "http://192.0.2.60/device.xml", udn="uuid:missing"
                )
        self.assertEqual(
            [(r.udn, r.friendly_name) for r in renderers],
            [("uuid:living", "Living room player"), ("uuid:bedroom", "Bedroom player")],
        )
        self.assertEqual(second.udn, "uuid:bedroom")
        self.assertEqual(
            [r.avtransport_control for r in renderers],
            [
                "http://192.0.2.60:9000/upnp/living/av",
                "http://192.0.2.60:9000/upnp/bedroom/av",
            ],
        )
        self.assertEqual(first.udn, "uuid:living")

    def test_fetch_renderer_accepts_unnamespaced_description(self):
        xml = """<root>
          <device>
            <deviceType>urn:schemas-upnp-org:device:MediaRenderer:1</deviceType>
            <friendlyName>Legacy renderer</friendlyName>
            <UDN>uuid:legacy</UDN>
            <serviceList><service>
              <serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>
              <controlURL>/AVTransport/control</controlURL>
            </service></serviceList>
          </device>
        </root>"""
        with patch.object(
                core.urllib.request, "urlopen",
                return_value=io.BytesIO(xml.encode())) as urlopen:
            device = core.fetch_renderer("http://192.0.2.70:1400/device.xml", timeout=1)
        self.assertEqual(device.friendly_name, "Legacy renderer")
        self.assertEqual(device.avtransport_control, "http://192.0.2.70:1400/AVTransport/control")
        urlopen.assert_called_once_with("http://192.0.2.70:1400/device.xml", timeout=1)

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

    def test_cleanup_moves_streams_to_restored_default_sink(self):
        speaker = (
            "alsa_output.pci-0000_00_1f.3-platform-skl_hda_dsp_generic."
            "HiFi__Speaker__sink"
        )
        outputs = app.PulseOutputs()
        outputs.module_ids = {app.COMPAT_SINK: "101", app.SILENT_SINK: "102"}
        sink_inputs = (
            "Sink Input #551\n"
            "\tSink: 8\n"
            "\tapplication.name = \"rust-radio\"\n"
        )
        calls = []

        def fake_pactl(*args):
            calls.append(args)
            if args == ("list", "short", "sinks"):
                return subprocess.CompletedProcess(
                    ["pactl"], 0,
                    "115\thdmi3\n118\t" + speaker + "\n"
                    "7\tbitperfect_dlna\n8\tbitperfect_dlna_silent\n",
                    "",
                )
            if args == ("get-default-sink",):
                return subprocess.CompletedProcess(["pactl"], 0, speaker + "\n", "")
            if args == ("list", "sink-inputs"):
                return subprocess.CompletedProcess(["pactl"], 0, sink_inputs, "")
            return subprocess.CompletedProcess(["pactl"], 0, "", "")

        with patch.object(outputs, "pactl", side_effect=fake_pactl):
            outputs.cleanup(speaker)
        self.assertIn(("move-sink-input", "551", speaker), calls)
        self.assertNotIn(("move-sink-input", "551", "hdmi3"), calls)
        self.assertNotIn(("set-default-sink", speaker), calls)
        self.assertIn(("unload-module", "101"), calls)
        self.assertIn(("unload-module", "102"), calls)

    def test_cleanup_restores_owned_default_and_keeps_user_choice(self):
        speaker = "speaker"
        headphones = "headphones"
        for current, restore, expected_set, expected_move in (
            (app.COMPAT_SINK, speaker, ("set-default-sink", speaker), speaker),
            (headphones, speaker, None, headphones),
        ):
            with self.subTest(current=current):
                outputs = app.PulseOutputs()
                output_calls = []

                def fake_pactl(*args, _outputs=outputs, _calls=output_calls):
                    _calls.append(args)
                    if args == ("list", "short", "sinks"):
                        return subprocess.CompletedProcess(
                            ["pactl"], 0,
                            f"1\t{headphones}\n2\t{speaker}\n"
                            "7\tbitperfect_dlna\n8\tbitperfect_dlna_silent\n",
                            "",
                        )
                    if args == ("get-default-sink",):
                        return subprocess.CompletedProcess(["pactl"], 0, current + "\n", "")
                    if args == ("list", "sink-inputs"):
                        return subprocess.CompletedProcess(
                            ["pactl"], 0,
                            "Sink Input #9\n\tSink: 8\n\tapplication.name = \"rust-radio\"\n",
                            "",
                        )
                    return subprocess.CompletedProcess(["pactl"], 0, "", "")

                with patch.object(outputs, "pactl", side_effect=fake_pactl):
                    outputs.cleanup(restore)
                self.assertIn(("move-sink-input", "9", expected_move), output_calls)
                if expected_set:
                    self.assertIn(expected_set, output_calls)
                else:
                    self.assertNotIn(("set-default-sink", speaker), output_calls)

    def test_route_mpris_suppressed_input_to_local_sink(self):
        outputs = app.PulseOutputs()
        sink_indices = {
            app.COMPAT_SINK: 7, app.SILENT_SINK: 8, "speaker": 9,
        }
        inputs = [{
            "id": 11, "sink_index": 8,
            "app": "rust-radio", "media": "Station",
        }]
        calls = []

        def fake_pactl(*args):
            calls.append(args)
            return subprocess.CompletedProcess(["pactl"], 0, "", "")

        with patch.object(outputs, "pactl", side_effect=fake_pactl):
            outputs.route_mpris_inputs(
                {"rustradio"}, "auto", sink_indices, inputs=inputs,
                local_names={"rustradio"}, local_sink="speaker",
            )
        self.assertIn(("move-sink-input", "11", "speaker"), calls)
        self.assertEqual(inputs[0]["sink_index"], 9)

    def test_move_inputs_off_compat_sink_to_local_sink(self):
        outputs = app.PulseOutputs()
        sink_indices = {
            app.COMPAT_SINK: 7, app.SILENT_SINK: 8, "speaker": 9,
        }
        inputs = [{
            "id": 11, "sink_index": 7,
            "app": "firefox", "media": "music",
        }]
        calls = []

        def fake_pactl(*args):
            calls.append(args)
            return subprocess.CompletedProcess(["pactl"], 0, "", "")

        with patch.object(outputs, "pactl", side_effect=fake_pactl):
            outputs.move_inputs_off_sinks(
                {app.COMPAT_SINK}, "speaker",
                sink_indices=sink_indices, inputs=inputs,
            )
        self.assertIn(("move-sink-input", "11", "speaker"), calls)
        self.assertEqual(inputs[0]["sink_index"], 9)

    def test_mpris_set_volume_sets_property(self):
        monitor = app.MprisMonitor.__new__(app.MprisMonitor)
        monitor.bus = Mock()
        self.assertTrue(monitor.set_volume(
            "org.mpris.MediaPlayer2.rustradio", 0.0
        ))
        args = monitor.bus.call_sync.call_args.args
        self.assertEqual(args[0], "org.mpris.MediaPlayer2.rustradio")
        self.assertEqual(args[3], "Set")
        self.assertEqual(
            args[4].unpack(),
            (app.PLAYER_IFACE, "Volume", 0.0),
        )

    def test_mpris_poll_reads_next_previous_capabilities(self):
        bus = "org.mpris.MediaPlayer2.rustradio"
        monitor = app.MprisMonitor.__new__(app.MprisMonitor)
        monitor.identity_cache = {}

        class Result:
            def __init__(self, value):
                self.value = value

            def unpack(self):
                return (self.value,)

        class Bus:
            def call_sync(self, bus_name, _path, _iface, method, params,
                          _reply_type, _flags, _timeout, _cancellable):
                if method == "ListNames":
                    return Result([bus])
                if method == "Get":
                    return Result("Rust Radio")
                if method == "GetAll":
                    return Result({
                        "PlaybackStatus": "Playing",
                        "Metadata": {
                            "xesam:url": "https://radio.test/stream",
                            "xesam:title": "Station",
                        },
                        "Position": 0,
                        "Volume": 1.0,
                        "CanGoNext": True,
                        "CanGoPrevious": False,
                    })
                raise AssertionError(method)

        monitor.bus = Bus()
        players = monitor.poll()
        self.assertTrue(players[0]["can_next"])
        self.assertFalse(players[0]["can_previous"])
        info = app.Engine._parse_player(players[0])
        self.assertTrue(info["can_next"])
        self.assertFalse(info["can_previous"])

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
        self.assertIsNone(players[0]["volume"])
        methods = [call[1] for call in calls]
        self.assertEqual(methods.count("GetAll"), 1)
        self.assertEqual(methods.count("Get"), 1)


    def test_poll_and_track_info_preserve_known_or_unknown_mpris_volume(self):
        bus = "org.mpris.MediaPlayer2.test"
        monitor = app.MprisMonitor.__new__(app.MprisMonitor)
        monitor.identity_cache = {bus: "Test"}
        monitor.bus = Mock()
        monitor.bus.call_sync.return_value.unpack.return_value = ([bus],)
        metadata = {"xesam:url": "https://radio.test/stream"}
        properties = {"PlaybackStatus": "Playing", "Metadata": metadata, "Position": 0}

        for value, expected in ((0.0, 0.0), (0.35, 0.35), (1.25, 1.25),
                                (None, None), ("invalid", None), (-1.0, None),
                                (float("nan"), None), (float("inf"), None)):
            for fallback in (False, True):
                with self.subTest(value=value, fallback=fallback):
                    def get(_bus, _interface, prop):
                        if prop == "Volume" and value is None:
                            raise OSError("Volume unavailable")
                        return {**properties, "Volume": value}[prop]
                    get_all = Mock(side_effect=OSError("GetAll unavailable")) if fallback else Mock(
                        return_value={**properties, "Volume": value}
                    )
                    with patch.object(monitor, "_get_all", get_all), \
                            patch.object(monitor, "_get", side_effect=get):
                        players = monitor.poll()
                    self.assertEqual(len(players), 1)
                    self.assertEqual(players[0]["volume"], expected)
                    info = app.Engine._parse_player(players[0])
                    self.assertEqual(info["volume"], expected)


class MetadataTests(unittest.TestCase):
    def test_mpris_parse_restores_fooyin_encoded_stream_url(self):
        info = app.Engine._parse_player({
            "bus": "org.mpris.MediaPlayer2.fooyin",
            "suffix": "fooyin", "identity": "Fooyin",
            "status": "Playing", "position_us": 0,
            "meta": {
                "xesam:url": "file:https://i4.streams.ovh:2200/ssl/rockmelo%3Fmp=/stream",
                "xesam:title": "Crash And Burn",
            },
        })
        expected = "https://i4.streams.ovh:2200/ssl/rockmelo?mp=/stream"
        self.assertEqual(info["kind"], "url")
        self.assertEqual(info["source"], expected)
        self.assertEqual(info["key"], f"url:{expected}")

        # Fooyin double-escapes pre-existing percent escapes as well.
        self.assertEqual(
            app.normalize_track_url(
                "file:https://example.com/a%2520b.mp3%3Fx=1&y=%2523z"
            ),
            ("url", "https://example.com/a%20b.mp3?x=1&y=%23z"),
        )
        # A plain http URL is left untouched, including an encoded '?' in its path.
        self.assertEqual(
            app.normalize_track_url("https://example.com/stream%3Fpart"),
            ("url", "https://example.com/stream%3Fpart"),
        )

    def test_direct_cli_normalizes_fooyin_stream_url(self):
        expected = "https://i4.streams.ovh:2200/ssl/rockmelo?mp=/stream"
        for raw in (
            expected,
            "file:https://i4.streams.ovh:2200/ssl/rockmelo%3Fmp=/stream",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(direct.normalize_input(raw), ("url", expected))

    def test_mpris_parse_extracts_track_number(self):
        info = app.Engine._parse_player({
            "bus": "org.mpris.MediaPlayer2.DeaDBeeF",
            "suffix": "deadbeef", "identity": "DeaDBeeF",
            "status": "Playing", "position_us": 1234,
            "meta": {
                "xesam:url": "file:///tmp/album.flac",
                "xesam:title": "Happy Ending",
                "mpris:length": 255026768,
                "xesam:trackNumber": 10,
            },
        })
        self.assertEqual(info["track_number"], 10)
        self.assertEqual(info["kind"], "file")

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

    def test_embedded_renderer_menu_tracks_and_selects_by_udn(self):
        location = "http://192.0.2.50:49494/device.xml"
        entries = (("Player", location), ("Player", location))
        self.tray._rebuild_renderer_menu(
            entries, location, False,
            ("uuid:living", "uuid:bedroom"), "uuid:bedroom",
        )
        living = self.tray._renderer_radio_by_id["udn:uuid:living"]
        bedroom = self.tray._renderer_radio_by_id["udn:uuid:bedroom"]
        self.assertTrue(bedroom.get_active())
        self.assertFalse(living.get_active())
        self.tray._updating = False
        living.activate()
        self.tray.engine.select_renderer.assert_called_once_with(
            location, "uuid:living"
        )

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
            # Long renderer names are truncated to 36 chars in the menu
            # label; the full name stays in the tooltip.
            self.assertEqual(
                [item.get_label() for item in rows],
                [
                    name if len(name) <= 36 else name[:35].rstrip() + "\u2026"
                    for name in expected
                ],
            )
            for item, name in zip(rows, expected):
                if len(name) > 36:
                    self.assertIn(name, item.get_tooltip_text() or "")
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


class UnixSignalTests(unittest.TestCase):
    def test_supports_glib_280_signal_add_full(self):
        callback = Mock()
        fake_add = Mock(return_value=11)
        fake_unix = type("GLibUnix280", (), {"signal_add_full": fake_add})()
        with patch.object(app, "GLibUnix", fake_unix):
            self.assertEqual(app._add_unix_signal(signal.SIGTERM, callback), 11)
        fake_add.assert_called_once_with(
            app.GLib.PRIORITY_DEFAULT, signal.SIGTERM, callback
        )

    def test_prefers_signal_add(self):
        callback = Mock()
        fake_add = Mock(return_value=12)
        fake_add_full = Mock()
        fake_unix = type("GLibUnixNew", (), {
            "signal_add": fake_add,
            "signal_add_full": fake_add_full,
        })()
        with patch.object(app, "GLibUnix", fake_unix):
            self.assertEqual(app._add_unix_signal(signal.SIGINT, callback), 12)
        fake_add.assert_called_once_with(
            app.GLib.PRIORITY_DEFAULT, signal.SIGINT, callback
        )
        fake_add_full.assert_not_called()

    def test_falls_back_to_glib_unix_signal_add(self):
        callback = Mock()
        priority = app.GLib.PRIORITY_DEFAULT
        fake_add = Mock(return_value=13)
        fake_glib = type("GLib280", (), {
            "PRIORITY_DEFAULT": priority,
            "unix_signal_add": fake_add,
        })()
        with patch.object(app, "GLibUnix", object()), \
                patch.object(app, "GLib", fake_glib):
            self.assertEqual(app._add_unix_signal(signal.SIGINT, callback), 13)
        fake_add.assert_called_once_with(priority, signal.SIGINT, callback)

    def test_import_works_when_glibunix_namespace_is_unavailable(self):
        root = Path(__file__).resolve().parent.parent
        script = (
            "import gi\n"
            "original = gi.require_version\n"
            "def require_version(name, version):\n"
            "    if name == 'GLibUnix':\n"
            "        raise ValueError('Namespace GLibUnix not available')\n"
            "    return original(name, version)\n"
            "gi.require_version = require_version\n"
            "import bitperfect_dlna as app\n"
            "assert app.GLibUnix is None\n"
            "print('import-ok')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=root,
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(
            result.returncode, 0, result.stdout + result.stderr
        )
        self.assertIn("import-ok", result.stdout)


class TrayUiTests(unittest.TestCase):
    @staticmethod
    def label_text(item):
        text = getattr(item, "_bitperfect_base_label", None)
        if text is not None:
            return text
        text = item.get_label()
        if text is not None:
            return text
        child = item.get_child()
        if isinstance(child, app.Gtk.Label):
            return child.get_label()
        if isinstance(child, app.Gtk.Box):
            for widget in child.get_children():
                if isinstance(widget, app.Gtk.Label):
                    return widget.get_label()
        return None

    @classmethod
    def setUpClass(cls):
        initialized, _ = app.Gtk.init_check([])
        if not initialized:
            raise unittest.SkipTest("GTK display unavailable")

    def setUp(self):
        # Real menu widgets with isolated tray backends and no running engine.
        patcher = patch.object(app, "_add_unix_signal")
        self.add_unix_signal = patcher.start()
        self.addCleanup(patcher.stop)
        for patcher in (
            patch.object(app, "Engine"),
            patch.object(app, "XApp"),
            patch.object(app.AyatanaAppIndicator3.Indicator, "new"),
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

    def test_tray_registers_sigint_and_sigterm_handlers(self):
        self.assertEqual(
            [(call.args[0], call.args[1]) for call in self.add_unix_signal.call_args_list],
            [
                (signal.SIGINT, self.tray._signal_quit),
                (signal.SIGTERM, self.tray._signal_quit),
            ],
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
        self.assertEqual(self.label_text(self.tray.compact_detail_item), "Track 99")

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

    def test_tray_icon_tracks_engine_state(self):
        self.tray.status_icon = Mock()
        self.tray.xapp_icon = Mock()
        self.tray.indicator.reset_mock()
        self.tray._apply_state(self.state)
        self.tray.indicator.set_icon_full.assert_not_called()
        self.tray.xapp_icon.set_icon_name.assert_not_called()
        self.tray.status_icon.set_from_pixbuf.assert_not_called()

        self.tray._apply_state(replace(self.state, status="Playing on renderer"))
        self.tray.indicator.set_icon_full.assert_called_once_with(
            "bitperfect-dlna-casting-symbolic",
            f"{app.APP_NAME} — casting tray icon",
        )
        self.tray.xapp_icon.set_icon_name.assert_called_once_with(
            "bitperfect-dlna-casting-symbolic"
        )
        self.tray.status_icon.set_from_pixbuf.assert_called_once()

        self.tray.indicator.set_icon_full.reset_mock()
        self.tray.xapp_icon.set_icon_name.reset_mock()
        self.tray._apply_state(replace(
            self.state, status="Playing on renderer", detail="Track 2",
        ))
        self.tray.indicator.set_icon_full.assert_not_called()
        self.tray.xapp_icon.set_icon_name.assert_not_called()

        self.tray._apply_state(replace(
            self.state, status="Bit-perfect paused — VLC", manual_paused=True,
        ))
        self.tray.indicator.set_icon_full.assert_called_once_with(
            "bitperfect-dlna-paused-symbolic",
            f"{app.APP_NAME} — paused tray icon",
        )
        self.tray.xapp_icon.set_icon_name.assert_called_once_with(
            "bitperfect-dlna-paused-symbolic"
        )

        self.tray.indicator.set_icon_full.reset_mock()
        self.tray._apply_state(replace(self.state, status="Cast failed: boom"))
        self.tray.indicator.set_icon_full.assert_called_once_with(
            "bitperfect-dlna-error-symbolic",
            f"{app.APP_NAME} — error tray icon",
        )

    def test_legacy_tray_pixbuf_uses_panel_colour_variant(self):
        light = app._load_tray_pixbuf("casting", dark_panel=False)
        dark = app._load_tray_pixbuf("casting", dark_panel=True)
        self.assertIsNotNone(light)
        self.assertIsNotNone(dark)
        self.assertEqual((light.get_width(), light.get_height()), (24, 24))
        self.assertEqual((dark.get_width(), dark.get_height()), (24, 24))
        self.assertNotEqual(light.get_pixels(), dark.get_pixels())

    def test_playback_controls_are_hidden_when_unavailable(self):
        self.tray._apply_state(self.state)
        for item in (
            *self.tray._pause_items, *self.tray._prev_items,
            *self.tray._next_items, *self.tray._stop_items,
        ):
            self.assertFalse(item.get_visible())
            self.assertFalse(item.get_sensitive())
        self.assertTrue(self.tray.controls_separator.get_visible())
        self.assertFalse(self.tray.post_controls_separator.get_visible())
        self.assertFalse(self.tray.compact_controls_separator.get_visible())

        # Tray backends may call show_all() again when attaching/remapping
        # menus. State-managed rows must remain hidden through that pass.
        self.tray.menu.show_all()
        self.tray.control_menu.show_all()
        self.assertFalse(self.tray.pause_item.get_visible())
        self.assertFalse(self.tray.stop_item.get_visible())
        self.assertFalse(self.tray.compact_pause_item.get_visible())
        self.assertTrue(self.tray.controls_separator.get_visible())
        self.assertFalse(self.tray.compact_controls_separator.get_visible())

        playing = replace(
            self.state, manual_active=True, manual_playing=True,
            manual_has_prev=True, manual_has_next=False,
        )
        self.tray._apply_state(playing)
        self.assertTrue(self.tray.pause_item.get_visible())
        self.assertTrue(self.tray.prev_item.get_visible())
        self.assertFalse(self.tray.next_item.get_visible())
        self.assertTrue(self.tray.stop_item.get_visible())
        self.assertTrue(self.tray.controls_separator.get_visible())
        self.assertTrue(self.tray.post_controls_separator.get_visible())
        self.assertTrue(self.tray.compact_controls_separator.get_visible())
        self.tray.menu.show_all()
        self.tray.control_menu.show_all()
        self.assertTrue(self.tray.pause_item.get_visible())
        self.assertFalse(self.tray.next_item.get_visible())

        self.tray._apply_state(self.state)
        self.assertFalse(self.tray.pause_item.get_visible())
        self.assertFalse(self.tray.stop_item.get_visible())
        self.assertTrue(self.tray.controls_separator.get_visible())

    def test_cast_controls_visible_for_active_nonmanual_cast(self):
        cast_state = replace(
            self.state, cast_active=True, cast_paused=True,
            cast_has_prev=True, cast_has_next=False,
        )
        self.tray._apply_state(cast_state)
        for item in (
            *self.tray._pause_items, *self.tray._prev_items,
            *self.tray._stop_items,
        ):
            self.assertTrue(item.get_visible())
            self.assertTrue(item.get_sensitive())
        for item in self.tray._next_items:
            self.assertFalse(item.get_visible())
        for item in self.tray._pause_items:
            self.assertEqual(self.label_text(item), "Resume")
        self.assertTrue(self.tray.controls_separator.get_visible())
        self.assertTrue(self.tray.compact_controls_separator.get_visible())
        self.tray.prev_item.activate()
        self.tray.engine.cast_previous.assert_called_once_with()

        self.tray._apply_state(replace(
            cast_state, cast_paused=False,
            cast_has_prev=False, cast_has_next=True,
        ))
        self.assertEqual(self.label_text(self.tray.pause_item), "Pause")
        self.assertFalse(self.tray.prev_item.get_visible())
        self.assertTrue(self.tray.next_item.get_visible())

        self.tray._on_toggle_pause()
        self.tray.engine.toggle_cast_pause.assert_called_once_with()
        self.tray.next_item.activate()
        self.tray.engine.cast_next.assert_called_once_with()
        self.tray.stop_item.activate()
        self.tray.engine.stop_cast.assert_called_once_with()

        # After Stop cast, controls give way to a Start cast button.
        stopped_state = replace(
            self.state, cast_active=False, cast_restart_available=True,
        )
        self.tray._apply_state(stopped_state)
        for item in self.tray._start_items:
            self.assertTrue(item.get_visible())
            self.assertTrue(item.get_sensitive())
        for item in (*self.tray._pause_items, *self.tray._stop_items):
            self.assertFalse(item.get_visible())
        self.assertTrue(self.tray.controls_separator.get_visible())
        self.assertTrue(self.tray.compact_controls_separator.get_visible())
        self.tray.start_item.activate()
        self.tray.engine.start_cast.assert_called_once_with()

        self.tray._apply_state(self.state)
        self.assertFalse(self.tray.pause_item.get_visible())
        self.assertFalse(self.tray.stop_item.get_visible())
        self.assertTrue(self.tray.controls_separator.get_visible())

    def test_long_menu_labels_are_truncated_with_full_tooltips(self):
        detail = "John Holden - Art and Craft [EZZ] — House of Prog"
        renderer_name = "Bitperfect Player (SHIELD Android TV)"
        self.tray._apply_state(replace(
            self.state,
            detail=detail,
            renderer=renderer_name,
            renderer_location="http://renderer.test/device.xml",
        ))
        detail_label = self.label_text(self.tray.detail_item)
        self.assertTrue(detail_label.endswith("…"))
        self.assertTrue(detail_label.startswith("John Holden"))
        self.assertLessEqual(len(detail_label), 36)
        self.assertEqual(self.tray.detail_item.get_tooltip_text(), detail)
        renderer_label = self.label_text(self.tray.renderer_item)
        self.assertTrue(renderer_label.endswith("…"))
        self.assertLessEqual(len(renderer_label), 36)
        self.assertEqual(
            self.tray.renderer_item.get_tooltip_text(),
            f"{renderer_name}\nhttp://renderer.test/device.xml",
        )

    def test_menu_icons_avoid_appindicator_image_column_overlap(self):
        if self.tray._wayland_backend:
            self.assertNotIsInstance(self.tray.detail_item, app.Gtk.ImageMenuItem)
            self.assertTrue(self.tray.detail_item._bitperfect_text_icon)
            self.assertTrue(self.tray.detail_item.get_label().startswith("♫\u2003"))
            self.assertTrue(self.tray.settings_menu_item.get_label().startswith("⚙\u2003"))
            # Submenu items must stay native so the StatusNotifier/DBusMenu
            # host receives real child menus instead of leaf click actions.
            self.assertIsNotNone(self.tray.cast_menu_item.get_submenu())
            self.assertIsNotNone(self.tray.settings_menu_item.get_submenu())
        else:
            image = self.tray.detail_item.get_image()
            icon_name, _size = image.get_icon_name()
            self.assertEqual(icon_name, "audio-x-generic-symbolic")
            context = image.get_style_context()
            self.assertTrue(context.has_class("bitperfect-menu-icon"))
            color = context.get_color(app.Gtk.StateFlags.NORMAL)
            self.assertGreater(color.red, 0.9)
            self.assertGreater(color.green, 0.95)
            self.assertEqual(color.blue, 1.0)

    def test_log_file_controls_in_settings_menu(self):
        settings_menu = app._get_menu_submenu(self.tray.settings_menu_item)
        self.assertIn(self.tray.log_menu_item, settings_menu.get_children())
        log_menu = app._get_menu_submenu(self.tray.log_menu_item)
        self.assertIsNotNone(log_menu)
        children = log_menu.get_children()
        self.assertIn(self.tray.log_file_item, children)
        self.assertIn(self.tray.clear_log_item, children)
        self.assertEqual(self.label_text(self.tray.log_file_item), "Enable log file")
        self.assertEqual(self.label_text(self.tray.clear_log_item), "Clear log file")
        self.assertTrue(self.tray.log_file_item.get_active())

        self.tray.log_file_item.set_active(False)
        self.tray.engine.set_log_file_enabled.assert_called_once_with(False)
        self.tray.engine.set_log_file_enabled.reset_mock()
        self.tray._apply_state(replace(self.state, log_file_enabled=False))
        self.assertFalse(self.tray.log_file_item.get_active())
        self.tray.log_file_item.set_active(True)
        self.tray.engine.set_log_file_enabled.assert_called_once_with(True)

        with patch.object(app, "clear_log_files", return_value=True) as clear_log:
            self.tray.clear_log_item.activate()
        clear_log.assert_called_once_with()

        dialog = Mock()
        with patch.object(app, "clear_log_files", return_value=False), \
                patch.object(app.Gtk, "MessageDialog", return_value=dialog):
            self.tray.clear_log_item.activate()
        dialog.run.assert_called_once_with()
        dialog.destroy.assert_called_once_with()

    def test_no_renderer_status_is_not_cropped(self):
        status = "Renderer not found — retrying…"
        self.tray._apply_state(replace(
            self.state,
            renderer="No renderer", renderer_location="", renderers=(),
            searching=False, status=status, detail="",
        ))
        self.assertEqual(self.label_text(self.tray.status_item), status)
        self.assertEqual(self.label_text(self.tray.compact_status_item), status)
        self.assertEqual(self.label_text(self.tray.renderer_item), "Renderer")
        placeholder = self.tray.renderer_menu.get_children()[0]
        self.assertEqual(self.label_text(placeholder), "No DLNA devices found")

    def test_audio_properties_row_and_clean_auto_stop_item(self):
        self.tray._apply_state(replace(
            self.state, detail="Track — Artist", audio_properties="FLAC · 44.1 kHz · 16-bit · 956 kbps",
        ))
        expected = "FLAC · 44.1 kHz · 16-bit · 956 kbps"
        visible = (
            "FLAC · 44.1 kHz · 16-bit · 956 kb…"
            if self.tray._wayland_backend else expected
        )
        self.assertEqual(self.label_text(self.tray.properties_item), visible)
        self.assertEqual(self.label_text(self.tray.compact_properties_item), visible)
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
        settings_menu = app._get_menu_submenu(self.tray.settings_menu_item)
        discovery_menu = app._get_menu_submenu(self.tray.discovery_menu_item)
        delay_menu = app._get_menu_submenu(self.tray.startup_delay_item)
        self.assertIsNotNone(discovery_menu)
        self.assertIsNotNone(delay_menu)
        self.assertIn(self.tray.startup_delay_items[5.0], delay_menu.get_children())
        with patch.object(self.tray.renderer_menu, "get_mapped", return_value=True), \
                patch.object(self.tray.renderer_menu, "popdown") as renderer_popdown, \
                patch.object(settings_menu, "get_mapped", return_value=True), \
                patch.object(settings_menu, "popdown") as settings_popdown, \
                patch.object(discovery_menu, "get_mapped", return_value=True), \
                patch.object(discovery_menu, "popdown") as discovery_popdown, \
                patch.object(delay_menu, "get_mapped", return_value=True), \
                patch.object(delay_menu, "popdown") as delay_popdown:
            self.tray._close_submenus(self.tray.menu)
        renderer_popdown.assert_called_once()
        settings_popdown.assert_called_once()
        discovery_popdown.assert_called_once()
        delay_popdown.assert_called_once()

    def test_no_tray_icon_selector_is_exposed(self):
        settings_menu = app._get_menu_submenu(self.tray.settings_menu_item)
        labels = []

        def collect(menu):
            for item in menu.get_children():
                labels.append(self.label_text(item))
                submenu = app._get_menu_submenu(item)
                if submenu is not None:
                    collect(submenu)

        collect(settings_menu)
        self.assertNotIn("Tray icon", labels)
        self.assertFalse(hasattr(self.tray, "tray_icon_items"))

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
            # The AppIndicator fallback may refresh the menu after the
            # constructor installs it; repeated installation is harmless.
            tray.indicator.set_menu.assert_called_with(tray.menu)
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
        self.assertEqual(self.label_text(self.tray.cast_folder_item), "Cast audio folder…")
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
