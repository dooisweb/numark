"""Channel strips: bass, mid, treble and volume, run by PipeWire's filter-chain."""
import functools
import math
import os
import re
import subprocess
import tempfile

import audio

BANDS = {"bass": "bq_lowshelf", "mid": "bq_peaking", "treble": "bq_highshelf"}


RANGE_DB = 12
PREFIX = "turntable-mix"
SPOTIFY_SINK = PREFIX + "-spotify"
FILE = "turntable-file"  # the name our file player plays under
LEFT_SINK = PREFIX + "-left"  # for another app, a file or a carried loop

TEMPLATE = """
context.properties = {{ log.level = 0 }}
context.spa-libs = {{
  audio.convert.* = audioconvert/libspa-audioconvert
  support.* = support/libspa-support
}}
context.modules = [
  {{ name = libpipewire-module-rt flags = [ ifexists nofail ] }}
  {{ name = libpipewire-module-protocol-native }}
  {{ name = libpipewire-module-client-node }}
  {{ name = libpipewire-module-adapter }}
  {{ name = libpipewire-module-filter-chain
    args = {{
      node.description = "{label}"
      audio.rate = {rate}
      audio.channels = 2
      audio.position = [ FL FR ]
      filter.graph = {{
        nodes = [ {nodes} ]
        links = [ {links} ]
        inputs = [ "{first}_l:In" "{first}_r:In" ]
        outputs = [ {outputs} ]
      }}
      capture.props = {{ {capture} }}
      playback.props = {{ {playback} }}
    }}
  }}
]
"""

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGINS = {name: os.path.join(HERE, name + ".so") for name in ("limiter", "looper", "fx")}


@functools.cache
def build_plugins():
    """Compile the plugins when missing or outdated. Returns whether they can be used."""
    header = os.path.join(HERE, "ladspa_min.h")
    try:
        for name, library in PLUGINS.items():
            source = os.path.join(HERE, name + ".c")
            newest = max(os.path.getmtime(source), os.path.getmtime(header))
            if not os.path.exists(library) or os.path.getmtime(library) < newest:
                subprocess.run(["cc", "-O2", "-shared", "-fPIC", source, "-o", library, "-lm"],
                               check=True, capture_output=True, timeout=30)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


class Voice:
    """What a channel does to its source, besides the user's own settings.

    freq: where the tone knobs act (Hz).
    shape: fixed filters before the knobs, as (type, Hz, Q, dB).
    loudness: always level to this many LUFS, with a limiter catching the peaks. None = only
    while normalize is on; otherwise the channel is lowered by its largest boost to avoid
    distortion.
    """

    def __init__(self, bass, mid, treble, shape=(), loudness=None):
        self.freq = {"bass": bass, "mid": mid, "treble": treble}
        self.shape, self.loudness = shape, loudness


FULL_RANGE = Voice(100.0, 1000.0, 8000.0)
# Measured on the PT01: thin below 500 Hz, and records differ by 10 dB while
# Spotify stays near -14 LUFS. The shelf adds body and the high-pass keeps motor rumble from being raised with it.
TURNTABLE = Voice(200.0, 1200.0, 3500.0, loudness=-13.5,
                  shape=(("bq_highpass", 35.0, 0.7, 0.0), ("bq_lowshelf", 400.0, 0.6, 6.0)))
CEILING_DB = -1.0
LOUDNESS = TURNTABLE.loudness  # what normalize brings every source to


CUT = 0.06  # part of the crossfader's travel, at each end, that a sharp curve uses


def crossfade(position, sharp=False):
    """Position 0..1 -> (left gain, right gain) with constant total loudness.

    sharp: both sources stay up until close to an end, for quick cuts.
    """
    if sharp:
        position = 0.5 * min(position / CUT, 1) + 0.5 * max((position - 1) / CUT + 1, 0)
    turn = position * math.pi / 2
    return math.cos(turn), math.sin(turn)


class Settings:
    """Volume 0..1 (same curve as the system volume) and three gains in dB."""
    SAVED = ("volume", "bass", "mid", "treble")
    fade = 1.0      # from the crossfader
    enabled = True
    # Effects start neutral every time; they are not saved.
    filter = 0.0    # -1 removes highs, +1 removes lows
    low_end = 1.0   # 0 hands the bass to the other channel
    echo = 0.0      # 1 while the echo pad is held
    delay = 0.45    # seconds between repeats
    wave = 0.0      # 1 while the filter moves with the beat
    period = 2.0    # seconds for the filter to close and open again
    space = 0.0     # reverb amount
    decay = 2.0     # reverb length in seconds
    normal = False  # bring this source to the common loudness
    song = 0        # changes with every song, so its loudness is measured afresh
    isolator = False  # knobs below zero fade their band out completely
    deck = None     # deck.Deck, for loops and pads

    def __init__(self, volume=1.0, voice=FULL_RANGE):
        self.voice = voice
        self.volume, self.bass, self.mid, self.treble = volume, 0.0, 0.0, 0.0

    def levelled(self):
        return (self.normal or self.voice.loudness is not None) and build_plugins()

    def controls(self):
        # Without a limiter, boosting lowers the whole channel by the same amount, so
        # the equalizer does not push loud music into distortion.
        limited = self.levelled()
        boost = 0.0 if limited else max(0.0, self.bass, self.mid, self.treble)
        gain = self.volume ** 3 * 10 ** (-boost / 20) * self.fade * self.enabled
        tone = {band: getattr(self, band) for band in BANDS}
        left = dict.fromkeys(BANDS, 1.0)  # how much of each band the isolator lets through
        if self.isolator and build_plugins():
            left = {band: min(1.0, 1 + db / RANGE_DB) for band, db in tone.items()}
            tone = {band: max(0.0, db) for band, db in tone.items()}
        values = {f"{band}_{side}:Gain": tone[band] for side in "lr" for band in BANDS}
        if build_plugins():
            fixed = self.voice.loudness is not None
            values.update({"limiter:Target": self.voice.loudness if fixed else LOUDNESS,
                           "limiter:Ceiling": CEILING_DB if limited else 0.0,
                           # Records follow quickly; finished songs keep their quiet parts quiet.
                           "limiter:Hold": 5.0 if fixed else 20.0,
                           "limiter:Song": float(self.song), "limiter:On": float(limited)})
            values.update({"fx:Volume": gain, "fx:Filter": self.filter, "fx:Bass": self.low_end,
                           "fx:Echo": self.echo, "fx:Time": self.delay,
                           "fx:Wave": self.wave, "fx:Period": self.period,
                           "fx:Space": self.space, "fx:Decay": self.decay,
                           "fx:Low": left["bass"], "fx:Mid": left["mid"],
                           "fx:High": left["treble"]})
        else:
            values.update({"vol_l:Gain 1": gain, "vol_r:Gain 1": gain})
        return values


def _ladspa(name, controls):
    listed = " ".join(f'"{key}" = {value:.5f}' for key, value in controls.items())
    return (f'{{ type = ladspa name = {name} plugin = "{PLUGINS[name]}" label = {name} '
            f'control = {{ {listed} }} }}')


def _graph(settings):
    """Return (nodes, links, first node, outputs): shape, tone knobs, limiter, fx."""
    values, voice, native = settings.controls(), settings.voice, build_plugins()
    stages = [(f"shape{i}", *stage) for i, stage in enumerate(voice.shape)]
    stages += [(band, label, voice.freq[band], 0.7, values[f"{band}_l:Gain"])
               for band, label in BANDS.items()]
    chain = []
    if native:
        chain.append(("limiter", {k[8:]: v for k, v in values.items()
                                  if k.startswith("limiter:")}))
    if native and settings.deck:
        chain.append(("looper", {}))
    if native:
        chain.append(("fx", {k[3:]: v for k, v in values.items() if k.startswith("fx:")}))
    nodes, links, outputs = [_ladspa(*plugin) for plugin in chain], [], []
    for side in "lr":
        out = None
        for name, label, freq, q, gain in stages:
            nodes.append('{ type = builtin name = %s_%s label = %s control = '
                         '{ "Freq" = %.1f "Q" = %.2f "Gain" = %.3f } }'
                         % (name, side, label, freq, q, gain))
            if out:
                links.append(f'{{ output = "{out}" input = "{name}_{side}:In" }}')
            out = f"{name}_{side}:Out"
        for name, _ in chain:
            links.append(f'{{ output = "{out}" input = "{name}:In {side.upper()}" }}')
            out = f"{name}:Out {side.upper()}"
        if not native:
            nodes.append('{ type = builtin name = vol_%s label = mixer control = '
                         '{ "Gain 1" = %.6f } }' % (side, values[f"vol_{side}:Gain 1"]))
            links.append(f'{{ output = "{out}" input = "vol_{side}:In 1" }}')
            out = f"vol_{side}:Out"
        outputs.append(f'"{out}"')
    return " ".join(nodes), " ".join(links), stages[0][0], " ".join(outputs)


class Strip:
    def __init__(self, name, label, capture, playback, settings):
        self.node = name
        nodes, links, first, outputs = _graph(settings)
        common = "node.latency = 2048/%d resample.quality = 10 " % audio.RATE
        text = TEMPLATE.format(label=label, rate=audio.RATE, nodes=nodes, links=links, first=first, outputs=outputs,
                               capture=f'node.name = "{name}" ' + common + capture,
                               playback=f'node.name = "{name}-out" ' + common + playback)
        fd, self.path = tempfile.mkstemp(".conf", PREFIX + "-", os.environ.get("XDG_RUNTIME_DIR"))
        with os.fdopen(fd, "w") as f:
            f.write(text)
        env = dict(os.environ, TURNTABLE_DECK=settings.deck.path) if settings.deck else None
        self.proc = audio._spawn(["pipewire", "-c", self.path], env=env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def alive(self):
        return self.proc.poll() is None

    def apply(self, settings):
        """Change tone and volume while playing. Returns False if PipeWire refused."""
        params = " ".join(f'"{k}" {v:.6f}' for k, v in settings.controls().items())
        r = subprocess.run(["pw-cli", "set-param", self.node, "Props", "{ params = [ %s ] }" % params],
                           capture_output=True, text=True, timeout=5)
        return r.returncode == 0 and "rror" not in r.stdout + r.stderr

    def close(self):
        audio.stop(self.proc)
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass


def turntable_strip(source, sink, settings):
    subprocess.run(["pactl", "set-source-volume", source, "100%"], timeout=5)
    # dont-reconnect: never fall back to the laptop mic or speakers.
    return Strip(PREFIX + "-turntable", "Turntable",
                 f'target.object = "{source}" node.dont-reconnect = true',
                 f'target.object = "{sink}" node.dont-reconnect = true media.role = Music', settings)


def virtual_strip(name, label, sink, settings):
    """A virtual output that apps play into."""
    return Strip(name, f"{label} (Turntable mixer)",
                 "media.class = Audio/Sink priority.session = 1 priority.driver = 1",
                 f'target.object = "{sink}" media.role = Music', settings)


SPOTIFY = re.compile(r"spotify", re.I)


def app_streams(wanted):
    """[(index, sink index, playing, app name)] of other programs' streams.

    wanted: an app name, or a pattern to look for in everything that identifies a stream.
    """
    found = []
    for s in audio._pactl("sink-inputs"):
        p = s.get("properties", {})
        name = p.get("application.name") or p.get("node.name", "")
        if p.get("node.name", "").startswith(PREFIX) or name.startswith("turntable-"):
            continue
        ident = " ".join(p.get(k, "") for k in ("application.name", "application.process.binary",
                                                "application.id", "node.name",
                                                "pipewire.access.portal.app_id"))
        if name == wanted if isinstance(wanted, str) else wanted.search(ident):
            found.append((s["index"], s["sink"], not s["corked"], name))
    return found


def stream_nodes(wanted):
    """PipeWire's ids of an app's streams, or of our own file player's (FILE)."""
    if wanted == FILE:
        return {s["properties"]["object.id"] for s in audio._pactl("sink-inputs")
                if s.get("properties", {}).get("application.name") == FILE}
    index = {i for i, *_ in app_streams(wanted)}
    return {s["properties"]["object.id"] for s in audio._pactl("sink-inputs")
            if s["index"] in index and "object.id" in s.get("properties", {})}


def set_speed(node, rate, first=False):
    """Make an app's stream play faster or slower, pitch included. 1 = normal.

    PipeWire simply asks the app for its sound sooner or later. first: naming a resampler
    quality (the default one) makes streams that needed no resampling so far respond.
    """
    extra = ' params = [ "resample.quality" 4 ]' if first else ""
    for props in ([f"{{ rate: 1.0{extra} }}"] if first else []) + [f"{{ rate: {rate:.6f} }}"]:
        subprocess.run(["pw-cli", "set-param", node, "Props", props],
                       capture_output=True, timeout=5)


def other_apps():
    """Names of the apps with sound that could play on the left channel."""
    spotify = {index for index, *_ in app_streams(SPOTIFY)}
    return sorted({name for index, _, _, name in app_streams(re.compile(""))
                   if name and index not in spotify and not name.startswith("speech-dispatcher")})


def route(strip, wanted, sink):
    """Send an app (or None) through a virtual strip, and the strip to `sink`.

    Returns (playing, settled). Not settled: something had to be moved, and a move can
    get lost on a busy computer, so look again shortly.
    """
    settled = True
    sinks = {s["index"]: s["name"] for s in audio._pactl("sinks")}
    if strip not in sinks.values():
        return False, False
    for s in audio._pactl("sink-inputs"):
        if (s.get("properties", {}).get("node.name") == strip + "-out"
                and sinks.get(s["sink"]) != sink):
            move_stream(s["index"], sink)
            settled = False
    streams = app_streams(wanted) if wanted else []
    for index, current, *_ in streams:
        if sinks.get(current) != strip:
            move_stream(index, strip)
            settled = False
    return any(playing for _, _, playing, _ in streams), settled


def release(wanted):
    """Give an app its normal output back."""
    for index, *_ in app_streams(wanted):
        move_stream(index, "@DEFAULT_SINK@")


def move_stream(index, sink):
    return subprocess.run(["pactl", "move-sink-input", str(index), sink],
                          capture_output=True, timeout=5).returncode == 0
