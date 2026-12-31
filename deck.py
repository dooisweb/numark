"""Loops and sample pads: the app's side of the memory shared with looper.c."""
import mmap
import os
import tempfile
import time

import numpy as np

import audio

RING, LONGEST, PADS, SEAM = 1048576, 480000, 4, 240  # as in looper.c, in frames
LAYOUT = np.dtype([
    ("pos", "<i8"), ("clock", "<i8"),
    ("seq", "<i8"), ("slot", "<i8"), ("length", "<i8"), ("anchor", "<i8"), ("at", "<i8"),
    ("done", "<i8"), ("active", "<i8"),
    ("play", "<i8", PADS), ("stop", "<i8", PADS), ("size", "<i8", PADS),
    ("ring", "<f4", (RING, 2)), ("loop", "<f4", (2, LONGEST, 2)),
    ("pad", "<f4", (PADS, LONGEST, 2))])
# One beat four times, then twice as fast, then twice as fast again, then the drop.
BUILD = ((1, 0), (0.5, 4), (0.25, 6), (0, 8))  # (loop length, start), in beats


class Deck:
    """One channel's loop and pads. Samples live in memory until the app closes."""

    def __init__(self, prefix):
        fd, self.path = tempfile.mkstemp(".deck", prefix + "-", os.environ.get("XDG_RUNTIME_DIR"))
        os.ftruncate(fd, LAYOUT.itemsize)
        self.map = np.frombuffer(mmap.mmap(fd, LAYOUT.itemsize), LAYOUT)
        os.close(fd)
        self.beat = self.anchor = 0
        self.tape = None    # what the current loop is cut from
        self.loop = 0       # length playing, in beats; 0 = live
        self.stages = []    # rest of a build-up
        self.building = False
        self.kept = None    # what to return to after a roll
        self.started = [None] * PADS

    def get(self, field):
        return int(self.map[field][0])

    def now(self):
        """The frame being played, finer than the plugin's block size."""
        pos, late = self.get("pos"), time.monotonic_ns() - self.get("clock")
        return pos + min(max(late, 0) * audio.RATE // 1_000_000_000, 4096)

    def heard(self, start, end):
        """Copy frames start..end of what this channel played."""
        return self.map["ring"][0][np.arange(start, end) & (RING - 1)]

    # --- loops
    def capture(self, beat, end=None):
        """Remember the last four beats up to `end`. beat: frames per beat."""
        self.beat = max(12 * round(beat / 12), 1920)  # so quarters and thirds divide exactly
        self.anchor = self.get("pos") if end is None else end
        size = min(4 * self.beat, LONGEST)
        self.tape = self.heard(self.anchor - size - SEAM, self.anchor)

    def fits(self, beats):
        return self.beat * beats <= LONGEST

    def order(self, beats, at=0):
        """Play a loop of the last `beats` beats (0 = live) from frame `at` on."""
        header, size = self.map, round(beats * self.beat)
        header["seq"] += 1  # odd: the plugin ignores a half-written order
        if size:
            cut = self.tape[len(self.tape) - size:].copy()
            before = self.tape[len(self.tape) - size - SEAM:len(self.tape) - size]
            ramp = np.linspace(0, 1, SEAM, dtype="f4")[:, None]
            cut[-SEAM:] += (before - cut[-SEAM:]) * ramp  # the end leads into the start
            slot = 1 - self.get("active")
            header["loop"][0][slot][:size] = cut
            header["slot"] = slot
        header["length"], header["anchor"], header["at"] = size, self.anchor, at
        header["seq"] += 1

    def set_loop(self, beats):
        self.stages, self.building = [], False
        self.order(beats)
        self.loop = beats

    def roll(self, beats, beat):
        """Repeat the last `beats` beats until end_roll(). Call again to change length."""
        if self.kept is None:
            self.kept = (self.tape, self.beat, self.anchor, 0 if self.building else self.loop)
            self.stages, self.building = [], False
            self.capture(beat)
        self.order(beats)

    def ahead_of(self, other):
        """How many frames this deck's count is ahead of another's, or None if not both running."""
        for _ in range(3):
            pos, clock, theirs, their_clock = (self.get("pos"), self.get("clock"),
                                               other.get("pos"), other.get("clock"))
            if (pos, theirs) == (self.get("pos"), other.get("pos")):
                break
        # Both advance in the same sound cycle, a few ms apart; otherwise one is behind.
        if abs(clock - their_clock) > 10_000_000 or time.monotonic_ns() - clock > 200_000_000:
            return None
        return pos - theirs

    def take_loop(self, tape, beat, anchor, beats):
        """Continue a loop cut on another deck. anchor: already in this deck's frames."""
        self.stages, self.building, self.kept = [], False, None
        self.tape, self.beat, self.anchor = tape, beat, anchor
        self.order(beats)
        self.loop = beats

    def end_roll(self):
        """Back to what played before, live or a loop, still in time."""
        if self.kept:
            self.tape, self.beat, self.anchor, self.loop = self.kept
            self.kept = None
            self.order(self.loop)

    def build(self):
        self.stages, self.building = list(BUILD), True
        self.follow()

    def follow(self):
        """Call regularly: moves a build-up along, each step exactly on the beat."""
        if not self.building or self.get("done") != self.get("seq"):
            return
        reached = [s for s in BUILD if s not in self.stages]
        if reached:
            self.loop = reached[-1][0]
        if self.stages:
            beats, start = self.stages.pop(0)
            self.order(beats, self.anchor + start * self.beat if start else 0)
        else:
            self.building = False

    # --- pads
    def filled(self, pad):
        return self.map["size"][0][pad] > 0

    def press(self, pad, lead):
        """Play a filled pad or start sampling on an empty one.

        lead: frames between a sound passing here and reaching the ear.
        """
        if self.filled(pad):
            self.map["play"][0][pad] += 1
        else:
            self.started[pad] = self.now() - lead

    def release(self, pad, lead):
        """Finish sampling. Returns seconds, 0 if there is nothing to keep, None if not sampling."""
        start, self.started[pad] = self.started[pad], None
        if start is None:
            return None
        end = min(self.now() - lead, self.get("pos"), start + LONGEST)
        size = end - start
        if size < audio.RATE // 10:
            return 0
        sound = self.heard(start, end)
        if np.abs(sound).max() < 0.003:
            return 0
        sound[:96] *= np.linspace(0, 1, 96, dtype="f4")[:, None]
        sound[-480:] *= np.linspace(1, 0, 480, dtype="f4")[:, None]
        self.map["pad"][0][pad][:size] = sound
        self.map["size"][0][pad] = size
        return size / audio.RATE

    def clear(self, pad):
        self.map["stop"][0][pad] += 1
        self.map["size"][0][pad] = 0

    def close(self):
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
