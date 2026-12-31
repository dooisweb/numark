"""What the mixer hears in a source: its key, its waveform, and the end of a record side.

Each class is fed 10 ms stereo blocks from a capture thread; the window reads the results.
"""
import numpy as np

RATE = 48000

# How strongly each note of the scale belongs to a key (Krumhansl and Kessler).
MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
NOTES = ("C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B")


class Key:
    """`key` is (note 0-11, minor?, cents off standard pitch) or None."""
    FFT, HOP, RATE = 8192, 4096, RATE // 4  # 0.68 s windows
    BINS = 120                              # per octave, 10 cents each

    def __init__(self):
        self.window = np.hanning(self.FFT).astype("f4")
        self.freq = np.arange(self.FFT // 2 + 1) * self.RATE / self.FFT
        self.clear()

    def reset(self):
        """Forget everything. Safe to call while another thread is feeding."""
        self.stale, self.key = True, None

    def clear(self):
        self.stale, self.key = False, None
        self.parts, self.size = [], 0
        self.sound = np.zeros(self.FFT, "f4")
        self.notes = np.zeros(self.BINS)
        self.frames, self.recent = 0, []

    def feed(self, frames):
        if self.stale:
            self.clear()
        self.parts.append(frames.mean(axis=1).reshape(-1, 4).mean(axis=1))
        self.size += len(self.parts[-1])
        if self.size < self.HOP:
            return
        fresh = np.concatenate(self.parts)
        self.parts, self.size = [], 0
        self.sound = np.concatenate((self.sound, fresh))[-self.FFT:]
        if np.abs(fresh).max() < 0.002:
            return
        self.listen()
        self.frames += 1
        if self.frames >= 45 and self.frames % 6 == 0:  # from 15 s on, every 2 s
            guess = self.guess()
            if not self.stale:
                self.settle(guess)

    def listen(self):
        size = np.sqrt(np.abs(np.fft.rfft(self.sound * self.window)))
        low, high = np.searchsorted(self.freq, (80, 2000))
        around = np.convolve(size, np.ones(41) / 41, "same")  # drums raise whole regions
        i = np.arange(low, high)
        a, b, c = size[i - 1], size[i], size[i + 1]
        peak = (b > a) & (b >= c) & (b > 1.5 * around[i])
        i, a, b, c = i[peak], a[peak], b[peak], c[peak]
        if not len(i):
            return
        exact = (i + 0.5 * (a - c) / (a - 2 * b + c)) * self.RATE / self.FFT
        pitch = 12 * np.log2(exact / 440) + 9  # semitones above C
        bins = np.round(pitch * self.BINS / 12).astype(int) % self.BINS
        heard = np.bincount(bins, b - around[i], self.BINS)
        self.notes = self.notes * 0.988 + heard / heard.sum()  # remembers about 30 s

    def guess(self):
        step = self.BINS // 12
        turn = np.exp(2j * np.pi * np.arange(self.BINS) / step)
        tune = np.angle(self.notes @ turn) / (2 * np.pi)  # semitones off standard pitch
        note = np.round(np.arange(self.BINS) / step - tune).astype(int) % 12
        chroma = np.bincount(note, self.notes, 12)
        scores = np.array([[np.corrcoef(np.roll(shape, n), chroma)[0, 1] for n in range(12)]
                           for shape in (MAJOR, MINOR)])
        minor, tonic = np.unravel_index(scores.argmax(), scores.shape)
        best, second = np.sort(scores.ravel())[[-1, -2]]
        if best < 0.6 or best - second < 0.02:
            return None
        return int(tonic), bool(minor), round(float(tune) * 100)

    def settle(self, guess):
        self.recent = (self.recent + [guess])[-4:]
        same = [g for g in self.recent if g and guess and g[:2] == guess[:2]]
        if len(same) >= 3:
            self.key = guess
        elif len(self.recent) == 4 and not (self.key and any(
                g and g[:2] == self.key[:2] for g in self.recent)):
            self.key = None


def shift_key(key, rate):
    """The key as heard when the song plays `rate` times as fast."""
    cents = key[2] + 1200 * float(np.log2(rate))
    notes = round(cents / 100)
    return (key[0] + notes) % 12, key[1], round(cents - 100 * notes)


def key_name(key):
    return f"{NOTES[key[0]]} {'min' if key[1] else 'maj'}"


def keys_fit(a, b):
    """Whether two songs share enough notes, at the pitch they are really heard."""
    gap = (a[0] - b[0]) * 100 + a[2] - b[2]
    if a[1] == b[1]:
        good = (0, 500, 700)       # same key, or one step round the circle of fifths
    else:
        good = (900,) if a[1] else (300,)  # relative keys, such as A minor and C major
    return any(abs((gap - g + 600) % 1200 - 600) <= 30 for g in good)


class Wave:
    """The last 15 s as a picture: loudness and bass for every 10 ms."""
    SPAN = 1500

    def __init__(self):
        self.full, self.bass, self.count = np.zeros(self.SPAN, "f4"), np.zeros(self.SPAN, "f4"), 0

    def feed(self, frames):
        mono = frames.mean(axis=1)
        at = self.count % self.SPAN
        self.full[at] = np.abs(mono).max()
        low = np.abs(np.fft.rfft(mono)[:2]) * 2 / len(mono)  # below about 150 Hz
        self.bass[at] = min(float(low[1] + low[0] / 2), self.full[at])
        self.count += 1

    def bars(self, number, each=3):
        """(loudness, bass) for the last `number` bars, newest last, scaled to 0..1."""
        end = self.count // each * each  # whole bars only, or they would flicker
        at = np.arange(end - number * each, end) % self.SPAN
        full, bass = (a[at].reshape(number, each).max(axis=1) for a in (self.full, self.bass))
        top = max(float(full.max()), 0.02)
        return full / top, bass / top


class SideEnd:
    """Notices that a record has finished, despite crackle and the click of the last groove."""
    WINDOW, DROP, HEARD = 800, 22.0, 20.0  # blocks, dB, seconds

    def __init__(self):
        self.ended = False
        self.reset()

    def reset(self):
        self.blocks = np.full(self.WINDOW, -120.0)
        self.count, self.music, self.heard = 0, None, 0.0

    def feed(self, frames):
        self.blocks[self.count % self.WINDOW] = 10 * np.log10(float(np.mean(frames ** 2)) + 1e-12)
        self.count += 1
        if self.count % 50 or self.count < self.WINDOW:
            return
        level = float(np.percentile(self.blocks, 85))  # ignores short clicks
        if self.music is None or level > self.music:
            if level > -50:
                self.music = level
        elif level > self.music - 12:
            self.music -= 0.05  # follow quieter songs slowly
        if self.music is None:
            return
        if level > self.music - 15:
            self.heard += 0.5
        elif level < self.music - self.DROP and self.heard >= self.HEARD:
            self.ended = True
            self.music, self.heard = None, 0.0
