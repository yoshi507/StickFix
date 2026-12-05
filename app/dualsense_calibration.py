"""Experimental standard-DualSense USB calibration protocol.

Protocol commands follow dualshock-tools/ds5-calibration-tool.py and the
independently maintained Sense Calibrator implementation. This code is
restricted to USB 054c:0ce6; it does not support Bluetooth or DualSense Edge.
"""
from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Protocol

SONY_VID = 0x054C
DUALSENSE_PID = 0x0CE6
USB_INTERFACE = 0
INPUT_ENDPOINT = 0x84
# Feature-report payload sizes from the DualSense HID report descriptor.
# The report ID is supplied separately by the USB control-transfer header.
FEATURE_REPORT_LENGTHS = {0x80: 63, 0x81: 63, 0x82: 9, 0x83: 63}
GET_REPORT = 0x01
SET_REPORT = 0x09
CLASS_INTERFACE_IN = 0xA1
CLASS_INTERFACE_OUT = 0x21

NVS_LOCKED = 0x03030201
NVS_UNLOCKED = 0x03030200
NVS_PENDING_REBOOT = 0x15010100


class CalibrationError(RuntimeError):
    pass


class UnsupportedController(CalibrationError):
    pass


class ProtocolMismatch(CalibrationError):
    pass


class UnsafeState(CalibrationError):
    pass


class UsbTransport(Protocol):
    idVendor: int
    idProduct: int

    def ctrl_transfer(self, bmRequestType, bRequest, wValue, wIndex, data_or_wLength, timeout=None): ...
    def is_kernel_driver_active(self, interface): ...
    def detach_kernel_driver(self, interface): ...
    def attach_kernel_driver(self, interface): ...


@dataclass(frozen=True)
class NvsStatus:
    state: str
    raw: int


class DualSenseCalibration:
    """Synchronous, single-session USB protocol wrapper with fail-closed state."""

    def __init__(self, device: UsbTransport, usb_util=None, interface_number: int = USB_INTERFACE):
        if (getattr(device, "idVendor", None), getattr(device, "idProduct", None)) != (SONY_VID, DUALSENSE_PID):
            raise UnsupportedController("Only a standard DualSense (USB 054c:0ce6) is supported.")
        self.device = device
        self.usb_util = usb_util
        self.interface_number = interface_number
        self.detached_kernel_driver = False
        self.closed = False
        self.poisoned = False
        self.unlocked = False
        self.nvs_unknown = False
        self.active_target: int | None = None

    @classmethod
    def connect(cls, usb_module=None) -> "DualSenseCalibration":
        if usb_module is None:
            try:
                import usb.core
                import usb.util
            except ImportError as exc:
                raise CalibrationError("PyUSB is missing. Install python3-usb and reconnect.") from exc
            usb_core, usb_util = usb.core, usb.util
        else:
            usb_core, usb_util = usb_module.core, usb_module.util
        device = usb_core.find(idVendor=SONY_VID, idProduct=DUALSENSE_PID)
        if device is None:
            raise CalibrationError("No standard DualSense found over USB. Bluetooth is not supported.")
        session = None
        try:
            # The DualSense is normally already configured by the kernel.
            # Calling set_configuration() again can return EBUSY while the
            # PlayStation HID driver owns its interface. Reuse the active
            # configuration; only configure the device when it has none.
            try:
                config = device.get_active_configuration()
            except usb_core.USBError:
                device.set_configuration()
                config = device.get_active_configuration()
            hid_interface = None
            for interface in config:
                if any(endpoint.bEndpointAddress == INPUT_ENDPOINT for endpoint in interface):
                    hid_interface = interface.bInterfaceNumber
                    break
            if hid_interface is None:
                raise CalibrationError("Could not identify the DualSense HID interface (USB input endpoint 0x84 missing).")
            session = cls(device, usb_util, hid_interface)
            try:
                if device.is_kernel_driver_active(hid_interface):
                    device.detach_kernel_driver(hid_interface)
                    session.detached_kernel_driver = True
            except (NotImplementedError, AttributeError):
                pass
            usb_util.claim_interface(device, hid_interface)
        except Exception as exc:
            try:
                if session is not None and session.detached_kernel_driver:
                    device.attach_kernel_driver(session.interface_number)
            except Exception:
                pass
            raise CalibrationError(f"Could not claim the controller USB interface: {exc}") from exc
        return session

    def _ensure_ready(self):
        if self.closed:
            raise UnsafeState("USB session is closed.")
        if self.poisoned:
            raise UnsafeState("The controller stopped responding. Power it off, reconnect, and start a new session.")

    def _get(self, report_id: int, payload_size: int) -> bytes:
        self._ensure_ready()
        raw = bytes(self.device.ctrl_transfer(
            CLASS_INTERFACE_IN, GET_REPORT, (3 << 8) | report_id, self.interface_number,
            payload_size + 1, timeout=1500
        ))
        if len(raw) != payload_size + 1 or raw[0] != report_id:
            self.poisoned = True
            raise ProtocolMismatch(f"Unexpected feature report 0x{report_id:02x} response.")
        return raw[1:]

    def _set(self, report_id: int, payload: bytes) -> None:
        self._ensure_ready()
        report_length = FEATURE_REPORT_LENGTHS.get(report_id)
        if report_length is None:
            raise CalibrationError(f"Unknown DualSense feature report 0x{report_id:02x}.")
        if len(payload) > report_length:
            raise CalibrationError(
                f"Feature report 0x{report_id:02x} payload is too long "
                f"({len(payload)} > {report_length})."
            )
        # DualSense firmware silently discards short SET_REPORT payloads.
        # Pad to the report descriptor's declared REPORT_COUNT before sending.
        packet = bytes((report_id,)) + bytes(payload).ljust(report_length, b"\x00")
        try:
            written = self.device.ctrl_transfer(
                CLASS_INTERFACE_OUT, SET_REPORT, (3 << 8) | report_id,
                self.interface_number, packet, timeout=1500
            )
        except Exception:
            self.poisoned = True
            raise
        if written is not None and int(written) != len(packet):
            self.poisoned = True
            raise ProtocolMismatch(f"Short USB write for feature report 0x{report_id:02x}.")

    def _request(self, report_id: int, payload: bytes, response_id: int, response_size: int) -> bytes:
        self._set(report_id, payload)
        try:
            return self._get(response_id, response_size)
        except Exception:
            self.poisoned = True
            raise

    def read_sticks(self, timeout: int = 20):
        """Read one standard 64-byte USB input report (0x01) from interrupt IN."""
        self._ensure_ready()
        try:
            raw = bytes(self.device.read(INPUT_ENDPOINT, 64, timeout=timeout))
        except Exception as exc:
            message = str(exc).lower()
            if "timed out" in message or "timeout" in message:
                return None
            raise CalibrationError(f"Could not read DualSense stick input: {exc}") from exc
        if len(raw) != 64 or raw[0] != 0x01:
            raise ProtocolMismatch("Unexpected DualSense USB input report; expected 64-byte report 0x01.")
        # USB report 0x01: bytes 1..4 are LX, LY, RX, RY (0..255).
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
        """Read NVS state; this sends only the documented status-query command."""
        raw = self._request(0x80, bytes((3, 3)), 0x81, 64)
        if len(raw) < 4:
            self.poisoned = True
            raise ProtocolMismatch("NVS status response was truncated.")
        value = int.from_bytes(raw[:4], "big")
        states = {
            NVS_LOCKED: "locked",
            NVS_UNLOCKED: "unlocked",
            NVS_PENDING_REBOOT: "pending_reboot",
        }
        return NvsStatus(states.get(value, "unknown"), value)

    def _calibration_command(self, operation: int, target: int, expected_status) -> bytes:
        raw = self._request(0x82, bytes((operation, 1, target)), 0x83, 4)
        statuses = expected_status if isinstance(expected_status, tuple) else (expected_status,)
        if raw[:3] != bytes((1, target, 1)) or raw[3] not in statuses:
            expected = ','.join(hex(x) for x in statuses)
            self.poisoned = True
            raise ProtocolMismatch(
                'Calibration response mismatch (expected status ' + expected + ', got ' + raw.hex() + '). '
                'The controller may have accepted the command; reconnect before retrying.'
            )
        return raw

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
        self._calibration_command(2, 1, 0x02)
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
        self._calibration_command(2, 2, 0x02)
        self.active_target = None

    def _nvs_command(self, action: int, key: bytes | None = None) -> None:
        payload = bytes((3, action)) + (key or b"")
        raw = self._request(0x80, payload, 0x81, 64)
        if not raw:
            raise ProtocolMismatch("NVS command returned an empty response.")

    def save_to_memory(self) -> NvsStatus:
        """Persist current RAM calibration using the documented unlock→lock sequence."""
        self._ensure_ready()
        if self.active_target is not None:
            raise UnsafeState("Finish the active calibration phase before saving.")
        before = self.query_nvs_status()
        if before.state != "locked":
            raise UnsafeState(f"Refusing to save: NVS is {before.state}, not confirmed locked.")
        # Never retry unlock. If its response is lost, memory state is unknown.
        try:
            self._nvs_command(2, bytes((101, 50, 64, 12)))
            self.unlocked = True
        except Exception as exc:
            self.nvs_unknown = True
            raise CalibrationError("NVS unlock could not be confirmed. Memory state is unknown. Do not retry; power the controller off (hold PS for 10 seconds) before reconnecting.") from exc

        try:
            self._nvs_command(1)
            self.unlocked = False
        except Exception as lock_error:
            self.nvs_unknown = True
            raise CalibrationError(
                "NVS lock could not be confirmed; memory state is unknown. Do not retry or start another calibration. Power the controller off (hold PS for 10 seconds) before reconnecting."
            ) from lock_error

        status = self.query_nvs_status()
        if status.state != "locked":
            self.nvs_unknown = True
            raise CalibrationError(f"Save sequence ended with NVS state '{status.state}', not locked.")
        return status

    def close(self) -> None:
        if self.closed:
            return
        # If the unlock succeeded but lock failed, one best-effort lock is safe.
        if self.unlocked and not self.poisoned:
            try:
                self._nvs_command(1)
                self.unlocked = False
            except Exception:
                self.nvs_unknown = True
        try:
            if self.usb_util is not None:
                self.usb_util.release_interface(self.device, self.interface_number)
        finally:
            if self.detached_kernel_driver:
                try:
                    self.device.attach_kernel_driver(self.interface_number)
                except Exception:
                    pass
            self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
