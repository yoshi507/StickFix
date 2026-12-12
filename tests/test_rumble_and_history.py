"""Mock-hidraw tests for rumble packets, FF passthrough and drift history.

No controller, hidraw node or GTK display is required: the rumble
transport is a fake that records every output report StickFix would
have written to /dev/hidraw*.
"""
import json
import os
import tempfile
import unittest

from app.dualsense_rumble import (
    DEFAULT_TEST_SECONDS, FLAG0_COMPATIBLE_VIBRATION, FLAG0_HAPTICS_SELECT,
    MAX_RUMBLE_SECONDS, OUTPUT_REPORT_ID, OUTPUT_REPORT_SIZE,
    DualSenseRumble, ForceFeedbackPassthrough, RumbleError,
    build_ff_effect, build_rumble_report, build_rumble_report_from_magnitudes,
    parse_ff_effect, parse_input_report, parse_rumble_report,
)
from app.drift_history import (
    DriftHistory, default_history_path, graph_series, graph_y_max,
)


class FakeHidrawTransport:
    """Stands in for HidrawRumbleTransport; records written reports."""

    path = "/dev/hidraw-mock"

    def __init__(self, fail=False):
        self.reports = []
        self.closed = False
        self.fail = fail

    def write_report(self, report):
        if self.fail:
            raise OSError("mock hidraw write failed")
        self.reports.append(bytes(report))

    def close(self):
        self.closed = True


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class RumblePacketTests(unittest.TestCase):
    def test_report_shape_and_flags(self):
        report = build_rumble_report(left=1.0, right=0.5)
        self.assertEqual(len(report), OUTPUT_REPORT_SIZE)
        self.assertEqual(report[0], OUTPUT_REPORT_ID)
        # Kernel legacy-rumble combination: haptics-select + compatible
        # vibration; no lightbar/LED/mic fields may be marked valid.
        self.assertEqual(report[1], FLAG0_HAPTICS_SELECT | FLAG0_COMPATIBLE_VIBRATION)
        self.assertEqual(report[2], 0)   # valid_flag1
        self.assertEqual(report[39], 0)  # valid_flag2
        parsed = parse_rumble_report(report)
        self.assertEqual(parsed["motor_left"], 255)
        self.assertEqual(parsed["motor_right"], 128)  # round(0.5 * 255)

    def test_motor_byte_offsets(self):
        report = build_rumble_report(left=0.25, right=0.75)
        self.assertEqual(report[4], 64)   # motor_left (strong)
        self.assertEqual(report[3], 191)  # motor_right (weak)
        self.assertTrue(all(b == 0 for b in report[5:39]))
        self.assertTrue(all(b == 0 for b in report[40:]))

    def test_strengths_are_clamped_not_wrapped(self):
        report = build_rumble_report(left=7.5, right=-2)
        self.assertEqual(report[4], 255)
        self.assertEqual(report[3], 0)
        self.assertEqual(build_rumble_report(left=float("nan"))[4], 0)

    def test_stop_report_is_zero_motors_with_flags(self):
        parsed = parse_rumble_report(build_rumble_report(0, 0))
        self.assertEqual((parsed["motor_left"], parsed["motor_right"]), (0, 0))
        self.assertEqual(parsed["valid_flag0"],
                         FLAG0_HAPTICS_SELECT | FLAG0_COMPATIBLE_VIBRATION)

    def test_ff_magnitudes_scale_like_kernel(self):
        report = build_rumble_report_from_magnitudes(strong=0xFFFF, weak=0x8000)
        self.assertEqual(report[4], 0xFFFF // 256)
        self.assertEqual(report[3], 0x8000 // 256)
        report = build_rumble_report_from_magnitudes(strong=999999, weak=-5)
        self.assertEqual((report[4], report[3]), (255, 0))

    def test_parse_rejects_wrong_report(self):
        with self.assertRaises(RumbleError):
            parse_rumble_report(b"\x02\x03")
        with self.assertRaises(RumbleError):
            parse_rumble_report(bytes(OUTPUT_REPORT_SIZE))  # id 0x00


class InputReportParsingTests(unittest.TestCase):
    def _report(self, status=0x18):
        report = bytearray(64)
        report[0] = 0x01
        report[1:5] = bytes((130, 126, 200, 40))   # LX LY RX RY
        report[5], report[6] = 12, 250             # L2 R2 analogue
        report[7] = 42                             # sequence
        report[8:12] = bytes((0x20, 0x01, 0x00, 0x00))
        report[53] = status
        return bytes(report)

    def test_parses_sticks_triggers_and_battery(self):
        parsed = parse_input_report(self._report())
        self.assertEqual((parsed["left_x"], parsed["left_y"]), (130, 126))
        self.assertEqual((parsed["right_x"], parsed["right_y"]), (200, 40))
        self.assertEqual((parsed["left_trigger"], parsed["right_trigger"]), (12, 250))
        self.assertEqual(parsed["sequence"], 42)
        # status 0x18: charging (high nibble 1), capacity 8 -> 85%.
        self.assertEqual(parsed["battery_percent"], 85)
        self.assertTrue(parsed["charging"])
        self.assertFalse(parsed["fully_charged"])

    def test_fully_charged_status(self):
        parsed = parse_input_report(self._report(status=0x2A))
        self.assertEqual(parsed["battery_percent"], 100)
        self.assertTrue(parsed["fully_charged"])

    def test_parse_rejects_short_or_wrong_id(self):
        with self.assertRaises(RumbleError):
            parse_input_report(b"\x01" + bytes(10))
        with self.assertRaises(RumbleError):
            parse_input_report(b"\x31" + bytes(63))  # Bluetooth report


class RumbleControllerTests(unittest.TestCase):
    def setUp(self):
        self.transport = FakeHidrawTransport()
        self.clock = FakeClock()
        self.rumble = DualSenseRumble(self.transport, clock=self.clock)

    def test_start_then_safety_auto_stop(self):
        duration = self.rumble.start(0.6, 0.4, duration=DEFAULT_TEST_SECONDS)
        self.assertEqual(duration, DEFAULT_TEST_SECONDS)
        self.assertTrue(self.rumble.active)
        self.assertEqual(len(self.transport.reports), 1)
        self.clock.advance(DEFAULT_TEST_SECONDS - 0.1)
        self.assertFalse(self.rumble.poll())
        self.clock.advance(0.2)
        self.assertTrue(self.rumble.poll())  # auto-stop fired
        self.assertFalse(self.rumble.active)
        stop = parse_rumble_report(self.transport.reports[-1])
        self.assertEqual((stop["motor_left"], stop["motor_right"]), (0, 0))

    def test_duration_is_capped(self):
        duration = self.rumble.start(1, 1, duration=3600)
        self.assertEqual(duration, MAX_RUMBLE_SECONDS)
        self.clock.advance(MAX_RUMBLE_SECONDS + 1)
        self.assertTrue(self.rumble.poll())

    def test_stop_is_idempotent_and_close_stops_motors(self):
        self.rumble.start(0.5, 0.5)
        self.rumble.stop()
        count = len(self.transport.reports)
        self.rumble.stop()
        self.assertEqual(len(self.transport.reports), count)  # no extra writes
        self.rumble.start(0.5, 0.5)
        self.rumble.close()
        self.assertTrue(self.transport.closed)
        stop = parse_rumble_report(self.transport.reports[-1])
        self.assertEqual((stop["motor_left"], stop["motor_right"]), (0, 0))
        self.rumble.close()  # second close is a no-op

    def test_write_failure_is_reported(self):
        rumble = DualSenseRumble(FakeHidrawTransport(fail=True), clock=self.clock)
        with self.assertRaises(RumbleError):
            rumble.start(0.5, 0.5)


class ForceFeedbackPassthroughTests(unittest.TestCase):
    def setUp(self):
        self.transport = FakeHidrawTransport()
        self.clock = FakeClock()
        self.sink = DualSenseRumble(self.transport, clock=self.clock)
        self.ff = ForceFeedbackPassthrough(self.sink, clock=self.clock)

    def test_ff_effect_round_trip(self):
        raw = build_ff_effect(effect_id=3, strong=0xC000, weak=0x4000,
                              replay_length_ms=750)
        self.assertEqual(len(raw), 48)
        effect = parse_ff_effect(raw)
        self.assertEqual(effect["id"], 3)
        self.assertEqual(effect["strong_magnitude"], 0xC000)
        self.assertEqual(effect["weak_magnitude"], 0x4000)
        self.assertEqual(effect["replay_length_ms"], 750)

    def test_upload_play_stop_forwards_magnitudes(self):
        effect = parse_ff_effect(build_ff_effect(1, strong=0xFFFF, weak=0x8000))
        self.assertEqual(self.ff.upload(effect), 0)
        self.assertTrue(self.ff.play(1, 1))
        report = parse_rumble_report(self.transport.reports[-1])
        self.assertEqual(report["motor_left"], 255)
        self.assertEqual(report["motor_right"], 128)
        self.assertTrue(self.ff.play(1, 0))
        report = parse_rumble_report(self.transport.reports[-1])
        self.assertEqual((report["motor_left"], report["motor_right"]), (0, 0))

    def test_unsupported_effect_type_rejected(self):
        effect = parse_ff_effect(build_ff_effect(2, effect_type=0x51))  # FF_PERIODIC
        self.assertEqual(self.ff.upload(effect), -1)
        self.assertFalse(self.ff.play(2, 1))

    def test_replay_length_auto_stops(self):
        effect = parse_ff_effect(build_ff_effect(1, strong=0x8000, weak=0,
                                                 replay_length_ms=500))
        self.ff.upload(effect)
        self.ff.play(1, 1)
        self.clock.advance(0.6)
        self.assertTrue(self.ff.poll())
        report = parse_rumble_report(self.transport.reports[-1])
        self.assertEqual(report["motor_left"], 0)

    def test_gain_scales_and_erase_stops(self):
        effect = parse_ff_effect(build_ff_effect(1, strong=0xFFFF, weak=0xFFFF))
        self.ff.upload(effect)
        self.ff.set_gain(0x8000)
        self.ff.play(1, 1)
        report = parse_rumble_report(self.transport.reports[-1])
        self.assertEqual(report["motor_left"], (0xFFFF * 0x8000 // 0xFFFF) // 256)
        self.ff.erase(1)
        report = parse_rumble_report(self.transport.reports[-1])
        self.assertEqual(report["motor_left"], 0)
        self.assertFalse(self.ff.play(1, 1))  # erased effect cannot play


class DriftHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "nested", "drift-history.json")
        self.history = DriftHistory(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_persists_and_reloads(self):
        self.history.record(4.25, 1.5, device_name="DualSense",
                            left_centre=(0.04, 0.01), sample_count=285,
                            timestamp="2026-12-01T10:00:00+00:00")
        self.history.record(6.0, 2.0, device_name="DualSense",
                            source="centre_calibration",
                            timestamp="2026-12-12T10:00:00+00:00")
        reloaded = DriftHistory(self.path)
        self.assertEqual(len(reloaded.entries), 2)
        self.assertEqual(reloaded.entries[0]["left_offset_percent"], 4.25)
        self.assertEqual(reloaded.entries[0]["left_centre"], [0.04, 0.01])
        self.assertEqual(reloaded.entries[1]["source"], "centre_calibration")
        with open(self.path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["format"],
                             "stickfix-drift-history-v1")

    def test_summary_delta_and_stats(self):
        for index, left in enumerate((2.0, 5.0, 4.0)):
            self.history.record(left, left / 2, device_name="Pad",
                                timestamp=f"2026-12-0{index + 1}T10:00:00+00:00")
        summary = self.history.summary("Pad")
        self.assertEqual(summary["count"], 3)
        self.assertEqual(summary["left_delta"], -1.0)
        self.assertEqual(summary["left_min"], 2.0)
        self.assertEqual(summary["left_max"], 5.0)
        self.assertAlmostEqual(summary["left_mean"], 11 / 3, places=2)

    def test_device_filter_falls_back_to_all(self):
        self.history.record(3.0, device_name="Pad A",
                            timestamp="2026-12-01T10:00:00+00:00")
        self.assertEqual(len(self.history.for_device("Pad A")), 1)
        self.assertEqual(len(self.history.for_device("Unknown pad")), 1)
        self.assertEqual(len(self.history.for_device(None)), 1)

    def test_cap_prunes_oldest(self):
        history = DriftHistory(self.path, max_entries=3)
        for index in range(5):
            history.record(float(index),
                           timestamp=f"2026-12-0{index + 1}T10:00:00+00:00")
        self.assertEqual([e["left_offset_percent"] for e in history.entries],
                         [2.0, 3.0, 4.0])
        self.assertEqual(len(DriftHistory(self.path, max_entries=3).entries), 3)

    def test_corrupt_file_is_empty_history_not_a_crash(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        history = DriftHistory(self.path)
        self.assertEqual(history.entries, [])
        history.record(1.0, timestamp="2026-12-12T10:00:00+00:00")
        self.assertEqual(len(DriftHistory(self.path).entries), 1)

    def test_invalid_entries_are_dropped_on_load(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump({"entries": [
                {"timestamp": "2026-12-01T10:00:00+00:00",
                 "left_offset_percent": 3.0},
                {"left_offset_percent": 9.0},          # no timestamp
                {"timestamp": "2026-12-02T10:00:00+00:00",
                 "left_offset_percent": "lots"},        # not a number
                "nonsense",
            ]}, handle)
        self.assertEqual(len(DriftHistory(self.path).entries), 1)

    def test_clear(self):
        self.history.record(3.0, timestamp="2026-12-01T10:00:00+00:00")
        self.history.clear()
        self.assertEqual(DriftHistory(self.path).entries, [])

    def test_graph_series_and_y_max(self):
        self.assertEqual(graph_series([]), [])
        self.history.record(4.0, None, timestamp="2026-12-01T10:00:00+00:00")
        self.assertEqual(graph_series(self.history.entries), [(0.5, 4.0, None)])
        self.history.record(30.0, 12.0, timestamp="2026-12-12T10:00:00+00:00")
        series = graph_series(self.history.entries)
        self.assertEqual([point[0] for point in series], [0.0, 1.0])
        self.assertEqual(graph_y_max(self.history.entries), 50.0)
        self.assertEqual(graph_y_max([]), 10.0)

    def test_default_path_honours_xdg(self):
        path = default_history_path({"XDG_DATA_HOME": "/tmp/xdg", "HOME": "/home/x"})
        self.assertEqual(path, "/tmp/xdg/stickfix/drift-history.json")
        path = default_history_path({"HOME": "/home/x"})
        self.assertEqual(path, "/home/x/.local/share/stickfix/drift-history.json")


if __name__ == "__main__":
    unittest.main()
