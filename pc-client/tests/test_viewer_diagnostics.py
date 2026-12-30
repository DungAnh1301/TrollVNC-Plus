"""Offline Qt integration checks; no USB, HTTP or desktop interaction."""
import importlib.util
import os
from pathlib import Path
import sys
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
HAS_QT = bool(importlib.util.find_spec("PySide6")) and bool(importlib.util.find_spec("requests"))
if HAS_QT:
    import fakeremote_viewer as viewer_module
    from PySide6.QtWidgets import QApplication


@unittest.skipUnless(HAS_QT, "PySide6 and requests are required")
class ViewerDiagnosticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.events = []
        self.patches = [
            mock.patch.object(viewer_module, "DIAGNOSTICS_ACTIVE", True),
            mock.patch.object(viewer_module, "diag", side_effect=lambda event, **fields: self.events.append((event, fields))),
            mock.patch.object(viewer_module.FakeRemoteViewer, "scan_devices", lambda self: None),
            mock.patch.object(viewer_module.FakeRemoteViewer, "_load_config", lambda self: None),
            mock.patch.object(viewer_module.FakeRemoteViewer, "_remember_window_geometry", lambda self: None),
            mock.patch.object(viewer_module.FakeRemoteViewer, "_register_global_hotkeys", lambda self: None),
            mock.patch.object(viewer_module.FakeRemoteViewer, "_unregister_global_hotkeys", lambda self: None),
        ]
        for patch in self.patches:
            patch.start()
        self.window = viewer_module.FakeRemoteViewer()

    def tearDown(self):
        self.window.close()
        for patch in reversed(self.patches):
            patch.stop()

    def _lock_phone(self):
        phone = {"mode": "usb", "device_id": 7, "udid": "test-phone-private-id", "ip": "127.0.0.1",
                 "key": "usb:test-phone-private-id", "label": "Test iPhone", "media": True, "vnc": True}
        self.window.dev_combo.addItem(phone["label"], phone)
        self.window._locked_device = phone
        return phone

    def _poll(self, devices):
        with mock.patch.object(viewer_module, "usbmux_list_usb_devices", return_value=devices):
            self.window._check_auto_reconnect()
            deadline = time.monotonic() + 2
            while self.window._reconnect_probe_id and time.monotonic() < deadline:
                self.application.processEvents()
                time.sleep(0.002)
            self.assertIsNone(self.window._reconnect_probe_id)

    def test_failed_fallback_triggers_reconnect_even_with_same_id(self):
        phone = self._lock_phone()
        self.window.viewport._h264_falling_back = True
        self.window.viewport._on_vnc_disc("simulated transient failure")
        with (
            mock.patch.object(viewer_module, "usbmux_connect_device") as dial,
            mock.patch.object(self.window, "_connect_selected_device") as connect,
        ):
            self._poll([phone])
        dial.assert_called_once_with(7, 5901, timeout=1.2)
        connect.assert_called_once()
        applied = [f for event, f in self.events if event == "reconnect.applying"][-1]
        self.assertTrue(applied["viewport"]["fallback_failed_seen"])
        self.assertNotIn(phone["udid"], repr(applied))

    def test_empty_scan_then_replug_restores_dropdown_and_opens_h264_on_new_id(self):
        phone = self._lock_phone()
        self.window._on_scan_done([])
        self.assertIsNone(self.window.current_device())
        with (
            mock.patch.object(viewer_module, "usbmux_connect_device") as dial,
            mock.patch.object(viewer_module, "USBPortForwarder") as forwarder,
            mock.patch.object(viewer_module, "_diagnostic_get") as get,
            mock.patch.object(self.window.viewport, "connect_to") as connect,
        ):
            get.return_value.status_code = 200
            get.return_value.json.return_value = {"h264": True}
            forwarder.return_value.local_port = 51001
            self._poll([{"device_id": 8, "udid": "other"}, dict(phone, device_id=11)])
        dial.assert_called_once_with(11, 5901, timeout=1.2)
        self.assertEqual(self.window.dev_combo.count(), 1)
        self.assertEqual(self.window.current_device(), dict(phone, device_id=11))
        connect.assert_called_once()
        self.assertTrue(connect.call_args.kwargs["use_h264"])
        self.assertEqual(connect.call_args.kwargs["usb_device_id"], 11)
        self.assertEqual(connect.call_args.kwargs["usb_udid"], phone["udid"])

    def test_transient_usb_gap_keeps_video_but_persistent_loss_resets_once(self):
        phone = self._lock_phone()
        viewport = self.window.viewport
        viewport._vnc_client._sock = mock.Mock()
        with (
            mock.patch.object(viewport, "disconnect_vnc", wraps=viewport.disconnect_vnc) as stop,
            mock.patch.object(viewer_module, "usbmux_connect_device") as dial,
            mock.patch.object(self.window, "_connect_selected_device") as connect,
        ):
            self._poll([])
            self._poll([phone])
            self._poll([])
            stop.assert_not_called()
            self.assertTrue(viewport.is_connected())
            self._poll([{"udid": "other", "device_id": 8}])
            self._poll([])
            stop.assert_called_once()
            dial.assert_not_called()
            self.assertFalse(viewport.is_connected())
            self.assertIsNone(self.window.current_device())
            self.assertEqual(self.window._locked_device, phone)
            self._poll([phone])
            connect.assert_called_once()
            self.assertEqual(self.window.current_device(), phone)

    def test_scan_cannot_select_another_phone_or_apply_old_probe(self):
        phone = self._lock_phone()
        other = dict(phone, key="usb:other", udid="other", device_id=8)
        self.window._on_scan_done([other])
        self.assertIsNone(self.window.current_device())
        self.window._reconnect_probe_id = "pending"
        with mock.patch.object(self.window, "_connect_selected_device") as connect:
            self.window._on_reconnect_checked("expired", "ready", dict(phone, device_id=11))
            self.assertEqual(self.window._reconnect_probe_id, "pending")
            self.window._on_reconnect_checked("pending", "ready", other)
            connect.assert_not_called()
        self.assertEqual(self.window._locked_device, phone)
        self.assertIsNone(self.window.current_device())

    def test_heartbeat_reports_blocking_stages_without_consuming_frame_statistics(self):
        self.window.viewport._vnc_client._stat_frames = 7
        self.window._diagnostic_tick()
        snapshot = [fields for event, fields in self.events if event == "viewer.snapshot"][-1]
        self.assertIn("rfb", snapshot["viewport"])
        self.assertIn("ui_tick_gap_ms", snapshot)
        self.assertEqual(self.window.viewport._vnc_client._stat_frames, 7)

    def test_release_keeps_automatic_updates_without_diagnostic_ui_or_heartbeat(self):
        with (
            mock.patch.object(viewer_module, "DIAGNOSTICS_ACTIVE", False),
            mock.patch.object(viewer_module, "DIAGNOSTIC_BUILD", False),
            mock.patch.object(viewer_module, "AutoUpdateWorker") as updater,
            mock.patch.object(viewer_module, "_diagnostic_get", side_effect=AssertionError("unexpected network")),
        ):
            window = viewer_module.FakeRemoteViewer()
            try:
                dialog = viewer_module.SetupDialog(window)
                tabs = dialog.findChild(viewer_module.QTabWidget)
                self.assertNotIn("Chẩn đoán kết nối", [tabs.tabText(i) for i in range(tabs.count())])
                self.assertFalse(window._diagnostic_timer.isActive())
                self.assertTrue(dialog.auto_update_chk.isChecked())
                dialog.close()
                with mock.patch.object(sys, "frozen", True, create=True):
                    window.start_auto_update()
                updater.return_value.start.assert_called_once()
            finally:
                window.close()

    def test_diagnostic_tab_opens_without_contacting_an_unavailable_phone(self):
        with mock.patch.object(viewer_module, "_diagnostic_get", side_effect=AssertionError("unexpected network")):
            dialog = viewer_module.SetupDialog(self.window)
            tabs = dialog.findChild(viewer_module.QTabWidget)
            index = next(i for i in range(tabs.count()) if tabs.tabText(i) == "Chẩn đoán kết nối")
            tabs.setCurrentIndex(index)
            buttons = {button.text() for button in tabs.currentWidget().findChildren(viewer_module.QPushButton)}
            self.assertIn("Xuất log chẩn đoán (.zip)", buttons)
            self.assertIn("Đánh dấu: vừa đổi VPN", buttons)
            dialog.close()

    def test_http_metadata_failure_does_not_replace_original_transport_error(self):
        original = RuntimeError("original transport failure")
        with mock.patch.object(viewer_module, "diag_exception") as log_error:
            with self.assertRaises(RuntimeError) as caught:
                viewer_module._diagnostic_http_call(mock.Mock(side_effect=original), "GET",
                                                  "http://127.0.0.1:999999/api/ping")
        self.assertIs(caught.exception, original)
        self.assertEqual(log_error.call_args.args[0], "http.failed")
        self.assertEqual(log_error.call_args.kwargs["endpoint_metadata_error"], "ValueError")

    def test_http_trace_preserves_result_and_never_copies_request_payload(self):
        response = mock.Mock(status_code=200)
        call = mock.Mock(return_value=response)
        result = viewer_module._diagnostic_http_call(
            call, "POST", "http://127.0.0.1:12345/api/clipboard?token=private",
            data=b"private clipboard", headers={"Authorization": "private token"}, timeout=0.35,
        )
        self.assertIs(result, response)
        self.assertEqual(call.call_args.kwargs["data"], b"private clipboard")
        logged = repr(self.events)
        self.assertNotIn("private clipboard", logged)
        self.assertNotIn("private token", logged)
        self.assertNotIn("token=private", logged)
        self.assertTrue(any(event == "http.response" for event, _ in self.events))


if __name__ == "__main__":
    unittest.main()
