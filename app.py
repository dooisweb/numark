#!/usr/bin/env python3
"""Turntable: mix a USB turntable with Spotify, with tone controls and VU meters."""
import json
import math
import os
import subprocess
import threading

import gi
import numpy as np

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk, Pango  # noqa: E402

import audio  # noqa: E402
import deck  # noqa: E402
import mixer  # noqa: E402
import ears  # noqa: E402
import player  # noqa: E402
import recorder  # noqa: E402
import spotify  # noqa: E402
import sync  # noqa: E402
from meter import VUMeter  # noqa: E402
from tempo import Tempo, speed_error  # noqa: E402
from widgets import Display, Fader, Knob, Pad, Strip, install_style  # noqa: E402

BLOCK = 480 * 8  # 10 ms of float32 stereo
SAVED = os.path.join(GLib.get_user_config_dir(), "turntable-mixer.json")


def load_settings():
    """Return ({channel: Settings}, crossfader position)."""
    settings = {"turntable": mixer.Settings(1.0, mixer.TURNTABLE), "spotify": mixer.Settings(1.0)}
    fader = 0.5
    try:
        with open(SAVED) as f:
            saved = json.load(f)
        for name, s in settings.items():
            for key in s.SAVED:
                low, high = (0.0, 1.0) if key == "volume" else (-mixer.RANGE_DB, mixer.RANGE_DB)
                setattr(s, key, min(max(float(saved[name][key]), low), high))
        fader = min(max(float(saved.get("crossfader", 0.5)), 0.0), 1.0)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return settings, fader


def load_saved():
    """Everything saved when the app last closed, or {}."""
    try:
        with open(SAVED) as f:
            saved = json.load(f)
        return saved if isinstance(saved, dict) else {}
    except (OSError, ValueError):
        return {}


def key(label, light=False, toggle=False, **props):
    button = (Gtk.ToggleButton if toggle else Gtk.Button)(label=label, css_classes=["key"], **props)
    if light:
        button.add_css_class("light")
    return button


class Channel(Gtk.Box):
    """One source: keys on the outside, tone knobs, and the volume fader by the centre."""

    def __init__(self, title, settings, color, mirrored, changed, touched):
        super().__init__(spacing=8, hexpand=True, vexpand=True)
        self.title, self.settings = title, settings
        self.changed, self.touched = changed, touched

        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, width_request=104)
        self.heading = Gtk.Label(label=title, xalign=0, css_classes=["name"], max_width_chars=9,
                                 ellipsize=Pango.EllipsizeMode.END)
        side.append(self.heading)
        self.state = Gtk.Label(xalign=0, yalign=0, wrap=True, width_chars=11, max_width_chars=11,
                               height_request=36, css_classes=["state"])
        side.append(self.state)
        self.led = Gtk.Box(halign=Gtk.Align.CENTER, margin_top=6, css_classes=["led"])
        side.append(self.led)
        self.power = key("on", toggle=True, height_request=88)
        self.power.connect("toggled", lambda b: (self.led.add_css_class if b.get_active()
                                                 else self.led.remove_css_class)("lit"))
        side.append(self.power)
        self.extra = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, vexpand=True,
                             valign=Gtk.Align.CENTER)
        side.append(self.extra)
        flat = key("flat", light=True, height_request=64)
        flat.connect("clicked", self.flatten)
        side.append(flat)
        side.append(Gtk.Label(label="TONE TO 0", css_classes=["label"]))

        tones = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        self.knobs = {}
        for band in ("treble", "mid", "bass"):
            tones.append(Gtk.Label(label=band.upper(), css_classes=["label"]))
            knob = Knob(f"{title} {band}", mixer.RANGE_DB, getattr(settings, band), color)
            knob.connect("changed", self.turned, band)
            knob.connect("held", self.held, band)
            tones.append(knob)
            self.knobs[band] = knob

        level = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, width_request=96)
        level.append(Gtk.Label(label="VOLUME", css_classes=["label"]))
        self.fader = Fader(f"{title} volume", settings.volume * 100, (0.93, 0.915, 0.89))
        self.fader.connect("changed", self.faded)
        self.fader.connect("held", self.held, "volume")
        level.append(self.fader)

        for part in (level, tones, side) if mirrored else (side, tones, level):
            self.append(part)

    def flatten(self, *_):
        for knob in self.knobs.values():
            knob.set_value(0)

    def turned(self, _knob, value, band):
        setattr(self.settings, band, value)
        self.changed()
        self.show(band, None)

    def faded(self, _fader, value):
        self.settings.volume = value / 100
        self.changed()
        self.show("volume", None)

    def held(self, _control, down, what):
        self.show(what, down)

    def show(self, what, down):
        value = getattr(self.settings, what)
        if what == "volume":
            self.touched(f"{self.title} volume", f"{value * 100:.0f}", "%", down)
        elif self.settings.isolator and value < 0:
            left = 100 * (1 + value / mixer.RANGE_DB)
            self.touched(f"{self.title} {what}" + ("" if left else ": out"), f"{left:.0f}", "%", down)
        else:
            self.touched(f"{self.title} {what}", f"{value:.1f}" if value else "0", "dB", down)


# What the touch strips offer: (label, length in beats) from left to right.
STRIP_EFFECTS = {
    "roll": (("2/3", 2 / 3), ("1/3", 1 / 3), ("1/6", 1 / 6), ("1/12", 1 / 12)),
    "filter": (("3", 3), ("2", 2), ("1", 1), ("1/2", 0.5)),
    "echo": (("1/4", 0.25), ("1/2", 0.5), ("3/4", 0.75), ("1", 1)),
    "reverb": (),
}


class Effects(Gtk.Box):
    """The fx page's controls for one source: filter knob and touch strip."""

    def __init__(self, title, settings, color, changed, touched, acted):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, hexpand=True, vexpand=True)
        self.title, self.settings = title, settings
        self.changed, self.touched = changed, touched
        self.heading = Gtk.Label(label=title, css_classes=["name"])
        self.append(self.heading)
        self.append(Gtk.Label(label="FILTER", css_classes=["label"]))
        self.filter = Knob(f"{title} filter", 100, 0.0, color, step=4, detent=5, largest=290)
        self.filter.connect("changed", self.turned)
        self.filter.connect("held", lambda _k, down: self.show(down))
        self.append(self.filter)
        ends = Gtk.Box(homogeneous=True)
        ends.append(Gtk.Label(label="LESS HIGHS", css_classes=["label"]))
        ends.append(Gtk.Label(label="LESS LOWS", css_classes=["label"]))
        self.append(ends)
        self.strip = Strip(f"{title} effect strip", acted)
        self.strip.set_margin_top(10)
        self.append(self.strip)

    def turned(self, _knob, value):
        self.settings.filter = value / 100
        self.changed()
        self.show(None)

    def show(self, down):
        value = self.filter.value
        what = "filter off" if not value else "less highs" if value < 0 else "less lows"
        self.touched(f"{self.title}: {what}", f"{abs(value):.0f}", "%", down)


class PadBank(Gtk.Box):
    """The pads page's controls for one source: loop lengths, build-up and four samples."""
    LENGTHS = (("4", 4), ("2", 2), ("1", 1), ("1/2", 0.5), ("1/4", 0.25))

    def __init__(self, title, window):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8, hexpand=True, vexpand=True)
        self.name = self.title = title  # the title follows the source, the name does not
        self.window, self.deck = window, window.decks[title]
        self.mark = None  # (frame, beats): first tap of a loop made by hand
        self.heading = Gtk.Label(label=title, css_classes=["name"])
        self.append(self.heading)
        self.append(Gtk.Label(label="LOOP THE LAST BEATS", css_classes=["label"]))
        row, self.loops = Gtk.Box(spacing=6, homogeneous=True), {}
        for label, beats in self.LENGTHS:
            button = key(label, height_request=72)
            button.add_css_class("narrow")
            button.connect("clicked", self.on_loop, beats)
            row.append(button)
            self.loops[beats] = button
        self.append(row)
        self.build_key = key("build-up", hexpand=True)
        self.build_key.connect("clicked", self.on_build)
        one = key("set the 1", hexpand=True)
        one.connect("clicked", lambda *_: window.set_one(title))
        row = Gtk.Box(spacing=6, homogeneous=True)
        row.append(self.build_key)
        row.append(one)
        if title == "spotify":
            carry = key("carry left", hexpand=True)
            carry.connect("clicked", window.on_carry)
            row.append(carry)
        for button in (self.build_key, one):
            button.add_css_class("narrow")
        self.append(row)
        self.append(Gtk.Label(label="SAMPLES", margin_top=8, css_classes=["label"]))
        grid = Gtk.Grid(row_spacing=8, column_spacing=8, row_homogeneous=True,
                        column_homogeneous=True, vexpand=True)
        self.pads = []
        for i in range(deck.PADS):
            pad = Pad("", lambda down, n=i: self.on_pad(n, down), hexpand=True, vexpand=True,
                      height_request=84)
            grid.attach(pad, i % 2, i // 2, 1, 1)
            self.pads.append(pad)
            self.name_pad(i)
        self.append(grid)
        self.clear_key = key("clear a pad", light=True, toggle=True)
        self.append(self.clear_key)

    def name_pad(self, i):
        size = int(self.deck.map["size"][0][i])
        self.pads[i].set_label(f"{size / audio.RATE:.1f} s" if size else "hold to sample")
        (self.pads[i].add_css_class if size else self.pads[i].remove_css_class)("light")

    def ready(self):
        if self.window.strip_of(self.name):
            return True
        self.window.notice("turn turntable on first" if self.title == "turntable"
                           else f"no sound output for {self.title}")
        return False

    def show_loop(self, beats):
        self.window.touched(f"{self.title}: loop", f"{beats:g}" if beats else "0",
                            "beat" if beats else "off", None)

    def on_loop(self, _button, beats):
        d = self.deck
        if not self.ready():
            return
        if d.loop or d.building:  # change length, or leave with the lit key
            if beats == d.loop and not d.building:
                beats = 0
            if not d.fits(beats):
                self.window.notice("that loop would be longer than 10 seconds")
                return
        elif self.name == "turntable" and self.window.source == "loop":
            if d.tape is None or not d.fits(beats):
                return  # nothing else to loop on this channel
        else:
            bpm = self.window.tempo_of(self.name)
            if bpm:
                self.mark = None
                d.capture(60 * audio.RATE / bpm)
            elif not self.loop_by_hand(beats):
                return
        d.set_loop(beats)
        self.show_loop(beats)

    def loop_by_hand(self, beats):
        """No BPM: the first tap marks the start, the second one the end."""
        d, end = self.deck, self.deck.get("pos")
        start, planned = self.mark or (end, None)
        if planned != beats or not audio.RATE // 5 <= end - start <= deck.LONGEST:
            self.mark = (end, beats)
            self.window.notice("no bpm found: tap the same key again where the loop should end")
            return False
        self.mark = None
        self.window.notice_until = 0
        self.window.routine("looping")
        d.capture((end - start) / beats, end)
        return True

    def on_build(self, *_):
        d = self.deck
        if not self.ready():
            return
        if d.building:
            self.leave()
            return
        bpm = self.window.tempo_of(self.name)
        beat = d.beat if d.loop else bpm and 60 * audio.RATE / bpm
        if not beat:
            self.window.notice("no bpm found: make a loop first, then press build-up")
            return
        d.capture(beat)
        if not d.fits(1):
            self.window.notice("that loop is too long for a build-up")
            return
        d.build()

    def leave(self):
        """Back to the live sound."""
        self.mark = None
        if self.deck.loop or self.deck.building:
            self.deck.set_loop(0)

    def on_pad(self, i, down):
        d, lead = self.deck, self.window.lead()
        if self.clear_key.get_active():
            if down:
                d.clear(i)
                self.name_pad(i)
            else:
                self.clear_key.set_active(False)
            return
        if down:
            if self.ready():
                d.press(i, lead)
                if not d.filled(i):
                    self.pads[i].set_label("sampling")
            return
        seconds = d.release(i, lead)
        if seconds == 0:
            self.window.notice("nothing sampled, hold the pad while music plays")
        elif seconds:
            self.window.touched(f"{self.title}: sample {i + 1}", f"{seconds:.1f}", "s", None)
        self.name_pad(i)

    def refresh(self):
        before = self.deck.loop
        self.deck.follow()
        if self.deck.loop != before:
            self.show_loop(self.deck.loop)
        for beats, button in self.loops.items():
            (button.add_css_class if beats == self.deck.loop else button.remove_css_class)("lit")
        (self.build_key.add_css_class if self.deck.building
         else self.build_key.remove_css_class)("lit")


class Window(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Turntable", default_width=960, default_height=1000)
        self.turntable = None
        self.outputs = []
        self.default = ""
        self.play = self.play_route = None
        self.tap = None
        self.meter = VUMeter()
        self.pending = 0
        self.auto_label = ""
        self.held = 0
        self.param_timer = 0
        self.glide = None
        self.shape = None
        self.settings, self.fader_position = load_settings()
        self.spotify = None
        self.spotify_playing = False
        self.route_tries = 0
        self.mix_tap = None
        self.apply_timer = 0
        self.closed = False
        self.record = None
        self.spotify_tap = None
        self.beats = {"turntable": Tempo(), "spotify": Tempo()}
        self.keys = {name: ears.Key() for name in self.beats}
        self.waves = {name: ears.Wave() for name in self.beats}
        # Tempo and key are found at the song's own speed, whatever beat sync does to it.
        self.undo = {name: sync.Undo(self.beats[name], self.keys[name]) for name in self.beats}
        self.sync = None
        self.far = None  # tempos last reported as too far apart
        self.side = ears.SideEnd()
        self.handover = 0  # automix: until when to wait for spotify to start playing
        self.glide_step = 5
        # The left channel plays the turntable, another app, a file or a loop from Spotify.
        # Inside, that channel is always called "turntable".
        self.source = "turntable"
        self.names = {"turntable": "turntable", "spotify": "spotify"}
        self.app = self.player = self.left = None
        self.left_playing, self.left_tries = False, 0
        self.tones = {}         # what the left knobs were set to, per source
        self.carry = None       # a loop on its way from spotify
        self.carried_key = None
        self.doubled = {"turntable": False, "spotify": False}
        self.check = None  # speed check in progress: {"until": time, "turntable"/"spotify": bpm}
        self.check_result = None
        saved = load_saved()
        self.effect = "echo"  # what the touch strips play
        self.strips_down = set()
        self.riding = {}  # {channel: (effect, frames per beat)} while a strip is held
        self.sharp = saved.get("curve") == "sharp"
        self.show_waves = saved.get("waves") is not False
        self.center_lock = saved.get("center lock") is not False
        for settings in self.settings.values():
            settings.isolator = saved.get("isolator") is True
        self.decks = {}
        if mixer.build_plugins():
            for name, settings in self.settings.items():
                self.decks[name] = settings.deck = deck.Deck(mixer.PREFIX)
            self.sync = sync.Sync(self.decks, self.undo, self.own_tempo)
        self.normal = bool(saved.get("normalize", True)) and bool(self.decks)
        for settings in self.settings.values():
            settings.normal = self.normal
        platter = saved.get("platter")  # percent off, from the last speed check
        self.platter = platter if isinstance(platter, (int, float)) and abs(platter) <= 12 else None
        self.fixing = None

        self.notice_until = 0
        self.build()
        self.choice = None  # None = automatic, else a sink name
        self.connect("close-request", self.on_close)
        self.refresh()
        self.events = audio._spawn(["pactl", "subscribe"], stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL)
        threading.Thread(target=self.watch, daemon=True).start()
        GLib.timeout_add(33, self.tick)

    def build(self):
        install_style()
        # No scrolling area: it would steal vertical finger drags from the controls.
        self.frame = Gtk.AspectFrame(ratio=0.95, obey_child=False, xalign=0.5, yalign=0.5)
        self.set_child(self.frame)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, css_classes=["body"])
        self.frame.set_child(body)

        top = Gtk.Box(spacing=10)
        self.sync_key = key("sync", sensitive=bool(self.sync), width_request=92)
        self.sync_key.connect("clicked", self.on_sync)
        self.normal_key = key("normalize", toggle=True, sensitive=bool(self.decks),
                              active=self.normal)
        self.normal_key.connect("toggled", self.on_normalize)
        for button in (self.sync_key, self.normal_key):
            top.append(button)
        top.append(Gtk.Box(hexpand=True))
        self.output_key = key("output", light=True)
        self.output_key.connect("clicked", self.choose_output)
        self.meter_key = key("meter mix", toggle=True)
        self.full_key = key("full screen", toggle=True)
        self.full_key.connect("toggled", lambda b: self.fullscreen() if b.get_active()
                              else self.unfullscreen())
        close = key("close", light=True)
        close.connect("clicked", lambda *_: self.close())
        self.pads_key = key("pads", toggle=True, sensitive=bool(self.decks))
        self.pads_key.connect("toggled", self.on_page, "pads")
        self.fx_key = key("fx", toggle=True)
        self.fx_key.connect("toggled", self.on_page, "fx")
        self.iso_key = key("isolator", toggle=True, sensitive=bool(self.decks),
                           active=self.settings["turntable"].isolator)
        self.iso_key.connect("toggled", self.on_isolator)
        for button in (self.pads_key, self.fx_key, self.iso_key, self.output_key, self.meter_key,
                       self.full_key, close):
            top.append(button)
        for button in (self.sync_key, self.normal_key, self.pads_key, self.fx_key, self.iso_key,
                       self.output_key, self.meter_key, self.full_key, close):
            button.add_css_class("top")
        body.append(top)

        self.display = Display()
        tap = Gtk.GestureClick()
        tap.connect("pressed", self.on_display_tap)
        self.display.add_controller(tap)
        body.append(self.display)

        desk = Gtk.Box(spacing=20, homogeneous=True, vexpand=True)
        self.channels = {
            "turntable": Channel("turntable", self.settings["turntable"], (1.0, 0.33, 0.08),
                                 False, self.tone_changed, self.touched),
            "spotify": Channel("spotify", self.settings["spotify"], (0.19, 0.19, 0.195),
                               True, self.tone_changed, self.touched)}
        for channel in self.channels.values():
            desk.append(channel)
        self.pages = Gtk.Stack(vexpand=True)
        self.pages.add_named(desk, "mix")
        self.pages.add_named(self.build_fx(), "fx")
        self.banks = {name: PadBank(name, self) for name in self.decks}
        pads = Gtk.Box(spacing=28, homogeneous=True)
        for bank in self.banks.values():
            pads.append(bank)
        self.pages.add_named(pads, "pads")
        body.append(self.pages)
        self.button = self.channels["turntable"].power
        self.button.connect("toggled", self.on_listen)
        mute = self.channels["spotify"].power
        mute.set_active(True)
        mute.connect("toggled", self.on_spotify_power)

        self.source_key = key("source", light=True)
        self.source_key.connect("clicked", self.choose_source)
        self.record_key = key("record", toggle=True)
        self.record_key.connect("toggled", self.on_record)
        self.speed_key = key("speed\ncheck", toggle=True)
        self.speed_key.get_child().set_justify(Gtk.Justification.CENTER)
        self.speed_key.connect("toggled", self.on_speed_check)
        self.fix_key = key("fix\nspeed")
        self.fix_key.get_child().set_justify(Gtk.Justification.CENTER)
        self.fix_key.connect("clicked", self.choose_recording)
        self.speed_keys = Gtk.Box(spacing=4, homogeneous=True)
        for button in (self.speed_key, self.fix_key):
            button.add_css_class("narrow")
            self.speed_keys.append(button)
        self.pause_key = key("pause", visible=False)
        self.pause_key.connect("clicked", self.on_pause)
        self.restart_key = key("restart", visible=False)
        self.restart_key.connect("clicked", self.on_restart)
        for part in (self.source_key, self.record_key, self.speed_keys, self.pause_key,
                     self.restart_key):
            self.channels["turntable"].extra.append(part)

        self.remote = spotify.Remote(self.on_song)
        self.play_key = key("play")
        self.next_key = key("next")
        self.back_key = key("back")
        skip = Gtk.Box(spacing=4, homogeneous=True)
        for button, action in ((self.play_key, self.remote.play_pause),
                               (self.back_key, self.remote.back),
                               (self.next_key, self.remote.next)):
            button.connect("clicked", action)
            if button is not self.play_key:
                button.add_css_class("narrow")
                skip.append(button)
        self.auto_key = key("automix", toggle=True)
        self.auto_key.add_css_class("narrow")
        self.auto_key.connect("toggled", self.on_automix)
        for part in (self.play_key, skip, self.auto_key):
            self.channels["spotify"].extra.append(part)
        self.song_title = ""
        self.on_song()
        GLib.timeout_add_seconds(1, self.follow_song)

        row = Gtk.Box(spacing=12)
        self.only = {}
        self.cross = Fader("Crossfader", self.fader_position * 100, (0.27, 0.27, 0.275),
                           sideways=True, home=50.0)
        self.cross.connect("changed", self.on_cross)
        self.cross.connect("held", lambda _c, down: self.show_cross(down))
        for name, side in (("turntable", 0.0), ("spotify", 100.0)):
            only = key(f"only\n{name}", width_request=112)
            only.get_child().set_justify(Gtk.Justification.CENTER)
            only.connect("clicked", self.on_only, side)
            self.only[name] = only
        middle = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        middle.append(Gtk.Label(label="CROSSFADER", css_classes=["label"]))
        middle.append(self.cross)
        row.append(self.only["turntable"])
        row.append(middle)
        row.append(self.only["spotify"])
        body.append(row)
        self.cross.set_vexpand(False)
        self.on_cross()
        self.display.param = None
        self.warn_ticks = 0

    def on_page(self, button, name):
        other = self.fx_key if name == "pads" else self.pads_key
        if button.get_active():
            other.set_active(False)
            self.pages.set_visible_child_name(name)
        elif not other.get_active():
            self.pages.set_visible_child_name("mix")

    def strip_of(self, name):
        """The channel's running audio strip, or None."""
        strip = self.spotify if name == "spotify" else \
            self.play if self.source == "turntable" else self.left
        return strip if strip and strip.alive() else None

    def lead(self):
        """Frames between a sound passing the pads and reaching the ear (an estimate)."""
        out = self.target()
        return int(audio.RATE * (0.26 if out and out["bluetooth"] else 0.06))

    def build_fx(self):
        page = Gtk.Box(spacing=20)
        self.effects = {name: Effects(name, self.settings[name], color, self.fx_changed,
                                      self.touched, lambda *a, n=name: self.on_strip(n, *a))
                        for name, color in (("turntable", (1.0, 0.33, 0.08)),
                                            ("spotify", (0.19, 0.19, 0.195)))}
        middle = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, width_request=200,
                         valign=Gtk.Align.CENTER)
        middle.append(Gtk.Label(label="BASS", css_classes=["label"]))
        self.swap_key = key("bass swap")
        self.swap_key.connect("clicked", self.on_swap)
        middle.append(self.swap_key)
        self.bass_label = Gtk.Label(css_classes=["state"])
        middle.append(self.bass_label)
        middle.append(Gtk.Label(label="STRIP EFFECT", margin_top=6, css_classes=["label"]))
        grid, group = Gtk.Grid(row_spacing=6, column_spacing=6, column_homogeneous=True), None
        self.effect_keys = {}
        for i, name in enumerate(STRIP_EFFECTS):
            button = key(name, toggle=True, active=name == self.effect, group=group)
            button.add_css_class("narrow")
            button.connect("toggled", self.on_effect, name)
            group = group or button
            grid.attach(button, i % 2, i // 2, 1, 1)
            self.effect_keys[name] = button
        middle.append(grid)
        self.on_effect(self.effect_keys[self.effect], self.effect)
        middle.append(Gtk.Label(label="FILTER KNOB", margin_top=6, css_classes=["label"]))
        filters = Gtk.Box(spacing=6, homogeneous=True)
        self.lock_key = key("center\nlock", toggle=True, active=self.center_lock)
        self.lock_key.get_child().set_justify(Gtk.Justification.CENTER)
        self.lock_key.connect("toggled", self.on_center_lock)
        reset = key("fx off", light=True)
        reset.connect("clicked", self.on_fx_off)
        for button in (self.lock_key, reset):
            button.add_css_class("narrow")
            filters.append(button)
        middle.append(filters)
        self.on_center_lock(self.lock_key)
        middle.append(Gtk.Label(label="CROSSFADER CURVE", margin_top=6, css_classes=["label"]))
        curves = Gtk.Box(spacing=6, homogeneous=True)
        smooth = key("smooth", toggle=True, active=not self.sharp)
        self.sharp_key = key("sharp", toggle=True, active=self.sharp, group=smooth)
        self.sharp_key.connect("toggled", self.on_curve)
        for button in (smooth, self.sharp_key):
            button.add_css_class("narrow")
            curves.append(button)
        middle.append(curves)
        for part in (self.effects["turntable"], middle, self.effects["spotify"]):
            page.append(part)
        self.bass_owner = None
        self.show_bass()
        return page

    # --- effects
    def fx_changed(self):
        """Apply, and mark the fx key while an effect shapes the sound."""
        active = self.bass_owner or any(s.filter for s in self.settings.values())
        self.fx_key.set_label("fx on" if active else "fx")
        self.tone_changed()

    def on_swap(self, *_):
        """Give the bass to one source only; the first press picks the louder one."""
        if self.bass_owner:
            self.give_bass("spotify" if self.bass_owner == "turntable" else "turntable")
        else:
            self.give_bass("spotify" if self.cross.value > 50 else "turntable")

    def give_bass(self, owner):
        self.bass_owner = owner
        for name, s in self.settings.items():
            s.low_end = 1.0 if owner in (None, name) else 0.0
        self.show_bass()
        self.fx_changed()

    def show_bass(self):
        self.bass_label.set_text(f"only {self.names[self.bass_owner]}" if self.bass_owner else "both")
        (self.swap_key.add_css_class if self.bass_owner
         else self.swap_key.remove_css_class)("lit")

    def on_curve(self, button):
        self.sharp = button.get_active()
        self.on_cross()

    def on_center_lock(self, button):
        self.center_lock = button.get_active()
        for effect in self.effects.values():
            effect.filter.lock = self.center_lock

    def on_isolator(self, button):
        on = button.get_active()
        for settings in self.settings.values():
            settings.isolator = on
        self.notice("isolator on: turn treble, mid or bass fully left to remove it" if on
                    else "isolator off: tone knobs go down to -12 dB")
        self.tone_changed()

    def on_effect(self, button, name):
        if button.get_active():
            self.effect = name
            zones = tuple(label for label, _ in STRIP_EFFECTS[name])
            title = {"roll": "roll, in beats", "filter": "filter, beats per sweep",
                     "echo": "tape echo, in beats", "reverb": "reverb"}[name]
            for effect in self.effects.values():
                effect.strip.offer(title, zones, ("small", "large"))

    def on_strip(self, name, down, value):
        """A finger on a touch strip: start, change or end its effect."""
        settings = self.settings[name]
        if not self.decks or value is None:
            return
        if name not in self.riding:
            if not down or not self.banks[name].ready():
                return
            # The tempo is fixed while the finger is down: following the BPM would wobble.
            self.riding[name] = (self.effect, 60 * audio.RATE / (self.tempo_of(name) or 100.0))
        effect, beat = self.riding[name]
        label, beats = STRIP_EFFECTS[effect][value] if STRIP_EFFECTS[effect] else ("", 0)
        seconds = beats * beat / audio.RATE
        shown = (f"{beats:.2f}".rstrip("0").rstrip("."), "beat")
        if effect == "roll":
            if down:
                settings.deck.roll(beats, beat)
            else:
                settings.deck.end_roll()
        elif effect == "filter":
            settings.wave, settings.period = float(down), seconds
        elif effect == "echo":
            settings.echo, settings.delay = float(down), min(max(seconds, 0.05), 2.5)
            shown = (f"{settings.delay:.2f}", "s")
        else:
            settings.space = 0.35 + 0.65 * value if down else 0.0
            settings.decay = 0.8 + 5.2 * value
            shown = (f"{value * 100:.0f}", "%")
        started = name not in self.strips_down
        (self.strips_down.add if down else self.strips_down.discard)(name)
        self.touched(f"{self.names[name]}: {effect} {label}".rstrip(), *shown,
                     (True if started else None) if down else False)
        if not down:
            del self.riding[name]
        if effect != "roll":
            self.apply_now(starting=started or not down)

    def apply_now(self, starting):
        """Apply at once when a finger lands or lifts, and at a calm pace while it slides."""
        if not starting:
            self.tone_changed()
            return
        if self.apply_timer:
            GLib.source_remove(self.apply_timer)
        self.apply_tone()

    def tempo_of(self, name):
        """The BPM as heard and shown."""
        bpm = self.own_tempo(name)
        if not bpm or (name == "turntable" and self.source == "loop"):
            return bpm
        return bpm * self.undo[name].rate * (2 if self.doubled[name] else 1)

    def own_tempo(self, name):
        """The BPM at the song's own speed."""
        if name == "turntable" and self.source == "loop":
            d = self.decks[name]
            return 60 * audio.RATE / d.beat if d.tape is not None else None
        return self.beats[name].bpm

    def key_of(self, name):
        """The key as heard."""
        if name == "turntable" and self.source == "loop":
            return self.carried_key
        found = self.keys[name].key
        return found and ears.shift_key(found, self.undo[name].rate)

    # --- normalize and beat sync
    def on_normalize(self, button):
        self.normal = button.get_active()
        for settings in self.settings.values():
            settings.normal = self.normal
        self.tone_changed()
        self.notice("normalize on: every song gets the same loudness" if self.normal
                    else "normalize off: only the turntable is levelled")

    def new_song(self, name):
        """Another song started: measure its loudness afresh, at its normal speed."""
        self.settings[name].song = (self.settings[name].song + 1) % 1000
        self.tone_changed()
        if self.sync:
            self.sync.normal(name)

    def on_sync(self, *_):
        """Off, on, on but half a beat over (for songs that lock between the beats), off."""
        s = self.sync
        if not s.on:
            s.on, s.half, self.far = True, False, None
            s.follower = "spotify"
            if self.source in ("app", "file") and self.cross.value > 50:
                s.follower = "turntable"  # the one you hear least follows
            self.follow_sync()
            leader = next(n for n in self.names if n != s.follower)
            self.notice(f"sync on: {self.names[s.follower]} follows {self.names[leader]}")
        elif not s.half:
            s.half = True
            self.notice("sync moved over by half a beat, tap again to switch it off")
        else:
            s.on = s.half = False
            self.notice("sync off, back to normal speed")
        self.sync_key.set_label("sync +\u00bd" if s.half else "sync on" if s.on else "sync")
        (self.sync_key.add_css_class if s.on else self.sync_key.remove_css_class)("lit")

    def follow_sync(self):
        s = self.sync
        if not s:
            return
        place = self.cross.value
        if self.source in ("turntable", "loop"):
            s.follower = "spotify"  # a record cannot change its speed from here
        elif place >= 99:
            s.follower = "turntable"
        elif place <= 1:
            s.follower = "spotify"
        s.audible = 1 < place if s.follower == "spotify" else place < 99
        if self.player:
            self.player.set_speed(s.rate("turntable"))
        change = (s.rate(s.follower) - 1) * 100
        self.display.sync = {"off": "", "waiting": "sync waits for both bpm", "far": "no sync",
                             "moving": "syncing", "locked": f"in sync {change:+.1f}%"}[s.state]
        if s.state == "far":
            both = [self.own_tempo(name) for name in self.names]
            if all(both) and self.far != [round(b) for b in both]:
                self.far = [round(b) for b in both]
                self.notice("{} and {} bpm are too far apart to sync".format(*self.far))

    def on_fx_off(self, *_):
        for effect in self.effects.values():
            effect.filter.set_value(0)
        self.give_bass(None)

    # --- recording speed
    def choose_recording(self, *_):
        if self.platter is None:
            self.notice("run a speed check first, it measures how far off the platter is")
            return
        if abs(self.platter) < 0.15:
            self.notice("the platter was right on speed, nothing to fix")
            return
        current = self.record.path if self.record else None
        found = recorder.recordings(skip=current)[:5]
        if not found:
            self.notice("no recordings yet, press record first")
            return
        pop = Gtk.Popover(position=Gtk.PositionType.RIGHT, has_arrow=False)
        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        word = "slow" if self.platter < 0 else "fast"
        rows.append(Gtk.Label(label=f"recorded {abs(self.platter):.1f}% too {word}, "
                                    "make a corrected copy of:", css_classes=["state"]))
        for path in found:
            name = os.path.basename(path).removesuffix(".flac")
            row = key(name, light=True)
            row.connect("clicked", self.on_fix, path, pop)
            rows.append(row)
        pop.set_child(rows)
        pop.set_parent(self.fix_key)
        pop.connect("closed", lambda p: GLib.idle_add(p.unparent))
        pop.popup()

    def on_fix(self, _row, path, pop):
        pop.popdown()
        try:
            self.fixing = recorder.SpeedFix(path, self.platter)
        except OSError as err:
            self.warn(str(err))
            return
        self.fix_key.set_sensitive(False)
        self.notice("correcting the speed, the original stays")
        GLib.timeout_add(200, self.follow_fix)

    def follow_fix(self):
        if self.closed or not self.fixing:
            return False
        if self.fixing.running():
            return True
        fix, self.fixing = self.fixing, None
        self.fix_key.set_sensitive(True)
        self.notice(f"saved: {os.path.basename(fix.path)}" if fix.finish()
                    else "the speed could not be corrected")
        return False

    def reshape(self):
        """Fill the window, but keep the device's proportions sensible."""
        shape = (self.get_width(), self.get_height())
        if shape == self.shape or not all(shape):
            return
        self.shape = shape
        self.frame.set_ratio(min(max(shape[0] / shape[1], 0.8), 1.6))
        self.display.set_content_height(int(min(max(shape[1] * 0.24, 150), 300)))
        self.cross.set_content_height(int(min(max(shape[1] * 0.095, 70), 110)))

    # --- display
    def touched(self, title, digits, unit, down):
        """Show the value being changed; keep it briefly after the finger lifts."""
        if down is not None:
            self.held = max(0, self.held + (1 if down else -1))
        self.display.param = (title, digits, unit)
        if self.param_timer:
            GLib.source_remove(self.param_timer)
        self.param_timer = GLib.timeout_add(1500, self.clear_param)

    def clear_param(self):
        if self.held:
            return True
        self.param_timer = 0
        self.display.param = None
        return False

    def on_display_tap(self, _gesture, _presses, x, y):
        """A BPM: doubles or halves it. Below: waveforms or song. Meters: clears the clip light."""
        for name, (x1, y1, x2, y2) in zip(self.beats, self.display.bpm_zones):
            if x1 <= x <= x2 and y1 <= y <= y2:
                self.doubled[name] = not self.doubled[name]
                return
        if self.display.bpm_zones and x >= self.display.bpm_zones[0][0]:
            self.show_waves = not self.show_waves
            return
        self.meter.clipped = [False, False]

    # --- what the left channel plays
    def choose_source(self, *_):
        pop = Gtk.Popover(position=Gtk.PositionType.RIGHT, has_arrow=False)
        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        def offer(label, active, *source):
            row = key(label, light=True, toggle=True, active=active)
            row.get_child().set_ellipsize(Pango.EllipsizeMode.END)
            row.get_child().set_max_width_chars(34)
            row.connect("clicked", lambda *_: (pop.popdown(), self.set_source(*source)))
            rows.append(row)

        offer("turntable", self.source == "turntable", "turntable")
        apps = mixer.other_apps()
        for name in apps[:4]:
            offer(name, self.app == name, "app", name)
        if not apps:
            rows.append(Gtk.Label(label="other apps appear here while they play",
                                  css_classes=["state"]))
        for path in recorder.recordings(skip=self.record.path if self.record else None)[:3]:
            offer(os.path.basename(path), bool(self.player) and self.player.path == path,
                  "file", path)
        other = key("choose a music file", light=True)
        other.connect("clicked", lambda *_: (pop.popdown(), self.pick_file()))
        rows.append(other)
        pop.set_child(rows)
        pop.set_parent(self.source_key)
        pop.connect("closed", lambda p: GLib.idle_add(p.unparent))
        pop.popup()

    def pick_file(self):
        kinds = Gtk.FileFilter(name="Music")
        kinds.add_mime_type("audio/*")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(kinds)
        dialog = Gtk.FileDialog(title="Play a file on the left channel", filters=filters)

        def chosen(_dialog, result):
            try:
                path = dialog.open_finish(result).get_path()
            except GLib.Error:  # closed without choosing
                return
            if path:
                self.set_source("file", path)
        dialog.open(self, None, chosen)

    def set_source(self, kind, what=None):
        """kind: "turntable", "app" (what: its name), "file" (what: its path) or "loop"."""
        if not mixer.build_plugins() and kind == "loop":
            return
        try:
            new_player = player.FilePlayer(what) if kind == "file" else None
        except OSError as err:
            self.warn(str(err))
            return
        settings, channel = self.settings["turntable"], self.channels["turntable"]
        # Leave the old source tidy.
        self.speed_key.set_active(False)
        if self.record:
            self.finish_recording()
        if self.play:
            self.stop_listening()
        if self.sync:
            self.sync.normal("turntable")
        if self.app:
            mixer.release(self.app)
        if self.player:
            self.player.stop()
        if self.banks:
            self.banks["turntable"].leave()
            self.decks["turntable"].tape = None
        self.tones[self.source] = {k: getattr(settings, k) for k in settings.SAVED}
        if kind == "turntable" and self.left:
            self.left.close()
            self.left = None
        self.source, self.app, self.player = kind, what if kind == "app" else None, new_player
        self.left_playing, self.left_tries, self.carry = False, 0, None
        self.new_song("turntable")
        if self.sync:
            self.sync.channels["turntable"].nodes = set()
        self.doubled["turntable"] = False
        audio.stop(self.tap[0] if self.tap else None)
        self.tap, self.meter = None, VUMeter()
        self.waves["turntable"] = ears.Wave()
        self.forget("turntable")
        self.side.reset()
        self.side.ended = False

        # Only the turntable needs levelling and extra body.
        settings.voice = mixer.TURNTABLE if kind == "turntable" else mixer.FULL_RANGE
        tone = self.tones.get(kind, {"volume": 1.0, "bass": 0.0, "mid": 0.0, "treble": 0.0})
        self.set_tone(**tone)
        self.button.set_active(kind != "turntable")
        self.button.set_sensitive(True)
        settings.enabled = True

        name = what.lower() if kind == "app" else kind
        self.names["turntable"] = name if len(name) <= 14 else name[:13].rstrip() + "."
        for part in (channel, self.effects["turntable"], self.banks.get("turntable")):
            if part:
                part.title = self.names["turntable"]
                part.heading.set_text(part.title)
        self.only["turntable"].get_child().set_text(f"only\n{self.names['turntable']}")
        self.show_bass()
        for part in (self.record_key, self.speed_keys):
            part.set_visible(kind == "turntable")
        for part in (self.pause_key, self.restart_key):
            part.set_visible(kind == "file")
        if kind == "file":
            self.notice(f"playing {new_player.name}")
        elif kind == "app":
            self.notice(f"{what} now plays on the left channel")
        self.schedule()

    def set_tone(self, volume, **bands):
        channel = self.channels["turntable"]
        channel.fader.set_value(volume * 100, snap=False)
        for band, value in bands.items():
            channel.knobs[band].set_value(value, snap=False)

    def left_sounds(self):
        """Whether another source than the turntable is sounding on the left channel."""
        return self.left_playing or (self.source == "loop" and bool(self.decks["turntable"].loop))

    def sync_left(self):
        """Keep the left channel's virtual strip and its app or file connected."""
        if self.source == "turntable":
            return
        out, before = self.target(), self.left_playing
        if self.left and not self.left.alive():
            self.left.close()
            self.left = None
        if out and not self.left:
            self.left = mixer.virtual_strip(mixer.LEFT_SINK, "Left channel", out["name"],
                                            self.settings["turntable"])
        try:
            self.left_playing, settled = (mixer.route(mixer.LEFT_SINK, self.app, out["name"])
                                          if out else (False, True))
        except (subprocess.SubprocessError, ValueError, OSError):
            self.left_playing, settled = False, False
        if self.source == "file":
            if settled and out and self.player.wanted and not self.player.output:
                self.player.play(mixer.LEFT_SINK)
            self.left_playing = self.player.playing()
        elif before and not self.left_playing and self.side.heard >= self.side.HEARD:
            self.side.ended = True  # the app stopped playing
        if self.sync:
            self.sync.channels["turntable"].nodes = self.nodes(
                {"app": self.app, "file": mixer.FILE}.get(self.source))
        self.left_tries = 0 if settled else self.left_tries + 1
        if 0 < self.left_tries <= 20:
            self.schedule()
        self.show_left_state()

    @staticmethod
    def nodes(wanted):
        try:
            return mixer.stream_nodes(wanted) if wanted else set()
        except (subprocess.SubprocessError, ValueError, OSError):
            return set()

    def show_left_state(self):
        if not self.settings["turntable"].enabled:
            state = "off"
        elif self.source == "file":
            clock = "{:d}:{:02d}".format(*divmod(int(self.player.position()), 60))
            state = clock if self.player.playing() else f"paused {clock}"
        elif self.source == "loop":
            state = "looping" if self.decks["turntable"].loop else "loop off"
        else:
            state = "playing" if self.left_playing else "press play there"
        self.channels["turntable"].state.set_text(state)
        if self.player:
            self.pause_key.set_label("pause" if self.player.wanted else "play")

    def on_pause(self, *_):
        if self.player.wanted:
            self.player.pause()
        else:
            self.player.wanted = True
        self.refresh()

    def on_restart(self, *_):
        self.player.stop()
        self.player.start, self.player.wanted = 0.0, True
        self.refresh()

    def follow_file(self):
        if self.player and self.player.ended():
            self.side.ended = True
            self.refresh()

    # --- carrying a loop from spotify to the left channel
    def on_carry(self, *_):
        here, there = self.decks["spotify"], self.decks["turntable"]
        if self.play or (self.left_playing and self.settings["turntable"].enabled):
            self.notice(f"turn {self.names['turntable']} off first, the loop needs its channel")
            return
        if self.carry or not self.banks["spotify"].ready():
            return
        if not self.spotify_playing:
            self.notice("play a song in spotify first")
            return
        beats = here.loop
        if here.building or not beats:
            bpm = self.tempo_of("spotify")
            if not bpm:
                self.notice("no bpm found: make a loop on spotify first, then carry it")
                return
            self.banks["spotify"].leave()
            here.capture(60 * audio.RATE / bpm)
            beats = 4 if here.fits(4) else 2
        found = self.key_of("spotify")
        if self.source != "loop":
            self.set_source("loop")
        # The loop already holds Spotify's tone, except for what comes after the loop engine.
        s = self.settings["spotify"]
        bands = {b: min(0.0, getattr(s, b)) if s.isolator else 0.0 for b in mixer.BANDS}
        boost = 0.0 if s.levelled() else max(0.0, s.bass, s.mid, s.treble)  # boosts lower the whole channel
        self.set_tone(volume=s.volume * 10 ** (-boost / 60), **bands)
        self.effects["turntable"].filter.set_value(self.effects["spotify"].filter.value)
        self.settings["turntable"].enabled = True
        self.button.set_active(True)
        self.carried_key = found
        self.carry = {"loop": (here.tape.copy(), here.beat), "anchor": here.anchor,
                      "beats": beats, "placed": False,
                      "until": GLib.get_monotonic_time() + 6_000_000}
        there.tape = None
        self.notice("carrying the loop to the left channel")

    def follow_carry(self):
        carry = self.carry
        if not carry:
            return
        here, there = self.decks["spotify"], self.decks["turntable"]
        if not carry["placed"]:
            ahead = there.ahead_of(here) if self.left and self.left.alive() else None
            if ahead is not None:
                there.take_loop(*carry["loop"], carry["anchor"] + ahead, carry["beats"])
                carry["placed"] = True
                self.glide, self.glide_step = 0.0, 3
                self.sync_mix_tap()
            elif GLib.get_monotonic_time() > carry["until"]:
                self.carry = None
                self.notice("the loop could not be carried, try again")
        elif self.glide is None:
            self.carry = None
            if self.cross.value > 0:  # a finger took over the crossfader
                self.notice("the loop plays on the left, press next when you are ready")
                return
            self.banks["spotify"].leave()
            if self.remote.state == "ready":
                self.remote.next()
                self.notice("loop on the left, next song on the right: fade when ready")
            else:
                self.notice("loop on the left: start the next song in spotify, then fade")

    # --- listening along
    def listeners(self, name):
        return self.undo[name], self.waves[name]

    def forget(self, name):
        """Another song: start finding its tempo and key from scratch."""
        self.beats[name].reset()
        self.keys[name].reset()

    def set_one(self, name):
        """The beat heard now is the first of a phrase."""
        done = self.beats[name].set_one(self.lead() / audio.RATE, 0.5 if self.doubled[name] else 1)
        self.notice(f"{self.names[name]}: counting eight bars from here" if done
                    else f"{self.names[name]}: no beat found yet, wait for the bpm")
        if done:
            self.show_waves = True

    def picture(self, name):
        """What the display draws for one source: (bars, beats, count)."""
        tempo, wave, late = self.beats[name], self.waves[name], self.lead() / audio.RATE
        double, now, one = 2 if self.doubled[name] else 1, tempo.position(), tempo.one
        beats, count = [], None
        if now is not None and tempo.bpm:
            each = tempo.grid[2] / 3 / double / self.undo[name].rate  # display bars per beat
            start = (one or 0) * double
            for number in range(math.floor(now * double), math.floor(now * double) - 40, -1):
                step = round(number - start)
                kind = "beat" if one is None or step < 0 or step % 4 else \
                    "bar" if step % 32 else "phrase"
                beats.append(((now * double - number) * each, kind))
            if one is not None:
                count = max(0.0, (tempo.position(late) - one) * double)
        return wave.bars, beats, count

    # --- automix
    def on_automix(self, button):
        self.side.ended = False
        self.handover = 0
        self.notice("automix on: spotify takes over when the left channel ends"
                    if button.get_active() else "automix off")

    def follow_automix(self):
        if self.side.ended:
            self.side.ended = False
            self.forget("turntable")
            what = "the record" if self.source == "turntable" else self.names["turntable"]
            on = self.play or (self.source != "turntable" and self.button.get_active())
            if self.auto_key.get_active() and on and self.cross.value < 100:
                if not self.spotify_playing and self.remote.state != "ready":
                    self.notice(f"{what} ended, but spotify is not open to take over")
                    return
                self.channels["spotify"].power.set_active(True)
                if not self.spotify_playing:
                    self.remote.play_pause()
                self.handover = GLib.get_monotonic_time() + 8_000_000
                self.notice(f"{what} ended, fading to spotify")
        if not self.handover:
            return
        if self.spotify_playing:
            self.handover, self.glide, self.glide_step = 0, 100.0, 0.8  # about 4 s
        elif GLib.get_monotonic_time() > self.handover:
            self.handover = 0
            self.notice("spotify did not start, so nothing was faded")

    # --- recording
    def on_record(self, button):
        if button.get_active() and not self.record:
            try:
                self.record = recorder.Recorder(self.turntable["name"])
                self.display.say("recording the turntable")
            except OSError as err:
                button.set_active(False)
                self.warn(str(err))
        elif not button.get_active() and self.record:
            self.finish_recording()

    def finish_recording(self):
        record, self.record = self.record, None
        saved = record.finish()
        self.record_key.set_active(False)
        self.notice(f"saved in Music/Turntable: {os.path.basename(record.path)}" if saved
                    else "the recording could not be completed")

    def warn(self, message):
        self.display.say(warning=message)
        self.warn_ticks = 120

    def notice(self, message):
        """A status message that routine refreshes leave alone for a few seconds."""
        self.display.say(message)
        self.notice_until = GLib.get_monotonic_time() + 8_000_000

    # --- speed check
    def on_speed_check(self, button):
        self.check_result = None
        if not button.get_active():
            self.check = None
            self.idle_status()
            return
        for beat in self.beats.values():
            beat.reset()  # only trust what is heard from now on
        self.check = {"until": GLib.get_monotonic_time() + 180_000_000}
        self.follow_check()

    def follow_check(self):
        if self.check is None:
            return
        for name, beat in self.beats.items():
            # A full window gives the precision a speed difference needs.
            if beat.bpm and beat.count >= 2000:
                self.check[name] = beat.bpm
        vinyl, reference = self.check.get("turntable"), self.check.get("spotify")
        if vinyl and reference:
            error = speed_error(vinyl, reference)
            if error is None:
                self.notice("speed check: these do not seem to be the same song")
            else:
                self.check_result = self.platter = error
                word = "slow" if error < -0.15 else "fast" if error > 0.15 else "right on speed"
                amount = "" if word == "right on speed" else f"{abs(error):.1f}% "
                self.notice(f"platter {amount}{word} ({33.333 * (1 + error / 100):.1f} rpm at 33)")
                self.touched("platter speed", f"{error:.1f}", "%", None)
        elif GLib.get_monotonic_time() > self.check["until"]:
            self.notice("speed check: no clear beat found, try a song with drums")
        else:
            missing = [n for n, v in (("the record", vinyl), ("the same song on spotify", reference))
                       if not v]
            self.display.say("speed check: play " + " and ".join(missing) + ", about 25 s")
            return
        self.check = None
        self.speed_key.set_active(False)

    def on_song(self):
        remote = self.remote
        if remote.title != self.song_title:
            self.song_title = remote.title
            self.forget("spotify")
            self.new_song("spotify")
        self.play_key.set_label("pause" if remote.playing else "play")
        for button in (self.play_key, self.next_key, self.back_key):
            button.set_sensitive(remote.state == "ready")
        self.display.song = remote if remote.state == "ready" and remote.title else None
        self.show_spotify_state()

    def follow_song(self):
        self.remote.read_position()
        if self.source != "turntable":
            self.show_left_state()
        self.follow_check()
        return not self.closed

    def show_spotify_state(self):
        if not self.settings["spotify"].enabled:
            state = "off"
        elif self.spotify_playing:
            state = "playing"
        elif self.remote.state == "closed":
            state = "app not open"
        else:
            state = "paused" if self.remote.title else "press play"
        self.channels["spotify"].state.set_text(state)
        if self.remote.state == "blocked":
            self.display.say("open the mixer from the app launcher to control spotify")

    def choose_output(self, *_):
        pop = Gtk.Popover(position=Gtk.PositionType.BOTTOM, has_arrow=False)
        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for name, label in [(None, f"automatic: {self.auto_label}")] + [
                (o["name"], o["label"]) for o in self.outputs]:
            row = key(label, light=True, toggle=True, active=name == self.choice)
            row.connect("clicked", self.on_output, name, pop)
            rows.append(row)
        pop.set_child(rows)
        pop.set_parent(self.output_key)
        pop.connect("closed", lambda p: GLib.idle_add(p.unparent))
        pop.popup()

    # --- mixing
    def on_cross(self, *_):
        left, right = mixer.crossfade(self.cross.value / 100, self.sharp)
        self.settings["turntable"].fade, self.settings["spotify"].fade = left, right
        for name, side in (("turntable", 0.0), ("spotify", 100.0)):
            (self.only[name].add_css_class if self.cross.value == side
             else self.only[name].remove_css_class)("lit")
        self.tone_changed()
        self.show_cross(None)

    def show_cross(self, down):
        value = self.cross.value
        if down:
            self.glide = None  # the finger wins over an automatic move
        if value == 50:
            self.touched("crossfader: both", "0", "", down)
        else:
            self.touched("crossfader: " + self.names["turntable" if value < 50 else "spotify"],
                         f"{abs(value - 50) * 2:.0f}", "%", down)

    def on_only(self, _button, side):
        """Glide to one source; pressing it again glides back to both."""
        aim = self.glide if self.glide is not None else self.cross.value
        self.glide, self.glide_step = (50.0 if aim == side else side), 5

    def on_spotify_power(self, button):
        self.settings["spotify"].enabled = button.get_active()
        self.tone_changed()
        self.schedule()

    # --- devices
    def watch(self):
        for line in self.events.stdout:
            if b" on source #" in line or b" on sink #" in line \
                    or b" on sink-input #" in line or b" on server" in line:
                GLib.idle_add(self.schedule)

    def schedule(self):
        if not self.pending:
            self.pending = GLib.timeout_add(300, self.refresh)
        return False

    def refresh(self):
        self.pending = 0
        if self.closed:
            return False
        try:
            self.turntable, self.outputs, self.default = audio.list_devices()
        except (subprocess.SubprocessError, ValueError, OSError) as err:
            self.display.say(f"Cannot read audio devices: {err}")
            return False
        names = [o["name"] for o in self.outputs]
        if self.choice and self.choice not in names:
            self.choice = None
        auto = audio.pick_output(self.outputs, self.default)
        self.auto_label = auto["label"] if auto else "none"
        now = self.target()
        self.display.output = now["label"] if now else "no output"
        self.sync_left()
        self.sync_tap()
        self.sync_spotify()

        if self.play:
            src, dst = self.play_route
            if not self.turntable or self.turntable["name"] != src:
                self.stop_listening("turntable unplugged, playback stopped")
            elif dst not in names:
                # Never jump to the speakers by surprise when earbuds drop.
                self.stop_listening("output disconnected, press on to use another one")
            elif self.target()["name"] != dst:
                self.start_listening()
            else:  # e.g. headphones plugged in or out
                self.routine("playing")
        else:
            self.idle_status()
        self.sync_mix_tap()
        return False

    def sync_spotify(self):
        out = self.target()
        if self.spotify and not self.spotify.alive():
            self.spotify.close()
            self.spotify = None
        if out and not self.spotify:
            self.spotify = mixer.virtual_strip(mixer.SPOTIFY_SINK, "Spotify", out["name"],
                                               self.settings["spotify"])
            self.schedule()  # route once the strip has appeared
        try:
            self.spotify_playing, settled = (mixer.route(mixer.SPOTIFY_SINK, mixer.SPOTIFY,
                                                         out["name"]) if out else (False, True))
        except (subprocess.SubprocessError, ValueError, OSError):
            self.spotify_playing, settled = False, False
        if self.sync:
            self.sync.channels["spotify"].nodes = self.nodes(mixer.SPOTIFY)
        self.route_tries = 0 if settled else self.route_tries + 1
        if 0 < self.route_tries <= 20:  # about 6 s, then wait for the next device event
            self.schedule()
        self.show_spotify_state()
        self.sync_spotify_tap()

    def tone_changed(self):
        if not self.apply_timer:
            self.apply_timer = GLib.timeout_add(40, self.apply_tone)

    def apply_tone(self):
        self.apply_timer = 0
        ok = True
        for strip, name in ((self.play or self.left, "turntable"), (self.spotify, "spotify")):
            if strip and strip.alive():
                ok = strip.apply(self.settings[name]) and ok
        if not ok:  # strip still starting: try again shortly
            self.apply_timer = GLib.timeout_add(300, self.apply_tone)
        return False

    def idle_status(self):
        if self.source != "turntable":
            self.show_left_state()
            self.routine("playing" if self.left_playing or self.spotify_playing else "ready")
            return
        self.button.set_sensitive(bool(self.turntable and self.outputs))
        self.channels["turntable"].state.set_text("off" if self.turntable else "not connected")
        self.routine("turntable connected, press on to hear it" if self.turntable
                     else "turntable not found, plug in its usb cable")

    def routine(self, message):
        """Everyday status, shown only when nothing more important is."""
        if self.remote.state != "blocked" and self.check is None \
                and GLib.get_monotonic_time() >= self.notice_until:
            self.display.say(message)

    def target(self):
        if self.choice:
            return next(o for o in self.outputs if o["name"] == self.choice)
        return audio.pick_output(self.outputs, self.default)

    # --- listening
    def on_output(self, _row, name, pop):
        self.choice = name
        pop.popdown()
        if self.play:
            self.start_listening()
        self.schedule()

    def on_listen(self, button):
        if self.source != "turntable":
            self.settings["turntable"].enabled = button.get_active()
            self.tone_changed()
            self.show_left_state()
        elif button.get_active() and not self.play:
            self.start_listening()
        elif not button.get_active() and self.play:
            self.stop_listening()

    def start_listening(self):
        if self.play:
            self.play.close()
        out = self.target()
        self.play_route = (self.turntable["name"], out["name"])
        self.play = mixer.turntable_strip(*self.play_route, self.settings["turntable"])
        self.button.set_active(True)
        self.channels["turntable"].state.set_text("playing")
        self.sync_mix_tap()
        self.display.say("playing")

    def stop_listening(self, message=None):
        if self.play:
            self.play.close()
        self.play = self.play_route = None
        if self.banks:
            self.banks["turntable"].leave()
        self.sync_mix_tap()
        self.button.set_active(False)
        self.idle_status()
        if message:
            self.warn(message)

    # --- meter
    def sync_tap(self):
        wanted = self.turntable["name"] if self.turntable else None
        if self.source != "turntable":
            wanted = mixer.LEFT_SINK + ".monitor" if self.left_playing else None
        if self.tap and (self.tap[1] != wanted or self.tap[0].poll() is not None):
            audio.stop(self.tap[0])
            self.tap = None
            self.meter = VUMeter()
        if self.record and not self.turntable:
            self.finish_recording()
        self.record_key.set_sensitive(bool(self.turntable))
        if not wanted:
            self.forget("turntable")
            self.side.reset()
        if wanted and not self.tap:
            proc = audio.start_tap(wanted)
            self.tap = (proc, wanted)
            threading.Thread(target=self.read_tap, daemon=True,
                             args=(proc, self.meter, *self.listeners("turntable"), self.side)).start()

    def sync_spotify_tap(self):
        """Listen to Spotify before its fader, so its BPM shows even when it is faded out."""
        if self.spotify_tap and (not self.spotify_playing or self.spotify_tap.poll() is not None):
            audio.stop(self.spotify_tap)
            self.spotify_tap = None
            self.forget("spotify")
        if self.spotify_playing and not self.spotify_tap:
            self.spotify_tap = audio.start_tap(mixer.SPOTIFY_SINK + ".monitor")
            threading.Thread(target=self.read_tap, daemon=True,
                             args=(self.spotify_tap, VUMeter(), *self.listeners("spotify"))).start()

    def sync_mix_tap(self):
        """Watch the summed output for distortion while something plays."""
        out = self.target() if self.play or self.spotify_playing or self.left_sounds() else None
        wanted = out["name"] + ".monitor" if out else None
        if self.mix_tap and (self.mix_tap[1] != wanted or self.mix_tap[0].poll() is not None):
            audio.stop(self.mix_tap[0])
            self.mix_tap = None
        if wanted and not self.mix_tap:
            proc, meter = audio.start_tap(wanted), VUMeter()
            self.mix_tap = (proc, wanted, meter)
            threading.Thread(target=self.read_tap, args=(proc, meter), daemon=True).start()

    @staticmethod
    def read_tap(proc, *listeners):
        while len(data := proc.stdout.read(BLOCK)) == BLOCK:
            frames = np.frombuffer(data, "<f4").reshape(-1, 2)
            for listener in listeners:
                listener.feed(frames)
        listeners[0].level[:] = 0  # the meter

    def tick(self):
        if self.play and not self.play.alive() and not self.pending:
            self.stop_listening("playback stopped, the audio route closed")
            self.schedule()
        if self.mix_tap and any(self.mix_tap[2].clipped):
            self.mix_tap[2].clipped = [False, False]
            self.display.say(warning="too loud, lower a volume")
            self.warn_ticks = 120
        elif self.warn_ticks:
            self.warn_ticks -= 1
            if not self.warn_ticks:
                self.display.say(warning="")
        self.follow_automix()
        self.follow_file()
        self.follow_carry()
        self.follow_sync()
        if self.glide is not None:
            gap = self.glide - self.cross.value
            if abs(gap) <= self.glide_step:
                self.cross.set_value(self.glide)
                self.glide = None
            else:
                self.cross.set_value(self.cross.value + math.copysign(self.glide_step, gap), snap=False)
        for bank in self.banks.values():
            bank.refresh()
        if self.banks:
            looping = any(d.loop or d.building for d in self.decks.values())
            self.pads_key.set_label("pads on" if looping else "pads")
        self.reshape()
        # A carried loop is made after the point where the left channel is measured.
        mixed = self.meter_key.get_active() or self.source == "loop"
        meter = (self.mix_tap[2] if self.mix_tap else None) if mixed else self.meter
        show = self.display
        show.levels = meter.vu() if meter else [-100.0, -100.0]
        show.clipped = [self.warn_ticks > 0] * 2 if mixed else list(self.meter.clipped)
        show.names = tuple(self.names.values())
        show.source = "mix out" if mixed else self.names["turntable"] + " in"
        left = self.play or (self.left_sounds() and self.settings["turntable"].enabled)
        show.playing = [bool(left), self.spotify_playing and self.settings["spotify"].enabled]
        for i, name in enumerate(self.beats):
            show.bpm[i] = self.tempo_of(name)
        both = [self.key_of(name) for name in self.keys]
        show.keys = [ears.key_name(found) if found else "" for found in both]
        show.fit = ears.keys_fit(*both) if all(both) else None
        show.waves = [self.picture(name) for name in self.beats] if self.show_waves else None
        show.recording = self.record.seconds() if self.record else None
        if self.record and not self.record.alive():
            self.finish_recording()
        show.queue_draw()
        return True

    def on_close(self, *_):
        self.closed = True
        if self.source != "turntable":  # only the turntable's own tone is saved
            for band, value in self.tones["turntable"].items():
                setattr(self.settings["turntable"], band, value)
        try:
            with open(SAVED, "w") as f:
                saved = {name: {k: getattr(s, k) for k in s.SAVED}
                         for name, s in self.settings.items()}
                saved["crossfader"] = self.cross.value / 100
                saved["curve"] = "sharp" if self.sharp else "smooth"
                saved["center lock"] = self.center_lock
                saved["waves"] = self.show_waves
                saved["normalize"] = self.normal
                saved["isolator"] = self.settings["turntable"].isolator
                if self.platter is not None:
                    saved["platter"] = self.platter
                json.dump(saved, f, indent=2)
        except OSError:
            pass
        if self.sync:
            self.sync.close()
        mixer.release(mixer.SPOTIFY)  # give the apps their normal output back first
        if self.app:
            mixer.release(self.app)
        if self.player:
            self.player.stop()
        self.remote.close()
        if self.record:
            self.record.finish()
        if self.fixing:
            self.fixing.cancel()
        audio.stop(self.spotify_tap)
        for strip in (self.play, self.left, self.spotify):
            if strip:
                strip.close()
        for d in self.decks.values():
            d.close()
        for proc in (self.tap and self.tap[0], self.mix_tap and self.mix_tap[0], self.events):
            audio.stop(proc)
        self.play = self.left = self.spotify = self.tap = self.mix_tap = None
        return False


def activate(app):
    (app.get_active_window() or Window(app)).present()


if __name__ == "__main__":
    application = Gtk.Application(application_id="local.turntable",
                                  flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
    application.connect("activate", activate)
    application.set_accels_for_action("window.close", ["<Control>q", "<Control>w"])
    application.run()
