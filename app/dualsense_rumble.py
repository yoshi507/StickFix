"""DualSense rumble over Linux hidraw, plus force-feedback passthrough logic.

The USB output report layout follows the Linux kernel's hid-playstation
driver: report 0x02, a 47-byte common section and 15 reserved bytes
(63 bytes total). ``valid_flag0`` bit 1 selects classic rumble-style
haptics and bit 0 marks the DualShock-4-compatible motor fields valid;
that legacy combination is understood by every DualSense firmware, so
StickFix does not need to probe the firmware version for the newer
``valid_flag2`` vibration mode before it can rumble safely.

Only the motor fields are ever set. Lightbar, player LEDs, microphone
and adaptive-trigger fields stay zero with their valid flags clear, so a
rumble report cannot disturb them.

This module is deliberately GTK-free so the packet construction, report
parsing and passthrough state machine can be unit-tested with a mock
hidraw transport and no controller attached.
"""
from __future__ import annotations

import os
import struct
import time

try:  # Running as a script next to dualsense_calibration.py (installed layout).
    from dualsense_calibration import (
        DUALSENSE_PID, SONY_VID, CalibrationError, HidrawDevice,
    )
except ImportError:  # Imported as app.dualsense_rumble (tests / source tree).
    from app.dualsense_calibration import (
        DUALSENSE_PID, SONY_VID, CalibrationError, HidrawDevice,
    )

OUTPUT_REPORT_ID = 0x02
OUTPUT_REPORT_SIZE = 63  # report id + 47-byte common section + 15 reserved
INPUT_REPORT_ID = 0x01
INPUT_REPORT_SIZE = 64

# valid_flag0 bits (hid-playstation: DS_OUTPUT_VALID_FLAG0_*).
FLAG0_COMPATIBLE_VIBRATION = 0x01
FLAG0_HAPTICS_SELECT = 0x02

# Offsets within the full USB output report (including the report id).
_OFF_VALID_FLAG0 = 1
_OFF_VALID_FLAG1 = 2
_OFF_MOTOR_RIGHT = 3  # weak / high-frequency motor
_OFF_MOTOR_LEFT = 4   # strong / low-frequency motor
_OFF_VALID_FLAG2 = 39  # 1 (id) + 38 (offset inside the common section)

# A single test/passthrough burst is never allowed to run unbounded: even
# if the UI timer or a game misbehaves, the motors are stopped after this.
MAX_RUMBLE_SECONDS = 10.0
DEFAULT_TEST_SECONDS = 2.0


class RumbleError(RuntimeError):
    pass


def _clamp01(value) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.0
    if value != value:  # NaN
        return 0.0
    return max(0.0, min(1.0, value))


def _motor_byte(strength) -> int:
    return int(round(_clamp01(strength) * 255))


def build_rumble_report(left=0.0, right=0.0) -> bytes:
    """Build a 63-byte USB output report driving the two rumble motors.

    ``left`` is the strong/low-frequency motor and ``right`` the
    weak/high-frequency motor, each a 0.0-1.0 strength. Values outside
    that range are clamped rather than wrapping into the next field.
    """
    report = bytearray(OUTPUT_REPORT_SIZE)
    report[0] = OUTPUT_REPORT_ID
    report[_OFF_VALID_FLAG0] = FLAG0_HAPTICS_SELECT | FLAG0_COMPATIBLE_VIBRATION
    report[_OFF_VALID_FLAG1] = 0
    report[_OFF_MOTOR_RIGHT] = _motor_byte(right)
    report[_OFF_MOTOR_LEFT] = _motor_byte(left)
    report[_OFF_VALID_FLAG2] = 0
    return bytes(report)


def build_rumble_report_from_magnitudes(strong=0, weak=0) -> bytes:
    """Build a report from Linux FF_RUMBLE magnitudes (0-0xFFFF).

    The kernel scales magnitudes to motor bytes with ``/ 256``; matching
    that keeps passthrough strength identical to what the physical
    controller would have received from hid-playstation directly.
    """
    def scale(magnitude):
        try:
            magnitude = int(magnitude)
        except (TypeError, ValueError):
            magnitude = 0
        return max(0, min(0xFFFF, magnitude)) // 256

    report = bytearray(build_rumble_report())
    report[_OFF_MOTOR_LEFT] = scale(strong)
    report[_OFF_MOTOR_RIGHT] = scale(weak)
    return bytes(report)


def parse_rumble_report(report) -> dict:
    """Parse an output report back into its rumble fields (for tests)."""
    report = bytes(report)
    if len(report) != OUTPUT_REPORT_SIZE or report[0] != OUTPUT_REPORT_ID:
        raise RumbleError(
            f"Unexpected DualSense output report "
            f"(len={len(report)}, id={report[0] if report else None!r})."
        )
    return {
        "valid_flag0": report[_OFF_VALID_FLAG0],
        "valid_flag1": report[_OFF_VALID_FLAG1],
        "valid_flag2": report[_OFF_VALID_FLAG2],
        "motor_left": report[_OFF_MOTOR_LEFT],
        "motor_right": report[_OFF_MOTOR_RIGHT],
        "left": report[_OFF_MOTOR_LEFT] / 255.0,
        "right": report[_OFF_MOTOR_RIGHT] / 255.0,
    }


def parse_input_report(report) -> dict:
    """Parse a 64-byte USB input report (0x01).

    Offsets follow ``struct dualsense_input_report`` in hid-playstation:
    sticks, triggers, sequence, buttons, motion, touch points, then the
    status byte (battery capacity in the low nibble, charging state in
    the high nibble) at offset 53 including the report id.
    """
    report = bytes(report)
    if len(report) != INPUT_REPORT_SIZE or report[0] != INPUT_REPORT_ID:
        raise RumbleError(
            f"Unexpected DualSense input report "
            f"(len={len(report)}, id={report[0] if report else None!r}); "
            f"expected {INPUT_REPORT_SIZE}-byte report 0x01."
        )
    status = report[53]
    charging_code = (status >> 4) & 0x0F
    return {
        "left_x": report[1], "left_y": report[2],
        "right_x": report[3], "right_y": report[4],
        "left_trigger": report[5], "right_trigger": report[6],
        "sequence": report[7],
        "buttons": bytes(report[8:12]),
        "battery_percent": min((status & 0x0F) * 10 + 5, 100),
        "charging": charging_code == 0x1,
        "fully_charged": charging_code == 0x2,
    }


class HidrawRumbleTransport:
    """Writes output reports to an open DualSense hidraw node."""

    def __init__(self, device):
        self.device = device

    @classmethod
    def connect(cls) -> "HidrawRumbleTransport":
        return cls(HidrawDevice.connect())

    @property
    def path(self):
        return getattr(self.device, "path", None)

    def write_report(self, report: bytes) -> None:
        if getattr(self.device, "closed", False):
            raise RumbleError("The DualSense hidraw device is closed.")
        view = memoryview(bytes(report))
        while view:
            written = os.write(self.device.fd, view)
            if written <= 0:
                raise RumbleError("Short write to the DualSense hidraw device.")
            view = view[written:]

    def close(self):
        self.device.close()


class DualSenseRumble:
    """Rumble with a hard auto-stop deadline, over an injectable transport.

    ``transport`` only needs ``write_report(bytes)`` and ``close()``, so
    tests drive this with a mock hidraw device. ``clock`` is injectable
    for the same reason; the UI additionally schedules a GLib timeout,
    but the deadline here is the safety net if that timer is lost.
    """

    def __init__(self, transport, clock=time.monotonic):
        self.transport = transport
        self.clock = clock
        self.deadline = None
        self.left = 0.0
        self.right = 0.0
        self.closed = False

    @classmethod
    def connect(cls) -> "DualSenseRumble":
        try:
            transport = HidrawRumbleTransport.connect()
        except CalibrationError as exc:
            raise RumbleError(str(exc)) from exc
        return cls(transport)

    @property
    def path(self):
        return getattr(self.transport, "path", None)

    @property
    def active(self) -> bool:
        return self.deadline is not None and (self.left > 0 or self.right > 0)

    def _send(self, report: bytes):
        if self.closed:
            raise RumbleError("Rumble device is closed.")
        try:
            self.transport.write_report(report)
        except RumbleError:
            raise
        except OSError as exc:
            raise RumbleError(f"Could not write rumble report: {exc}") from exc

    def start(self, left=0.5, right=0.5, duration=DEFAULT_TEST_SECONDS):
        """Start both motors; they auto-stop after ``duration`` seconds.

        Duration is clamped to (0, MAX_RUMBLE_SECONDS] so no caller can
        leave the motors running indefinitely.
        """
        duration = max(0.05, min(MAX_RUMBLE_SECONDS, float(duration)))
        self.left, self.right = _clamp01(left), _clamp01(right)
        self._send(build_rumble_report(self.left, self.right))
        self.deadline = self.clock() + duration
        return duration

    def set_magnitudes(self, strong=0, weak=0, duration=MAX_RUMBLE_SECONDS):
        """FF_RUMBLE passthrough entry point (0-0xFFFF magnitudes)."""
        duration = max(0.05, min(MAX_RUMBLE_SECONDS, float(duration)))
        self._send(build_rumble_report_from_magnitudes(strong, weak))
        self.left = max(0, min(0xFFFF, int(strong))) / 0xFFFF
        self.right = max(0, min(0xFFFF, int(weak))) / 0xFFFF
        self.deadline = self.clock() + duration if (strong or weak) else None

    def stop(self):
        """Stop both motors now. Safe to call repeatedly."""
        was_active = self.deadline is not None or self.left or self.right
        self.deadline = None
        self.left = self.right = 0.0
        if was_active and not self.closed:
            self._send(build_rumble_report(0.0, 0.0))

    def poll(self) -> bool:
        """Enforce the auto-stop deadline. Returns True if it fired."""
        if self.deadline is not None and self.clock() >= self.deadline:
            self.stop()
            return True
        return False

    def close(self):
        if self.closed:
            return
        try:
            self.stop()
        except Exception:
            pass  # Closing must never fail because the pad went away.
        finally:
            self.closed = True
            try:
                self.transport.close()
            except Exception:
                pass


# --- Linux force-feedback (uinput) passthrough ---------------------------
#
# Games upload FF_RUMBLE effects to the StickFix Virtual controller and
# then play/stop them by id. The structures below mirror
# include/uapi/linux/input.h and include/uapi/linux/uinput.h on 64-bit
# Linux (the ff_effect union contains a pointer, so it is 8-byte aligned
# and the struct is 48 bytes).

EV_FF = 0x15
FF_RUMBLE = 0x50
FF_GAIN = 0x60
FF_AUTOCENTER = 0x61

# Explicit layout: type u16, id s16, direction u16, trigger.button u16,
# trigger.interval u16, replay.length u16, replay.delay u16, 2 pad bytes,
# then the union; for FF_RUMBLE: strong_magnitude u16, weak_magnitude u16.
_FF_EFFECT_HEADER = struct.Struct("<HhHHHHHHHH")
FF_EFFECT_SIZE = 48
UINPUT_FF_UPLOAD_SIZE = 8 + 2 * FF_EFFECT_SIZE   # request_id, retval, effect, old
UINPUT_FF_ERASE_SIZE = 12                        # request_id, retval, effect_id


def parse_ff_effect(data) -> dict:
    """Parse a struct ff_effect (at least the header + rumble union)."""
    data = bytes(data)
    if len(data) < 20:
        raise RumbleError(f"ff_effect too short ({len(data)} bytes).")
    (effect_type, effect_id, direction, trigger_button, trigger_interval,
     replay_length, replay_delay, _pad, strong, weak) = _FF_EFFECT_HEADER.unpack_from(data)
    return {
        "type": effect_type, "id": effect_id, "direction": direction,
        "trigger_button": trigger_button, "trigger_interval": trigger_interval,
        "replay_length_ms": replay_length, "replay_delay_ms": replay_delay,
        "strong_magnitude": strong, "weak_magnitude": weak,
    }


def build_ff_effect(effect_id=0, strong=0, weak=0, replay_length_ms=0,
                    replay_delay_ms=0, effect_type=FF_RUMBLE) -> bytes:
    """Build a 48-byte struct ff_effect (used by tests and diagnostics)."""
    header = _FF_EFFECT_HEADER.pack(
        effect_type, effect_id, 0, 0, 0,
        max(0, min(0xFFFF, int(replay_length_ms))),
        max(0, min(0xFFFF, int(replay_delay_ms))),
        0,
        max(0, min(0xFFFF, int(strong))),
        max(0, min(0xFFFF, int(weak))),
    )
    return header.ljust(FF_EFFECT_SIZE, b"\x00")


class ForceFeedbackPassthrough:
    """Tracks uploaded FF_RUMBLE effects and forwards play/stop to a sink.

    ``sink`` is a DualSenseRumble (or anything with set_magnitudes/stop).
    Multiple effects may be uploaded; the most recently played one wins,
    which matches how games use rumble in practice and keeps the safety
    deadline simple. Gain (FF_GAIN, 0-0xFFFF) scales both motors.
    """

    def __init__(self, sink, clock=time.monotonic):
        self.sink = sink
        self.clock = clock
        self.effects = {}
        self.playing_id = None
        self.gain = 0xFFFF
        self.deadline = None

    def upload(self, effect: dict) -> int:
        """Register an uploaded effect. Returns 0, or -1 if unsupported."""
        if effect.get("type") != FF_RUMBLE:
            return -1  # Only rumble is advertised on the virtual device.
        self.effects[effect["id"]] = effect
        return 0

    def erase(self, effect_id) -> int:
        if self.playing_id == effect_id:
            self.stop()
        self.effects.pop(effect_id, None)
        return 0

    def _scaled(self, magnitude):
        return int(max(0, min(0xFFFF, int(magnitude))) * self.gain / 0xFFFF)

    def play(self, effect_id, value=1) -> bool:
        """Handle an EV_FF play (value>0) or stop (value==0) event."""
        if value == 0:
            if self.playing_id == effect_id:
                self.stop()
            return True
        effect = self.effects.get(effect_id)
        if effect is None:
            return False
        replay_ms = effect.get("replay_length_ms") or 0
        # replay_length 0 means "until stopped" in the FF API; the sink's
        # own MAX_RUMBLE_SECONDS cap still bounds it, and poll() enforces
        # the deadline here as well.
        duration = replay_ms / 1000.0 if replay_ms else MAX_RUMBLE_SECONDS
        self.sink.set_magnitudes(
            self._scaled(effect["strong_magnitude"]),
            self._scaled(effect["weak_magnitude"]),
            duration=duration,
        )
        self.playing_id = effect_id
        self.deadline = self.clock() + min(duration, MAX_RUMBLE_SECONDS)
        return True

    def set_gain(self, value):
        self.gain = max(0, min(0xFFFF, int(value)))
        if self.playing_id is not None and self.playing_id in self.effects:
            self.play(self.playing_id, 1)

    def stop(self):
        self.playing_id = None
        self.deadline = None
        self.sink.stop()

    def poll(self) -> bool:
        """Auto-stop when the replay length (or safety cap) expires."""
        if self.deadline is not None and self.clock() >= self.deadline:
            self.stop()
            return True
        # Also let the sink enforce its own deadline.
        poll = getattr(self.sink, "poll", None)
        return bool(poll and poll())
