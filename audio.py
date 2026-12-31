"""Device discovery and routing. Audio stays inside PipeWire, never in Python."""
import json
import re
import subprocess

TURNTABLE = re.compile(r"PCM29\d\d|USB[ _]AUDIO[ _]CODEC|numark|turntable", re.I)
RATE = 48000


def _pactl(kind):
    out = subprocess.run(["pactl", "-f", "json", "list", kind],
                         capture_output=True, text=True, timeout=5, check=True).stdout
    return json.loads(out or "[]")


def output_label(raw):
    """Name the socket in use when a device has several, e.g. headphones or speaker."""
    label = raw.get("description") or raw["name"]
    ports = raw.get("ports") or []
    active = next((p for p in ports if p["name"] == raw.get("active_port")), None)
    if len(ports) < 2 or not active:
        return label
    socket = active["name"].replace("[Out] ", "")
    return {"Headphones": "Headphone jack", "Speaker": "Laptop speakers"}.get(
        socket, f"{socket} ({label})")


def _device(raw):
    p = raw.get("properties", {})
    return {
        "name": raw["name"],
        "label": output_label(raw),
        "bus": p.get("device.bus", ""),
        "monitor": p.get("device.class") == "monitor" or raw["name"].endswith(".monitor"),
        "bluetooth": raw["name"].startswith("bluez") or p.get("device.api") == "bluez5",
        "priority": int(p.get("priority.session", 0)),
        "ident": " ".join([raw["name"], raw.get("description") or "",
                           p.get("alsa.card_name", ""), p.get("node.description", "")]),
    }


def is_turntable(dev):
    return dev["bus"] == "usb" and not dev["monitor"] and bool(TURNTABLE.search(dev["ident"]))


def list_devices():
    """Return (turntable or None, outputs, default output name)."""
    sources = [_device(s) for s in _pactl("sources")]
    sinks = [_device(s) for s in _pactl("sinks")]
    default = subprocess.run(["pactl", "get-default-sink"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    turntable = next((s for s in sources if is_turntable(s)), None)
    # The turntable's USB chip also announces an output. Playing there is silent.
    outputs = [s for s in sinks if not is_turntable(s) and not s["name"].startswith("turntable-mix")]
    return turntable, outputs, default


def pick_output(outputs, default):
    """Bluetooth first, then the system default, then the highest priority."""
    if not outputs:
        return None
    return max(outputs, key=lambda d: (d["bluetooth"], d["name"] == default, d["priority"]))


def _spawn(cmd, **kw):
    # pdeathsig: no orphan keeps playing if the app crashes.
    return subprocess.Popen(["setpriv", "--pdeathsig", "TERM", *cmd], **kw)


def start_tap(source):
    """Raw float32 stereo on stdout, used only for metering."""
    return _spawn(["parec", "-d", source, "--raw", "--format=float32le", "--rate=%d" % RATE,
                   "--channels=2", "--latency-msec=20", "--client-name=turntable-meter",
                   "--property=node.dont-reconnect=true"],
                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


def stop(proc):
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
