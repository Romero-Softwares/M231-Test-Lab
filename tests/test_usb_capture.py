import io
import json
import unittest
from unittest.mock import patch

from usb_machine_emulator.capture import CaptureDriver
from usb_machine_emulator.driver_transport import DriverStatus, VirtualUsbDriver


class UsbCaptureTests(unittest.TestCase):
    def test_capture_refuses_to_reuse_an_active_usb_session(self):
        driver = CaptureDriver(io.StringIO())
        busy = DriverStatus(3, True, 37, 0)
        with patch.object(driver, "status_info", return_value=busy):
            with patch.object(VirtualUsbDriver, "plug_in") as connect:
                with self.assertRaisesRegex(RuntimeError, "em uso"):
                    driver.plug_in()
                connect.assert_not_called()

    def test_queued_frame_is_distinct_from_host_data(self):
        stream = io.StringIO()
        driver = CaptureDriver(stream)
        frame = b"\x7f" + b"\x80" * 35 + b"\r"
        with patch.object(VirtualUsbDriver, "push_machine_bytes") as push:
            driver.push_machine_bytes(frame)
            push.assert_called_once_with(frame)
        with patch.object(VirtualUsbDriver, "pull_host_bytes", side_effect=[b"", b"H\xff"]):
            self.assertEqual(driver.pull_host_bytes(), b"")
            self.assertEqual(driver.pull_host_bytes(), b"H\xff")
        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(
            [(item["event"], item["hex"]) for item in events],
            [("queued", frame.hex()), ("host", "48ff")],
        )

    def test_failed_push_is_not_reported_as_queued(self):
        stream = io.StringIO()
        driver = CaptureDriver(stream)
        with patch.object(VirtualUsbDriver, "push_machine_bytes", side_effect=OSError):
            with self.assertRaises(OSError):
                driver.push_machine_bytes(b"frame")
        self.assertEqual(stream.getvalue(), "")
