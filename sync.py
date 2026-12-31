"""Beat sync: changes the speed of an app or file so its beats fall on the other channel's.

Speed and pitch change together, like the pitch fader of a turntable. The beats are compared
in what both channels really play (deck.Deck's memory), so delays on the way do not matter.
"""
import math
import subprocess
import threading
import time

import numpy as np

import mixer
from tempo import FFT, HOP, RATE, band_edges

MOST = 0.08        # speed change allowed to match a tempo
AUDIBLE = 0.02     # extra change while moving the beats into place, when you can hear it
SILENT = 0.08      # the same while the channel is faded out
WINDOW = 10 * RATE  # frames compared, at most
SLEW = 0.02        # speed change per second


class Undo:
    """Hands listeners the song at its original speed, in 10 ms blocks."""

    def __init__(self, *listeners):
        self.listeners, self.rate = listeners, 1.0
        self.rest = self.ready = np.zeros((0, 2), "f4")
        self.at = 0.0  # where in `rest` the next frame is read

    def feed(self, frames):
        rate = self.rate
        if rate == 1.0 and not len(self.rest) and not len(self.ready):
            self.hand(frames)
            return
        heard = np.concatenate((self.rest, frames))
        many = max(0, math.ceil((len(heard) - 1 - self.at) * rate))
        where = self.at + np.arange(many + 1) / rate
        at = where[:-1].astype(int)
        part = (where[:-1] - at)[:, None].astype("f4")
        made = heard[at] * (1 - part) + heard[at + 1] * part
        used = min(int(where[-1]), len(heard))
        self.rest, self.at = heard[used:], where[-1] - used
        self.ready = np.concatenate((self.ready, made))
        while len(self.ready) >= HOP:
            self.hand(self.ready[:HOP])
            self.ready = self.ready[HOP:]

    def hand(self, frames):
        for listener in self.listeners:
            listener.feed(frames)


def onsets(sound):
    """How much new sound starts in every 10 ms."""
    mono = np.concatenate((np.zeros(FFT - HOP, "f4"), sound.mean(axis=1)))
    pieces = np.lib.stride_tricks.sliding_window_view(mono, FFT)[::HOP]
    size = np.abs(np.fft.rfft(pieces * np.hanning(FFT).astype("f4")))
    bands = np.log1p(100 * np.add.reduceat(size, band_edges(), axis=1)[:, :-1])
    rise = np.maximum(np.diff(bands, axis=0, prepend=bands[:1]), 0).sum(axis=1)
    rise = np.maximum(rise - np.convolve(rise, np.ones(61) / 61, "same"), 0)
    return np.minimum(rise, 6 * rise.std())


def beat_phase(sound, when, freq):
    """Where in a beat (0..1) the sound ends, or None without a clear beat.

    when: the song's own time in seconds at every 10 ms of the sound. freq: beats per second.
    """
    x = onsets(sound)
    wave = x @ np.exp(-2j * np.pi * freq * when)
    if abs(wave) < 0.08 * x.sum() or not x.sum():
        return None
    return (freq * when[-1] + np.angle(wave) / (2 * np.pi)) % 1


def match(leader, follower):
    """(speed for the follower, beats per second to compare the leader at, and the follower).

    leader, follower: BPM. A song at half or double the tempo fits too. None if too far apart.
    """
    many = min((1, 2, 0.5), key=lambda m: abs(math.log(leader * m / follower)))
    speed = leader * many / follower
    if abs(speed - 1) > MOST:
        return None
    # Compare at the faster of the two, where both songs have a beat.
    return speed, leader * max(many, 1) / 60, follower * max(1 / many, 1) / 60


class Channel:
    """The speed of one channel, now and in the last seconds."""

    def __init__(self, deck, undo):
        self.deck, self.undo = deck, undo
        self.rate = self.goal = 1.0
        self.nodes, self.known, self.ready = set(), set(), set()
        self.log = [(-10 ** 12, 1.0)]  # (deck frame, speed from there on)

    def time(self, end, size):
        """The song's own time at every 10 ms of the last `size` frames up to `end`."""
        frame = np.arange(end - size, end, HOP) + HOP
        starts, rates = np.array([s for s, _ in self.log], float), [r for _, r in self.log]
        starts[0] = min(starts[0], frame[0] - 1)
        song = np.concatenate(([0], np.cumsum(np.diff(starts) * rates[:-1])))
        i = np.searchsorted(starts, frame, "right") - 1
        song = song[i] + (frame - starts[i]) * np.array(rates)[i]
        return (song - song[0]) / RATE

    def set(self, rate):
        """Send a speed to every stream that does not have it yet."""
        nodes = set(self.nodes)
        for node in nodes:
            if node not in self.known or rate != self.rate:
                mixer.set_speed(node, rate, first=rate != 1 and node not in self.ready)
                if rate != 1:
                    self.ready.add(node)
        self.known = nodes
        self.ready &= nodes
        if rate != self.rate:
            at = self.deck.get("pos")
            self.log = ([e for e in self.log if e[0] < at][-200:] + [(at, rate)])
            self.rate = self.undo.rate = rate


class Sync:
    """Runs in its own thread. The window sets what to do and reads `state` and `off_by`."""
    STEP = 0.25

    def __init__(self, decks, undos, tempo_of, start=True):
        """tempo_of(name): the BPM of a channel at its original speed, or None."""
        self.channels = {name: Channel(decks[name], undos[name]) for name in decks}
        self.tempo_of = tempo_of
        self.on = self.half = False
        self.follower, self.audible = "spotify", True
        self.state = "off"   # or "waiting", "far", "moving", "locked"
        self.off_by = None   # beats the follower is ahead
        self.good = self.count = 0
        self.lock = threading.Lock()
        self.closed = False
        if start:
            threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while not self.closed:
            began = time.monotonic()
            with self.lock:
                if self.closed:
                    return
                try:
                    self.step()
                except (OSError, subprocess.SubprocessError):
                    pass  # a stream just left: the window reports the new ones shortly
            time.sleep(max(0.05, self.STEP - (time.monotonic() - began)))

    def step(self):
        self.count += 1
        if self.on:
            if self.count % 2 == 0:  # comparing takes some work
                self.aim()
        else:
            self.state, self.off_by, self.good = "off", None, 0
            for channel in self.channels.values():
                channel.goal = 1.0
        for channel in self.channels.values():
            most = SLEW * self.STEP * (1 if self.audible else 8)
            gap = channel.goal - channel.rate
            rate = channel.goal if abs(gap) <= most else channel.rate + math.copysign(most, gap)
            channel.set(channel.rate if rate != 1.0 and abs(rate - channel.rate) < 5e-5 else rate)

    def aim(self):
        """Choose the follower's speed: the leader's tempo, plus or minus a bit to move along."""
        leader = next(n for n in self.channels if n != self.follower)
        ahead, behind = self.channels[leader], self.channels[self.follower]
        lead, own = self.tempo_of(leader), self.tempo_of(self.follower)
        if not lead or not own:
            self.state, self.off_by, self.good = "waiting", None, 0
            return  # a break without drums: keep the speed
        found = match(lead * ahead.rate, own)
        if not found:
            self.state, self.off_by, self.good, behind.goal = "far", None, 0, 1.0
            return
        speed, lead_freq, own_freq = found
        self.off_by = self.compare(ahead, behind, lead_freq / ahead.rate, own_freq)
        if self.off_by is None:
            self.good, behind.goal = max(0, self.good - 1), speed  # unclear: just keep the tempo
            self.state = "locked" if self.good else "moving"
            return
        most = AUDIBLE if self.audible else SILENT
        slow = 3 if abs(self.off_by) > 0.05 else 10  # seconds; gently once in place
        nudge = -self.off_by / (slow * lead_freq)
        behind.goal = speed * (1 + max(-most, min(most, nudge)))
        if abs(self.off_by) < 0.05:
            self.good = min(self.good + 1, 8)
        elif abs(self.off_by) > 0.1 or self.state != "locked":
            self.good = 0
        self.state = "locked" if self.good >= (1 if self.state == "locked" else 4) else "moving"

    def compare(self, leader, follower, lead_freq, own_freq):
        """How many beats (-0.5..0.5) the follower is ahead, or None if unclear."""
        apart = follower.deck.ahead_of(leader.deck)
        if apart is None:
            return None
        end = follower.deck.get("pos")
        size = min(end, end - apart, WINDOW) // HOP * HOP
        if size < WINDOW // 2:
            return None
        own = beat_phase(follower.deck.heard(end - size, end), follower.time(end, size), own_freq)
        end -= apart
        lead = beat_phase(leader.deck.heard(end - size, end), leader.time(end, size), lead_freq)
        if own is None or lead is None:
            return None
        return (own - lead + 0.5 * self.half + 0.5) % 1 - 0.5

    def rate(self, name):
        return self.channels[name].rate

    def normal(self, name):
        """Another song or source: back to its normal speed at once."""
        with self.lock:
            channel = self.channels[name]
            channel.goal = 1.0
            try:
                channel.set(1.0)
            except (OSError, subprocess.SubprocessError):
                pass
            self.good = 0

    def close(self):
        """Leave every app at its normal speed."""
        for name in self.channels:
            self.normal(name)
        self.closed = True
