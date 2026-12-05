"""Guarded USB protocol for standard Sony DualSense stick calibration.

Protocol research credit: Paolo "the_al", dualshock-tools/ds4-tools.
This module deliberately exposes individual, verified steps; the UI must obtain
explicit confirmation before calling unlock_persistent().
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

SONY_VID = 0x054C
DUALSENSE_PID = 0x0CE6
DUALSENSE_EDGE_PID = 0x0DF2
USB_INTERFACE = 0
HID_GET_REPORT = 0x01
HID_SET_REPORT = 0x09
HID_CLASS_INTERFACE_IN = 0xA1
HID_CLASS_INTERFACE_OUT = 0x21


class CalibrationError(RuntimeError):
    """Base error for controller protocol and safety failures."""


class UnsupportedController(CalibrationError):
    """Raised unless the connected device is a standard DualSense."""


class ProtocolMismatch(CalibrationError):
    """Raised when a controller response differs from the expected response."""


class UnsafeState(CalibrationError):
    """Raised when an operation is attempted in an unsafe session state."""


class UsbTransport(Protocol):
    idVendor: int
    idProduct: int

    def ctrl_transfer(self, bmRequestType, bRequest, wValue, wIndex, data_or_wLength, timeout=None): ...
    def is_kernel_driver_active(self, interface): ...
    def detach_kernel_driver(self, interface): ...
    def attach_kernel_driver(self, interface): ...


@dataclass(frozen=True)
class CalibrationStatus:
    target: str
    ready: bool
    raw: bytes


class DualSenseCalibration:
    """One USB session. No writes occur until explicitly unlocked by the caller."""

    TARGET_CENTRE = 1
    TARGET_RANGE = 2
    @staticmethod
    def EXPECTED_READY(target: int) -> bytes:
        return bytes((1, target, 1, 0xFF))

    def __init__(self, device: UsbTransport):
        if getattr(device, "idVendor", None) != SONY_VID or getattr(device, "idProduct", None) != DUALSENSE_PID:
            raise UnsupportedController(
                "Only a standard DualSense (054C:0CE6) is supported. "
                "DualSense Edge and other controllers are rejected."
            )
        self.device = device
        self.unlocked = False
        self.closed = False
        self.active_target: int | None = None
        self.detached_kernel_driver = False

    @classmethod
    def connect(cls, usb_module=None) -> "DualSenseCalibration":
        """Find and claim a wired standard DualSense using PyUSB."""
        if usb_module is None:
            try:
                import usb.core as usb_core
                import usb.util as usb_util
            except ImportError as exc:
                raise CalibrationError(
                    "PyUSB is required. Install python3-usb (or python3-pyusb)."
                ) from exc
        else:
            usb_core, usb_util = usb_module.core, usb_module.util

        device = usb_core.find(idVendor=SONY_VID, idProduct=DUALSENSE_PID)
        if device is None:
            raise CalibrationError(
                "No standard DualSense found over USB. Connect it with a data cable; "
                "Bluetooth is not supported for hardware calibration."
            )
        try:
            device.set_configuration()
            if device.is_kernel_driver_active(USB_INTERFACE):
                device.detach_kernel_driver(USB_INTERFACE)
                detached = True
            else:
                detached = False
            usb_util.claim_interface(device, USB_INTERFACE)
        except Exception as exc:
            raise CalibrationError(f"Could not claim the DualSense USB interface: {exc}") from exc

        session = cls(device)
        session.detached_kernel_driver = detached
        session._usb_util = usb_util
        return session

    def _ensure_open(self):
        if self.closed:
            raise UnsafeState("The USB calibration session is closed.")

    def get_feature_report(self, report_id: int, payload_size: int) -> bytes:
        self._ensure_open()
        response = self.device.ctrl_transfer(
            HID_CLASS_INTERFACE_IN, HID_GET_REPORT, report_id,
            USB_INTERFACE, payload_size + 1, timeout=1500
        )
        raw = bytes(response)
        if len(raw) != payload_size + 1 or raw[0] != report_id:
            raise ProtocolMismatch(
                f"Feature report 0x{report_id:02X} had an unexpected length or report ID."
            )
        return raw[1:]

    def set_feature_report(self, report_id: int, payload: bytes) -> None:
        self._ensure_open()
        packet = bytes((report_id,)) + bytes(payload)
        written = self.device.ctrl_transfer(
            HID_CLASS_INTERFACE_OUT, HID_SET_REPORT,
            (3 << 8) | report_id, USB_INTERFACE, packet, timeout=1500
        )
        if written is not None and int(written) != len(packet):
            raise ProtocolMismatch(
                f"Controller accepted only {written} of {len(packet)} report bytes."
            )

    def _send_calibration_command(self, operation: int, target: int) -> CalibrationStatus:
        if target not in (self.TARGET_CENTRE, self.TARGET_RANGE):
            raise ValueError("Unknown calibration target.")
        self.set_feature_report(0x82, bytes((operation, 1, target)))
        raw = self.get_feature_report(0x83, 4)
        expected = self.EXPECTED_READY(target)
        if raw != expected:
            raise ProtocolMismatch(
                "The controller did not echo the expected calibration-ready state "
                f"(target {target}, response {raw.hex()}). Operation stopped."
            )
        return CalibrationStatus(
            target="centre" if target == self.TARGET_CENTRE else "range",
            ready=True,
            raw=raw,
        )

    def unlock_persistent(self, *, confirmed: bool = False) -> None:
        """Unlock controller NVS. Caller must have shown an explicit warning."""
        self._ensure_open()
        if not confirmed:
            raise UnsafeState("Persistent calibration requires explicit user confirmation.")
        if self.unlocked:
            raise UnsafeState("Persistent storage is already unlocked.")
        # Reverse-engineered DualSense factory-service unlock sequence.
        self.set_feature_report(0x80, bytes((3, 2, 101, 50, 64, 12)))
        self.unlocked = True
        try:
            status = self.read_nvs_status()
            if status != "unlocked(permanent)":
                raise ProtocolMismatch(
                    f"Controller did not confirm NVS unlock (status: {status})."
                )
        except Exception:
            # Best effort: never leave a possibly unlocked NVS session behind.
            try:
                self.lock_persistent()
            finally:
                raise

    def read_nvs_status(self) -> str:
        """Read the controller's NVS mirror status using the research status command."""
        self._ensure_open()
        self.set_feature_report(0x80, bytes((3, 3)))
        payload = self.get_feature_report(0x81, 64)
        if len(payload) < 4:
            raise ProtocolMismatch("NVS status report was too short.")
        code = int.from_bytes(payload[:4], "big")
        return {
            0x03030200: "unlocked(permanent)",
            0x03030201: "locked(temporary)",
            0x15010100: "pending_reboot",
        }.get(code, f"unknown({code:#010x})")

    def begin_centre(self) -> CalibrationStatus:
        return self._send_calibration_command(1, self.TARGET_CENTRE)

    def sample_centre(self) -> CalibrationStatus:
        if self.active_target != self.TARGET_CENTRE:
            raise UnsafeState("Centre sampling has not been started.")
        return self._send_calibration_command(3, self.TARGET_CENTRE)

    def _finish_calibration(self, target: int) -> None:
        self.set_feature_report(0x82, bytes((2, 1, target)))
        raw = self.get_feature_report(0x83, 4)
        expected = bytes((1, target, 1, 2))
        if raw != expected:
            raise ProtocolMismatch(
                "The controller did not confirm calibration completion "
                f"(target {target}, response {raw.hex()})."
            )

    def finish_centre(self) -> None:
        if self.active_target != self.TARGET_CENTRE:
            raise UnsafeState("Centre calibration is not active.")
        self._finish_calibration(self.TARGET_CENTRE)
        self.active_target = None

    def begin_range(self) -> CalibrationStatus:
        return self._send_calibration_command(1, self.TARGET_RANGE)

    def finish_range(self) -> None:
        if self.active_target != self.TARGET_RANGE:
            raise UnsafeState("Range calibration is not active.")
        self._finish_calibration(self.TARGET_RANGE)
        self.active_target = None

    def start(self, target: str) -> CalibrationStatus:
        if self.active_target is not None:
            raise UnsafeState("Another calibration operation is already active.")
        if target == "centre":
            result = self.begin_centre()
            self.active_target = self.TARGET_CENTRE
        elif target == "range":
            result = self.begin_range()
            self.active_target = self.TARGET_RANGE
        else:
            raise ValueError("target must be 'centre' or 'range'")
        return result

    def sample(self) -> CalibrationStatus:
        return self.sample_centre()

    def finish(self) -> None:
        if self.active_target == self.TARGET_CENTRE:
            self.finish_centre()
        elif self.active_target == self.TARGET_RANGE:
            self.finish_range()
        else:
            raise UnsafeState("No calibration operation is active.")

    def lock_persistent(self) -> None:
        self._ensure_open()
        if self.unlocked:
            # Always attempt to re-lock, including after a failed calibration step.
            self.set_feature_report(0x80, bytes((3, 1)))
            self.unlocked = False
            status = self.read_nvs_status()
            if status != "locked(temporary)":
                raise ProtocolMismatch(
                    f"Controller did not confirm NVS re-lock (status: {status})."
                )

    def close(self) -> None:
        if self.closed:
            return
        lock_error = None
        try:
            self.lock_persistent()
        except Exception as exc:  # cleanup must still release the USB interface
            lock_error = exc
        try:
            usb_util = getattr(self, "_usb_util", None)
            if usb_util is not None:
                usb_util.release_interface(self.device, USB_INTERFACE)
        finally:
            if self.detached_kernel_driver:
                try:
                    self.device.attach_kernel_driver(USB_INTERFACE)
                except Exception:
                    pass
            self.closed = True
        if lock_error is not None:
            raise CalibrationError(f"Could not confirm NVS re-lock: {lock_error}") from lock_error

    def __enter__(self):
        self._ensure_open()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
