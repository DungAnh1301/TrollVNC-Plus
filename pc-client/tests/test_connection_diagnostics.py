"""Temporary diagnostic regression checks; no sockets or iOS devices are used."""

import json
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from PySide6.QtWidgets import QApplication
except ImportError as exc:
    raise unittest.SkipTest("PySide6 is required for the connection diagnostic checks") from exc

import h264_stream_client as h264_module
import native_vnc_widget as viewport_module


class _ChunkStream:
    def __init__(self, chunks):
        self.chunks = iter(chunks)

    def recv(self, _size):
        return next(self.chunks, b"")


class _ChunkSocket:
    def __init__(self, chunks):
        self.chunks = iter(chunks)

    def recv_into(self, target):
        chunk = next(self.chunks, b"")
        target[:len(chunk)] = chunk
        return len(chunk)


class ConnectionDiagnosticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.events = []
        self.patches = []
        for module in (h264_module, viewport_module):
            self.patches.append(patch.object(module, "diag", self._record))
            self.patches.append(patch.object(module, "diag_exception", self._record_exception))
        for item in self.patches:
            item.start()
        self.addCleanup(self._stop_patches)
        self.callbacks = dict(
            on_frame_cb=lambda: None, on_resize_cb=lambda *_: None,
            on_connected_cb=lambda *_: None, on_disconnected_cb=lambda *_: None,
        )

    def _stop_patches(self):
        for item in reversed(self.patches):
            item.stop()

    def _record(self, event, **fields):
        self.events.append((event, fields))

    def _record_exception(self, event, exc=None, **fields):
        self.events.append((event, dict(fields, exception_type=type(exc).__name__)))

    def _event(self, name):
        return next(fields for event, fields in self.events if event == name)

    def test_h264_short_reads_report_partial_progress_and_eof(self):
        progress = []
        result = h264_module._recv_exact_stream(
            _ChunkStream([b"a", b"bc", b"d"]), 4,
            lambda got, expected: progress.append((got, expected)),
        )
        self.assertEqual(result, b"abcd")
        self.assertEqual(progress, [(0, 4), (1, 4), (3, 4), (4, 4)])
        progress.clear()
        with self.assertRaises(ConnectionError):
            h264_module._recv_exact_stream(
                _ChunkStream([b"ab"]), 5,
                lambda got, expected: progress.append((got, expected)),
            )
        self.assertEqual(progress[-1], (2, 5))

    def test_rfb_short_reads_report_partial_progress_and_eof(self):
        progress = []
        result = viewport_module._recv_exact(
            _ChunkSocket([b"a", b"bcd"]), 4,
            lambda got, expected: progress.append((got, expected)),
        )
        self.assertEqual(result, b"abcd")
        self.assertEqual(progress, [(0, 4), (1, 4), (4, 4)])
        progress.clear()
        with self.assertRaises(ConnectionError):
            viewport_module._recv_exact(
                _ChunkSocket([b"ab"]), 5,
                lambda got, expected: progress.append((got, expected)),
            )
        self.assertEqual(progress[-1], (2, 5))

    def test_input_send_failure_unblocks_idle_video_and_disconnects_once(self):
        disconnected = Mock()
        self.callbacks['on_disconnected_cb'] = disconnected
        client = h264_module.H264StreamClient(**self.callbacks)
        reading, shutdown, ready = threading.Event(), threading.Event(), threading.Event()
        video, sender = Mock(), Mock()

        def read(_n):
            reading.set()
            shutdown.wait(3)
            return b''

        video.recv.side_effect = read
        video.shutdown.side_effect = lambda *_: shutdown.set()

        def send(_data):
            if ready.is_set():
                raise ConnectionAbortedError(10053, 'synthetic send failure')
            ready.set()

        sender.sendall.side_effect = send
        with patch.object(client, '_open_socket', side_effect=lambda *args: sender if args[-1] == 'input' else video), \
                patch.object(h264_module, 'av', Mock()):
            try:
                client.start('127.0.0.1')
                self.assertTrue(ready.wait(2))
                self.assertTrue(reading.wait(2))
                self.assertTrue(client.connected)  # No frames on a quiet screen.
                client.send_pointer(1, 0, 0)
                self.assertTrue(shutdown.wait(2))
                client._vid_thread.join(2)
                client._in_thread.join(2)
                self.assertFalse(client._vid_thread.is_alive())
                self.assertFalse(client._in_thread.is_alive())
                self.assertFalse(client.connected)
                self.assertIsNone(client._in_sock)
                self.assertIsNone(client._vid_sock)
                disconnected.assert_called_once()
                self.assertEqual(self._event('h264.input_exception')['stage'], 'socket_send')
                self.assertEqual(self._event('h264.disconnected_callback')['reason_code'], 'input_channel_failed')
            finally:
                client.stop()
                shutdown.set()

    def test_late_input_and_video_open_cannot_replace_or_stop_new_session(self):
        disconnected = Mock()
        self.callbacks['on_disconnected_cb'] = disconnected
        client = h264_module.H264StreamClient(**self.callbacks)
        pending = {channel: threading.Event() for channel in ('input', 'video')}
        old = {channel: Mock() for channel in pending}
        release, running, sent, shutdown = (threading.Event() for _ in range(4))
        video, sender = Mock(), Mock()

        def open_socket(host, *args):
            channel = args[-1]
            if host == 'old':
                pending[channel].set()
                release.wait(4)
                return old[channel]
            return sender if channel == 'input' else video

        def read(_n):
            running.set()
            shutdown.wait(4)
            return b''

        video.recv.side_effect = read
        video.shutdown.side_effect = lambda *_: shutdown.set()
        sender.sendall.side_effect = lambda *_: sent.set()
        with patch.object(client, '_open_socket', side_effect=open_socket), \
                patch.object(h264_module, 'av', Mock()):
            try:
                client.start('old')
                self.assertTrue(all(event.wait(2) for event in pending.values()))
                previous_threads = (client._vid_thread, client._in_thread)
                client.start('new')
                self.assertTrue(running.wait(2))
                self.assertTrue(sent.wait(2))
                release.set()
                for thread in previous_threads:
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
                for sock in old.values():
                    sock.close.assert_called_once()
                    sock.sendall.assert_not_called()
                self.assertIs(client._vid_sock, video)
                self.assertIs(client._in_sock, sender)
                self.assertTrue(client.connected)
                disconnected.assert_not_called()
            finally:
                release.set()
                client.stop()
                shutdown.set()
                client._vid_thread.join(2)
                client._in_thread.join(2)

    def test_usb_retry_never_substitutes_a_different_phone(self):
        client = h264_module.H264StreamClient(**self.callbacks)
        with patch.object(h264_module, 'usbmux_list_usb_devices', return_value=[{'udid': 'other', 'device_id': 12}]), \
                patch.object(h264_module, 'usbmux_connect_device', side_effect=ConnectionRefusedError()) as dial:
            with self.assertRaises(ConnectionRefusedError):
                client._open_socket('127.0.0.1', 5911, True, 7, 'locked-phone')
            dial.assert_called_once_with(7, 5911, timeout=4.0)
            self._event('h264.usb_target_missing')

    def test_failed_fallback_releases_connection_and_records_failure(self):
        viewport = viewport_module.NativeVNCViewport()
        self.addCleanup(viewport.close)
        viewport._diag_session_id = "viewport-test"
        viewport._h264_falling_back = True
        viewport._is_h264_active = False
        viewport._client = viewport._vnc_client
        viewport._on_vnc_disc("synthetic VNC failure")
        self.assertFalse(viewport._h264_falling_back)
        self.assertFalse(viewport.is_connected())
        snapshot = viewport.diagnostic_snapshot()
        self.assertFalse(snapshot["underlying_connected"])
        self.assertFalse(snapshot["fallback_reports_connected_without_socket"])
        self.assertTrue(snapshot["fallback_failed_seen"])
        self.assertFalse(snapshot["connected_result"])
        self._event("viewport.fallback_failed_latch_cleared")
        json.dumps(snapshot)

    def test_input_counts_do_not_log_keys_coordinates_or_payloads(self):
        secret_keysym = 0x1234ABCD
        for cls in (h264_module.H264StreamClient, viewport_module.NativeRFBClient):
            client = cls(**self.callbacks)
            client._fb_w = client._fb_h = 2000
            before = len(self.events)
            for _ in range(12):
                client.send_key(secret_keysym, True)
                client.send_key(secret_keysym, False)
                client.send_pointer(1, 1234, 1567)
            self.assertEqual(len(self.events), before, "input activity must not write a log per event")
            snapshot = client.diagnostic_snapshot()
            self.assertEqual(snapshot["input_events_key"], 24)
            self.assertEqual(snapshot["input_events_pointer"], 12)
            serialized = json.dumps(snapshot)
            self.assertNotIn(str(secret_keysym), serialized)
            self.assertNotIn("1234", serialized)
            self.assertNotIn("1567", serialized)
            self.assertNotIn("payload", snapshot)

    def test_snapshot_failure_is_isolated_from_connection_decisions(self):
        viewport = viewport_module.NativeVNCViewport()
        self.addCleanup(viewport.close)
        broken_timer = Mock()
        broken_timer.isActive.side_effect = RuntimeError("synthetic deleted timer")
        with patch.object(viewport, "_h264_watchdog", broken_timer):
            snapshot = viewport.diagnostic_snapshot()
        self.assertEqual(snapshot["snapshot_error_type"], "RuntimeError")
        self.assertFalse(viewport.is_connected())
        self._event("viewport.snapshot_failed")


if __name__ == "__main__":
    unittest.main()
