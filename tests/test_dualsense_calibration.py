import unittest

from app.dualsense_calibration import (
    CalibrationError, DualSenseCalibration, ProtocolMismatch,
    UnsafeState, UnsupportedController, NVS_LOCKED, NVS_UNLOCKED,
)


class FakeUsb:
    idVendor = 0x054C
    idProduct = 0x0CE6

    def __init__(self):
        self.calls = []
        self.nvs = NVS_LOCKED
        self.calibration_reply = bytes((0x83, 1, 1, 1, 0xFF))
        self.read_values = [(128, 128, 128, 128)]
        self.read_index = 0

    def read(self, endpoint, size, timeout=None):
        values = self.read_values[self.read_index % len(self.read_values)]
        self.read_index += 1
        return bytes((0x01,)) + bytes(values) + bytes(59)

    def ctrl_transfer(self, request_type, request, value, index, data, timeout=None):
        self.calls.append((request_type, request, value, index, data))
        if request == 0x01:
            report_id = value & 0xFF
            if report_id == 0x81:
                return bytes((0x81,)) + self.nvs.to_bytes(4, "big") + bytes(60)
            return self.calibration_reply
        if isinstance(data, bytes):
            if data[:3] == bytes((0x80, 3, 2)):
                self.nvs = NVS_UNLOCKED
            elif data[:3] == bytes((0x80, 3, 1)):
                self.nvs = NVS_LOCKED
            elif data[:3] == bytes((0x82, 1, 1)) and data[3] == 2:
                self.calibration_reply = bytes((0x83, 1, 2, 1, 1))
            elif data[:3] == bytes((0x82, 2, 1)):
                self.calibration_reply = bytes((0x83, 1, data[3], 1, 2))
            elif data[:3] == bytes((0x82, 2, 2)):
                self.calibration_reply = bytes((0x83, 1, data[3], 1, 2))
        return len(data) if isinstance(data, bytes) else 0


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.usb = FakeUsb()
        self.session = DualSenseCalibration(self.usb)

    def test_connect_discovers_hid_interface_from_input_endpoint(self):
        class Endpoint:
            bEndpointAddress = 0x84
        class Interface:
            bInterfaceClass = 3
            bInterfaceNumber = 3
            def __iter__(self): return iter([Endpoint()])
        class Config:
            def __iter__(self): return iter([Interface()])
        class Device(FakeUsb):
            def __init__(self):
                super().__init__()
                self.configuration_calls = 0
            def set_configuration(self):
                self.configuration_calls += 1
            def get_active_configuration(self): return Config()
            def is_kernel_driver_active(self, interface): return True
            def detach_kernel_driver(self, interface): self.detached = interface
            def attach_kernel_driver(self, interface): self.attached = interface
        class Core:
            USBError = Exception
            def __init__(self, device): self.device = device
            def find(self, **kwargs): return self.device
        class Util:
            def __init__(self): self.claimed = []; self.released = []
            def claim_interface(self, device, interface): self.claimed.append(interface)
            def release_interface(self, device, interface): self.released.append(interface)

        device, util = Device(), Util()
        module = type("UsbModule", (), {"core": Core(device), "util": util})()
        session = DualSenseCalibration.connect(module)
        self.assertEqual(session.interface_number, 3)
        self.assertEqual(util.claimed, [3])
        self.assertEqual(device.configuration_calls, 0,
                         "must reuse the active USB configuration")
        self.assertEqual(device.detached, 3)
        session.close()
        self.assertEqual(util.released, [3])
        self.assertEqual(device.attached, 3)

    def test_rejects_edge(self):
        edge = FakeUsb()
        edge.idProduct = 0x0DF2
        with self.assertRaises(UnsupportedController):
            DualSenseCalibration(edge)

    def test_reads_usb_stick_input_report(self):
        self.assertEqual(self.session.read_sticks(), (128, 128, 128, 128))

    def test_center_stability_preflight_accepts_stationary_sticks(self):
        count = self.session.check_center_stable(duration=0.05, min_samples=2)
        self.assertGreaterEqual(count, 2)

    def test_center_stability_preflight_rejects_moving_sticks(self):
        self.usb.read_values = [(128, 128, 128, 128), (180, 128, 128, 128)]
        with self.assertRaises(UnsafeState):
            self.session.check_center_stable(duration=0.05, max_span=12, min_samples=2)

    def test_status_query_is_read_only(self):
        self.assertEqual(self.session.query_nvs_status().state, "locked")
        gets = [c for c in self.usb.calls if c[1] == 0x01]
        self.assertEqual(gets[0][2], 0x0381, "GET_REPORT wValue must encode Feature report type (3) and report ID (0x81)")
        writes = [c for c in self.usb.calls if c[1] == 0x09]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][4], bytes((0x80, 3, 3)) + bytes(61))

    def test_begin_centre_checks_exact_response(self):
        self.session.begin_center()
        self.assertEqual(self.session.active_target, 1)
        self.assertEqual(self.usb.calls[-2][4], bytes((0x82, 1, 1, 1)) + bytes(6))

    def test_wrong_centre_response_aborts_and_poisons(self):
        self.usb.calibration_reply = bytes((0x83, 1, 1, 0, 0))
        with self.assertRaises(ProtocolMismatch):
            self.session.begin_center()
        with self.assertRaises(UnsafeState):
            self.session.begin_center()

    def test_center_sequence(self):
        self.session.begin_center()
        self.session.sample_center()
        self.session.sample_center()
        self.session.sample_center()
        self.session.finish_center()
        self.assertIsNone(self.session.active_target)
        writes = [c[4] for c in self.usb.calls if c[1] == 0x09 and c[4][0] == 0x82]
        self.assertEqual(writes, [
            bytes((0x82, 1, 1, 1)) + bytes(6),
            bytes((0x82, 3, 1, 1)) + bytes(6),
            bytes((0x82, 3, 1, 1)) + bytes(6),
            bytes((0x82, 3, 1, 1)) + bytes(6),
            bytes((0x82, 2, 1, 1)) + bytes(6),
        ])

    def test_range_sequence(self):
        self.session.begin_range()
        self.session.finish_range()
        writes = [c[4] for c in self.usb.calls if c[1] == 0x09 and c[4][0] == 0x82]
        self.assertEqual(writes, [
            bytes((0x82, 1, 1, 2)) + bytes(6),
            bytes((0x82, 2, 1, 2)) + bytes(6),
        ])

    def test_no_nested_calibration(self):
        self.session.begin_center()
        with self.assertRaises(UnsafeState):
            self.session.begin_range()

    def test_save_requires_locked_start_state(self):
        self.usb.nvs = NVS_UNLOCKED
        with self.assertRaises(UnsafeState):
            self.session.save_to_memory()
        self.assertFalse(any(c[1] == 0x09 and c[4].startswith(bytes((0x80, 3, 2, 101, 50, 64, 12))) for c in self.usb.calls))

    def test_save_unlocks_locks_and_verifies_locked_status(self):
        result = self.session.save_to_memory()
        self.assertEqual(result.state, "locked")
        writes = [c[4] for c in self.usb.calls if c[1] == 0x09]
        self.assertTrue(any(w.startswith(bytes((0x80, 3, 2, 101, 50, 64, 12))) and len(w) == 64 for w in writes))
        self.assertTrue(any(w.startswith(bytes((0x80, 3, 1))) and len(w) == 64 for w in writes))
        self.assertEqual(self.usb.nvs, NVS_LOCKED)

    def test_save_does_not_retry_unlock(self):
        self.usb.nvs = 0xDEADBEEF
        with self.assertRaises(UnsafeState):
            self.session.save_to_memory()
        self.assertFalse(any(c[1] == 0x09 and c[4].startswith(bytes((0x80, 3, 2, 101, 50, 64, 12))) for c in self.usb.calls))

    def test_save_requires_no_active_calibration(self):
        self.session.begin_center()
        with self.assertRaises(UnsafeState):
            self.session.save_to_memory()

    def test_close_releases_interface_and_restores_kernel_driver(self):
        class Util:
            def __init__(self): self.released = []
            def release_interface(self, device, interface): self.released.append(interface)
        util = Util()
        session = DualSenseCalibration(self.usb, util)
        session.detached_kernel_driver = True
        attached = []
        self.usb.attach_kernel_driver = lambda interface: attached.append(interface)
        session.close()
        self.assertEqual(util.released, [0])
        self.assertEqual(attached, [0])
        self.assertTrue(session.closed)


if __name__ == "__main__":
    unittest.main()
