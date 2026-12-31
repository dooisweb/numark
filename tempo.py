"""Beat detection from live sound, and the platter speed check built on it."""
import numpy as np

RATE = 48000
HOP = 480            # 10 ms
FFT = 1024
SPAN = 2400          # onsets kept: 24 s
NEEDED = 900         # first answer after 9 s
SLOWEST, FASTEST = 70.0, 140.0  # one octave, so 75 and 150 both read as 75
HARMONICS = ((1, 1.0), (2, 1.0), (4, 0.7))


def band_edges():
    """Eight bands from bass to cymbals, so a kick counts as much as a hi-hat."""
    edges = np.geomspace(40, 12000, 9) * FFT / RATE
    return np.unique(np.maximum(1, np.round(edges).astype(int)))


class Tempo:
    """Feed 10 ms stereo blocks; `bpm` is a steady value or None."""

    def __init__(self):
        self.window = np.hanning(FFT).astype("f4")
        self.edges = band_edges()
        self.clear()

    def reset(self):
        """Forget everything. Safe to call while another thread is feeding."""
        self.stale, self.bpm, self.count = True, None, 0
        self.grid = self.one = None

    def clear(self):
        self.stale = False
        self.tail = np.zeros(FFT, "f4")
        self.bands = None
        self.onsets = np.zeros(SPAN)
        self.count = self.quiet = 0
        self.recent = []
        self.bpm = None
        self.grid = None  # (block of a beat, that beat's number, blocks per beat)
        self.one = None   # number of the beat the user called "one"

    def feed(self, frames):
        if self.stale:
            self.clear()
        mono = frames.mean(axis=1)
        self.tail = np.concatenate((self.tail[len(mono):], mono))
        if np.abs(mono).max() < 0.002:
            self.quiet += 1
            if self.quiet == 200 and self.count:  # 2 s of silence: another song follows
                self.clear()
                self.quiet = 200
            if self.quiet > 200:
                return
        else:
            self.quiet = 0
        spectrum = np.abs(np.fft.rfft(self.tail * self.window))
        bands = np.log1p(100 * np.add.reduceat(spectrum, self.edges)[:-1])
        rise = 0.0 if self.bands is None else float(np.maximum(bands - self.bands, 0).sum())
        self.bands = bands
        self.onsets = np.roll(self.onsets, -1)
        self.onsets[-1] = rise
        self.count += 1
        if self.count >= NEEDED and self.count % 100 == 0:
            guess = self.estimate()
            if not self.stale:
                self.settle(guess)
                self.track()

    def settle(self, guess):
        """Trust a tempo only when the last few answers agree."""
        self.recent = (self.recent + [guess])[-4:]
        good = [g for g in self.recent if g]
        if len(good) >= 3 and max(good) / min(good) < 1.012:
            self.bpm = float(np.median(good))
        elif len(self.recent) == 4 and len(good) < 2:
            self.bpm = None
        elif len(good) == 4:
            self.bpm = None  # answers disagree

    def track(self):
        """Find where the beats fall, and keep numbering them."""
        if not self.bpm:
            return  # keep counting at the last known tempo
        period = 6000 / self.bpm
        size = min(self.count, 1200)
        x = self.onsets[-size:]
        x = np.minimum(np.maximum(x - np.convolve(x, np.ones(61) / 61, "same"), 0), 6 * x.std())
        wave = x @ np.exp(-2j * np.pi * np.arange(size) / period)
        first = self.count - size + 1 + (-np.angle(wave) / (2 * np.pi)) % 1 * period
        beat = first + (self.count - first) // period * period
        number = 0
        if self.grid:
            before, number, _ = self.grid
            number += round((beat - before) / period)
        self.grid = (beat, number, period)

    def position(self, late=0.0):
        """Beats counted so far, with fraction, as heard `late` seconds ago; or None."""
        grid = self.grid
        return grid and grid[1] + (self.count - late * 100 - grid[0]) / grid[2]

    def set_one(self, late=0.0, step=1.0):
        """Call the nearest beat "one". step: 0.5 when the BPM is shown doubled."""
        now = self.position(late)
        if now is None:
            return False
        self.one = round(now / step) * step
        return True

    def estimate(self):
        x = self.onsets[-min(self.count, SPAN):]
        kernel = np.ones(61) / 61
        x = np.maximum(x - np.convolve(x, kernel, "same"), 0)
        if x.std() < 1e-6:
            return None
        x = np.minimum(x / x.std(), 6)  # one record click must not outweigh the beat
        x = (x - x.mean()) * np.hanning(len(x))
        t = np.arange(len(x)) * HOP / RATE

        def score(bpms):
            total = np.zeros(len(bpms))
            for k, weight in HARMONICS:
                waves = np.exp(-2j * np.pi * np.outer(bpms / 60 * k, t))
                total += weight * np.abs(waves @ x)
            return total

        coarse = np.arange(SLOWEST, FASTEST, 0.4)
        values = score(coarse)
        best = coarse[values.argmax()]
        if values.max() < 2.6 * np.median(values):
            return None  # no clear beat
        fine = np.arange(best - 0.6, best + 0.6, 0.02)
        return float(fine[score(fine).argmax()])


def speed_error(turntable, reference):
    """Percent the platter is off (negative = slow), or None if the songs differ.

    The two readings may have landed on different multiples of the same beat.
    """
    ratios = [turntable / reference * m for m in (1, 2, 0.5, 1.5, 2 / 3, 4 / 3, 0.75)]
    plain = [r for r in ratios[:3] if abs(r - 1) <= 0.12]
    best = min(plain or ratios, key=lambda r: abs(r - 1))
    limit = 0.12 if plain else 0.05
    return (best - 1) * 100 if abs(best - 1) <= limit else None
