"""GTK workflow for guarded, persistent DualSense hardware recalibration."""
from __future__ import annotations

import time
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib

from dualsense_calibration import CalibrationError, DualSenseCalibration, UnsafeState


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
• The previous calibration cannot currently be backed up or restored by StickFix.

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

Choose Save to run the controller's NVS unlock → lock sequence. StickFix will check that NVS reports locked afterwards. This verifies the memory protection state, not a byte-for-byte read-back of calibration data.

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
            on_status("Hardware calibration saved.")

        _message(
            parent,
            "Calibration save sequence completed",
            """The controller acknowledged the calibration steps and NVS now reports LOCKED.

Disconnect safely, power-cycle the controller, then connect it to your PS5 and run a drift test. StickFix cannot independently read back the stored calibration values, so the PS5 test is the final confirmation.

If the drift remains, the stick may be mechanically worn.""",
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
