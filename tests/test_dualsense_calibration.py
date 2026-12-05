import unittest
from unittest.mock import patch

from app.dualsense_calibration import (
    CalibrationError, DualSenseCalibration, HidrawDevice, ProtocolMismatch,
    UnsafeState, UnsupportedController, NVS_LOCKED, NVS_UNLOCKED,
    FEATURE_REPORT_LENGTHS, _hidraw_feature_ioctl,
)


class FakeHidraw:
    idVendor = 0x054C
    idProduct = 0x0CE6

    def __init__(self):
        self.set_calls = []
        self.get_calls = []
        self.nvs = NVS_LOCKED
        self.calibration_reply = bytes((1, 1, 1, 0xFF)) + bytes(59)
        self.read_values = [(128, 128, 128, 128)]
        self.read_index = 0
        self.closed = False

    def set_feature(self, report_id, payload):
        self.set_calls.append((report_id, bytes(payload)))
        if report_id == 0x80 and payload[:2] == bytes((3, 2)):
            self.nvs = NVS_UNLOCKED
        elif report_id == 0x80 and payload[:2] == bytes((3, 1)):
            self.nvs = NVS_LOCKED
        elif report_id == 0x82 and payload[:3] == bytes((2, 1, 1)):
            self.calibration_reply = bytes((1, 1, 2, 0x01)) + bytes(59)
        elif report_id == 0x82 and payload[:3] == bytes((1, 1, 2)):
            self.calibration_reply = bytes((1, 2, 1, 0x01)) + bytes(59)
        elif report_id == 0x82 and payload[:3] == bytes((2, 1, 2)):
            self.calibration_reply = bytes((1, 2, 2, 0x01)) + bytes(59)

    def get_feature(self, report_id):
        self.get_calls.append(report_id)
        if report_id == 0x81:
            return self.nvs.to_bytes(4, "big") + bytes(59)
        return self.calibration_reply

    def read_input(self, timeout_ms=20):
        values = self.read_values[self.read_index % len(self.read_values)]
        self.read_index += 1
        return bytes((0x01,)) + bytes(values) + bytes(59)

    def close(self):
        self.closed = True


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.usb = FakeHidraw()
        self.session = DualSenseCalibration(self.usb)

    def test_connect_uses_hidraw_transport_factory(self):
        device = FakeHidraw()
        session = DualSenseCalibration.connect(lambda: device)
        self.assertIs(session.device, device)
        session.close()
        self.assertTrue(device.closed)

    def test_rejects_edge(self):
        edge = FakeHidraw()
        edge.idProduct = 0x0DF2
        with self.assertRaises(UnsupportedController):
            DualSenseCalibration(edge)

    def test_hidraw_get_feature_uses_full_descriptor_report_length(self):
        device = HidrawDevice("/dev/hidraw-test", 9, 0x054C, 0x0CE6)
        seen = {}

        def fake_ioctl(fd, request, packet, mutate):
            seen["fd"] = fd
            seen["request"] = request
            seen["packet"] = bytes(packet)
            seen["size"] = len(packet)
            packet[1:5] = NVS_LOCKED.to_bytes(4, "big")
            return len(packet)

        with patch("app.dualsense_calibration.fcntl.ioctl", side_effect=fake_ioctl):
            payload = device.get_feature(0x81)

        self.assertEqual(seen["fd"], 9)
        self.assertEqual(seen["size"], FEATURE_REPORT_LENGTHS[0x81] + 1)
        self.assertEqual(seen["packet"][0], 0x81)
        self.assertEqual(seen["request"], _hidraw_feature_ioctl(0x07, 64))
        self.assertEqual(payload[:4], NVS_LOCKED.to_bytes(4, "big"))
        device.closed = True  # test descriptor was synthetic

    def test_hidraw_set_feature_pads_to_descriptor_report_length(self):
        device = HidrawDevice("/dev/hidraw-test", 9, 0x054C, 0x0CE6)
        seen = {}

        def fake_ioctl(fd, request, packet, mutate):
            seen["request"] = request
            seen["packet"] = bytes(packet)
            return len(packet)

        with patch("app.dualsense_calibration.fcntl.ioctl", side_effect=fake_ioctl):
            device.set_feature(0x80, bytes((3, 3)))

        self.assertEqual(len(seen["packet"]), 64)
        self.assertEqual(seen["packet"][:3], bytes((0x80, 3, 3)))
        self.assertEqual(seen["request"], _hidraw_feature_ioctl(0x06, 64))
        device.closed = True

    def test_reads_hidraw_input_report(self):
        self.assertEqual(self.session.read_sticks(), (128, 128, 128, 128))

    def test_center_stability_preflight_accepts_stationary_sticks(self):
        count = self.session.check_center_stable(duration=0.05, min_samples=2)
        self.assertGreaterEqual(count, 2)

    def test_center_stability_preflight_rejects_moving_sticks(self):
        self.usb.read_values = [(128, 128, 128, 128), (180, 128, 128, 128)]
        with self.assertRaises(UnsafeState):
            self.session.check_center_stable(duration=0.05, max_span=12, min_samples=2)

    def test_status_query_reads_exact_64_byte_feature_report(self):
        self.assertEqual(self.session.query_nvs_status().state, "locked")
        self.assertEqual(self.usb.get_calls, [0x81])
        self.assertEqual(self.usb.set_calls, [(0x80, bytes((3, 3)))])

    def test_begin_centre_checks_exact_response(self):
        self.session.begin_center()
        self.assertEqual(self.session.active_target, 1)
        self.assertEqual(self.usb.set_calls[-1], (0x82, bytes((1, 1, 1))))

    def test_wrong_centre_response_aborts_and_poisons(self):
        self.usb.calibration_reply = bytes((1, 1, 1, 0)) + bytes(59)
        with self.assertRaises(ProtocolMismatch):
            self.session.begin_center()
        with self.assertRaises(UnsafeState):
            self.session.begin_center()

    def test_center_finish_accepts_real_hidraw_reply(self):
        self.session.begin_center()
        # Observed on hardware: 01 01 02 01. The specified finish reply
        # is the first three bytes; byte four is trailing data, not status.
        self.usb.calibration_reply = bytes((1, 1, 2, 1)) + bytes(59)
        self.session.finish_center()
        self.assertIsNone(self.session.active_target)

    def test_center_sequence(self):
        self.session.begin_center()
        self.session.sample_center()
        self.session.sample_center()
        self.session.sample_center()
        self.session.finish_center()
        self.assertIsNone(self.session.active_target)
        self.assertEqual(
            [payload for report, payload in self.usb.set_calls if report == 0x82],
            [bytes((1, 1, 1)), bytes((3, 1, 1)), bytes((3, 1, 1)),
             bytes((3, 1, 1)), bytes((2, 1, 1))],
        )

    def test_range_sequence(self):
        self.session.begin_range()
        self.session.finish_range()
        self.assertEqual(
            [payload for report, payload in self.usb.set_calls if report == 0x82],
            [bytes((1, 1, 2)), bytes((2, 1, 2))],
        )

    def test_no_nested_calibration(self):
        self.session.begin_center()
        with self.assertRaises(UnsafeState):
            self.session.begin_range()

    def test_save_requires_locked_start_state(self):
        self.usb.nvs = NVS_UNLOCKED
        with self.assertRaises(UnsafeState):
            self.session.save_to_memory()
        self.assertFalse(any(report == 0x80 and payload[:6] == bytes((3, 2, 101, 50, 64, 12))
                             for report, payload in self.usb.set_calls))

    def test_save_unlocks_locks_and_verifies_locked_status(self):
        result = self.session.save_to_memory()
        self.assertEqual(result.state, "locked")
        self.assertIn((0x80, bytes((3, 2, 101, 50, 64, 12))), self.usb.set_calls)
        self.assertIn((0x80, bytes((3, 1))), self.usb.set_calls)
        self.assertEqual(self.usb.nvs, NVS_LOCKED)

    def test_save_does_not_retry_unlock(self):
        self.usb.nvs = 0xDEADBEEF
        with self.assertRaises(UnsafeState):
            self.session.save_to_memory()
        self.assertFalse(any(report == 0x80 and payload[:6] == bytes((3, 2, 101, 50, 64, 12))
                             for report, payload in self.usb.set_calls))

    def test_save_requires_no_active_calibration(self):
        self.session.begin_center()
        with self.assertRaises(UnsafeState):
            self.session.save_to_memory()

    def test_close_closes_hidraw_without_detaching_kernel_driver(self):
        self.session.close()
        self.assertTrue(self.usb.closed)
        self.assertTrue(self.session.closed)


if __name__ == "__main__":
    unittest.main()
