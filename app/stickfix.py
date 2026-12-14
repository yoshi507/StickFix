#!/usr/bin/env python3
"""StickFix: Linux game-controller diagnostics and live drift correction."""
import errno, fcntl, glob, json, math, os, struct, sys, time
from datetime import datetime, timezone

# Sibling modules (dualsense_rumble, drift_history, hardware_wizard) live
# next to this file in both the source tree and the installed layout.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk, Gdk, GLib
    GTK_AVAILABLE = True
except (ImportError, ValueError):
    # Pure helpers stay importable (and unit-testable) without GTK; only
    # actually opening the window requires it.
    GTK_AVAILABLE = False
    Gdk = GLib = None

    def _gtk_stub_class(name):
        def __init__(self, *args, **kwargs):
            raise RuntimeError(
                "GTK 3 is not available. Install python3-gi and "
                "gir1.2-gtk-3.0, then run StickFix again.")
        return type(name, (), {"__init__": __init__})

    class _GtkStub:
        DrawingArea = _gtk_stub_class("DrawingArea")
        ApplicationWindow = _gtk_stub_class("ApplicationWindow")
        Application = _gtk_stub_class("Application")

    Gtk = _GtkStub()

from drift_history import DriftHistory, graph_series, graph_y_max
from dualsense_rumble import (
    DEFAULT_TEST_SECONDS, EV_FF, FF_AUTOCENTER, FF_GAIN, FF_RUMBLE,
    UINPUT_FF_ERASE_SIZE, UINPUT_FF_UPLOAD_SIZE, DualSenseRumble,
    ForceFeedbackPassthrough, RumbleError, parse_ff_effect,
)

VERSION = "0.4.0"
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

def _uinput_ioc(direction, number, size):
    return (direction << 30) | (size << 16) | (ord("U") << 8) | number

class VirtualController:
    """Clone a physical evdev gamepad through uinput while correcting stick axes.

    When a DualSense rumble device is supplied, the virtual controller
    also advertises EV_FF/FF_RUMBLE: effects a game uploads to the
    virtual pad are forwarded to the physical DualSense motors over
    hidraw. Force-feedback setup is fail-soft — if it cannot be set up,
    stick correction still runs exactly as before.
    """
    UI_SET_EVBIT = 0x40045564
    UI_SET_FFBIT = 0x4004556b
    UI_DEV_CREATE = 0x5501
    UI_DEV_DESTROY = 0x5502
    UI_DEV_SETUP = 0x405c5503
    UI_ABS_SETUP = 0x401c5504
    EVIOCGRAB = 0x40044590
    EV_UINPUT = 0x0101
    UI_FF_UPLOAD = 1
    UI_FF_ERASE = 2
    UI_BEGIN_FF_UPLOAD = _uinput_ioc(3, 200, UINPUT_FF_UPLOAD_SIZE)
    UI_END_FF_UPLOAD = _uinput_ioc(1, 201, UINPUT_FF_UPLOAD_SIZE)
    UI_BEGIN_FF_ERASE = _uinput_ioc(3, 202, UINPUT_FF_ERASE_SIZE)
    UI_END_FF_ERASE = _uinput_ioc(1, 203, UINPUT_FF_ERASE_SIZE)
    BIT_IOCTL = {1: 0x40045565, 2: 0x40045566, 3: 0x40045567,
                 4: 0x40045568, 5: 0x4004556d, 17: 0x40045569,
                 18: 0x4004556a, 20: 0x4004556c}
    MAX_CODES = {1: 0x2ff, 2: 0x0f, 3: 0x3f, 4: 0x07,
                 5: 0x10, 17: 0x0f, 18: 0x07, 20: 0x01}

    def __init__(self, source, deadzone, centres, rumble=None):
        self.source, self.deadzone, self.centres = source, deadzone, centres
        self.rumble = rumble
        self.ff = None
        self.ff_error = None
        self.ff_buffer = b""
        self.fd = None
        self.grabbed = False
        self.pairs = [(ABS_X, ABS_Y)]
        if source.right:
            self.pairs.append(source.right)

    def start(self):
        try:
            # Read/write so force-feedback upload/play events can be read
            # back from the virtual device; fall back to write-only (no
            # rumble passthrough) if the node only allows writing.
            self.fd = os.open("/dev/uinput", os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
        except PermissionError:
            if self.rumble is not None:
                self.ff_error = "/dev/uinput is write-only for this user"
            try:
                self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
            except Exception:
                self.stop()  # releases the rumble device too
                raise
        except Exception:
            self.stop()
            raise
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

            if self.rumble is not None and self.ff_error is None:
                try:
                    ioctl_write(self.fd, self.UI_SET_EVBIT, EV_FF)
                    ioctl_write(self.fd, self.UI_SET_FFBIT, FF_RUMBLE)
                    ioctl_write(self.fd, self.UI_SET_FFBIT, FF_GAIN)
                    self.ff = ForceFeedbackPassthrough(self.rumble)
                except OSError as exc:
                    self.ff = None
                    self.ff_error = str(exc)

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

    def poll_ff(self):
        """Forward game force-feedback events to the physical DualSense.

        Called from the UI poll loop. Any failure disables passthrough
        (recorded in ff_error) instead of disturbing stick correction.
        """
        if self.ff is None or self.fd is None:
            if self.rumble is not None:
                self.rumble.poll()
            return
        try:
            self.ff.poll()
            try:
                data = os.read(self.fd, EVENT.size * 64)
            except BlockingIOError:
                return
            if not data:
                return
            self.ff_buffer += data
            count = len(self.ff_buffer) // EVENT.size
            for i in range(count):
                _, _, event_type, code, value = EVENT.unpack_from(
                    self.ff_buffer, i * EVENT.size)
                self._handle_ff_event(event_type, code, value)
            self.ff_buffer = self.ff_buffer[count * EVENT.size:]
        except (OSError, RumbleError) as exc:
            self.ff_error = str(exc)
            try:
                self.ff.stop()
            except Exception:
                pass
            self.ff = None

    def _handle_ff_event(self, event_type, code, value):
        if event_type == self.EV_UINPUT and code == self.UI_FF_UPLOAD:
            upload = bytearray(UINPUT_FF_UPLOAD_SIZE)
            struct.pack_into("<Ii", upload, 0, value & 0xFFFFFFFF, 0)
            fcntl.ioctl(self.fd, self.UI_BEGIN_FF_UPLOAD, upload, True)
            try:
                effect = parse_ff_effect(upload[8:8 + 48])
                retval = self.ff.upload(effect)
            except RumbleError:
                retval = -1
            struct.pack_into("<i", upload, 4, retval)
            fcntl.ioctl(self.fd, self.UI_END_FF_UPLOAD, bytes(upload))
        elif event_type == self.EV_UINPUT and code == self.UI_FF_ERASE:
            erase = bytearray(UINPUT_FF_ERASE_SIZE)
            struct.pack_into("<Ii", erase, 0, value & 0xFFFFFFFF, 0)
            fcntl.ioctl(self.fd, self.UI_BEGIN_FF_ERASE, erase, True)
            effect_id = struct.unpack_from("<I", erase, 8)[0]
            struct.pack_into("<i", erase, 4, self.ff.erase(effect_id))
            fcntl.ioctl(self.fd, self.UI_END_FF_ERASE, bytes(erase))
        elif event_type == EV_FF:
            if code == FF_GAIN:
                self.ff.set_gain(value)
            elif code == FF_AUTOCENTER:
                pass  # Advertised nowhere; ignore if a game sends it anyway.
            else:
                self.ff.play(code, value)

    def stop(self):
        if self.ff is not None:
            try:
                self.ff.stop()
            except Exception:
                pass
            self.ff = None
        if self.rumble is not None:
            self.rumble.close()  # also sends the motor-stop report
            self.rumble = None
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

class HistoryView(Gtk.DrawingArea):
    """Left/right resting-offset percentage over recorded measurements."""

    LEFT_COLOUR = (.18, .72, .98)
    RIGHT_COLOUR = (.98, .62, .18)

    def __init__(self):
        super().__init__()
        self.set_size_request(520, 170)
        self.entries = []
        self.connect("draw", self.draw)

    def set_entries(self, entries):
        self.entries = list(entries)
        self.queue_draw()

    def draw(self, _, cr):
        w, h = self.get_allocated_width(), self.get_allocated_height()
        left_pad, right_pad, top_pad, bottom_pad = 44, 14, 14, 26
        plot_w = max(10, w - left_pad - right_pad)
        plot_h = max(10, h - top_pad - bottom_pad)
        y_max = graph_y_max(self.entries)
        cr.select_font_face("Sans", 0, 0); cr.set_font_size(11)

        # Gridlines + y labels (offset %).
        for fraction in (0.0, 0.5, 1.0):
            y = top_pad + plot_h * (1.0 - fraction)
            cr.set_source_rgba(.55, .68, .82, .35); cr.set_line_width(1)
            cr.move_to(left_pad, y); cr.line_to(left_pad + plot_w, y); cr.stroke()
            cr.set_source_rgb(.62, .70, .80)
            label = f"{y_max * fraction:.0f}%"
            cr.move_to(left_pad - 6 - cr.text_extents(label).width, y + 4)
            cr.show_text(label)

        if not self.entries:
            cr.set_source_rgb(.62, .70, .80); cr.set_font_size(12)
            text = "No drift measurements yet — run the 10-second test."
            cr.move_to(max(left_pad, (w - cr.text_extents(text).width) / 2),
                       top_pad + plot_h / 2)
            cr.show_text(text)
            return False

        series = graph_series(self.entries)
        for index, colour in ((1, self.LEFT_COLOUR), (2, self.RIGHT_COLOUR)):
            points = [(left_pad + x * plot_w,
                       top_pad + plot_h * (1.0 - min(value, y_max) / y_max))
                      for x, *values in series
                      for value in (values[index - 1],) if value is not None]
            if not points:
                continue
            cr.set_source_rgb(*colour); cr.set_line_width(2)
            cr.move_to(*points[0])
            for point in points[1:]:
                cr.line_to(*point)
            if len(points) > 1:
                cr.stroke()
            for x, y in points:
                cr.arc(x, y, 3.2, 0, math.tau); cr.fill()

        # Legend + date range.
        cr.set_font_size(11)
        x = left_pad
        for label, colour in (("Left stick", self.LEFT_COLOUR),
                              ("Right stick", self.RIGHT_COLOUR)):
            cr.set_source_rgb(*colour); cr.rectangle(x, h - 18, 12, 4); cr.fill()
            cr.set_source_rgb(.80, .86, .94); cr.move_to(x + 16, h - 12)
            cr.show_text(label)
            x += 16 + cr.text_extents(label).width + 18
        dates = (self.entries[0]["timestamp"][:10],
                 self.entries[-1]["timestamp"][:10])
        cr.set_source_rgb(.62, .70, .80)
        cr.move_to(left_pad + plot_w - cr.text_extents(dates[-1]).width, h - 12)
        cr.show_text(dates[-1])
        if dates[0] != dates[-1]:
            cr.move_to(left_pad, top_pad - 3); cr.show_text(dates[0])
        return False

class Window(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="StickFix")
        self.set_default_size(820, 640); self.set_border_width(18)
        self.device, self.devices, self.started, self.report = None, [], None, None
        self.correction = None
        self.history = DriftHistory()
        self.rumble_device = None
        self.rumble_timeout = None
        self.centres = {}
        self.calibration_started = None
        self.calibration_samples = {"lx": [], "ly": [], "rx": [], "ry": []}
        self.duration = 10.0
        self.samples = self.empty_samples()
        self.install_css()
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=13)
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.add(root); self.add(scrolled)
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
        history_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8); history_panel.get_style_context().add_class("panel"); root.pack_start(history_panel,False,False,0)
        history_title = Gtk.Label(); history_title.set_markup("<b>Drift history</b>"); history_title.set_xalign(0); history_panel.pack_start(history_title,False,False,0)
        self.history_text = Gtk.Label(label=""); self.history_text.set_xalign(0); self.history_text.set_line_wrap(True); self.history_text.get_style_context().add_class("muted"); history_panel.pack_start(self.history_text,False,False,0)
        self.history_view = HistoryView(); history_panel.pack_start(self.history_view,False,False,0)
        history_buttons = Gtk.Box(spacing=8); history_panel.pack_start(history_buttons,False,False,0)
        clear_history = Gtk.Button(label="Clear history"); clear_history.connect("clicked", self.clear_history); history_buttons.pack_start(clear_history,False,False,0)
        correction_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8); correction_panel.get_style_context().add_class("panel"); root.pack_start(correction_panel,False,False,0)
        correction_title = Gtk.Label(); correction_title.set_markup("<b>Live drift correction</b>"); correction_title.set_xalign(0); correction_panel.pack_start(correction_title,False,False,0)
        self.correction_status = Gtk.Label(label="First calibrate the sticks with both untouched."); self.correction_status.set_xalign(0); self.correction_status.set_line_wrap(True); self.correction_status.get_style_context().add_class("muted"); correction_panel.pack_start(self.correction_status,False,False,0)
        correction_buttons = Gtk.Box(spacing=8); correction_panel.pack_start(correction_buttons,False,False,0)
        self.hardware_btn = Gtk.Button(label="Recalibrate controller hardware (PS5)")
        self.hardware_btn.connect("clicked", self.hardware_calibration)
        correction_buttons.pack_start(self.hardware_btn, False, False, 0)
        self.backup_btn = Gtk.Button(label="Export calibration backup")
        self.backup_btn.connect("clicked", lambda *_: self.hardware_action("export_calibration_backup"))
        correction_buttons.pack_start(self.backup_btn, False, False, 0)
        self.restore_btn = Gtk.Button(label="Restore calibration backup")
        self.restore_btn.connect("clicked", lambda *_: self.hardware_action("restore_calibration_backup"))
        correction_buttons.pack_start(self.restore_btn, False, False, 0)
        self.calibrate_btn = Gtk.Button(label="Calibrate centre (3 seconds)"); self.calibrate_btn.connect("clicked", self.begin_calibration); correction_buttons.pack_start(self.calibrate_btn,False,False,0)
        self.correct_btn = Gtk.Button(label="Start live correction"); self.correct_btn.set_sensitive(False); self.correct_btn.connect("clicked", self.toggle_correction); correction_buttons.pack_start(self.correct_btn,False,False,0)
        rumble_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8); rumble_panel.get_style_context().add_class("panel"); root.pack_start(rumble_panel,False,False,0)
        rumble_title = Gtk.Label(); rumble_title.set_markup("<b>Rumble test (DualSense USB)</b>"); rumble_title.set_xalign(0); rumble_panel.pack_start(rumble_title,False,False,0)
        self.rumble_status = Gtk.Label(label="Sends a hidraw output report to the standard DualSense motors. Stops automatically after 2 seconds. While live correction is running, game rumble is passed through to the same motors."); self.rumble_status.set_xalign(0); self.rumble_status.set_line_wrap(True); self.rumble_status.get_style_context().add_class("muted"); rumble_panel.pack_start(self.rumble_status,False,False,0)
        self.rumble_left, self.rumble_left_label = self.strength_slider(rumble_panel, "Strong motor (left)", 50)
        self.rumble_right, self.rumble_right_label = self.strength_slider(rumble_panel, "Weak motor (right)", 50)
        rumble_buttons = Gtk.Box(spacing=8); rumble_panel.pack_start(rumble_buttons,False,False,0)
        self.rumble_btn = Gtk.Button(label="Test rumble (2 seconds)"); self.rumble_btn.connect("clicked", self.test_rumble); rumble_buttons.pack_start(self.rumble_btn,False,False,0)
        self.rumble_stop_btn = Gtk.Button(label="Stop rumble"); self.rumble_stop_btn.set_sensitive(False); self.rumble_stop_btn.connect("clicked", lambda *_: self.stop_rumble()); rumble_buttons.pack_start(self.rumble_stop_btn,False,False,0)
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
        self.refresh_history()
        self.refresh(); GLib.timeout_add(35,self.poll); GLib.timeout_add_seconds(3,self.check_devices)

    def strength_slider(self, panel, label, value):
        row = Gtk.Box(spacing=10); panel.pack_start(row,False,False,0)
        row.pack_start(Gtk.Label(label=label),False,False,0)
        slider = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL,0,100,1)
        slider.set_value(value); slider.set_digits(0); slider.set_hexpand(True)
        row.pack_start(slider,True,True,0)
        value_label = Gtk.Label(label=f"{value:.0f}%"); row.pack_start(value_label,False,False,0)
        slider.connect("value-changed", lambda s: value_label.set_text(f"{s.get_value():.0f}%"))
        return slider, value_label

    def refresh_history(self):
        if not hasattr(self, "history_view"):
            return
        device_name = self.device.name if self.device else None
        entries = self.history.for_device(device_name)
        self.history_view.set_entries(entries)
        summary = self.history.summary(device_name)
        if not summary["count"]:
            self.history_text.set_text(
                "No measurements recorded yet. Each drift test and centre "
                "calibration is saved locally so you can see drift change over time.")
            return
        latest = summary["latest"]
        text = (f"{summary['count']} measurement(s) · latest {latest['timestamp'][:10]} · "
                f"left {latest['left_offset_percent']:.2f}%")
        if latest["right_offset_percent"] is not None:
            text += f" · right {latest['right_offset_percent']:.2f}%"
        if summary["left_delta"] is not None:
            text += f" · left change since previous {summary['left_delta']:+.2f}%"
        text += f" · left range {summary['left_min']:.2f}–{summary['left_max']:.2f}%"
        self.history_text.set_text(text)

    def record_history(self, source, left, right, left_centre=None,
                       right_centre=None, sample_count=None, duration=None):
        try:
            self.history.record(
                left, right,
                device_name=self.device.name if self.device else None,
                source=source, left_centre=left_centre,
                right_centre=right_centre, sample_count=sample_count,
                duration_seconds=duration)
        except (OSError, ValueError):
            pass  # History must never break a test/calibration result.
        self.refresh_history()

    def clear_history(self, *_):
        try:
            self.history.clear()
        except OSError:
            pass
        self.refresh_history()

    def test_rumble(self, *_):
        left = self.rumble_left.get_value() / 100.0
        right = self.rumble_right.get_value() / 100.0
        # Reuse the correction passthrough device when it is running so
        # only one hidraw writer drives the motors at a time.
        rumble = self.correction.rumble if self.correction else None
        try:
            if rumble is None:
                if self.rumble_device is None:
                    self.rumble_device = DualSenseRumble.connect()
                rumble = self.rumble_device
            rumble.start(left, right, duration=DEFAULT_TEST_SECONDS)
        except RumbleError as exc:
            self.rumble_status.set_text(
                f"Rumble unavailable: {exc} Connect a standard DualSense by "
                "USB and make sure the StickFix hidraw udev rule is installed "
                "(included in the .deb), then reconnect the controller.")
            if self.rumble_device is not None:
                self.rumble_device.close(); self.rumble_device = None
            return
        if self.rumble_timeout is not None:
            GLib.source_remove(self.rumble_timeout)
        self.rumble_timeout = GLib.timeout_add_seconds(
            int(DEFAULT_TEST_SECONDS), self._rumble_auto_stop)
        self.rumble_stop_btn.set_sensitive(True)
        where = f" via {rumble.path}" if rumble.path else ""
        self.rumble_status.set_text(
            f"Rumbling{where} — strong {left*100:.0f}%, weak {right*100:.0f}%. "
            "Stops automatically in 2 seconds.")

    def _rumble_auto_stop(self):
        self.rumble_timeout = None
        self.stop_rumble(auto=True)
        return False

    def stop_rumble(self, auto=False):
        was_active = (self.rumble_timeout is not None
                      or self.rumble_device is not None
                      or (self.correction is not None
                          and self.correction.rumble is not None
                          and self.correction.rumble.active))
        if self.rumble_timeout is not None:
            GLib.source_remove(self.rumble_timeout)
            self.rumble_timeout = None
        if self.correction and self.correction.rumble is not None:
            try:
                self.correction.rumble.stop()
            except RumbleError:
                pass
        if self.rumble_device is not None:
            self.rumble_device.close()  # sends the stop report first
            self.rumble_device = None
        if hasattr(self, "rumble_stop_btn"):
            self.rumble_stop_btn.set_sensitive(False)
            if was_active:
                self.rumble_status.set_text(
                    "Rumble stopped automatically." if auto else "Rumble stopped.")

    def hardware_calibration(self, *_):
        self.hardware_action("run_hardware_calibration")

    def hardware_action(self, action_name):
        self.stop_rumble()
        if self.correction:
            self.toggle_correction()
        import hardware_wizard
        action = getattr(hardware_wizard, action_name)
        buttons = (self.hardware_btn, self.backup_btn, self.restore_btn)
        for button in buttons:
            button.set_sensitive(False)
        self.close_device()
        try:
            action(self, on_status=lambda value: self.status.set_text(value))
        finally:
            for button in buttons:
                button.set_sensitive(True)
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
        left_offset = math.hypot(self.centres[ABS_X], self.centres[ABS_Y]) * 100
        right_offset = None
        right_centre = None
        if self.device and self.device.right and self.device.right[0] in self.centres:
            rx, ry = self.centres[self.device.right[0]], self.centres[self.device.right[1]]
            right_offset = math.hypot(rx, ry) * 100
            right_centre = (rx, ry)
        self.record_history(
            "centre_calibration", left_offset, right_offset,
            left_centre=(self.centres[ABS_X], self.centres[ABS_Y]),
            right_centre=right_centre,
            sample_count=len(samples["lx"]), duration=3.0)
        self.correction_status.set_text(
            f"Centre captured. Left offset: {left_offset:.1f}%. "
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
        self.stop_rumble()
        rumble, rumble_note = None, ""
        try:
            rumble = DualSenseRumble.connect()
        except RumbleError as exc:
            rumble_note = f" Rumble passthrough unavailable: {exc}"
        try:
            self.correction = VirtualController(
                self.device, self.deadzone.get_value()/100.0, self.centres,
                rumble=rumble)
            self.correction.start()
            self.correct_btn.set_label("Stop correction")
            self.calibrate_btn.set_sensitive(False)
            if self.correction.ff is not None:
                rumble_note = (" Game rumble is passed through to the "
                               "DualSense motors (FF_RUMBLE over hidraw).")
            elif rumble is not None:
                rumble_note = (f" Rumble passthrough could not be set up: "
                               f"{self.correction.ff_error}")
            self.correction_status.set_text(
                "Correction active. Select the StickFix Virtual controller "
                "in Steam or your game." + rumble_note)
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
            self.refresh_history()
        except PermissionError:
            self.status.set_text("Permission denied"); self.test_text.set_text("Linux denied access. Check input-device permissions.")
        except (OSError,ValueError) as exc:
            self.status.set_text("Could not open controller"); self.test_text.set_text(str(exc))

    def close_device(self):
        if hasattr(self, "rumble_device"):
            self.stop_rumble()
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
        if self.correction:
            self.correction.poll_ff()
        if self.rumble_device is not None:
            self.rumble_device.poll()  # safety deadline behind the UI timer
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
        def mean(values):
            return sum(values) / len(values) if values else None
        left_centre = (mean(self.samples["lx"]), mean(self.samples["ly"]))
        right_centre = ((mean(self.samples["rx"]), mean(self.samples["ry"]))
                        if self.samples["rx"] else None)
        self.record_history(
            "drift_test", left, right, left_centre=left_centre,
            right_centre=right_centre, sample_count=len(self.samples["lx"]),
            duration=self.duration)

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

def main():
    if not GTK_AVAILABLE:
        print("StickFix needs GTK 3: install python3-gi and gir1.2-gtk-3.0.",
              file=sys.stderr)
        return 1
    return App().run(sys.argv)

if __name__=="__main__": raise SystemExit(main())
