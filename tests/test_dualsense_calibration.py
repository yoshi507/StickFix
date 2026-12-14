import unittest
from unittest.mock import patch

from app.dualsense_calibration import (
    CalibrationError, DualSenseCalibration, HidrawDevice, ProtocolMismatch,
    UnsafeState, UnsupportedController, NVS_LOCKED, NVS_UNLOCKED,
    FEATURE_REPORT_LENGTHS, _hidraw_feature_ioctl, parse_firmware_info,
    parse_battery_status, make_calibration_backup, parse_calibration_backup,
    validate_calibration_values,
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
        self.battery_byte = 0x18  # charging, level 8 (~85%)
        self.calibration_values = [1000 + i * 10 for i in range(12)]
        self.serial = b"1234567890ABCDE12"
        self.firmware_payload = self._firmware_payload()
        self.test_reply = bytes(63)
        self.read_index = 0
        self.closed = False

    @staticmethod
    def _firmware_payload():
        payload = bytearray(63)
        payload[0:11] = b"Dec 16 2022"
        payload[11:19] = b"02:44:31"
        payload[19:21] = (0x0001).to_bytes(2, "little")
        payload[21:23] = (0x0002).to_bytes(2, "little")
        payload[23:27] = (0x00010401).to_bytes(4, "little")  # BDM-020
        payload[27:31] = (0x01020304).to_bytes(4, "little")
        payload[43:45] = (0x0102).to_bytes(2, "little")
        return bytes(payload)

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
        elif report_id == 0x80 and payload[:2] == bytes((12, 2)):
            body = b"".join(v.to_bytes(2, "little") for v in self.calibration_values)
            self.test_reply = bytes((12, 2, 2)) + body + bytes(63 - 3 - len(body))
        elif report_id == 0x80 and payload[:2] == bytes((12, 1)):
            self.calibration_values = [
                int.from_bytes(payload[2 + i * 2:4 + i * 2], "little") for i in range(12)]
        elif report_id == 0x80 and payload[:2] == bytes((1, 19)):
            self.test_reply = bytes((1, 19, 2)) + self.serial + bytes(63 - 3 - len(self.serial))

    def get_feature(self, report_id):
        self.get_calls.append(report_id)
        if report_id == 0x20:
            return self.firmware_payload
        if report_id == 0x81:
            # NVS status queries are distinguished by the preceding set call.
            if self.set_calls and self.set_calls[-1] == (0x80, bytes((3, 3))):
                return self.nvs.to_bytes(4, "big") + bytes(59)
            if self.set_calls and self.set_calls[-1][1][:2] in (bytes((3, 1)), bytes((3, 2))):
                return self.nvs.to_bytes(4, "big") + bytes(59)
            return self.test_reply
        return self.calibration_reply

    def read_input(self, timeout_ms=20):
        values = self.read_values[self.read_index % len(self.read_values)]
        self.read_index += 1
        report = bytearray(64)
        report[0] = 0x01
        report[1:5] = bytes(values)
        report[53] = self.battery_byte
        return bytes(report)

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


class IdentityBatteryBackupTests(unittest.TestCase):
    def setUp(self):
        self.usb = FakeHidraw()
        self.session = DualSenseCalibration(self.usb)

    def test_firmware_info_report_0x20(self):
        info = self.session.read_firmware_info()
        self.assertEqual(info.build_date, "Dec 16 2022")
        self.assertEqual(info.build_time, "02:44:31")
        self.assertEqual(info.board_model, "BDM-020")
        self.assertEqual(info.firmware_version, 0x01020304)
        self.assertIn(0x20, self.usb.get_calls)
        with self.assertRaises(ProtocolMismatch):
            parse_firmware_info(b"short")

    def test_serial_number_test_command(self):
        self.assertEqual(self.session.read_serial_number(), "1234567890ABCDE12")

    def test_battery_from_input_report(self):
        battery = self.session.read_battery()
        self.assertEqual((battery.percent, battery.state), (85, "charging"))
        self.assertEqual(battery.gate()[0], "ok")
        self.assertEqual(parse_battery_status(0x2A).percent, 100)
        self.assertEqual(parse_battery_status(0x03).gate()[0], "refuse")  # ~35% discharging
        self.assertEqual(parse_battery_status(0x13).gate()[0], "warn")    # ~35% charging
        self.assertEqual(parse_battery_status(0xF0).gate()[0], "refuse")  # charging error
        self.assertEqual(parse_battery_status(0x70).state, "unknown")

    def test_read_calibration_values(self):
        self.assertEqual(self.session.read_calibration_values(),
                         tuple(1000 + i * 10 for i in range(12)))

    def test_write_calibration_values_verifies_readback(self):
        values = tuple(2000 + i for i in range(12))
        self.assertEqual(self.session.write_calibration_values(values), values)
        self.assertEqual(self.usb.calibration_values, list(values))

    def test_write_rejects_bad_values(self):
        for bad in ([1] * 11, [65536] * 12, [-1] * 12, ["x"] * 12):
            with self.assertRaises(CalibrationError):
                validate_calibration_values(bad)

    def test_restore_writes_saves_and_verifies(self):
        values = tuple(3000 + i for i in range(12))
        result = self.session.restore_calibration(values)
        self.assertTrue(result.changed)
        self.assertEqual(result.after, values)
        self.assertEqual(self.usb.nvs, NVS_LOCKED)
        self.assertIn((0x80, bytes((3, 2, 101, 50, 64, 12))), self.usb.set_calls)

    def test_backup_roundtrip_and_checksum(self):
        info = self.session.read_firmware_info()
        backup = make_calibration_backup(
            self.session.read_calibration_values(), info, "1234567890ABCDE12")
        parsed = parse_calibration_backup(backup)
        self.assertEqual(parsed["values"], backup["values"])
        tampered = {**backup, "values": [0] * 12}
        with self.assertRaises(CalibrationError):
            parse_calibration_backup(tampered)
        with self.assertRaises(CalibrationError):
            parse_calibration_backup({"schema": "nope"})

    def test_clone_like_reply_rejected(self):
        self.usb.test_reply = bytes(63)
        # Force the finetune query to return the zeroed reply.
        original = self.usb.set_feature
        self.usb.set_feature = lambda rid, payload: self.usb.set_calls.append((rid, bytes(payload)))
        with self.assertRaises(ProtocolMismatch):
            self.session.read_calibration_values()
        self.assertTrue(self.session.poisoned)


if __name__ == "__main__":
    unittest.main()
