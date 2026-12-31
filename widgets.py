"""Touch-first controls and display, styled like a small hardware sampler."""
import math

import cairo
import gi
import numpy as np

gi.require_version("Gtk", "4.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, GLib, GObject, Gtk, Pango, PangoCairo  # noqa: E402

from meter import deflection  # noqa: E402

CSS = """
window { background: #e4e2de; color: #1d1d1d; font-family: "Liberation Sans", sans-serif; }
.body { background: linear-gradient(#d0cdc8, #c2beb9); border-radius: 10px; padding: 16px;
  box-shadow: inset 0 1px 0 #ebe8e4, inset 0 -2px 0 #a19d98; }
.name { font-size: 20px; }
.label { font-size: 13px; letter-spacing: .06em; }
.state { font-size: 14px; color: #45423e; }
.led { min-width: 10px; min-height: 10px; border-radius: 5px; background: #6d6863;
  box-shadow: inset 0 1px 2px rgba(0,0,0,.5); }
.led.lit { background: #ff2a12; box-shadow: 0 0 6px #ff5a3c; }
button.key { min-width: 64px; min-height: 60px; padding: 0 12px; border-radius: 6px;
  font-size: 14px; font-weight: 400; letter-spacing: .03em; text-shadow: none; outline: none;
  background: linear-gradient(#383838, #262626); color: #f3f1ed; border: 1px solid #111;
  box-shadow: inset 0 2px 0 #565656, inset 0 -4px 0 #171717, 0 3px 4px rgba(0,0,0,.35); }
button.key.light { background: linear-gradient(#f1eeea, #dedad5); color: #1d1d1d;
  border-color: #8d8984;
  box-shadow: inset 0 2px 0 #fff, inset 0 -4px 0 #bab5af, 0 3px 4px rgba(0,0,0,.3); }
button.key:active, button.key:checked, button.key.lit { background: linear-gradient(#ff5a22, #f94b12);
  color: #1a0d06; border-color: #a52d05; }
button.key:checked, button.key.lit { box-shadow: inset 0 2px 0 #ff8a5f, inset 0 -4px 0 #cf3a08,
  0 3px 4px rgba(0,0,0,.35); }
button.key:active { box-shadow: inset 0 3px 4px rgba(0,0,0,.4); }
button.key:disabled { color: #8b8782; }
button.key:focus-visible { outline: 3px solid #1d1d1d; outline-offset: 2px; }
button.key.light.lit { background: linear-gradient(#ff5a22, #f94b12); color: #1a0d06; border-color: #a52d05; }
button.key.narrow { min-width: 40px; padding: 0 4px; }
button.key.top { min-width: 54px; padding: 0 9px; }
popover contents { background: #c9c5c0; padding: 12px; border: 2px solid #1d1d1d; border-radius: 0;
  box-shadow: none; margin: 0; }
popover button.key { min-width: 300px; }
"""

GREEN = (0.45, 0.85, 0.45)
ORANGE, INK, RED = (1.0, 0.33, 0.1), (0.11, 0.11, 0.11), (1.0, 0.16, 0.07)
WHITE, CYAN, DIM = (0.94, 0.96, 0.97), (0.33, 0.75, 0.9), (0.115, 0.118, 0.122)
FONT = "Liberation Sans"


def install_style():
    provider = Gtk.CssProvider()
    provider.load_from_data(CSS.encode())
    Gtk.StyleContext.add_provider_for_display(
        Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


def text(cr, s, x, y, size, color, align=0.0):
    """Draw s with its baseline at y; align 0 left, .5 centre, 1 right."""
    cr.select_font_face(FONT)
    cr.set_font_size(size)
    cr.set_source_rgb(*color)
    cr.move_to(x - cr.text_extents(s).x_advance * align, y)
    cr.show_text(s)


def line(cr, s, x, y, width, size, color, lines=1):
    """Text of any script, cut with an ellipsis after `lines`. y is the top; returns its height."""
    layout = PangoCairo.create_layout(cr)
    font = Pango.FontDescription(FONT)
    font.set_absolute_size(size * Pango.SCALE)
    layout.set_font_description(font)
    layout.set_width(int(max(1, width) * Pango.SCALE))
    layout.set_ellipsize(Pango.EllipsizeMode.END)
    layout.set_wrap(Pango.WrapMode.WORD_CHAR)
    layout.set_height(-lines)
    layout.set_text(" ".join(s.split()), -1)
    cr.set_source_rgb(*color)
    cr.move_to(x, y)
    PangoCairo.show_layout(cr, layout)
    return layout.get_pixel_size()[1]


def clock(seconds):
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def disc(cr, x, y, r, color):
    cr.set_source_rgb(*color)
    cr.arc(x, y, r, 0, 2 * math.pi)
    cr.fill()


class Control(Gtk.DrawingArea):
    """Relative drag anywhere on the widget, so a touch never makes the value jump.

    Each control owns its finger: several can be moved at the same time.
    Mouse wheel and arrow keys work too. A double tap returns to `home`.
    """
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_FIRST, None, (float,)),
                    "held": (GObject.SignalFlags.RUN_FIRST, None, (bool,))}

    def __init__(self, label, low, high, value, step, home=None, detent=0.0, **size):
        super().__init__(focusable=True, hexpand=True, vexpand=True,
                         accessible_role=Gtk.AccessibleRole.SLIDER, **size)
        self.low, self.high, self.value = float(low), float(high), float(value)
        self.step, self.home, self.detent = step, home, detent
        self.raw = self.value
        self.last_tap, self.travelled, self.finger = 0, 0.0, False
        self.lock = False  # stop at `home` instead of passing it in one movement
        self.side = 0
        P = Gtk.AccessibleProperty
        self.update_property([P.LABEL, P.VALUE_MIN, P.VALUE_MAX, P.VALUE_NOW],
                             [label, self.low, self.high, self.value])
        self.set_draw_func(self.draw)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self.on_begin)
        drag.connect("drag-update", self.on_drag)
        drag.connect("drag-end", self.on_end)
        drag.connect("cancel", lambda *_: self.release())
        self.add_controller(drag)
        wheel = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        wheel.connect("scroll", self.on_scroll)
        self.add_controller(wheel)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.on_key)
        self.add_controller(keys)

    def fraction(self):
        return (self.value - self.low) / (self.high - self.low)

    def travel(self):
        """(pixels for the whole range, use the horizontal axis)"""
        return 220.0, False

    def on_begin(self, gesture, *_):
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        self.raw, self.travelled, self.finger = self.value, 0.0, True
        self.side = 0
        self.emit("held", True)
        self.queue_draw()

    def on_drag(self, _g, x, y):
        length, sideways = self.travel()
        self.travelled = max(self.travelled, abs(x), abs(y))
        if self.travelled < 4:  # a resting finger trembles
            return
        moved = x if sideways else -y
        self.set_value(self.stop_at_home(self.raw + moved / length * (self.high - self.low)))

    def stop_at_home(self, value):
        if not self.lock or self.home is None:
            return value
        # The side is the one it starts on, or the first one it leaves home for.
        self.side = self.side or (self.value > self.home) - (self.value < self.home)
        return self.home if (value - self.home) * self.side < 0 else value

    def on_end(self, *_):
        now = GLib.get_monotonic_time()
        if self.travelled < 12:
            if self.home is not None and now - self.last_tap < 450_000:
                self.set_value(self.home)
                now = 0
            self.last_tap = now
        else:
            self.last_tap = 0
        self.release()

    def release(self):
        if self.finger:
            self.finger = False
            self.emit("held", False)
            self.queue_draw()

    def nudge(self, steps):
        self.emit("held", True)
        self.side = 0
        self.set_value(self.stop_at_home(self.value + steps * self.step), snap=False)
        self.emit("held", False)

    def on_scroll(self, _c, _dx, dy):
        self.nudge(-dy)
        return True

    def on_key(self, _c, key, *_):
        steps = {Gdk.KEY_Up: 1, Gdk.KEY_Right: 1, Gdk.KEY_Down: -1, Gdk.KEY_Left: -1,
                 Gdk.KEY_Page_Up: 6, Gdk.KEY_Page_Down: -6}.get(key)
        if steps:
            self.nudge(steps)
        elif key == Gdk.KEY_Home and self.home is not None:
            self.set_value(self.home)
        else:
            return False
        return True

    def set_value(self, value, snap=True):
        value = min(max(value, self.low), self.high)
        if snap and self.home is not None and abs(value - self.home) < self.detent:
            value = float(self.home)
        if value != self.value:
            self.value = value
            self.update_property([Gtk.AccessibleProperty.VALUE_NOW], [float(value)])
            self.queue_draw()
            self.emit("changed", value)

    def focus_ring(self, cr, w, h):
        if self.has_visible_focus():
            cr.set_source_rgb(*INK)
            cr.set_line_width(2)
            cr.rectangle(2, 2, w - 4, h - 4)
            cr.stroke()


def cap(cr, x, y, r, color, pressed=False):
    """A moulded round cap with a concave top."""
    if not pressed:
        cr.set_source_rgba(0, 0, 0, 0.28)
        cr.arc(x, y + r * 0.13, r * 1.03, 0, 2 * math.pi)
        cr.fill()
    disc(cr, x, y, r, tuple(c * 0.72 for c in color))
    disc(cr, x, y - r * 0.03, r * 0.95, color)
    disc(cr, x, y, r * 0.70, tuple(c * 0.86 for c in color))
    disc(cr, x, y + r * 0.03, r * 0.67, tuple(min(1, c * 0.95 + 0.02) for c in color))


class Knob(Control):
    """Centre-zero knob with a ring of LEDs that stays visible around the finger."""
    TURN = math.radians(135)
    DOTS = 12  # per side

    def __init__(self, label, limit, value, color, step=0.5, detent=0.4, largest=190):
        self.color, self.largest = color, largest
        super().__init__(label, -limit, limit, value, step, home=0.0, detent=detent,
                         content_width=84, content_height=84)

    def draw(self, _a, cr, w, h):
        cx, cy, ring = w / 2, h / 2 + 2, min(w, h, self.largest) / 2 - 6
        top, lit = -math.pi / 2, self.value / self.high * self.DOTS
        for i in range(-self.DOTS, self.DOTS + 1):
            a = top + self.TURN * i / self.DOTS
            on = i == 0 or (0 < i <= lit + 0.01) or (lit - 0.01 <= i < 0)
            disc(cr, cx + ring * math.cos(a), cy + ring * math.sin(a),
                 max(2.0, ring * 0.045), RED if on else (0.52, 0.5, 0.475))
        r = ring * 0.76
        cap(cr, cx, cy, r, self.color, self.finger)
        a = top + self.TURN * self.value / self.high
        cr.set_source_rgb(*(INK if sum(self.color) > 1.2 else WHITE))
        cr.set_line_width(max(3, r * 0.09))
        cr.set_line_cap(1)
        cr.move_to(cx + r * 0.38 * math.cos(a), cy + r * 0.38 * math.sin(a))
        cr.line_to(cx + r * 0.86 * math.cos(a), cy + r * 0.86 * math.sin(a))
        cr.stroke()
        self.focus_ring(cr, w, h)


class Pad(Gtk.Button):
    """A key that acts only while it is held down, by finger, mouse, space or enter."""

    def __init__(self, label, held, **props):
        super().__init__(label=label, css_classes=["key"], **props)
        self.held, self.down = held, False
        press = Gtk.GestureDrag(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        press.connect("drag-begin", self.on_press)
        press.connect("drag-end", lambda *_: self.set(False))
        press.connect("cancel", lambda *_: self.set(False))
        self.add_controller(press)
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.on_key, True)
        keys.connect("key-released", self.on_key, False)
        self.add_controller(keys)
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda *_: self.set(False))
        self.add_controller(focus)
        self.connect("unmap", lambda *_: self.set(False))  # never stuck on

    def on_press(self, gesture, *_):
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        self.set(True)

    def on_key(self, _c, key, _code, _state, down):
        if key not in (Gdk.KEY_space, Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            return False
        self.set(down)
        return True

    def set(self, down):
        if down != self.down:
            self.down = down
            (self.add_css_class if down else self.remove_css_class)("lit")
            self.held(down)


class Strip(Gtk.DrawingArea):
    """Touch strip that plays an effect while held; sliding changes it.

    acted(down, value): value is the zone's number, or 0..1 on a strip without zones.
    """

    def __init__(self, label, acted):
        super().__init__(content_width=200, content_height=132, focusable=True,
                         accessible_role=Gtk.AccessibleRole.SLIDER)
        self.update_property([Gtk.AccessibleProperty.LABEL], [label])
        self.acted, self.down, self.value, self.x = acted, False, None, 0.5
        self.title, self.zones, self.ends = "", (), ("", "")
        self.set_draw_func(self.draw)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self.on_begin)
        drag.connect("drag-update", lambda _g, dx, _dy: self.slide(self.origin + dx))
        drag.connect("drag-end", lambda *_: self.release())
        drag.connect("cancel", lambda *_: self.release())
        self.add_controller(drag)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.on_key)
        keys.connect("key-released", lambda _c, key, *_: key == Gdk.KEY_space and self.release())
        self.add_controller(keys)
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda *_: self.release())
        self.add_controller(focus)
        self.connect("unmap", lambda *_: self.release())  # never stuck on

    def offer(self, title, zones=(), ends=("", "")):
        """Choose what the strip does: named zones, or a range between two ends."""
        self.release()
        self.title, self.zones, self.ends = title, zones, ends
        self.queue_draw()

    def on_begin(self, gesture, x, _y):
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        self.origin, self.down, self.value = x, True, None
        self.slide(x)

    def on_key(self, _c, key, *_):
        if key in (Gdk.KEY_Left, Gdk.KEY_Right):
            step = 1 / len(self.zones) if self.zones else 0.1
            self.place(self.x + (step if key == Gdk.KEY_Right else -step))
        elif key == Gdk.KEY_space:
            if not self.down:
                self.down, self.value = True, None
                self.place(self.x)
        else:
            return False
        return True

    def slide(self, x):
        self.place((x - 8) / max(1, self.get_width() - 16))

    def place(self, x):
        self.x = min(max(x, 0.0), 1.0)
        self.queue_draw()
        value = min(int(self.x * len(self.zones)), len(self.zones) - 1) if self.zones else self.x
        if self.down and value != self.value:
            self.value = value
            self.acted(True, value)

    def release(self):
        if self.down:
            self.down = False
            self.acted(False, self.value)
            self.queue_draw()

    def draw(self, _a, cr, w, h):
        cr.set_source_rgb(0.035, 0.036, 0.04)
        cr.rectangle(0, 0, w, h)
        cr.fill()
        text(cr, self.title, 12, 24, 15, ORANGE if self.down else WHITE)
        text(cr, "hold and slide", w - 12, 24, 13, (0.6, 0.61, 0.62), 1.0)
        top, tall = 36, h - 44
        zones = self.zones or [""]
        wide = (w - 16) / len(zones)
        for i, name in enumerate(zones):
            on = self.down and bool(self.zones) and i == self.value
            cr.set_source_rgb(*(ORANGE if on else (0.17, 0.172, 0.18)))
            cr.rectangle(8 + i * wide + 1.5, top, wide - 3, tall)
            cr.fill()
            text(cr, name, 8 + (i + 0.5) * wide, top + tall / 2 + 7, 20,
                 INK if on else WHITE, 0.5)
        if not self.zones:
            if self.down:
                cr.set_source_rgb(*ORANGE)
                cr.rectangle(9.5, top, (w - 19) * self.x, tall)
                cr.fill()
            for i, name in enumerate(self.ends):
                covered = self.down and self.x > (0.25 if i == 0 else 0.97)
                text(cr, name, (22, w - 22)[i], top + tall / 2 + 6, 16,
                     INK if covered else WHITE, float(i))
        if self.has_visible_focus():
            cr.set_source_rgb(*WHITE)
            cr.set_line_width(2)
            cr.rectangle(3, 3, w - 6, h - 6)
            cr.stroke()


class Fader(Control):
    """Slim slot with a round cap, vertical or horizontal."""

    def __init__(self, label, value, color, sideways=False, home=None):
        self.color, self.sideways = color, sideways
        size = (260, 84) if sideways else (76, 200)
        super().__init__(label, 0, 100, value, 2, home=home, detent=3,
                         content_width=size[0], content_height=size[1])

    def geometry(self, w, h):
        long, wide = (w, h) if self.sideways else (h, w)
        r = min(wide * 0.36, 38)
        return long, wide, r, r + 8

    def travel(self):
        long, _, _, pad = self.geometry(self.get_width(), self.get_height())
        return max(1.0, long - 2 * pad), self.sideways

    def draw(self, _a, cr, w, h):
        long, wide, r, pad = self.geometry(w, h)

        def at(f, across):
            along = pad + f * (long - 2 * pad)
            return (along, across) if self.sideways else (across, h - along)

        cr.set_line_width(1.5)
        cr.set_source_rgb(0.42, 0.405, 0.385)
        for i in range(11):
            reach = r * (1.0 if i % 5 == 0 else 0.72)
            for side in (-1, 1):
                cr.move_to(*at(i / 10, wide / 2 + side * r * 0.42))
                cr.line_to(*at(i / 10, wide / 2 + side * reach))
        cr.stroke()
        cr.set_line_cap(1)
        cr.set_line_width(9)
        cr.set_source_rgb(0.07, 0.07, 0.07)
        cr.move_to(*at(0, wide / 2))
        cr.line_to(*at(1, wide / 2))
        cr.stroke()
        x, y = at(self.fraction(), wide / 2)
        cap(cr, x, y, r, self.color, self.finger)
        cr.set_source_rgb(*(INK if sum(self.color) > 1.2 else WHITE))
        cr.set_line_width(3)
        dx, dy = (0, r * 0.45) if self.sideways else (r * 0.45, 0)
        cr.move_to(x - dx, y - dy)
        cr.line_to(x + dx, y + dy)
        cr.stroke()
        self.focus_ring(cr, w, h)


SEGMENTS = {"0": "abcdef", "1": "bc", "2": "abged", "3": "abgcd", "4": "fgbc", "5": "afgcd",
            "6": "afgedc", "7": "abc", "8": "abcdefg", "9": "abcdfg", "-": "g", " ": ""}


def segment_digit(cr, char, x, y, w, h, color, point=False):
    t = h * 0.10
    lines = {"a": (0, 0, 1, 0), "b": (1, 0, 1, .5), "c": (1, .5, 1, 1), "d": (0, 1, 1, 1),
             "e": (0, .5, 0, 1), "f": (0, 0, 0, .5), "g": (0, .5, 1, .5)}
    cr.set_line_cap(1)
    cr.set_line_width(t)
    for name, (x1, y1, x2, y2) in lines.items():
        cr.set_source_rgb(*(color if name in SEGMENTS.get(char, "") else DIM))
        gx, gy = (t * 0.85, 0) if y1 == y2 else (0, t * 0.85)
        slant = h * 0.08
        cr.move_to(x + x1 * w + gx + slant * (1 - y1), y + y1 * h + gy)
        cr.line_to(x + x2 * w - gx + slant * (1 - y2), y + y2 * h - gy)
        cr.stroke()
    disc(cr, x + w + t * 1.3, y + h, t * 0.62, color if point else DIM)


class Display(Gtk.DrawingArea):
    """Black glass panel: two needle meters, the value being changed, and messages."""
    SWEEP = math.radians(48)
    MARKS = [-20, -10, -7, -5, -3, -2, -1, 0, 1, 2, 3]

    def __init__(self):
        super().__init__(content_width=560, content_height=180, hexpand=True,
                         accessible_role=Gtk.AccessibleRole.STATUS)
        self.levels, self.clipped = [-100.0, -100.0], [False, False]
        self.source = "turntable in"
        self.names = ("turntable", "spotify")
        self.output = self.status = self.warning = ""
        self.playing = [False, False]
        self.bpm = [None, None]
        self.keys = ["", ""]
        self.sync = ""        # what beat sync is doing
        self.fit = None       # whether the two keys fit together, or None if unknown
        self.waves = None     # two (bars, beats, count) while the waveforms are shown
        self.recording = None  # seconds
        self.bpm_zones = []
        self.param = None  # (title, digits, unit)
        self.song = None  # spotify.Remote while it has a song
        self.faces = {}   # meter faces already drawn
        self.set_draw_func(self.draw)

    def say(self, status=None, warning=None):
        if status is not None:
            self.status = status
        if warning is not None:
            self.warning = warning
        self.update_property([Gtk.AccessibleProperty.LABEL], [self.warning or self.status])
        self.queue_draw()

    def draw(self, _a, cr, w, h):
        cr.new_sub_path()
        for x, y, a in ((w - 6, 6, -90), (w - 6, h - 6, 0), (6, h - 6, 90), (6, 6, 180)):
            cr.arc(x, y, 6, math.radians(a), math.radians(a + 90))
        cr.close_path()
        cr.set_source_rgb(0.035, 0.036, 0.04)
        cr.fill()
        foot = max(34, h * 0.2)
        mw = min((w - 24) * 0.32, (h - foot) * 1.55)
        for ch in (0, 1):
            cr.save()
            cr.translate(14 + ch * mw, 8)
            self.needle(cr, mw - 8, h - foot - 8, self.levels[ch], "LR"[ch], self.clipped[ch])
            cr.restore()
        left = 14 + 2 * mw + 20
        room = min(w - left - 16, (h - foot) * 3.0)
        self.readout(cr, w - 16 - room, 14, room, h - foot - 14)
        base = h - foot / 2 + 5
        cr.set_source_rgb(0.2, 0.2, 0.21)
        cr.rectangle(14, h - foot, w - 28, 1)
        cr.fill()
        cr.save()
        cr.rectangle(14, h - foot, w * 0.62, foot)
        cr.clip()
        start = 16
        if self.recording is not None:
            disc(cr, 23, base - 5, 7, RED)
            text(cr, f"rec {clock(self.recording)}", 38, base, 15, WHITE)
            start = 38 + 84
        status = self.warning or self.status
        if self.fit is not None and status in ("playing", "looping"):
            status += ", keys fit" if self.fit else ", keys clash"
        if self.sync and status.startswith(("playing", "looping")):
            status += ", " + self.sync
        text(cr, status, start, base, 15, ORANGE if self.warning else WHITE)
        cr.restore()
        cr.save()
        cr.rectangle(w * 0.64, h - foot, w * 0.36 - 14, foot)
        cr.clip()
        text(cr, self.output, w - 16, base, 15, CYAN, 1.0)
        cr.restore()

    def readout(self, cr, x, y, w, h):
        title, digits, unit = self.param or ("", "", "")
        size = min(17, h * 0.13)
        self.bpm_zones = []
        if self.param:
            text(cr, title, x, y + size, size, ORANGE)
        else:
            size = 15
            for i, name in enumerate(self.names):
                px, on = x + i * w * 0.52, self.playing[i]
                cr.set_source_rgb(*(ORANGE if on else (0.3, 0.3, 0.31)))
                cr.move_to(px, y + size * 0.1)
                cr.line_to(px + size * 0.8, y + size * 0.55)
                cr.line_to(px, y + size)
                cr.fill()
                text(cr, name, px + size * 1.15, y + size, size * 0.92,
                     WHITE if on else (0.55, 0.55, 0.56))
                beat = f"{self.bpm[i]:.1f}" + (" bpm" if not self.keys[i] else "") \
                    if self.bpm[i] else "- - bpm"
                text(cr, beat, px + size * 1.15, y + size * 2.25, size * 0.95,
                     CYAN if self.bpm[i] else (0.4, 0.4, 0.41))
                text(cr, self.keys[i], px + size * 1.15 + cr.text_extents(beat).x_advance + 9, y + size * 2.25, size * 0.95,
                     GREEN if self.fit else (0.72, 0.73, 0.74))
                self.bpm_zones.append((px, 0, px + w * 0.5, y + size * 2.25 + 12))
        if self.waves and not self.param:
            for i, wave in enumerate(self.waves):
                self.draw_wave(cr, x, y + 44 + i * (h - 46) / 2, w, (h - 46) / 2 - 4, *wave)
            return
        if self.song and not self.param:
            self.draw_song(cr, x, y + 46, w, h - 52)
            return
        # Three digits plus sign, right aligned, one optional decimal.
        dh = min(h * 0.56, (w - 38) / 3.2)
        dw, gap = dh * 0.5, dh * 0.3
        chars, points = [], []
        for c in digits:
            if c == ".":
                points[-1] = True
            else:
                chars.append(c)
                points.append(False)
        pad = 4 - len(chars)
        chars, points = [" "] * pad + chars, [False] * pad + points
        dy = y + (h * 0.32 if self.param else 52)
        dh = min(dh, h - (dy - y) - 6)
        for i in range(4):
            segment_digit(cr, chars[i], x + i * (dw + gap), dy, dw, dh, WHITE, points[i])
        text(cr, unit, x + 4 * (dw + gap) + 4, dy + dh, size * 1.1, WHITE)

    def draw_wave(self, cr, x, y, w, h, bars, beats, count):
        """bars(n) -> (loudness, bass); beats: [(bars ago, "beat", "bar" or "phrase")]."""
        cr.set_source_rgb(0.075, 0.077, 0.082)
        cr.rectangle(x, y, w, h)
        cr.fill()
        number = int(w)
        full, bass = bars(number)
        strip = 7
        middle, half = y + (h - strip) / 2, (h - strip) / 2 - 1
        def pixel(color):
            red, green, blue = (round(c * 255) for c in color)
            return 0xff000000 | red << 16 | green << 8 | blue

        tall = int(h - strip)
        picture = np.zeros((tall, number), np.uint32)  # transparent
        for ago, kind in beats:
            if ago < number:
                at = int(number - 1 - ago)
                picture[:, at:at + (2 if kind == "phrase" else 1)] = pixel(
                    {"beat": (0.24, 0.245, 0.255), "bar": (0.6, 0.61, 0.62),
                     "phrase": ORANGE}[kind])
        away = np.abs(np.arange(tall) + 0.5 - middle + y)[:, None]
        for values, color in ((full, (0.3, 0.5, 0.58)), (bass, ORANGE)):
            picture[(away <= values * half) & (values > 0.01)] = pixel(color)
        surface = cairo.ImageSurface.create_for_data(picture, cairo.FORMAT_ARGB32, number, tall,
                                                     number * 4)
        cr.set_source_surface(surface, round(x), round(y))
        cr.paint()
        # Phrase meter: eight bars, the current one filling up beat by beat.
        for i in range(8):
            cr.set_source_rgb(*DIM)
            cr.rectangle(x + i * w / 8 + 1, y + h - strip + 2, w / 8 - 2, strip - 2)
            cr.fill()
            if count is not None:
                filled = min(max(count % 32 / 4 - i, 0), 1)
                cr.set_source_rgb(*(ORANGE if i == 7 else WHITE))
                cr.rectangle(x + i * w / 8 + 1, y + h - strip + 2, (w / 8 - 2) * filled, strip - 2)
                cr.fill()
        if count is not None:
            label = f"{int(count % 32 // 4) + 1}.{int(count % 4) + 1}"
            cr.set_source_rgba(0.035, 0.036, 0.04, 0.8)
            cr.rectangle(x, y, 34, 19)
            cr.fill()
            text(cr, label, x + 5, y + 14, 14, WHITE)

    def draw_song(self, cr, x, y, w, h):
        song = self.song
        side = min(h, w * 0.4)
        cr.set_source_rgb(*DIM)
        cr.rectangle(x, y, side, side)
        cr.fill()
        if song.cover:
            cr.save()
            cr.rectangle(x, y, side, side)
            cr.clip()
            cr.translate(x, y)
            scale = side / max(1, min(song.cover.get_width(), song.cover.get_height()))
            cr.scale(scale, scale)
            Gdk.cairo_set_source_pixbuf(cr, song.cover, 0, 0)
            cr.paint()
            cr.restore()
        tx, tw = x + side + 14, w - side - 14
        size = min(19, max(15, h * 0.15))
        used = line(cr, song.title, tx, y - 3, tw, size, WHITE, 2)
        line(cr, song.artist, tx, y + used, tw, size * 0.85, (0.72, 0.73, 0.74))
        if song.length > 0:
            bar, part = y + side - 22, min(1.0, song.position / song.length)
            cr.set_source_rgb(0.25, 0.25, 0.26)
            cr.rectangle(tx, bar, tw, 4)
            cr.fill()
            cr.set_source_rgb(*ORANGE)
            cr.rectangle(tx, bar, tw * part, 4)
            cr.fill()
            text(cr, clock(song.position), tx, y + side, 13, WHITE)
            text(cr, clock(song.length), tx + tw, y + side, 13, (0.72, 0.73, 0.74), 1.0)

    def needle(self, cr, w, h, vu, name, clipped):
        """The face is drawn once and reused: only the needle moves."""
        look = (w, h, name, clipped, self.source)
        if look not in self.faces:
            if len(self.faces) > 12:  # other sizes and states
                self.faces.clear()
            face = cr.get_target().create_similar(cairo.CONTENT_COLOR_ALPHA, math.ceil(w) + 8,
                                                  math.ceil(h) + 8)
            pen = cairo.Context(face)
            pen.translate(4, 4)
            self.face(pen, w, h, name, clipped)
            self.faces[look] = face
        cr.set_source_surface(self.faces[look], -4, -4)
        cr.paint()
        r, cx, cy = self.dial(w, h)
        a = -math.pi / 2 - self.SWEEP + 2 * self.SWEEP * deflection(vu)
        cr.set_line_cap(0)
        cr.set_line_width(2.4)
        cr.set_source_rgb(*ORANGE)
        cr.move_to(cx, cy)
        cr.line_to(cx + r * math.cos(a), cy + r * math.sin(a))
        cr.stroke()
        disc(cr, cx, cy, r * 0.06, ORANGE)

    def dial(self, w, h):
        """(radius, centre x, centre y)"""
        return min(w / (2 * math.sin(self.SWEEP)) * 0.82, h * 0.76), w / 2, h * 0.93

    def face(self, cr, w, h, name, clipped):
        r, cx, cy = self.dial(w, h)

        def angle(value):
            return -math.pi / 2 - self.SWEEP + 2 * self.SWEEP * deflection(value)

        cr.set_line_cap(0)
        cr.set_line_width(2)
        cr.set_source_rgb(*WHITE)
        cr.arc(cx, cy, r, -math.pi / 2 - self.SWEEP, angle(0))
        cr.stroke()
        cr.set_line_width(5)
        cr.set_source_rgb(*RED)
        cr.arc(cx, cy, r, angle(0), angle(3))
        cr.stroke()
        size = max(10, r * 0.095)
        for m in self.MARKS:
            a, color = angle(m), (RED if m > 0 else WHITE)
            cr.set_source_rgb(*color)
            cr.set_line_width(1.4)
            cr.move_to(cx + r * math.cos(a), cy + r * math.sin(a))
            cr.line_to(cx + r * 1.05 * math.cos(a), cy + r * 1.05 * math.sin(a))
            cr.stroke()
            text(cr, str(abs(m)), cx + r * 1.14 * math.cos(a),
                 cy + r * 1.14 * math.sin(a) + size * 0.36, size, color, 0.5)
        text(cr, "VU", cx, cy - r * 0.45, size * 1.4, (0.62, 0.63, 0.64), 0.5)
        text(cr, name, 4, h - 2, size * 1.3, WHITE)
        text(cr, "clip", w - 4, h - 2, size * 1.2, RED if clipped else (0.36, 0.36, 0.37), 1.0)
        if name == "L":
            text(cr, self.source, 4, size * 1.1, size * 1.1, CYAN)
