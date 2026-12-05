"""DualSense calibration over Linux hidraw feature reports.

The kernel's usbhid/playstation drivers remain attached. This mirrors the
feature-report API used by WebHID calibrators and avoids detaching the USB
interface underneath the kernel HID stack.
"""
from __future__ import annotations

from dataclasses import dataclass
import fcntl
import glob
import os
import select
import struct
import time
from typing import Protocol

SONY_VID = 0x054C
DUALSENSE_PID = 0x0CE6
INPUT_REPORT_ID = 0x01

# Feature report payload lengths from the DualSense HID report descriptor;
# the report ID occupies the first byte of each hidraw ioctl buffer.
FEATURE_REPORT_LENGTHS = {0x80: 63, 0x81: 63, 0x82: 9, 0x83: 63}

NVS_LOCKED = 0x03030201
NVS_UNLOCKED = 0x03030200
NVS_PENDING_REBOOT = 0x15010100


def _ioc(direction: int, size: int, number: int) -> int:
    return (direction << 30) | (size << 16) | (ord("H") << 8) | number


HIDIOCGRAWINFO = _ioc(2, 8, 0x03)


def _hidraw_feature_ioctl(number: int, size: int) -> int:
    # HIDIOCGFEATURE/HIDIOCSFEATURE use _IOC_READ | _IOC_WRITE.
    return _ioc(3, size, number)


class CalibrationError(RuntimeError):
    pass


class UnsupportedController(CalibrationError):
    pass


class ProtocolMismatch(CalibrationError):
    pass


class UnsafeState(CalibrationError):
    pass


class HidrawDevice:
    """One open hidraw node for a standard wired DualSense."""

    def __init__(self, path: str, fd: int, vendor: int, product: int):
        self.path = path
        self.fd = fd
        self.idVendor = vendor
        self.idProduct = product
        self.closed = False

    @classmethod
    def connect(cls) -> "HidrawDevice":
        permission_denied = False
        for path in sorted(glob.glob("/dev/hidraw*")):
            try:
                fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
            except PermissionError:
                permission_denied = True
                continue
            except OSError:
                continue

            try:
                info = bytearray(8)
                fcntl.ioctl(fd, HIDIOCGRAWINFO, info, True)
                _bustype, vendor, product = struct.unpack("=IHH", info)
                if (vendor, product) == (SONY_VID, DUALSENSE_PID):
                    return cls(path, fd, vendor, product)
            except OSError:
                pass
            os.close(fd)

        if permission_denied:
            raise CalibrationError(
                "No access to the DualSense hidraw device. Install the StickFix hidraw udev rule, "
                "unplug and reconnect the controller, then try again."
            )
        raise CalibrationError(
            "No standard DualSense HID device found. Connect a DualSense by USB; Bluetooth is not supported."
        )

    def _ensure_open(self):
        if self.closed:
            raise CalibrationError("The DualSense hidraw device is closed.")

    def get_feature(self, report_id: int) -> bytes:
        self._ensure_open()
        payload_length = FEATURE_REPORT_LENGTHS.get(report_id)
        if payload_length is None:
            raise CalibrationError(f"Unknown DualSense feature report 0x{report_id:02x}.")
        packet = bytearray(payload_length + 1)
        packet[0] = report_id
        fcntl.ioctl(self.fd, _hidraw_feature_ioctl(0x07, len(packet)), packet, True)
        if packet[0] != report_id:
            raise ProtocolMismatch(f"Unexpected feature report 0x{report_id:02x} response.")
        return bytes(packet[1:])

    def set_feature(self, report_id: int, payload: bytes) -> None:
        self._ensure_open()
        report_length = FEATURE_REPORT_LENGTHS.get(report_id)
        if report_length is None:
            raise CalibrationError(f"Unknown DualSense feature report 0x{report_id:02x}.")
        if len(payload) > report_length:
            raise CalibrationError(
                f"Feature report 0x{report_id:02x} payload is too long "
                f"({len(payload)} > {report_length})."
            )
        packet = bytearray(bytes((report_id,)) + bytes(payload).ljust(report_length, b"\x00"))
        fcntl.ioctl(self.fd, _hidraw_feature_ioctl(0x06, len(packet)), packet, True)

    def read_input(self, timeout_ms: int = 20):
        self._ensure_open()
        ready, _, _ = select.select([self.fd], [], [], max(0, timeout_ms) / 1000.0)
        if not ready:
            return None
        try:
            return os.read(self.fd, 64)
        except BlockingIOError:
            return None

    def close(self):
        if not self.closed:
            os.close(self.fd)
            self.closed = True


class CalibrationTransport(Protocol):
    idVendor: int
    idProduct: int

    def get_feature(self, report_id: int) -> bytes: ...
    def set_feature(self, report_id: int, payload: bytes) -> None: ...
    def read_input(self, timeout_ms: int = 20): ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class NvsStatus:
    state: str
    raw: int


class DualSenseCalibration:
    """Synchronous, single-session protocol wrapper with fail-closed state."""

    def __init__(self, device: CalibrationTransport):
        if (getattr(device, "idVendor", None), getattr(device, "idProduct", None)) != (SONY_VID, DUALSENSE_PID):
            raise UnsupportedController("Only a standard DualSense (USB 054c:0ce6) is supported.")
        self.device = device
        self.closed = False
        self.poisoned = False
        self.unlocked = False
        self.nvs_unknown = False
        self.active_target: int | None = None

    @classmethod
    def connect(cls, transport_factory=None) -> "DualSenseCalibration":
        device = (transport_factory or HidrawDevice.connect)()
        try:
            return cls(device)
        except Exception:
            device.close()
            raise

    def _ensure_ready(self):
        if self.closed:
            raise UnsafeState("HID session is closed.")
        if self.poisoned:
            raise UnsafeState("The controller stopped responding. Power it off, reconnect, and start a new session.")

    def _get(self, report_id: int) -> bytes:
        self._ensure_ready()
        try:
            raw = bytes(self.device.get_feature(report_id))
        except Exception:
            self.poisoned = True
            raise
        expected = FEATURE_REPORT_LENGTHS[report_id]
        if len(raw) != expected:
            self.poisoned = True
            raise ProtocolMismatch(
                f"Unexpected feature report 0x{report_id:02x} length ({len(raw)}; expected {expected})."
            )
        return raw

    def _set(self, report_id: int, payload: bytes) -> None:
        self._ensure_ready()
        try:
            self.device.set_feature(report_id, payload)
        except Exception:
            self.poisoned = True
            raise

    def _request(self, report_id: int, payload: bytes, response_id: int) -> bytes:
        self._set(report_id, payload)
        try:
            return self._get(response_id)
        except Exception:
            self.poisoned = True
            raise

    def read_sticks(self, timeout: int = 20):
        """Read one standard 64-byte USB input report (0x01) from hidraw."""
        self._ensure_ready()
        try:
            raw = self.device.read_input(timeout_ms=timeout)
        except Exception as exc:
            raise CalibrationError(f"Could not read DualSense stick input: {exc}") from exc
        if raw is None:
            return None
        raw = bytes(raw)
        if len(raw) != 64 or raw[0] != INPUT_REPORT_ID:
            raise ProtocolMismatch("Unexpected DualSense input report; expected 64-byte report 0x01.")
        return tuple(raw[1:5])

    def check_center_stable(self, duration: float = 2.0, max_span: int = 12, min_samples: int = 20) -> int:
        """Require a stationary resting position before issuing centre-calibration writes."""
        deadline = time.monotonic() + duration
        captured = []
        while time.monotonic() < deadline:
            sample = self.read_sticks(timeout=20)
            if sample is not None:
                captured.append(sample)
            time.sleep(0.005)
        if len(captured) < min_samples:
            raise UnsafeState(
                f"Only {len(captured)} controller input samples arrived; cannot verify a stable centre."
            )
        for axis in range(4):
            values = [sample[axis] for sample in captured]
            if max(values) - min(values) > max_span:
                raise UnsafeState(
                    "Stick input was moving during centre preflight. Leave both sticks untouched and retry."
                )
        return len(captured)

    def query_nvs_status(self) -> NvsStatus:
        raw = self._request(0x80, bytes((3, 3)), 0x81)
        value = int.from_bytes(raw[:4], "big")
        states = {
            NVS_LOCKED: "locked",
            NVS_UNLOCKED: "unlocked",
            NVS_PENDING_REBOOT: "pending_reboot",
        }
        return NvsStatus(states.get(value, "unknown"), value)

    def _calibration_command(self, operation: int, target: int, expected_status=None) -> bytes:
        raw = self._request(0x82, bytes((operation, 1, target)), 0x83)
        # The reply prefix echoes device, target and operation. Finish (opcode 2)
        # is specified as the three-byte response 01 <target> 02; hidraw may
        # expose a fourth trailing byte, which is not part of that reply.
        response_operation = 1 if operation == 3 else operation
        expected_prefix = bytes((1, target, response_operation))
        statuses = expected_status if isinstance(expected_status, tuple) else (
            (expected_status,) if expected_status is not None else ()
        )
        valid_prefix = raw[:3] == expected_prefix
        valid_status = operation == 2 or (len(raw) >= 4 and raw[3] in statuses)
        if not valid_prefix or not valid_status:
            expected = "prefix " + expected_prefix.hex()
            if statuses:
                expected += " / status " + ",".join(hex(x) for x in statuses)
            self.poisoned = True
            raise ProtocolMismatch(
                'Calibration response mismatch (expected ' + expected + ', got ' + raw[:4].hex() + '). '
                'The controller may have accepted the command; reconnect before retrying.'
            )
        return raw[:4]

    def begin_center(self) -> None:
        self._ensure_ready()
        if self.active_target is not None:
            raise UnsafeState("A calibration phase is already active.")
        self._calibration_command(1, 1, 0xFF)
        self.active_target = 1

    def sample_center(self) -> None:
        self._ensure_ready()
        if self.active_target != 1:
            raise UnsafeState("Centre calibration has not been started.")
        self._calibration_command(3, 1, 0xFF)

    def finish_center(self) -> None:
        self._ensure_ready()
        if self.active_target != 1:
            raise UnsafeState("Centre calibration is not active.")
        self._calibration_command(2, 1)
        self.active_target = None

    def begin_range(self) -> None:
        self._ensure_ready()
        if self.active_target is not None:
            raise UnsafeState("A calibration phase is already active.")
        self._calibration_command(1, 2, (0x01, 0xFF))
        self.active_target = 2

    def finish_range(self) -> None:
        self._ensure_ready()
        if self.active_target != 2:
            raise UnsafeState("Range calibration is not active.")
        self._calibration_command(2, 2)
        self.active_target = None

    def _nvs_command(self, action: int, key: bytes | None = None) -> None:
        payload = bytes((3, action)) + (key or b"")
        raw = self._request(0x80, payload, 0x81)
        if not raw:
            raise ProtocolMismatch("NVS command returned an empty response.")

    def save_to_memory(self) -> NvsStatus:
        self._ensure_ready()
        if self.active_target is not None:
            raise UnsafeState("Finish the active calibration phase before saving.")
        before = self.query_nvs_status()
        if before.state != "locked":
            raise UnsafeState(f"Refusing to save: NVS is {before.state}, not confirmed locked.")
        try:
            self._nvs_command(2, bytes((101, 50, 64, 12)))
            self.unlocked = True
        except Exception as exc:
            self.nvs_unknown = True
            raise CalibrationError(
                "NVS unlock could not be confirmed. Memory state is unknown. Do not retry; "
                "power the controller off (hold PS for 10 seconds) before reconnecting."
            ) from exc

        try:
            self._nvs_command(1)
            self.unlocked = False
        except Exception as lock_error:
            self.nvs_unknown = True
            raise CalibrationError(
                "NVS lock could not be confirmed; memory state is unknown. Do not retry or start another "
                "calibration. Power the controller off (hold PS for 10 seconds) before reconnecting."
            ) from lock_error

        status = self.query_nvs_status()
        if status.state != "locked":
            self.nvs_unknown = True
            raise CalibrationError(f"Save sequence ended with NVS state '{status.state}', not locked.")
        return status

    def close(self) -> None:
        if self.closed:
            return
        if self.unlocked and not self.poisoned:
            try:
                self._nvs_command(1)
                self.unlocked = False
            except Exception:
                self.nvs_unknown = True
        try:
            self.device.close()
        finally:
            self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
