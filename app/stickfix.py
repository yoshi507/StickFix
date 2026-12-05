#!/usr/bin/env python3
"""StickFix: Linux game-controller diagnostics and live drift correction."""
import errno, fcntl, glob, json, math, os, struct, sys, time
from datetime import datetime, timezone
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GLib

VERSION = "0.3.5"
EV_ABS = 3
ABS_X, ABS_Y, ABS_Z, ABS_RX, ABS_RY, ABS_RZ = 0, 1, 2, 3, 4, 5
AXES = (ABS_X, ABS_Y, ABS_Z, ABS_RX, ABS_RY, ABS_RZ)
EVENT = struct.Struct("@llHHi")
ABSINFO = struct.Struct("=iiiiii")

def ioc_read(number, size):
    return (2 << 30) | (size << 16) | (ord("E") << 8) | number

def ioctl_read(fd, request, size):
    buf = bytearray(size)
    fcntl.ioctl(fd, request, buf, True)
    return bytes(buf)

def normalise(value, minimum, maximum):
    if maximum <= minimum: return 0.0
    centre = (minimum + maximum) / 2.0
    span = max(1.0, maximum - centre if value >= centre else centre - minimum)
    return max(-1.0, min(1.0, (value - centre) / span))

def centre_offset_percent(xs, ys):
    if not xs or not ys: return 0.0
    return min(100.0, math.hypot(sum(xs)/len(xs), sum(ys)/len(ys))*100.0)

def bit_set(bits, code):
    return code // 8 < len(bits) and bool(bits[code//8] & (1 << (code%8)))


def radial_deadzone(x, y, centre_x=0.0, centre_y=0.0, deadzone=0.05):
    """Subtract a measured resting centre, then apply a circular deadzone."""
    x, y = x - centre_x, y - centre_y
    magnitude = math.hypot(x, y)
    deadzone = max(0.0, min(0.95, float(deadzone)))
    if magnitude <= deadzone or magnitude == 0:
        return 0.0, 0.0
    scale = min(1.0, (magnitude - deadzone) / (magnitude * (1.0 - deadzone)))
    return (max(-1.0, min(1.0, x * scale)),
            max(-1.0, min(1.0, y * scale)))

def denormalise(value, minimum, maximum):
    """Convert -1..1 back to the raw ABS range, respecting its midpoint."""
    midpoint = (minimum + maximum) / 2.0
    span = (maximum - midpoint) if value >= 0 else (midpoint - minimum)
    return int(round(max(minimum, min(maximum, midpoint + value * span))))

def ioctl_write(fd, request, value):
    fcntl.ioctl(fd, request, struct.pack("i", int(value)))

class VirtualController:
    """Clone a physical evdev gamepad through uinput while correcting stick axes."""
    UI_SET_EVBIT = 0x40045564
    UI_DEV_CREATE = 0x5501
    UI_DEV_DESTROY = 0x5502
    UI_DEV_SETUP = 0x405c5503
    UI_ABS_SETUP = 0x401c5504
    EVIOCGRAB = 0x40044590
    BIT_IOCTL = {1: 0x40045565, 2: 0x40045566, 3: 0x40045567,
                 4: 0x40045568, 5: 0x4004556d, 17: 0x40045569,
                 18: 0x4004556a, 20: 0x4004556c}
    MAX_CODES = {1: 0x2ff, 2: 0x0f, 3: 0x3f, 4: 0x07,
                 5: 0x10, 17: 0x0f, 18: 0x07, 20: 0x01}

    def __init__(self, source, deadzone, centres):
        self.source, self.deadzone, self.centres = source, deadzone, centres
        self.fd = None
        self.grabbed = False
        self.pairs = [(ABS_X, ABS_Y)]
        if source.right:
            self.pairs.append(source.right)

    def start(self):
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            supported_types = [0, 1, 2, 3, 4, 5, 17, 18, 20]
            for event_type in supported_types:
                if event_type == 0 or self.source.capabilities.get(event_type):
                    ioctl_write(self.fd, self.UI_SET_EVBIT, event_type)
            for event_type, request in self.BIT_IOCTL.items():
                for code in self.source.capabilities.get(event_type, []):
                    ioctl_write(self.fd, request, code)

            bustype, vendor, product, version = self.source.input_id
            name = ("StickFix Virtual " + self.source.name).encode("utf-8")[:79]
            setup = struct.pack("=HHHH80sI", bustype, vendor, product, version, name, 0)
            fcntl.ioctl(self.fd, self.UI_DEV_SETUP, setup)

            # Start the virtual sticks at their corrected resting values, not
            # at the drifting raw values reported by the physical controller.
            corrected_initial = {}
            for pair in self.pairs:
                corrected_initial[pair[0]], corrected_initial[pair[1]] = self._corrected_pair(pair)

            for code, axis in self.source.axes.items():
                initial_value = corrected_initial.get(code, axis["value"])
                abs_setup = struct.pack("=H2xiiiiii", code, initial_value,
                    axis["min"], axis["max"], axis.get("fuzz", 0),
                    axis.get("flat", 0), axis.get("resolution", 0))
                fcntl.ioctl(self.fd, self.UI_ABS_SETUP, abs_setup)

            fcntl.ioctl(self.fd, self.UI_DEV_CREATE)
            fcntl.ioctl(self.source.fd, self.EVIOCGRAB, struct.pack("i", 1))
            self.grabbed = True
        except Exception:
            self.stop()
            raise

    def _corrected_pair(self, pair):
        raw_x = self.source.axes[pair[0]]["value"]
        raw_y = self.source.axes[pair[1]]["value"]
        ax, ay = self.source.axes[pair[0]], self.source.axes[pair[1]]
        x, y = normalise(raw_x, ax["min"], ax["max"]), normalise(raw_y, ay["min"], ay["max"])
        cx, cy = self.centres.get(pair[0], 0.0), self.centres.get(pair[1], 0.0)
        x, y = radial_deadzone(x, y, cx, cy, self.deadzone)
        return (denormalise(x, ax["min"], ax["max"]),
                denormalise(y, ay["min"], ay["max"]))

    def forward(self, events):
        if self.fd is None:
            return
        output = bytearray()
        axis_to_pair = {code: pair for pair in self.pairs for code in pair}
        for sec, usec, event_type, code, value in events:
            if event_type == EV_ABS and code in axis_to_pair:
                pair = axis_to_pair[code]
                x, y = self._corrected_pair(pair)
                output.extend(EVENT.pack(sec, usec, EV_ABS, pair[0], x))
                output.extend(EVENT.pack(sec, usec, EV_ABS, pair[1], y))
            else:
                output.extend(EVENT.pack(sec, usec, event_type, code, value))
        view = memoryview(output)
        while view:
            written = os.write(self.fd, view)
            view = view[written:]

    def stop(self):
        if self.grabbed and self.source and self.source.fd is not None:
            try:
                fcntl.ioctl(self.source.fd, self.EVIOCGRAB, struct.pack("i", 0))
            except OSError:
                pass
            self.grabbed = False
        if self.fd is not None:
            try:
                fcntl.ioctl(self.fd, self.UI_DEV_DESTROY)
            except OSError:
                pass
            os.close(self.fd)
            self.fd = None

class InputDevice:
    def __init__(self, path):
        self.path = path
        self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            raw = ioctl_read(self.fd, ioc_read(0x06, 256), 256)
            self.name = raw.split(b"\0", 1)[0].decode("utf-8", "replace") or "Unknown controller"
            self.input_id = struct.unpack("=HHHH", ioctl_read(self.fd, ioc_read(0x02, 8), 8))
            evbits = ioctl_read(self.fd, ioc_read(0x20, 4), 4)
            self.capabilities = {}
            for event_type in range(1, 0x20):
                if bit_set(evbits, event_type):
                    size = 96 if event_type in (1, 3) else 32
                    bits_for_type = ioctl_read(self.fd, ioc_read(0x20 + event_type, size), size)
                    limit = self._max_code(event_type)
                    if limit >= 0:
                        self.capabilities[event_type] = [c for c in range(limit + 1) if bit_set(bits_for_type, c)]
            keybits = ioctl_read(self.fd, ioc_read(0x20 + 1, 96), 96)
            lower_name = self.name.lower()
            self.is_gamepad = bit_set(keybits, 0x120) or bit_set(keybits, 0x130) or any(word in lower_name for word in ("controller", "gamepad", "joystick", "dualsense", "playstation", "xbox"))
            bits = ioctl_read(self.fd, ioc_read(0x20 + EV_ABS, 64), 64)
            self.axes = {}
            for code in self.capabilities.get(EV_ABS, []):
                if bit_set(bits, code):
                    raw = ioctl_read(self.fd, ioc_read(0x40 + code, ABSINFO.size), ABSINFO.size)
                    value, lo, hi, fuzz, flat, resolution = ABSINFO.unpack(raw)
                    self.axes[code] = {"value": value, "min": lo, "max": hi, "fuzz": fuzz, "flat": flat, "resolution": resolution}
            if ABS_X not in self.axes or ABS_Y not in self.axes:
                raise ValueError("No standard left-stick axes")
            self.right = ((ABS_RX, ABS_RY) if ABS_RX in self.axes and ABS_RY in self.axes
                          else ((ABS_Z, ABS_RZ) if ABS_Z in self.axes and ABS_RZ in self.axes else None))
            self.buffer = b""
        except Exception:
            os.close(self.fd)
            self.fd = None
            raise

    @staticmethod
    def _max_code(event_type):
        return {1: 0x2ff, 2: 0x0f, 3: 0x3f, 4: 0x07, 5: 0x10,
                17: 0x0f, 18: 0x07, 20: 0x01}.get(event_type, -1)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def read(self):
        try: data = os.read(self.fd, EVENT.size * 128)
        except BlockingIOError: return
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK): return
            raise
        if not data: return
        self.buffer += data
        count = len(self.buffer) // EVENT.size
        events = []
        for i in range(count):
            event = EVENT.unpack_from(self.buffer, i * EVENT.size)
            _, _, typ, code, value = event
            if typ == EV_ABS and code in self.axes: self.axes[code]["value"] = value
            events.append(event)
        self.buffer = self.buffer[count * EVENT.size:]
        return events

    def axis(self, code):
        a = self.axes[code]
        return normalise(a["value"], a["min"], a["max"])

    def stick(self, pair):
        return (self.axis(pair[0]), self.axis(pair[1])) if pair else None

def discover():
    found = []
    for path in sorted(glob.glob("/dev/input/event*")):
        try:
            d = InputDevice(path)
            name, valid = d.name, ABS_X in d.axes and ABS_Y in d.axes
            d.close()
            if valid and d.is_gamepad and not name.lower().startswith("stickfix virtual "): found.append((path, name))
        except (OSError, ValueError): pass
    return found

class StickView(Gtk.DrawingArea):
    def __init__(self, title):
        super().__init__()
        self.set_size_request(170, 170)
        self.title, self.x, self.y = title, 0.0, 0.0
        self.connect("draw", self.draw)

    def set_values(self, pair):
        self.x, self.y = pair if pair else (0.0, 0.0)
        self.queue_draw()

    def draw(self, _, cr):
        w, h = self.get_allocated_width(), self.get_allocated_height()
        cx, cy, r = w/2, h/2+8, min(w,h)*.35
        cr.set_source_rgba(.45,.58,.75,.18); cr.arc(cx,cy,r,0,math.tau); cr.fill_preserve()
        cr.set_source_rgba(.55,.68,.82,.8); cr.set_line_width(1.4); cr.stroke()
        cr.move_to(cx-r,cy); cr.line_to(cx+r,cy); cr.move_to(cx,cy-r); cr.line_to(cx,cy+r); cr.stroke()
        cr.set_source_rgb(.18,.72,.98); cr.arc(cx+self.x*r,cy+self.y*r,8,0,math.tau); cr.fill()
        cr.set_source_rgb(.8,.86,.94); cr.select_font_face("Sans",0,0); cr.set_font_size(12)
        cr.move_to(10,18); cr.show_text(self.title)
        return False

class Window(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="StickFix")
        self.set_default_size(820, 640); self.set_border_width(18)
        self.device, self.devices, self.started, self.report = None, [], None, None
        self.correction = None
        self.centres = {}
        self.calibration_started = None
        self.calibration_samples = {"lx": [], "ly": [], "rx": [], "ry": []}
        self.duration = 10.0
        self.samples = self.empty_samples()
        self.install_css()
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=13); self.add(root)
        header = Gtk.Box(spacing=10); root.pack_start(header, False, False, 0)
        titlebox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title = Gtk.Label(); title.set_markup('<span size="xx-large" weight="bold">StickFix</span>'); title.set_xalign(0)
        subtitle = Gtk.Label(label="Controller diagnostics · software correction · hardware calibration"); subtitle.set_xalign(0); subtitle.get_style_context().add_class("muted")
        titlebox.pack_start(title, False, False, 0); titlebox.pack_start(subtitle, False, False, 0)
        header.pack_start(titlebox, True, True, 0)
        self.status = Gtk.Label(label="Searching…"); self.status.get_style_context().add_class("status"); header.pack_end(self.status, False, False, 0)
        row = Gtk.Box(spacing=8); root.pack_start(row, False, False, 0)
        self.combo = Gtk.ComboBoxText(); self.combo.set_hexpand(True); self.combo.connect("changed", self.selected); row.pack_start(self.combo, True, True, 0)
        refresh = Gtk.Button(label="Refresh"); refresh.connect("clicked", lambda *_: self.refresh()); row.pack_start(refresh, False, False, 0)
        grid = Gtk.Grid(); grid.set_column_spacing(14); root.pack_start(grid, True, True, 0)
        self.left_card, self.left_view, self.left_text = self.card("LEFT STICK")
        self.right_card, self.right_view, self.right_text = self.card("RIGHT STICK")
        grid.attach(self.left_card,0,0,1,1); grid.attach(self.right_card,1,0,1,1)
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8); panel.get_style_context().add_class("panel"); root.pack_start(panel,False,False,0)
        lab = Gtk.Label(); lab.set_markup("<b>Resting drift test</b>"); lab.set_xalign(0); panel.pack_start(lab,False,False,0)
        self.test_text = Gtk.Label(label="Keep both sticks untouched, then run the test."); self.test_text.set_xalign(0); self.test_text.get_style_context().add_class("muted"); panel.pack_start(self.test_text,False,False,0)
        self.progress = Gtk.ProgressBar(); panel.pack_start(self.progress,False,False,0)
        buttons = Gtk.Box(spacing=8); panel.pack_start(buttons,False,False,0)
        self.test_btn = Gtk.Button(label="Run 10-second test"); self.test_btn.get_style_context().add_class("suggested-action"); self.test_btn.connect("clicked",self.start_test); buttons.pack_start(self.test_btn,False,False,0)
        self.report_btn = Gtk.Button(label="Export diagnostic report"); self.report_btn.set_sensitive(False); self.report_btn.connect("clicked",self.export_report); buttons.pack_start(self.report_btn,False,False,0)
        correction_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8); correction_panel.get_style_context().add_class("panel"); root.pack_start(correction_panel,False,False,0)
        correction_title = Gtk.Label(); correction_title.set_markup("<b>Live drift correction</b>"); correction_title.set_xalign(0); correction_panel.pack_start(correction_title,False,False,0)
        self.correction_status = Gtk.Label(label="First calibrate the sticks with both untouched."); self.correction_status.set_xalign(0); self.correction_status.set_line_wrap(True); self.correction_status.get_style_context().add_class("muted"); correction_panel.pack_start(self.correction_status,False,False,0)
        correction_buttons = Gtk.Box(spacing=8); correction_panel.pack_start(correction_buttons,False,False,0)
        self.hardware_btn = Gtk.Button(label="Recalibrate controller hardware (PS5)")
        self.hardware_btn.connect("clicked", self.hardware_calibration)
        correction_buttons.pack_start(self.hardware_btn, False, False, 0)
        self.calibrate_btn = Gtk.Button(label="Calibrate centre (3 seconds)"); self.calibrate_btn.connect("clicked", self.begin_calibration); correction_buttons.pack_start(self.calibrate_btn,False,False,0)
        self.correct_btn = Gtk.Button(label="Start live correction"); self.correct_btn.set_sensitive(False); self.correct_btn.connect("clicked", self.toggle_correction); correction_buttons.pack_start(self.correct_btn,False,False,0)
        profile = Gtk.Box(spacing=10); profile.get_style_context().add_class("panel"); root.pack_start(profile,False,False,0)
        profile.pack_start(Gtk.Label(label="Suggested software deadzone"),False,False,0)
        self.deadzone = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL,0,25,.5); self.deadzone.set_value(5); self.deadzone.set_digits(1); self.deadzone.set_hexpand(True); profile.pack_start(self.deadzone,True,True,0)
        self.dz_label = Gtk.Label(label="5.0%"); profile.pack_start(self.dz_label,False,False,0)
        self.deadzone.connect("value-changed",lambda s:self.dz_label.set_text(f"{s.get_value():.1f}%"))
        self.deadzone.connect("value-changed",lambda s:setattr(self.correction, "deadzone", s.get_value()/100.0) if self.correction else None)
        save = Gtk.Button(label="Save profile"); save.connect("clicked",self.export_profile); profile.pack_start(save,False,False,0)
        note = Gtk.Label(); note.set_line_wrap(True); note.set_xalign(0)
        note.set_markup('<span foreground="#a9b7c9">Live correction creates a virtual controller and temporarily grabs the physical one. Keep StickFix open while playing. Stop correction or close the app to restore the physical controller. Hardware wear is not repaired.</span>')
        root.pack_start(note,False,False,0)
        self.connect("destroy",lambda *_:self.close_device())
        self.refresh(); GLib.timeout_add(35,self.poll); GLib.timeout_add_seconds(3,self.check_devices)

    def hardware_calibration(self, *_):
        if self.correction:
            self.toggle_correction()
        from hardware_wizard import run_hardware_calibration
        self.hardware_btn.set_sensitive(False)
        self.close_device()
        try:
            run_hardware_calibration(self, on_status=lambda value: self.status.set_text(value))
        finally:
            self.hardware_btn.set_sensitive(True)
            self.refresh()

    def begin_calibration(self, *_):
        if not self.device:
            self.correction_status.set_text("Connect a controller first.")
            return
        if self.correction:
            self.toggle_correction()
        self.calibration_samples = {"lx": [], "ly": [], "rx": [], "ry": []}
        self.calibration_started = time.monotonic()
        self.calibrate_btn.set_sensitive(False)
        self.correct_btn.set_sensitive(False)
        self.correction_status.set_text("Calibrating… leave both sticks completely untouched for 3 seconds.")

    def finish_calibration(self):
        self.calibration_started = None
        samples = self.calibration_samples
        if len(samples["lx"]) < 20:
            self.correction_status.set_text("Not enough samples. Keep the controller connected and try again.")
            self.calibrate_btn.set_sensitive(True)
            return
        self.centres = {
            ABS_X: sum(samples["lx"]) / len(samples["lx"]),
            ABS_Y: sum(samples["ly"]) / len(samples["ly"])
        }
        if samples["rx"] and self.device and self.device.right:
            self.centres[self.device.right[0]] = sum(samples["rx"]) / len(samples["rx"])
            self.centres[self.device.right[1]] = sum(samples["ry"]) / len(samples["ry"])
        self.calibrate_btn.set_sensitive(True)
        self.correct_btn.set_sensitive(True)
        self.correction_status.set_text(
            f"Centre captured. Left offset: {math.hypot(self.centres[ABS_X], self.centres[ABS_Y])*100:.1f}%. "
            "Set the deadzone, then start correction."
        )

    def toggle_correction(self, *_):
        if self.correction:
            self.correction.stop()
            self.correction = None
            self.correct_btn.set_label("Start live correction")
            self.calibrate_btn.set_sensitive(True)
            self.correction_status.set_text("Correction stopped. Physical controller restored.")
            return
        if not self.device:
            self.correction_status.set_text("Connect a controller first.")
            return
        if ABS_X not in self.centres or ABS_Y not in self.centres:
            self.correction_status.set_text("Calibrate the resting centre first.")
            return
        try:
            self.correction = VirtualController(self.device, self.deadzone.get_value()/100.0, self.centres)
            self.correction.start()
            self.correct_btn.set_label("Stop correction")
            self.calibrate_btn.set_sensitive(False)
            self.correction_status.set_text("Correction active. Select the StickFix Virtual controller in Steam or your game.")
        except PermissionError:
            self.correction = None
            self.correction_status.set_text("Access to /dev/uinput was denied. Install StickFix’s uinput udev rule (included in the .deb), then log out and back in. Flatpak/source users: see the README. Do not run StickFix as root.")
        except FileNotFoundError:
            self.correction = None
            self.correction_status.set_text("The /dev/uinput device is missing. Load the uinput kernel module (sudo modprobe uinput), then retry. The .deb enables it automatically on future boots.")
        except OSError as exc:
            self.correction = None
            self.correction_status.set_text(f"Could not start virtual controller: {exc}")

    def install_css(self):
        css=b"window,dialog,messagedialog{background-color:#111722;color:#edf3fa}label,messagedialog label{color:#edf3fa}.muted{color:#9aa9bb}.status{color:#75d6a2;font-weight:bold}.panel,.stick-card{background:#1b2635;border-radius:12px;padding:13px}button{color:#17202c;background-color:#dbe5f1;background-image:none;border:1px solid #7d91a8;border-radius:6px;padding:8px 12px}button label{color:#17202c}button:hover{background-color:#c5d6e8}button:active{background-color:#aebfd2}button:disabled{color:#657386;background-color:#263345;border-color:#3b4a5d}button:disabled label{color:#9aa9bb}"
        p=Gtk.CssProvider(); p.load_from_data(css); Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(),p,Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def card(self,name):
        box=Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=7); box.get_style_context().add_class("stick-card")
        label=Gtk.Label(); label.set_markup(f"<b>{name}</b>"); box.pack_start(label,False,False,0)
        view=StickView(name.title()); box.pack_start(view,True,True,0)
        text=Gtk.Label(label="X +0.000   Y +0.000"); text.get_style_context().add_class("muted"); box.pack_start(text,False,False,0)
        return box,view,text

    @staticmethod
    def empty_samples(): return {"lx":[],"ly":[],"rx":[],"ry":[]}

    def refresh(self):
        previous=self.combo.get_active_id(); self.devices=discover(); self.combo.remove_all()
        for path,name in self.devices: self.combo.append(path,f"{name} — {path}")
        target=previous if previous and any(p==previous for p,_ in self.devices) else (self.devices[0][0] if self.devices else None)
        if target:
            self.combo.set_active_id(target)
            if not self.device or self.device.path!=target: self.open_device(target)
        else:
            self.close_device(); self.status.set_text("No readable controller"); self.test_text.set_text("Connect a controller, then press Refresh.")

    def check_devices(self):
        if {p for p,_ in discover()} != {p for p,_ in self.devices}: self.refresh()
        return True

    def selected(self,combo):
        path=combo.get_active_id()
        if path: self.open_device(path)

    def open_device(self,path):
        self.close_device()
        try:
            self.device=InputDevice(path); self.status.set_text(f"Connected · {self.device.name}")
            self.test_text.set_text("Keep both sticks untouched, then run the test.")
        except PermissionError:
            self.status.set_text("Permission denied"); self.test_text.set_text("Linux denied access. Check input-device permissions.")
        except (OSError,ValueError) as exc:
            self.status.set_text("Could not open controller"); self.test_text.set_text(str(exc))

    def close_device(self):
        if self.correction:
            self.correction.stop(); self.correction=None
        if hasattr(self, "correct_btn"):
            self.correct_btn.set_label("Start live correction")
            self.correct_btn.set_sensitive(False)
        if hasattr(self, "calibrate_btn"):
            self.calibrate_btn.set_sensitive(True)
        self.centres = {}
        self.calibration_started = None
        self.calibration_samples = {"lx": [], "ly": [], "rx": [], "ry": []}
        if self.device: self.device.close(); self.device=None

    def poll(self):
        if self.device:
            try:
                events = self.device.read()
                if self.correction and events: self.correction.forward(events)
                left=self.device.stick((ABS_X,ABS_Y)); right=self.device.stick(self.device.right)
                if self.calibration_started is not None:
                    self.calibration_samples["lx"].append(left[0]); self.calibration_samples["ly"].append(left[1])
                    if right:
                        self.calibration_samples["rx"].append(right[0]); self.calibration_samples["ry"].append(right[1])
                    remaining = 3.0 - (time.monotonic() - self.calibration_started)
                    self.correction_status.set_text(f"Calibrating… {max(0, remaining):.1f}s remaining. Do not touch the sticks.")
                    if remaining <= 0: self.finish_calibration()
                self.left_view.set_values(left); self.left_text.set_text(f"X {left[0]:+.3f}   Y {left[1]:+.3f}")
                self.right_view.set_values(right); self.right_text.set_text(f"X {right[0]:+.3f}   Y {right[1]:+.3f}" if right else "Right-stick mapping unavailable")
                if self.started is not None:
                    for key,value in zip(("lx","ly"),left): self.samples[key].append(value)
                    if right:
                        for key,value in zip(("rx","ry"),right): self.samples[key].append(value)
                    elapsed=time.monotonic()-self.started; self.progress.set_fraction(min(1,elapsed/self.duration))
                    self.test_text.set_text(f"Sampling… {max(0,self.duration-elapsed):.1f}s remaining")
                    if elapsed>=self.duration: self.finish_test()
            except OSError as exc:
                self.status.set_text(f"Input read error: {exc}"); self.close_device()
        return True

    def start_test(self,*_):
        if not self.device: self.test_text.set_text("Connect a controller first."); return
        self.samples=self.empty_samples(); self.report=None; self.report_btn.set_sensitive(False)
        self.started=time.monotonic(); self.test_btn.set_sensitive(False); self.progress.set_fraction(0)
        self.test_text.set_text("Sampling… keep both sticks untouched.")

    def finish_test(self):
        self.started=None; self.test_btn.set_sensitive(True)
        left=centre_offset_percent(self.samples["lx"],self.samples["ly"])
        right=centre_offset_percent(self.samples["rx"],self.samples["ry"]) if self.samples["rx"] else None
        self.report={"created_at":datetime.now(timezone.utc).isoformat(),"version":VERSION,
          "device_name":self.device.name if self.device else "Disconnected","device_path":self.device.path if self.device else None,
          "duration_seconds":self.duration,"sample_count":len(self.samples["lx"]),
          "left_stick_offset_percent":round(left,2),"right_stick_offset_percent":round(right,2) if right is not None else None,
          "samples":self.samples}
        self.test_text.set_text(f"Complete · Left offset {left:.2f}% · "+(f"Right offset {right:.2f}%" if right is not None else "Right stick unavailable"))
        self.report_btn.set_sensitive(True); self.progress.set_fraction(1)

    def save_path(self,title,default):
        dialog=Gtk.FileChooserDialog(title=title,parent=self,action=Gtk.FileChooserAction.SAVE)
        dialog.add_buttons("Cancel",Gtk.ResponseType.CANCEL,"Save",Gtk.ResponseType.ACCEPT); dialog.set_current_name(default)
        response=dialog.run(); path=dialog.get_filename() if response==Gtk.ResponseType.ACCEPT else None; dialog.destroy()
        return path

    def export_report(self,*_):
        if not self.report: return
        path=self.save_path("Export diagnostic report","stickfix-diagnostic.json")
        if path:
            with open(path,"w",encoding="utf-8") as f: json.dump(self.report,f,indent=2)
            self.test_text.set_text(f"Report saved: {os.path.basename(path)}")

    def export_profile(self,*_):
        profile={"format":"stickfix-profile-v1","created_at":datetime.now(timezone.utc).isoformat(),
          "device_name":self.device.name if self.device else None,"software_deadzone_percent":round(self.deadzone.get_value(),1),
          "measured_left_offset_percent":self.report.get("left_stick_offset_percent") if self.report else None,
          "measured_right_offset_percent":self.report.get("right_stick_offset_percent") if self.report else None,
          "notice":"Export only. Does not alter controller firmware or system-wide input behaviour."}
        path=self.save_path("Save software profile","stickfix-profile.json")
        if path:
            with open(path,"w",encoding="utf-8") as f: json.dump(profile,f,indent=2)
            self.test_text.set_text(f"Profile exported: {os.path.basename(path)}")

class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="io.github.yoshi507.StickFix"); self.connect("activate",self.activate_app)
    def activate_app(self,app): Window(app).show_all()

if __name__=="__main__": raise SystemExit(App().run(sys.argv))
