"""GTK workflow for guarded, persistent DualSense hardware recalibration."""
from __future__ import annotations

import json
import time
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib

from dualsense_calibration import (
    CalibrationError, CalibrationVerification, DualSenseCalibration, UnsafeState,
    make_calibration_backup, parse_calibration_backup,
)


def _message(parent, title, body, buttons=Gtk.ButtonsType.OK, kind=Gtk.MessageType.INFO, custom_buttons=None):
    dialog = Gtk.MessageDialog(
        transient_for=parent, modal=True, message_type=kind,
        buttons=Gtk.ButtonsType.NONE if custom_buttons else buttons,
        text=title,
    )
    if custom_buttons:
        for label, response in custom_buttons:
            dialog.add_button(label, response)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
    dialog.format_secondary_text(body)
    response = dialog.run()
    dialog.destroy()
    return response


def _range_dialog(parent, session):
    dialog = Gtk.Dialog(title="Calibrate stick range", transient_for=parent, modal=True)
    dialog.add_button("Finish range calibration", Gtk.ResponseType.OK)
    dialog.add_button("Stop", Gtk.ResponseType.CANCEL)
    finish = dialog.get_widget_for_response(Gtk.ResponseType.OK)
    finish.set_sensitive(False)
    content = dialog.get_content_area()
    label = Gtk.Label(label="""Slowly rotate BOTH sticks around their full circular edge.
Complete at least two rotations in each direction.

StickFix is reading the controller's USB input stream. Finish unlocks only after
15 seconds AND all four axes have reached both sides of their travel.""")
    label.set_margin_top(18)
    label.set_margin_bottom(12)
    label.set_margin_start(18)
    label.set_margin_end(18)
    content.pack_start(label, True, True, 0)
    progress = Gtk.ProgressBar()
    content.pack_start(progress, False, False, 8)
    detail = Gtk.Label(label="Waiting for stick movement…")
    detail.set_xalign(0)
    detail.set_margin_start(18)
    detail.set_margin_end(18)
    content.pack_start(detail, False, False, 8)

    extrema = [[255, 0] for _ in range(4)]
    samples = {"count": 0}
    started = time.monotonic()
    failure = {"error": None}

    def tick():
        elapsed = time.monotonic() - started
        try:
            values = session.read_sticks(timeout=1)
        except Exception as exc:
            failure["error"] = exc
            dialog.response(Gtk.ResponseType.CANCEL)
            return False

        if values is not None:
            samples["count"] += 1
            for index, value in enumerate(values):
                extrema[index][0] = min(extrema[index][0], value)
                extrema[index][1] = max(extrema[index][1], value)

        names = ("LX", "LY", "RX", "RY")
        reached = [
            low <= 32 and high >= 223
            for low, high in extrema
        ]
        detail.set_text("   ".join(
            f"{name} {extrema[i][0]:03d}–{extrema[i][1]:03d}"
            for i, name in enumerate(names)
        ) + f"   ·   {samples['count']} samples")

        ready = elapsed >= 15 and samples["count"] >= 100 and all(reached)
        finish.set_sensitive(ready)
        progress.set_fraction(min(1.0, elapsed / 30.0))
        progress.set_text(
            "Range coverage complete" if ready else
            f"{max(0, 15 - int(elapsed))}s minimum · "
            f"{sum(reached)}/4 axes covered"
        )
        progress.set_show_text(True)
        return True

    GLib.timeout_add(20, tick)
    dialog.show_all()
    response = dialog.run()
    dialog.destroy()
    if failure["error"] is not None:
        raise CalibrationError(f"USB stick-input monitoring failed: {failure['error']}") from failure["error"]
    return response == Gtk.ResponseType.OK


def _identity_lines(session):
    """Best-effort firmware/identity + battery + current calibration values."""
    firmware = session.read_firmware_info()
    serial = session.read_serial_number()
    battery = session.read_battery()
    values = session.read_calibration_values()
    lines = [firmware.describe()]
    lines.append(f"Serial {serial}" if serial else "Serial not reported by firmware")
    lines.append(battery.describe().capitalize() if battery else "Battery level unreadable")
    lines.append("Current calibration values: " + ", ".join(str(v) for v in values))
    return firmware, serial, battery, values, "\n".join(lines)


def _battery_gate(parent, battery):
    if battery is None:
        verdict, reason = "warn", "Battery level could not be read from the controller."
    else:
        verdict, reason = battery.gate()
    if verdict == "ok":
        return True
    if verdict == "refuse":
        _message(parent, "Battery check failed", reason, Gtk.ButtonsType.OK, Gtk.MessageType.ERROR)
        return False
    return _message(
        parent, "Battery warning",
        reason + "\n\nKeep the USB cable connected throughout. Continue anyway?",
        Gtk.ButtonsType.NONE, Gtk.MessageType.WARNING,
        custom_buttons=(("Cancel", Gtk.ResponseType.CANCEL), ("Continue", Gtk.ResponseType.OK)),
    ) == Gtk.ResponseType.OK


def _save_backup_file(parent, backup):
    dialog = Gtk.FileChooserDialog(
        title="Save calibration backup", transient_for=parent,
        action=Gtk.FileChooserAction.SAVE)
    dialog.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                       Gtk.STOCK_SAVE, Gtk.ResponseType.OK)
    dialog.set_do_overwrite_confirmation(True)
    dialog.set_current_name("stickfix-dualsense-calibration-backup.json")
    path = None
    if dialog.run() == Gtk.ResponseType.OK:
        path = dialog.get_filename()
    dialog.destroy()
    if not path:
        return None
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(backup, handle, indent=2)
        handle.write("\n")
    return path


def export_calibration_backup(parent, on_status=None):
    """Read identity/battery/calibration values and export a backup JSON."""
    session = None
    try:
        if on_status:
            on_status("Reading controller calibration…")
        session = DualSenseCalibration.connect()
        firmware, serial, battery, values, identity = _identity_lines(session)
        backup = make_calibration_backup(values, firmware, serial)
        path = _save_backup_file(parent, backup)
        if not path:
            return False
        _message(parent, "Calibration backup saved",
                 identity + f"\n\nSaved to {path}",
                 Gtk.ButtonsType.OK, Gtk.MessageType.INFO)
        return True
    except Exception as exc:
        _message(parent, "Backup export failed", str(exc),
                 Gtk.ButtonsType.OK, Gtk.MessageType.ERROR)
        return False
    finally:
        if session is not None:
            session.close()
        if on_status:
            on_status("Ready")


def restore_calibration_backup(parent, on_status=None):
    """Restore a backup: write values, read-back verify, save to NVS, verify."""
    chooser = Gtk.FileChooserDialog(
        title="Restore calibration backup", transient_for=parent,
        action=Gtk.FileChooserAction.OPEN)
    chooser.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                        Gtk.STOCK_OPEN, Gtk.ResponseType.OK)
    path = chooser.get_filename() if chooser.run() == Gtk.ResponseType.OK else None
    chooser.destroy()
    if not path:
        return False
    session = None
    try:
        with open(path, encoding="utf-8") as handle:
            backup = parse_calibration_backup(json.load(handle))
        if on_status:
            on_status("Checking controller before restore…")
        session = DualSenseCalibration.connect()
        firmware, serial, battery, current, identity = _identity_lines(session)
        nvs = session.query_nvs_status()
        if nvs.state != "locked":
            raise UnsafeState(
                f"Controller NVS is '{nvs.state}', not confirmed locked. Nothing was restored.")
        backup_serial = (backup.get("controller") or {}).get("serial_number")
        if backup_serial and serial and backup_serial != serial:
            raise UnsafeState(
                f"This backup belongs to controller {backup_serial}, but the connected "
                f"controller is {serial}. Refusing to restore another controller's calibration.")
        serial_note = (
            "Serial numbers match." if backup_serial and serial else
            "WARNING: serial could not be verified for this backup/controller pair.")
        if not _battery_gate(parent, battery):
            return False
        if _message(
            parent, "Restore this calibration?",
            identity + f"\n\n{serial_note}\nBackup created {backup.get('created_at', 'unknown')}"
            f"\nRestore values: " + ", ".join(str(v) for v in backup["values"])
            + "\n\nStickFix will write these values, verify them by read-back, "
              "save them to controller NVS, then read them back again. "
              "This uses the same experimental protocol as calibration.",
            Gtk.ButtonsType.NONE, Gtk.MessageType.WARNING,
            custom_buttons=(("Cancel", Gtk.ResponseType.CANCEL),
                            ("Restore and save", Gtk.ResponseType.OK)),
        ) != Gtk.ResponseType.OK:
            return False
        if on_status:
            on_status("Restoring calibration…")
        verification = session.restore_calibration(backup["values"])
        _message(parent, "Calibration restored",
                 verification.describe()
                 + "\n\nNVS reports locked. Power-cycle the controller and test on your PS5.",
                 Gtk.ButtonsType.OK, Gtk.MessageType.INFO)
        return True
    except Exception as exc:
        _message(parent, "Restore stopped", str(exc),
                 Gtk.ButtonsType.OK, Gtk.MessageType.ERROR)
        return False
    finally:
        if session is not None:
            session.close()
        if on_status:
            on_status("Ready")



def run_hardware_calibration(parent, on_status=None):
    """Run the complete centre → range → explicit persistent-save workflow."""
    session = None
    phase_incomplete = False

    if _message(
        parent,
        "Before you continue",
        """This writes new calibration values to the controller itself, so they can be used by your PS5.

• Use a standard DualSense connected by a USB data cable (not Bluetooth).
• Charge it to at least 50% and keep it plugged in throughout.
• Put it on a stable surface; do not touch the sticks during centre capture.
• Range calibration requires moving both sticks fully around their edges.
• This cannot repair worn or damaged stick hardware. Calibration can make a worn stick behave worse.
• StickFix first reads the firmware identity, battery level and current calibration values, and offers to export a backup you can restore later.

Continue only if you accept these risks.""",
        Gtk.ButtonsType.NONE,
        Gtk.MessageType.WARNING,
        custom_buttons=(("Cancel", Gtk.ResponseType.CANCEL), ("Continue", Gtk.ResponseType.OK)),
    ) != Gtk.ResponseType.OK:
        return False

    if on_status:
        on_status("Preparing USB calibration…")

    try:
        session = DualSenseCalibration.connect()
        nvs = session.query_nvs_status()
        if nvs.state != "locked":
            raise UnsafeState(
                f"Controller NVS is '{nvs.state}', not confirmed locked. "
                "No calibration was started. Power-cycle the controller and try again."
            )

        firmware, serial, battery, before_values, identity = _identity_lines(session)
        if not _battery_gate(parent, battery):
            return False
        backup_choice = _message(
            parent,
            "Controller identified",
            identity + "\n\nExport a backup of the current calibration before changing it? "
            "You can restore it later with 'Restore calibration backup'.",
            Gtk.ButtonsType.NONE,
            Gtk.MessageType.INFO,
            custom_buttons=(("Cancel", Gtk.ResponseType.CANCEL),
                            ("Continue without backup", Gtk.ResponseType.NO),
                            ("Save backup first", Gtk.ResponseType.YES)),
        )
        if backup_choice == Gtk.ResponseType.CANCEL:
            return False
        if backup_choice == Gtk.ResponseType.YES:
            saved = _save_backup_file(
                parent, make_calibration_backup(before_values, firmware, serial))
            if not saved:
                return False
            if on_status:
                on_status(f"Backup saved to {saved}")

        if _message(
            parent,
            "Centre calibration",
            """Place the controller flat and leave BOTH sticks completely untouched.

StickFix first checks the live USB stick readings for stability. If the sticks are moving, it will refuse to start centre calibration.""",
            Gtk.ButtonsType.OK_CANCEL,
            Gtk.MessageType.INFO,
        ) != Gtk.ResponseType.OK:
            return False

        if on_status:
            on_status("Checking that the sticks are stationary…")
        stable_samples = session.check_center_stable()
        if on_status:
            on_status(f"Centre stable ({stable_samples} samples). Capturing…")

        phase_incomplete = True
        session.begin_center()
        for _ in range(3):
            session.sample_center()
            time.sleep(0.15)
        session.finish_center()
        phase_incomplete = False

        if _message(
            parent,
            "Range calibration",
            """Next, both sticks need to travel through their full range. Rotate them slowly around the outer edge, completing at least two full rotations in each direction.

StickFix will monitor all four axes and will not enable Finish until each axis reaches both ends of its travel.""",
            Gtk.ButtonsType.OK_CANCEL,
            Gtk.MessageType.INFO,
        ) != Gtk.ResponseType.OK:
            raise CalibrationError(
                "Calibration was stopped after centre capture. The controller has temporary unsaved calibration; power it off (hold PS for 10 seconds) before using it or starting again."
            )

        if on_status:
            on_status("Capturing and measuring full stick range…")
        # Confirm the interrupt input endpoint is available before opening the
        # range session; a missing stream must not leave a half-started session.
        if session.read_sticks(timeout=1000) is None:
            raise CalibrationError("No DualSense USB stick-input report arrived. Range calibration was not started.")
        phase_incomplete = True
        session.begin_range()
        if not _range_dialog(parent, session):
            raise CalibrationError(
                "Range capture was interrupted. The controller may have an open calibration session. Power it off (hold PS for 10 seconds) before reconnecting or trying again."
            )
        session.finish_range()
        phase_incomplete = False

        if _message(
            parent,
            "Save calibration to controller memory?",
            """The centre and range calibration is now active in controller memory. It is not yet confirmed as saved permanently.

Choose Save to run the controller's NVS unlock → lock sequence. StickFix will check that NVS reports locked afterwards, then read the calibration values back and compare them with the pre-calibration backup values.

Do you want to save these calibration values?""",
            Gtk.ButtonsType.YES_NO,
            Gtk.MessageType.WARNING,
        ) != Gtk.ResponseType.YES:
            raise CalibrationError(
                "Calibration was not saved. It is temporary until the controller is powered off; hold the PS button for 10 seconds to return to the previous saved calibration."
            )

        if on_status:
            on_status("Saving calibration to controller memory…")
        status = session.save_to_memory()
        if status.state != "locked":
            raise CalibrationError("Save completed without a confirmed locked NVS state.")
        if on_status:
            on_status("Verifying saved calibration by read-back…")
        verification = CalibrationVerification(
            before_values, session.read_calibration_values())
        if on_status:
            on_status("Hardware calibration saved and read back.")

        _message(
            parent,
            "Calibration save sequence completed",
            "The controller acknowledged the calibration steps and NVS now reports LOCKED.\n\n"
            + verification.describe()
            + "\n\nDisconnect safely, power-cycle the controller, then connect it to your PS5 "
              "and run a drift test — that is the final confirmation.\n\n"
              "If the drift remains, the stick may be mechanically worn.",
            Gtk.ButtonsType.OK,
            Gtk.MessageType.INFO,
        )
        return True

    except Exception as exc:
        warning = str(exc)
        if phase_incomplete:
            warning += (
                "\n\nA calibration phase may be left open. Do not start another pass. "
                "Power the controller off (hold PS for 10 seconds), then reconnect it."
            )
        _message(
            parent, "Hardware calibration stopped", warning,
            Gtk.ButtonsType.OK, Gtk.MessageType.ERROR,
        )
        return False

    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                _message(
                    parent,
                    "Controller cleanup warning",
                    "StickFix could not confirm USB cleanup. If NVS may be unlocked, do not begin another calibration. Power off the controller and reconnect it before further use.",
                    Gtk.ButtonsType.OK,
                    Gtk.MessageType.ERROR,
                )
        if on_status:
            on_status("Ready")
