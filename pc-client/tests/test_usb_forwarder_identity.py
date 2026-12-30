"""Exercise USB reconnects without opening a listener or contacting an iPhone."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import trollvnc_plus as usb
except ModuleNotFoundError as exc:
    if exc.name not in ("PySide6", "requests"):
        raise
    raise unittest.SkipTest("USB client dependencies are unavailable") from exc


class USBForwarderIdentityTests(unittest.TestCase):
    def setUp(self):
        self.other = {"udid": "other-phone", "device_id": 8}
        self.target = {"udid": "selected-phone", "device_id": 11}
        self.client = Mock()
        self.remote = Mock()
        self.log = self.enterContext(patch.object(usb, "diag"))
        self.enterContext(patch.object(usb, "diag_exception"))
        self.dial = self.enterContext(patch.object(
            usb, "usbmux_connect_device", side_effect=[ConnectionRefusedError(), self.remote]
        ))

    def reconnect(self, udid, devices):
        with patch.object(usb.socket, "socket"), patch.object(usb.USBPortForwarder, "_accept_loop", lambda self: None):
            forwarder = usb.USBPortForwarder(7, 5910, udid=udid)
        self.addCleanup(forwarder.close)
        with patch.object(usb, "usbmux_list_usb_devices", return_value=devices), patch.object(forwarder, "_pipe"):
            forwarder._handle_client(self.client)
        self.client.close.assert_called_once()
        return forwarder.device_id

    def test_replug_prefers_matching_udid_after_id_change(self):
        self.assertEqual(self.reconnect(self.target["udid"], [self.other, self.target]), 11)
        self.assertEqual(self.dial.call_args_list, [call(7, 5910), call(11, 5910)])
        self.remote.close.assert_called_once()

    def test_missing_target_never_routes_to_another_phone(self):
        self.assertEqual(self.reconnect(self.target["udid"], [self.other]), 7)
        self.dial.assert_called_once_with(7, 5910)
        events = {entry.args[0]: entry.kwargs for entry in self.log.call_args_list}
        self.assertTrue(events["usb.forwarder.client.no_device"]["target_missing"])
        self.assertNotIn(self.target["udid"], repr(events))

    def test_unbound_client_preserves_first_phone_fallback(self):
        self.assertEqual(self.reconnect(None, [self.other, self.target]), 8)
        self.assertEqual(self.dial.call_args_list, [call(7, 5910), call(8, 5910)])


if __name__ == "__main__":
    unittest.main()
