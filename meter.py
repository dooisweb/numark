"""VU meter: average-responding, 99% of a step in 300 ms, plus a clip detector."""
import math

import numpy as np

REFERENCE_DBFS = -18.0          # a sine at this RMS level reads 0 VU
TAU = 0.300 / math.log(100)     # one-pole time constant giving 99% in 300 ms
SINE_FORM = math.pi / (2 * math.sqrt(2))  # rectified average -> RMS of a sine
CLIP = 32766 / 32768
CLIP_RUN = 3                    # consecutive full-scale samples


class VUMeter:
    def __init__(self, rate=48000):
        self.rate = rate
        self.level = np.zeros(2)
        self.clipped = [False, False]

    def feed(self, frames):
        """frames: float array (n, 2), best in blocks of about 10 ms."""
        if not len(frames):
            return
        mag = np.abs(frames)
        k = 1 - math.exp(-len(frames) / self.rate / TAU)
        self.level += (mag.mean(axis=0) * SINE_FORM - self.level) * k
        for ch in (0, 1):
            full = np.concatenate(([0], (mag[:, ch] >= CLIP).astype(int), [0]))
            edges = np.flatnonzero(np.diff(full))
            if len(edges) and (edges[1::2] - edges[::2]).max() >= CLIP_RUN:
                self.clipped[ch] = True

    def vu(self):
        return [20 * math.log10(max(v, 1e-9)) - REFERENCE_DBFS for v in self.level]


def deflection(vu):
    """Needle position 0..1. A real VU scale is linear in voltage, +3 VU at the right."""
    return min(max(10 ** ((vu - 3) / 20), 0.0), 1.04)
