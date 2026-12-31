import ctypes
import os
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import numpy as np

from audio import is_turntable, output_label, pick_output
from meter import VUMeter, deflection
from player import FilePlayer
import recorder
from deck import BUILD, Deck
import sync
from ears import Key, SideEnd, Wave, key_name, keys_fit, shift_key
from tempo import Tempo, speed_error
from mixer import PLUGINS, TURNTABLE, Settings, build_plugins, crossfade


def dev(name, bus="", bluetooth=False, priority=0, monitor=False):
    return dict(name=name, label=name, bus=bus, bluetooth=bluetooth,
                priority=priority, monitor=monitor, ident=name)


def sine(dbfs_rms, seconds, rate=48000):
    amp = 10 ** (dbfs_rms / 20) * 2 ** 0.5
    s = amp * np.sin(2 * np.pi * 1000 * np.arange(int(rate * seconds)) / rate)
    return np.column_stack([s, s / 2])


def run(signal):
    m = VUMeter()
    for i in range(0, len(signal), 480):
        m.feed(signal[i:i + 480])
    return m


def plugin(name):
    """Load a compiled plugin and return its (create, connect, run)."""
    assert build_plugins()
    lib = ctypes.CDLL(PLUGINS[name])
    lib.ladspa_descriptor.restype = ctypes.c_void_p
    fields = ctypes.cast(lib.ladspa_descriptor(0), ctypes.POINTER(ctypes.c_void_p))
    ptr, ulong = ctypes.c_void_p, ctypes.c_ulong
    return (ctypes.CFUNCTYPE(ptr, ptr, ulong)(fields[11]),
            ctypes.CFUNCTYPE(None, ptr, ulong, ptr)(fields[12]),
            ctypes.CFUNCTYPE(None, ptr, ulong)(fields[14]))


def through_fx(x, block=1024, changes=None, **controls):
    """Run mono x through the fx plugin. changes: {block number: {control: value}}."""
    make, connect, process = plugin("fx")
    order = ("volume", "filter", "bass", "echo", "time", "wave", "period", "space", "decay",
             "low", "mid", "high")
    values = dict(dict(volume=1, filter=0, bass=1, echo=0, time=0.5, wave=0, period=1, space=0,
                       decay=2, low=1, mid=1, high=1), **controls)
    knobs = {k: np.array([values[k]], "f4") for k in order}
    x = x[:len(x) // block * block].astype("f4")
    out = [np.zeros(len(x), "f4"), np.zeros(len(x), "f4")]
    handle = make(None, 48000)
    for i, k in enumerate(order):
        connect(handle, 4 + i, knobs[k].ctypes.data)
    for n in range(len(x) // block):
        for k, v in (changes or {}).get(n, {}).items():
            knobs[k][0] = v
        for port, a in enumerate((x, x, *out)):
            connect(handle, port, a.ctypes.data + 4 * n * block)
        process(handle, block)
    return out[0]


class Player:
    """Runs a sound through the looper plugin, block by block, with a Deck attached."""

    def __init__(self, x, block=1024):
        self.deck, self.x, self.block = Deck("tt-unittest"), x.astype("f4"), block
        os.environ["TURNTABLE_DECK"] = self.deck.path
        make, self.connect, self.process = plugin("looper")
        self.handle = make(None, 48000)
        del os.environ["TURNTABLE_DECK"]
        self.out = np.zeros((2, len(x)), "f4")
        self.at = 0

    def run(self, frames):
        for _ in range(round(frames / self.block)):
            for port, a in enumerate((self.x, self.x, *self.out)):
                self.connect(self.handle, port, a.ctypes.data + 4 * self.at)
            self.process(self.handle, self.block)
            self.at += self.block
            self.deck.follow()


class Tests(unittest.TestCase):
    def test_zero_vu_and_channels(self):
        left, right = run(sine(-18, 2)).vu()
        self.assertAlmostEqual(left, 0, delta=0.05)
        self.assertAlmostEqual(right, -6.02, delta=0.05)

    def test_rise_time(self):
        self.assertAlmostEqual(run(sine(-18, 0.3)).level[0] / 10 ** (-18 / 20), 0.99, delta=0.005)

    def test_clip(self):
        self.assertEqual(run(np.clip(sine(3, .1), -1, 1)).clipped, [True, False])
        self.assertEqual(run(sine(-6, .1)).clipped, [False, False])

    def test_boost_never_exceeds_unity(self):
        s = Settings()
        s.bass, s.treble = 12, -6
        c = s.controls()
        self.assertAlmostEqual(c["fx:Volume"] * 10 ** (12 / 20), 1)
        self.assertEqual((c["bass_r:Gain"], c["treble_l:Gain"]), (12, -6))
        s.volume = 0
        self.assertEqual(s.controls()["fx:Volume"], 0)

    def test_limited_channel_keeps_its_volume(self):
        s = Settings(1.0, TURNTABLE)
        s.bass = 12
        self.assertEqual(s.controls()["fx:Volume"], 1)

    def test_crossfade(self):
        for got, want in zip(crossfade(0) + crossfade(1), (1, 0, 0, 1)):
            self.assertAlmostEqual(got, want)
        left, right = crossfade(0.5)
        self.assertAlmostEqual(left, right)
        self.assertAlmostEqual(left ** 2 + right ** 2, 1)

    def test_limiter(self):
        make, connect, process = plugin("limiter")
        ceiling = 10 ** (-1 / 20)

        def play(peak, seconds=16, clicks=False):
            n = 48000 * seconds // 1024 * 1024
            x = (peak * np.sin(2 * np.pi * 997 * np.arange(n) / 48000)).astype("f4")
            if clicks:
                x[::24000] = 0.99
            out = [np.zeros(n, "f4"), np.zeros(n, "f4")]
            handle = make(None, 48000)
            connect(handle, 4, target.ctypes.data)
            connect(handle, 5, top.ctypes.data)
            for port, value in ((6, hold), (7, song), (8, on)):
                connect(handle, port, value.ctypes.data)
            for at in range(0, n, 1024):
                for port, a in enumerate((x, x, *out)):
                    connect(handle, port, a.ctypes.data + 4 * at)
                process(handle, 1024)
            np.testing.assert_array_equal(*out)
            return out[0]

        target, top = np.array([-14.0], "f4"), np.array([-1.0], "f4")
        hold, song, on = (np.array([v], "f4") for v in (5, 0, 1))
        ends = [20 * np.log10(play(p)[-48000:].std()) for p in (0.06, 0.4)]
        self.assertAlmostEqual(ends[0], ends[1], delta=0.3)  # quiet and loud records match
        self.assertAlmostEqual(ends[0], -14 - 3, delta=0.6)  # two equal sides add 3 dB
        self.assertLessEqual(np.abs(play(0.1, clicks=True)).max(), ceiling + 1e-6)
        faint = play(0.001)  # below the gate: noise is not pulled up
        self.assertAlmostEqual(np.abs(faint).max(), 0.001, delta=1e-5)

    def test_fx(self):
        n = np.arange(96000)

        def tone(hz, size=0.3):
            return size * np.sin(2 * np.pi * hz * n / 48000)

        def change(hz, **controls):
            return 20 * np.log10(through_fx(tone(hz), **controls)[48000:].std()
                                 / tone(hz)[48000:].std())

        clean = tone(1000)
        self.assertLess(np.abs(through_fx(clean)[24000:] - clean[24000:95232]).max(), 1e-4)
        self.assertLess(change(5000, filter=-0.6), -20)     # highs removed
        self.assertAlmostEqual(change(100, filter=-0.6), 0, delta=1)
        self.assertLess(change(80, filter=0.6), -20)        # lows removed
        self.assertAlmostEqual(change(8000, filter=0.6), 0, delta=1)
        self.assertLess(change(50, bass=0), -20)
        self.assertAlmostEqual(change(2000, bass=0), 0, delta=0.5)
        # Moving controls hard must not click: compare with the tone's own steepness.
        moved = through_fx(tone(200), changes={40: dict(filter=-1), 50: dict(volume=0, filter=0),
                                               60: dict(volume=1, bass=0)})
        self.assertLess(np.abs(np.diff(moved)).max(), 0.3 * 2 * np.pi * 200 / 48000 * 1.6)

    def test_loop(self):
        beat = 24000
        rng = np.random.default_rng(3)
        x = 0.3 * np.convolve(rng.normal(size=48000 * 20), np.ones(8) / 8, "same")
        player = Player(x)
        deck, out = player.deck, player.out[0]
        self.addCleanup(deck.close)
        player.run(beat * 6)
        self.assertTrue(np.array_equal(out[:player.at], player.x[:player.at]))  # untouched
        deck.capture(beat)
        start = player.at
        deck.set_loop(1)
        player.run(beat * 4)
        source = player.x[start - beat:start]
        steady = slice(300, beat - 300)  # away from the short crossfades
        for k in range(1, 3):            # every repeat lands exactly on the beat
            self.assertTrue(np.array_equal(out[start + k * beat:][steady], source[steady]))
        deck.set_loop(0.5)               # shorter, still in time
        half = player.at
        player.run(beat * 2)
        k = (half - start) // beat + 1
        self.assertTrue(np.array_equal(out[start + k * beat:][300:11700], source[12300:23700]))
        deck.set_loop(0)                 # back to live, as if it had never stopped
        player.run(beat)
        self.assertTrue(np.array_equal(out[player.at - 9000:player.at],
                                       player.x[player.at - 9000:player.at]))

    def test_loop_has_no_clicks(self):
        n = np.arange(48000 * 12)
        player = Player(0.3 * np.sin(2 * np.pi * 211.3 * n / 48000))
        self.addCleanup(player.deck.close)
        player.run(48000 * 4)
        player.deck.capture(23000)
        for beats in (1, 0.25, 4, 0):
            player.deck.set_loop(beats)
            player.run(48000 * 1.5)
        steepest = 0.3 * 2 * np.pi * 211.3 / 48000
        self.assertLess(np.abs(np.diff(player.out[0][:player.at])).max(), steepest * 1.4)

    def test_build_up(self):
        beat = 19992
        player = Player(np.random.default_rng(4).normal(0, 0.1, 48000 * 12))
        deck, out = player.deck, player.out[0]
        self.addCleanup(deck.close)
        player.run(beat * 5)
        deck.capture(beat)
        start = player.at
        deck.build()
        player.run(beat * 9)
        for (beats, begin), (_, end) in zip(BUILD, BUILD[1:]):
            size = int(beats * beat)
            first = start + begin * beat
            for at in range(first + size, start + end * beat - size + 1, size):
                self.assertTrue(np.array_equal(out[at + 300:at + size - 300],
                                               player.x[start - size + 300:start - 300]))
        drop = start + 8 * beat + 300
        self.assertTrue(np.array_equal(out[drop:player.at], player.x[drop:player.at]))
        self.assertFalse(deck.building)
        self.assertEqual(deck.loop, 0)

    def test_pads(self):
        x = np.zeros(48000 * 12)
        x[48000:96000] = 0.2 * np.sin(np.arange(48000) / 20)
        player = Player(x)
        deck, out = player.deck, player.out[0]
        self.addCleanup(deck.close)
        with unittest.mock.patch.object(deck, "now", lambda: deck.get("pos")):
            player.run(49152)
            deck.press(2, 0)
            player.run(24576)
            self.assertEqual(deck.release(2, 0), 24576 / 48000)
            player.run(48000 * 2)
            at = player.at
            deck.press(2, 0)              # now it plays
            player.run(48000)
            self.assertTrue(np.array_equal(out[at + 100:at + 24000], player.x[49252:73152]))
            self.assertEqual(np.abs(out[at + 24576:player.at]).max(), 0)
            deck.press(2, 0)
            player.run(4096)
            deck.press(2, 0)              # hit again while playing
            player.run(4096)
            deck.clear(2)
            player.run(9216)
            self.assertLess(np.abs(np.diff(out[at:player.at])).max(), 0.02)  # no clicks
            self.assertEqual(np.abs(out[player.at - 4096:player.at]).max(), 0)
            deck.press(2, 0)              # empty again: samples, but there is only silence
            player.run(24576)
            self.assertEqual(deck.release(2, 0), 0)

    def test_sharp_crossfader(self):
        self.assertEqual(crossfade(0.0, True), (1.0, 0.0))
        self.assertAlmostEqual(crossfade(1.0, True)[1], 1)
        for position in (0.06, 0.3, 0.5, 0.94):
            left, right = crossfade(position, True)
            self.assertAlmostEqual(left, right)

    def test_echo(self):
        x = np.zeros(48000 * 8)
        x[1000:3000] = 0.5 * np.sin(2 * np.pi * 800 * np.arange(2000) / 48000)
        out = through_fx(x, echo=1, time=0.5, changes={5: dict(echo=0, volume=0)})
        size = [np.abs(out[1000 + int(k * 24000):3000 + int(k * 24000)]).max() for k in range(8)]
        self.assertGreater(size[1], 0.1)              # rings on after fading out
        self.assertTrue(all(b < a for a, b in zip(size[1:], size[2:])))
        self.assertLess(np.abs(out[-4800:]).max(), 0.01)
        loud = through_fx(0.9 * np.sign(np.sin(np.arange(48000 * 6) / 40)), echo=1, time=0.1)
        self.assertLessEqual(np.abs(loud).max(), 1.0)  # never runs away

    def test_isolator(self):
        n = np.arange(96000)

        def change(hz, **controls):
            tone = 0.3 * np.sin(2 * np.pi * hz * n / 48000)
            return 20 * np.log10(through_fx(tone, **controls)[48000:].std() / 0.2121 + 1e-6)

        for band, inside, others in (("low", 60, (1000, 9000)), ("mid", 800, (40, 12000)),
                                     ("high", 10000, (60, 700))):
            self.assertLess(change(inside, **{band: 0}), -30)
            for hz in others:
                self.assertAlmostEqual(change(hz, **{band: 0}), 0, delta=1)
        for hz in (60, 250, 800, 2500, 9000):  # a barely turned knob keeps the rest intact
            self.assertAlmostEqual(change(hz, low=0.99), 0, delta=0.2)
        s = Settings(1.0, TURNTABLE)
        s.bass, s.treble = -12, 6
        self.assertEqual((s.controls()["fx:Low"], s.controls()["bass_l:Gain"]), (1, -12))
        s.isolator = True
        self.assertEqual((s.controls()["fx:Low"], s.controls()["bass_l:Gain"]), (0, 0))
        self.assertEqual((s.controls()["fx:High"], s.controls()["treble_l:Gain"]), (1, 6))

    def test_beat_filter(self):
        tone = 0.3 * np.sin(2 * np.pi * 4000 * np.arange(48000 * 4) / 48000)
        out = through_fx(tone, period=1.0, changes={47: dict(wave=1), 141: dict(wave=0)})
        start = 47 * 1024

        def level(seconds):
            at = start + int(seconds * 48000)
            return 20 * np.log10(out[at - 480:at + 480].std() / 0.2121)

        for beat in (0, 1):  # open on the beat, closed halfway
            self.assertGreater(level(beat + 0.02), -1)
            self.assertLess(level(beat + 0.5), -20)
        self.assertAlmostEqual(level(2.3), 0, delta=0.1)

    def test_reverb(self):
        rng = np.random.default_rng(5)
        x = np.zeros(48000 * 8)
        x[:96000] = rng.normal(0, 0.1, 96000)
        dry = through_fx(x)

        def tail(**controls):
            out = through_fx(x, space=1, changes={93: dict(space=0)}, **controls)
            self.assertLess(np.abs(out).max(), 1)
            return out

        def level(sound):
            return 20 * np.log10(sound.std() + 1e-9)

        short, long = tail(decay=1), tail(decay=6)
        wet = level((long - dry[:len(long)])[48000:90000]) - level(dry[48000:90000])
        self.assertTrue(-14 < wet < 0, wet)
        self.assertGreater(level(long[150000:160000]), level(short[150000:160000]) + 15)
        self.assertLess(level(short[-24000:]), -90)
        self.assertLess(level(long[-24000:]), level(long[110000:134000]) - 30)

    def test_roll(self):
        beat = 24000
        player = Player(np.random.default_rng(6).normal(0, 0.1, 48000 * 14))
        deck, out, x = player.deck, player.out[0], player.x
        self.addCleanup(deck.close)
        player.run(beat * 5)
        start = player.at
        deck.roll(1 / 3, beat)
        player.run(beat * 2)
        for at in range(start + 8000, start + 2 * beat - 8000, 8000):
            self.assertTrue(np.array_equal(out[at + 300:at + 7700], x[start - 7700:start - 300]))
        deck.end_roll()
        player.run(beat * 1.2)
        self.assertTrue(np.array_equal(out[player.at - 9000:player.at],
                                       x[player.at - 9000:player.at]))
        deck.capture(beat)             # over a loop: the loop comes back in time
        begun = player.at
        deck.set_loop(1)
        player.run(beat * 2)
        deck.roll(1 / 6, beat)
        player.run(beat)
        deck.end_roll()
        player.run(beat * 2)
        self.assertEqual(deck.loop, 1)
        self.assertTrue(np.array_equal(out[begun + 4 * beat + 300:begun + 5 * beat - 300],
                                       x[begun - beat + 300:begun - 300]))

    def test_carried_loop(self):
        """A loop moved to another deck, whose count differs, sounds the same at the same time."""
        beat = 24000
        x = np.random.default_rng(7).normal(0, 0.1, 48000 * 14)
        here, there = Player(x), Player(np.zeros(48000 * 14))
        for player in (here, there):
            self.addCleanup(player.deck.close)
        here.run(beat * 5)
        for _ in range(20):
            here.run(1024)
            there.run(1024)
        here.deck.capture(beat)
        here.deck.set_loop(2)
        ahead = there.deck.ahead_of(here.deck)
        self.assertEqual(ahead, there.at - here.at)
        there.deck.take_loop(here.deck.tape.copy(), here.deck.beat, here.deck.anchor + ahead, 2)
        a, b = here.at, there.at
        here.run(beat * 5)
        there.run(beat * 5)
        self.assertTrue(np.array_equal(here.out[0][a + 300:a + 110000],
                                       there.out[0][b + 300:b + 110000]))

    def test_file_player_refuses_other_files(self):
        with self.assertRaises(OSError):
            FilePlayer(__file__)

    def test_scale_end(self):
        self.assertAlmostEqual(deflection(3), 1)

    def test_turntable_detection(self):
        self.assertTrue(is_turntable(dev("alsa_input.usb-TI_USB_Audio_CODEC-00", "usb")))
        self.assertFalse(is_turntable(dev("alsa_input.pci-mic", "pci")))
        self.assertFalse(is_turntable(dev("USB_Audio_CODEC.monitor", "usb", monitor=True)))

    def test_label_names_socket(self):
        raw = {"name": "x", "description": "Laptop", "active_port": "[Out] Headphones",
               "ports": [{"name": "[Out] Speaker"}, {"name": "[Out] Headphones"}]}
        self.assertEqual(output_label(raw), "Headphone jack")
        self.assertEqual(output_label({**raw, "active_port": "[Out] Speaker"}), "Laptop speakers")
        self.assertEqual(output_label({"name": "x", "description": "Buds"}), "Buds")

    def test_output_choice(self):
        spk, hdmi, bt = dev("spk", priority=1000), dev("hdmi"), dev("bt", bluetooth=True)
        self.assertEqual(pick_output([spk, hdmi, bt], "spk")["name"], "bt")
        self.assertEqual(pick_output([spk, hdmi], "hdmi")["name"], "hdmi")
        self.assertEqual(pick_output([hdmi, spk], "turntable")["name"], "spk")
        self.assertIsNone(pick_output([], ""))

    def test_tempo(self):
        rate, rng = 48000, np.random.default_rng(1)
        t = np.arange(7200) / rate
        kick = 0.6 * np.sin(2 * np.pi * 60 * t) * np.exp(-30 * t)

        def heard(bpm):
            x = rng.normal(0, 0.02, rate * 16)
            for beat in np.arange(0, 15.5, 60 / bpm):
                x[int(beat * rate):int(beat * rate) + 7200] += kick
            tempo = Tempo()
            for i in range(0, len(x), 480):
                tempo.feed(np.column_stack([x[i:i + 480]] * 2))
            return tempo

        slow = heard(97)
        self.assertAlmostEqual(slow.bpm, 97, delta=0.1)
        self.assertAlmostEqual(heard(150).bpm, 75, delta=0.1)
        slow.reset()
        self.assertIsNone(slow.bpm)

    def test_speed_fix(self):
        rate = 48000
        tone = 0.99 * np.sin(2 * np.pi * 970 * np.arange(rate * 4) / rate)  # 1 kHz, 3% slow
        with tempfile.TemporaryDirectory() as home, \
                unittest.mock.patch.object(recorder, "folder", lambda: home):
            source = os.path.join(home, "turntable 2026-01-01 00-00-00.flac")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(rate), "-ac", "1",
                            "-i", "pipe:0", source], input=tone.astype("<f4").tobytes(), check=True)
            before = Path(source).read_bytes()
            fix = recorder.SpeedFix(source, -3.0)
            self.assertTrue(fix.finish())
            self.assertEqual(Path(source).read_bytes(), before)
            self.assertEqual(recorder.recordings(), [source])  # copies are not offered again
            with self.assertRaises(OSError):
                recorder.SpeedFix(source, -3.0)
            raw = subprocess.run(["ffmpeg", "-v", "error", "-i", fix.path, "-f", "f32le", "-"],
                                 capture_output=True, check=True).stdout
            self.assertEqual(len(os.listdir(home)), 2)
        x = np.frombuffer(raw, "<f4")
        self.assertAlmostEqual(len(x) / rate, 4 * 0.97, delta=0.01)
        size = np.abs(np.fft.rfft(x[:rate * 3] * np.hanning(rate * 3)))
        self.assertAlmostEqual(size.argmax() / 3, 1000, delta=0.4)
        self.assertLess(np.abs(x).max(), 0.95)

    def test_normalize(self):
        """Songs of different loudness match; inside a song, quiet parts stay quieter."""
        make, connect, process = plugin("limiter")
        rate, block = 48000, 960
        knobs = {4: -13.5, 5: -1, 6: 20, 7: 0, 8: 1}
        values = {port: np.array([v], "f4") for port, v in knobs.items()}

        def play(parts):  # (seconds, peak, song, on)
            handle, levels = make(None, rate), []
            for port, value in values.items():
                connect(handle, port, value.ctypes.data)
            for seconds, peak, song, on in parts:
                values[7][0], values[8][0] = song, on
                n = rate * seconds
                x = (peak * np.sin(2 * np.pi * 997 * np.arange(n) / rate)).astype("f4")
                out = [np.zeros(n, "f4"), np.zeros(n, "f4")]
                for at in range(0, n, block):
                    for port, a in enumerate((x, x, *out)):
                        connect(handle, port, a.ctypes.data + 4 * at)
                    process(handle, block)
                levels.append(20 * np.log10(out[0][-rate // 2:].std() * 2 ** 0.5 / peak))
            return levels

        first, second = play([(15, 0.4, 0, 1), (8, 0.1, 1, 1)])
        self.assertAlmostEqual(second - first, 20 * np.log10(4), delta=0.4)
        first, quiet = play([(25, 0.4, 0, 1), (4, 0.2, 0, 1)])
        self.assertLess(quiet - first, 1.5)  # the same song: hardly follows
        off, = play([(5, 0.4, 0, 0)])
        self.assertAlmostEqual(off, 0, delta=0.001)

    @staticmethod
    def drums(bpm, seconds, seed, start=0.2):
        rate, rng = 48000, np.random.default_rng(seed)
        t = np.arange(7200) / rate
        kick = 0.6 * np.sin(2 * np.pi * 60 * t) * np.exp(-30 * t)
        hat = rng.normal(0, 0.1, 7200) * np.exp(-90 * t)
        x, beat = rng.normal(0, 0.005, rate * seconds), 60 / bpm
        for i in range(int((seconds - 1) / beat)):
            for sound, at in ((kick, i), (hat, i), (hat, i + 0.5)):
                at = int((start + at * beat) * rate)
                x[at:at + 7200] += sound
        return x.astype("f4")

    def test_undo_speed(self):
        """A song played 5 % fast is measured at its own tempo."""
        x = self.drums(100, 40, 4)
        fast = np.interp(np.arange(0, len(x) - 1, 1.05), np.arange(len(x)), x).astype("f4")
        tempo = Tempo()
        undo = sync.Undo(tempo)
        undo.feed(np.zeros((480, 2), "f4"))
        undo.rate = 1.05
        for i in range(0, len(fast) - 480, 480):
            undo.feed(np.column_stack([fast[i:i + 480]] * 2))
        self.assertAlmostEqual(tempo.bpm, 100, delta=0.1)
        self.assertAlmostEqual(tempo.count, len(x) / 480, delta=3)

    def test_sync_match(self):
        self.assertAlmostEqual(sync.match(97, 100)[0], 0.97)
        speed, lead, own = sync.match(72, 140)  # double time
        self.assertAlmostEqual(speed, 144 / 140)
        self.assertAlmostEqual(lead, own * speed)
        speed, lead, own = sync.match(140, 72)
        self.assertAlmostEqual(speed, 70 / 72)
        self.assertAlmostEqual(lead, own * speed)
        self.assertIsNone(sync.match(97, 120))

    def test_sync_locks(self):
        """Beats end up together in what is really played, from any starting point."""
        for lead_bpm, own_bpm, start, half in ((97, 100, 0.2, False), (102, 97, 0.45, False),
                                               (72, 140, 0.33, False), (97, 100, 0.2, True)):
            with self.subTest(leader=lead_bpm, follower=own_bpm, half=half):
                rate, step = 48000, 12000
                a, b = self.drums(lead_bpm, 60, 1), self.drums(own_bpm, 65, 2, start)

                class Side:
                    def __init__(self):
                        self.out, self.song = np.zeros(0, "f4"), [0.0]

                    def get(self, _field):
                        return len(self.out)

                    def heard(self, start, end):
                        return np.column_stack([self.out[start:end]] * 2)

                    def ahead_of(self, other):
                        return len(self.out) - len(other.out)

                decks = {"turntable": Side(), "spotify": Side()}
                decks["spotify"].out = np.zeros(5000, "f4")  # counts need not agree
                undos = {name: sync.Undo() for name in decks}
                engine = sync.Sync(decks, undos, {"turntable": lead_bpm,
                                                  "spotify": own_bpm}.get, start=False)
                engine.on, engine.half = True, half
                engine.channels["spotify"].nodes = {"1"}
                speed, at, places = [1.0], 0.0, []
                with unittest.mock.patch.object(
                        sync.mixer, "set_speed", lambda _n, r, first: speed.__setitem__(0, r)):
                    for i in range(200):
                        where = at + np.arange(step) * speed[0]
                        at += step * speed[0]
                        decks["spotify"].out = np.concatenate((decks["spotify"].out, np.interp(
                            where, np.arange(len(b)), b).astype("f4")))
                        decks["turntable"].out = a[:(i + 1) * step]
                        engine.step()
                many = 2 if lead_bpm == 72 else 1
                lead = ((200 * step / rate - 0.2) * lead_bpm / 60 * many) % 1
                own = ((at / rate - start) * own_bpm / 60) % 1
                gap = (own - lead + 0.5 * half + 0.5) % 1 - 0.5
                self.assertEqual(engine.state, "locked")
                self.assertLess(abs(gap) * 60 / own_bpm, 0.012)  # seconds
                self.assertAlmostEqual(speed[0], lead_bpm * many / own_bpm, delta=0.002)

    def test_shifted_key(self):
        self.assertEqual(shift_key((9, True, 0), 2 ** (1 / 12)), (10, True, 0))
        note, minor, cents = shift_key((0, False, 0), 0.97)
        self.assertEqual((note, minor), (11, False))
        self.assertAlmostEqual(cents, 47, delta=1)

    def test_beat_positions(self):
        rate, rng = 48000, np.random.default_rng(2)
        t = np.arange(7200) / rate
        kick = 0.6 * np.sin(2 * np.pi * 60 * t) * np.exp(-30 * t)
        hat = rng.normal(0, 0.1, 7200) * np.exp(-90 * t)
        x, beat = rng.normal(0, 0.01, rate * 40), 60 / 97.3
        for i in range(int(39 / beat)):
            for sound, at in ((kick, i), (hat, i), (hat, i + 0.5)):
                start = int((0.2 + at * beat) * rate)
                x[start:start + 7200] += sound
        tempo, one = Tempo(), None
        for i in range(0, len(x), 480):
            tempo.feed(np.column_stack([x[i:i + 480]] * 2))
            true = ((i + 480) / rate - 0.2) / beat
            if one is None and tempo.grid and true > 32.1:
                self.assertTrue(tempo.set_one())
                one = 32
            elif one and i % 48000 == 0 and true < 60:
                self.assertAlmostEqual(tempo.position() - tempo.one, true - one, delta=0.06)
        self.assertIsNotNone(one)

    def test_key(self):
        rate, rng = 48000, np.random.default_rng(3)
        t = np.arange(rate) / rate

        def song(tonic, minor, cents=0):
            chords = ((0, 3, 7), (5, 8, 12), (7, 10, 14), (0, 3, 7)) if minor else \
                ((0, 4, 7), (5, 9, 12), (7, 11, 14), (0, 4, 7))
            for i in range(24):
                x = rng.normal(0, 0.02, rate)
                for note in (*chords[i % 4], chords[i % 4][0] - 12):
                    hz = 261.63 * 2 ** ((tonic + note + cents / 100) / 12)
                    for k in range(1, 6):
                        x = x + 0.08 / k * np.sin(2 * np.pi * hz * k * t)
                yield x

        def heard(*args):
            key = Key()
            for x in song(*args):
                for i in range(0, rate, 480):
                    key.feed(np.column_stack([x[i:i + 480]] * 2))
            return key.key

        for tonic, minor, cents in ((0, False, 0), (9, True, 0), (6, False, 0), (3, True, 0),
                                    (7, False, -30), (10, True, 25)):
            found = heard(tonic, minor, cents)
            self.assertEqual(found[:2], (tonic, minor))
            self.assertAlmostEqual(found[2], cents, delta=6)
        self.assertEqual(key_name((9, True, 0)), "A min")

    def test_no_key_in_noise(self):
        key, rng = Key(), np.random.default_rng(4)
        for _ in range(3000):
            key.feed(rng.normal(0, 0.1, (480, 2)).astype("f4"))
        self.assertIsNone(key.key)

    def test_keys_fit(self):
        c, a_minor, g, f_sharp = (0, False, 0), (9, True, 0), (7, False, 0), (6, False, 0)
        for other in (c, a_minor, g):
            self.assertTrue(keys_fit(c, other) and keys_fit(other, c))
        self.assertFalse(keys_fit(c, f_sharp))
        self.assertFalse(keys_fit(c, (0, True, 0)))
        self.assertFalse(keys_fit(c, (0, False, -45)))    # a slow platter: out of tune
        self.assertTrue(keys_fit((0, False, 45), (1, False, -45)))  # nearly the same pitch

    def test_side_end(self):
        rng = np.random.default_rng(5)

        def play(side, seconds, dbfs, clicks=False):
            for i in range(int(seconds * 100)):
                x = rng.normal(0, 10 ** (dbfs / 20), (480, 2))
                if clicks and i % 180 < 3:
                    x *= 60
                side.feed(x)
            ended, side.ended = side.ended, False
            return ended

        side = SideEnd()
        self.assertFalse(play(side, 30, -20))
        self.assertFalse(play(side, 4, -55))             # gap between songs
        self.assertFalse(play(side, 30, -30))            # a quieter song
        self.assertTrue(play(side, 12, -55, clicks=True))  # last groove
        self.assertFalse(play(side, 60, -55, clicks=True))  # only once
        self.assertFalse(play(side, 10, -20))            # just trying a record
        self.assertFalse(play(side, 12, -60))

    def test_wave(self):
        wave = Wave()
        for level in (0.1, 0.4):
            for _ in range(300):
                wave.feed(np.full((480, 2), level))
        full, bass = wave.bars(200)
        self.assertAlmostEqual(full[0], 0.25, places=5)
        self.assertEqual(full[-1], 1)

    def test_speed_error(self):
        self.assertAlmostEqual(speed_error(97, 100), -3)
        self.assertAlmostEqual(speed_error(138, 71), -2.8, delta=0.1)  # one read double
        self.assertIsNone(speed_error(100, 125))


if __name__ == "__main__":
    unittest.main()
