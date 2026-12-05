import unittest

from app.dualsense_calibration import (
    CalibrationError, DualSenseCalibration, ProtocolMismatch,
    UnsafeState, UnsupportedController,
)


class FakeUsb:
    idVendor = 0x054C
    idProduct = 0x0CE6

    def __init__(self):
        self.calls = []
        self.response = bytes((0x83, 1, 1, 1, 0xFF))
        self.nvs_status = 0x03030201

    def ctrl_transfer(self, request_type, request, value, index, data, timeout=None):
        self.calls.append((request_type, request, value, index, data))
        if request == 0x01:
            report_id = value & 0xFF
            if report_id == 0x81:
                return bytes((0x81,)) + self.nvs_status.to_bytes(4, "big") + bytes(60)
            return self.response
        if isinstance(data, bytes) and data[:3] == bytes((0x80, 3, 2)):
            self.nvs_status = 0x03030200
        elif isinstance(data, bytes) and data[:3] == bytes((0x80, 3, 1)):
            self.nvs_status = 0x03030201
        elif isinstance(data, bytes) and data[:3] == bytes((0x82, 2, 1)):
            self.response = bytes((0x83, 1, data[3], 1, 2))
        return len(data) if isinstance(data, bytes) else 0


class CalibrationProtocolTests(unittest.TestCase):
    def setUp(self):
        self.usb = FakeUsb()
        self.session = DualSenseCalibration(self.usb)

    def test_rejects_edge(self):
        edge = FakeUsb()
        edge.idProduct = 0x0DF2
        with self.assertRaises(UnsupportedController):
            DualSenseCalibration(edge)

    def test_persistent_unlock_requires_confirmation(self):
        with self.assertRaises(UnsafeState):
            self.session.unlock_persistent()
        self.assertEqual(self.usb.calls, [])

    def test_begin_centre_checks_controller_echo(self):
        result = self.session.start("centre")
        self.assertEqual(result.target, "centre")
        self.assertTrue(result.ready)
        self.assertEqual(self.usb.calls[0][2], 0x382)
        self.assertEqual(self.usb.calls[0][4], bytes((0x82, 1, 1, 1)))

    def test_wrong_echo_aborts(self):
        self.usb.response = bytes((0x83, 1, 2, 1, 0xFF))
        with self.assertRaises(ProtocolMismatch):
            self.session.start("centre")

    def test_sample_requires_active_centre_calibration(self):
        with self.assertRaises(UnsafeState):
            self.session.sample()

    def test_finish_requires_active_calibration(self):
        with self.assertRaises(UnsafeState):
            self.session.finish()

    def test_sample_and_finish_sequence(self):
        self.session.start("centre")
        self.session.sample()
        self.session.finish()
        calibration_writes = [
            call[4] for call in self.usb.calls
            if call[1] == 0x09 and isinstance(call[4], bytes) and call[4][0] == 0x82
        ]
        self.assertEqual(calibration_writes[1], bytes((0x82, 3, 1, 1)))
        self.assertEqual(calibration_writes[2], bytes((0x82, 2, 1, 1)))

    def test_unlock_and_relock_are_explicit(self):
        self.session.unlock_persistent(confirmed=True)
        self.assertTrue(self.session.unlocked)
        self.session.lock_persistent()
        self.assertFalse(self.session.unlocked)
        writes = [call[4] for call in self.usb.calls if call[1] == 0x09]
        self.assertEqual(writes[0], bytes((0x80, 3, 2, 101, 50, 64, 12)))
        self.assertIn(bytes((0x80, 3, 1)), writes)
        self.assertEqual(self.session.read_nvs_status(), "locked(temporary)")

    def test_context_close_relocks_unlocked_nvs(self):
        self.session.unlock_persistent(confirmed=True)
        self.session.close()
        self.assertFalse(self.session.unlocked)
        writes = [call[4] for call in self.usb.calls if call[1] == 0x09]
        self.assertEqual(writes[-2], bytes((0x80, 3, 1)))

    def test_closed_session_rejects_operations(self):
        self.session.close()
        with self.assertRaises(UnsafeState):
            self.session.start("centre")


if __name__ == "__main__":
    unittest.main()
