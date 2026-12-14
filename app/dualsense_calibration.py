"""DualSense calibration over Linux hidraw feature reports.

The kernel's usbhid/playstation drivers remain attached. This mirrors the
feature-report API used by WebHID calibrators and avoids detaching the USB
interface underneath the kernel HID stack.
"""
from __future__ import annotations

from dataclasses import dataclass
import binascii
from datetime import datetime, timezone
import fcntl
import glob
import json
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
FEATURE_REPORT_LENGTHS = {0x20: 63, 0x80: 63, 0x81: 63, 0x82: 9, 0x83: 63}

# In-memory stick-module ("finetune") calibration values: 12 little-endian
# uint16s read with test command (12, 2) and written with (12, 1) on the
# 0x80/0x81 channel, as documented by the dualshock-tools research.
CALIBRATION_VALUE_LABELS = ("LL", "LT", "RL", "RT", "LR", "LB", "RR", "RB", "LX", "LY", "RX", "RY")
BACKUP_SCHEMA = "stickfix-dualsense-calibration-backup"
BACKUP_SCHEMA_VERSION = 1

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


@dataclass(frozen=True)
class FirmwareInfo:
    build_date: str
    build_time: str
    firmware_type: int
    firmware_series: int
    hardware_info: int
    firmware_version: int
    update_version: int
    sbl_version: int
    venom_version: int
    spider_version: int

    @property
    def board_model(self) -> str:
        return board_model_for_hardware(self.hardware_info)

    def describe(self) -> str:
        return (
            f"Board {self.board_model} · firmware 0x{self.firmware_version:08x} "
            f"(built {self.build_date} {self.build_time}) · "
            f"HW 0x{self.hardware_info:08x} · update 0x{self.update_version:04x}"
        )


def board_model_for_hardware(hardware_info: int) -> str:
    code = (hardware_info >> 8) & 0xFF
    return {
        0x03: "BDM-010", 0x04: "BDM-020", 0x05: "BDM-030", 0x06: "BDM-040",
        0x07: "BDM-050", 0x08: "BDM-050", 0x09: "BDM-060R",
        0x11: "BDM-060M", 0x13: "BDM-060X",
    }.get(code, "Unknown")


def parse_firmware_info(payload: bytes) -> FirmwareInfo:
    """Parse the 63-byte payload of feature report 0x20 (report ID stripped).

    Layout follows hid-playstation / dualshock-tools: ASCII build date/time,
    then little-endian type/series/hardware/firmware fields.
    """
    payload = bytes(payload)
    if len(payload) != FEATURE_REPORT_LENGTHS[0x20]:
        raise ProtocolMismatch(
            f"Unexpected firmware-info length ({len(payload)}; expected 63).")
    def text(start, length):
        return payload[start:start + length].decode("ascii", "replace").strip("\x00 ")
    def u16(offset):
        return int.from_bytes(payload[offset:offset + 2], "little")
    def u32(offset):
        return int.from_bytes(payload[offset:offset + 4], "little")
    return FirmwareInfo(
        build_date=text(0, 11), build_time=text(11, 8),
        firmware_type=u16(19), firmware_series=u16(21),
        hardware_info=u32(23), firmware_version=u32(27),
        update_version=u16(43), sbl_version=u32(47),
        venom_version=u32(51), spider_version=u32(55),
    )


@dataclass(frozen=True)
class BatteryStatus:
    percent: int | None  # approximate; controller reports 0-10 steps
    state: str  # discharging | charging | complete | error | unknown
    raw_level: int
    raw_state: int

    @property
    def charging(self) -> bool:
        return self.state in ("charging", "complete")

    def describe(self) -> str:
        if self.percent is None:
            return f"battery state {self.state} (raw 0x{self.raw_state:x}{self.raw_level:x})"
        suffix = {"charging": ", charging", "complete": ", fully charged"}.get(self.state, "")
        return f"battery ~{self.percent}%{suffix}"

    def gate(self, minimum: int = 50) -> tuple[str, str]:
        """Return (verdict, reason): 'ok', 'warn' (user may confirm) or 'refuse'."""
        if self.state == "error":
            return "refuse", "The controller reports a battery/charging error. Fix that before calibrating."
        if self.percent is None:
            return "warn", "Battery level could not be read."
        if self.percent >= minimum or self.state == "complete":
            return "ok", ""
        if self.charging:
            return "warn", f"Battery is ~{self.percent}% (charging); {minimum}%+ is recommended."
        return "refuse", f"Battery is ~{self.percent}% and not charging; charge to at least {minimum}% first."


def parse_battery_status(status_byte: int) -> BatteryStatus:
    """Parse the status byte (offset 53 of the 64-byte USB input report)."""
    level = status_byte & 0x0F
    state_code = (status_byte >> 4) & 0x0F
    if state_code == 0:
        return BatteryStatus(min(level * 10 + 5, 100), "discharging", level, state_code)
    if state_code == 1:
        return BatteryStatus(min(level * 10 + 5, 100), "charging", level, state_code)
    if state_code == 2:
        return BatteryStatus(100, "complete", level, state_code)
    if state_code in (0x0A, 0x0B, 0x0F):
        return BatteryStatus(None, "error", level, state_code)
    return BatteryStatus(None, "unknown", level, state_code)


@dataclass(frozen=True)
class CalibrationVerification:
    before: tuple
    after: tuple

    @property
    def changed(self) -> bool:
        return self.before != self.after

    def describe(self) -> str:
        fmt = lambda values: ", ".join(
            f"{label}={value}" for label, value in zip(CALIBRATION_VALUE_LABELS, values))
        change = "changed" if self.changed else "unchanged (already matched, or calibration produced identical values)"
        return f"Read-back calibration values {change}.\nBefore: {fmt(self.before)}\nAfter:  {fmt(self.after)}"


def validate_calibration_values(values) -> tuple:
    values = tuple(values)
    if len(values) != len(CALIBRATION_VALUE_LABELS):
        raise CalibrationError(
            f"Calibration data must contain {len(CALIBRATION_VALUE_LABELS)} values; got {len(values)}.")
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFF:
            raise CalibrationError(f"Calibration value {value!r} is not a uint16 (0-65535).")
    return values


def _backup_checksum(values, serial_number, hardware_info) -> str:
    canonical = json.dumps(
        {"values": list(values), "serial_number": serial_number,
         "hardware_info": hardware_info},
        sort_keys=True, separators=(",", ":")).encode()
    return f"{binascii.crc32(canonical) & 0xFFFFFFFF:08x}"


def make_calibration_backup(values, firmware: FirmwareInfo | None = None,
                            serial_number: str | None = None) -> dict:
    values = validate_calibration_values(values)
    hardware_info = firmware.hardware_info if firmware else None
    return {
        "schema": BACKUP_SCHEMA,
        "schema_version": BACKUP_SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "controller": {
            "model": "DualSense (USB 054c:0ce6)",
            "serial_number": serial_number,
            "board_model": firmware.board_model if firmware else None,
            "hardware_info": hardware_info,
            "firmware_version": firmware.firmware_version if firmware else None,
            "firmware_build": (
                f"{firmware.build_date} {firmware.build_time}" if firmware else None),
        },
        "labels": list(CALIBRATION_VALUE_LABELS),
        "values": list(values),
        "checksum_crc32": _backup_checksum(values, serial_number, hardware_info),
        "notice": (
            "In-memory stick-module calibration values read from the controller. "
            "Restoring writes these values back and saves them to NVS; it is the "
            "same experimental reverse-engineered protocol as calibration itself."),
    }


def parse_calibration_backup(data) -> dict:
    """Validate a backup dict (schema, labels, bounds, CRC). Returns it normalised."""
    if not isinstance(data, dict) or data.get("schema") != BACKUP_SCHEMA:
        raise CalibrationError("This is not a StickFix DualSense calibration backup file.")
    if data.get("schema_version") != BACKUP_SCHEMA_VERSION:
        raise CalibrationError(
            f"Unsupported backup schema version {data.get('schema_version')!r}.")
    if tuple(data.get("labels") or ()) != CALIBRATION_VALUE_LABELS:
        raise CalibrationError("Backup calibration labels do not match this StickFix version.")
    values = validate_calibration_values(data.get("values") or ())
    controller = data.get("controller") or {}
    expected = _backup_checksum(
        values, controller.get("serial_number"), controller.get("hardware_info"))
    if data.get("checksum_crc32") != expected:
        raise CalibrationError("Backup checksum mismatch — the file is corrupted or was edited.")
    return {**data, "values": list(values), "controller": controller}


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
        raw = self._read_input_report(timeout=timeout)
        return None if raw is None else tuple(raw[1:5])

    def _read_input_report(self, timeout: int = 20):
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
        return raw

    def read_battery(self, attempts: int = 50) -> BatteryStatus | None:
        """Read actual battery level/state from the USB input report status byte."""
        for _ in range(max(1, attempts)):
            raw = self._read_input_report(timeout=20)
            if raw is not None:
                return parse_battery_status(raw[53])
            time.sleep(0.01)
        return None

    def read_firmware_info(self) -> FirmwareInfo:
        return parse_firmware_info(self._get(0x20))

    def _test_command(self, device: int, action: int, length: int):
        """Factory test command on 0x80/0x81; None if firmware ignores it."""
        self._set(0x80, bytes((device, action)))
        for _ in range(5):
            raw = self._get(0x81)
            if raw[:3] == bytes((device, action, 2)):
                return raw[3:3 + length]
            time.sleep(0.01)
        return None

    def read_serial_number(self) -> str | None:
        raw = self._test_command(1, 19, 17)
        if not raw:
            return None
        serial = raw.decode("ascii", "ignore").strip("\x00 ")
        return serial or None

    def read_calibration_values(self) -> tuple:
        """Read the 12 in-memory stick-module calibration values (read-back)."""
        self._ensure_ready()
        if self.active_target is not None:
            raise UnsafeState("Finish the active calibration phase before reading calibration values.")
        self._set(0x80, bytes((12, 2)))
        time.sleep(0.1)
        raw = self._get(0x81)
        if raw[0] != 12 or raw[1] not in (2, 4) or raw[2] != 2:
            self.poisoned = True
            raise ProtocolMismatch(
                "Controller did not return stick-module calibration data "
                f"(reply prefix {raw[:3].hex()}). It may be a clone or unsupported firmware; "
                "reconnect before retrying.")
        return validate_calibration_values(
            int.from_bytes(raw[3 + i * 2:5 + i * 2], "little") for i in range(12))

    def write_calibration_values(self, values) -> tuple:
        """Write calibration values to controller memory and verify by read-back.

        This changes the live (in-memory) calibration only; call
        save_to_memory() to persist it in NVS.
        """
        self._ensure_ready()
        if self.active_target is not None:
            raise UnsafeState("Finish the active calibration phase before writing calibration values.")
        values = validate_calibration_values(values)
        payload = bytes((12, 1)) + b"".join(
            value.to_bytes(2, "little") for value in values)
        self._set(0x80, payload)
        time.sleep(0.1)
        read_back = self.read_calibration_values()
        if read_back != values:
            raise ProtocolMismatch(
                "Calibration write did not verify: controller read-back differs "
                f"(wrote {list(values)}, read {list(read_back)}). "
                "Nothing was saved to NVS; power-cycle the controller to discard the live values.")
        return read_back

    def restore_calibration(self, values) -> CalibrationVerification:
        """Write backed-up values, verify, persist to NVS, verify again."""
        before = self.read_calibration_values()
        self.write_calibration_values(values)
        self.save_to_memory()
        after = self.read_calibration_values()
        if after != validate_calibration_values(values):
            raise ProtocolMismatch(
                "Restore saved to NVS but final read-back differs from the backup. "
                "Power-cycle and re-check before recalibrating.")
        return CalibrationVerification(before, after)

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
