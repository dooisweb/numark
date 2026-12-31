"""Remote control and current song of the Spotify app on this computer, over MPRIS (D-Bus)."""
import threading
import urllib.parse
import urllib.request

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, Gio, GLib  # noqa: E402

NAME = "org.mpris.MediaPlayer2.spotify"
PATH = "/org/mpris/MediaPlayer2"
PLAYER = "org.mpris.MediaPlayer2.Player"
PROPS = "org.freedesktop.DBus.Properties"


def fetch_cover(url):
    """Download a cover from Spotify's own image servers only."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "https" or not host.endswith((".scdn.co", ".spotifycdn.com")):
        return None
    with urllib.request.urlopen(url, timeout=6) as reply:
        data = reply.read(3_000_000)
    loader = GdkPixbuf.PixbufLoader()
    loader.write(data)
    loader.close()
    return loader.get_pixbuf()


class Remote:
    """state: "closed", "blocked" (security policy) or "ready". Calls changed() on updates."""

    def __init__(self, changed):
        self.changed = changed
        self.state, self.playing = "closed", False
        self.title = self.artist = self.track = ""
        self.length = self.position = 0.0  # seconds
        self.cover, self.cover_url = None, ""
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.signal = self.bus.signal_subscribe(
            NAME, PROPS, "PropertiesChanged", PATH, PLAYER, Gio.DBusSignalFlags.NONE,
            lambda *_: self.read())
        self.watch = Gio.bus_watch_name_on_connection(
            self.bus, NAME, Gio.BusNameWatcherFlags.NONE,
            lambda *_: self.read(), lambda *_: self.gone())

    def close(self):
        self.bus.signal_unsubscribe(self.signal)
        Gio.bus_unwatch_name(self.watch)
        self.changed = lambda: None

    def gone(self):
        self.state, self.playing, self.title, self.artist = "closed", False, "", ""
        self.cover, self.cover_url = None, ""
        self.changed()

    def call(self, interface, method, args=None, done=None):
        def finish(bus, result):
            try:
                reply = bus.call_finish(result)
            except GLib.Error as err:
                if err.matches(Gio.dbus_error_quark(), Gio.DBusError.ACCESS_DENIED):
                    self.state = "blocked"
                    self.changed()
                return
            if done:
                done(reply.unpack())

        self.bus.call(NAME, PATH, interface, method, args, None,
                      Gio.DBusCallFlags.NO_AUTO_START, 3000, None, finish)

    def play_pause(self, *_):
        self.call(PLAYER, "PlayPause")

    def next(self, *_):
        self.call(PLAYER, "Next")

    def back(self, *_):
        self.call(PLAYER, "Previous")

    def read(self):
        self.call(PROPS, "GetAll", GLib.Variant("(s)", (PLAYER,)), self.on_props)

    def read_position(self):
        if self.state == "ready" and self.playing:
            self.call(PROPS, "Get", GLib.Variant("(ss)", (PLAYER, "Position")), self.on_position)

    def on_position(self, reply):
        self.position = max(0.0, float(reply[0] or 0) / 1e6)

    def on_props(self, reply):
        props = reply[0]
        meta = props.get("Metadata") or {}
        self.state = "ready"
        self.playing = props.get("PlaybackStatus") == "Playing"
        self.title = str(meta.get("xesam:title") or "")
        self.artist = ", ".join(str(a) for a in meta.get("xesam:artist") or [])
        self.length = float(meta.get("mpris:length") or 0) / 1e6
        self.position = float(props.get("Position") or 0) / 1e6
        url = str(meta.get("mpris:artUrl") or "")
        if url != self.cover_url:
            self.cover, self.cover_url = None, url
            if url:
                threading.Thread(target=self.load_cover, args=(url,), daemon=True).start()
        self.changed()

    def load_cover(self, url):
        try:
            cover = fetch_cover(url)
        except (OSError, ValueError, GLib.Error):
            cover = None
        GLib.idle_add(self.on_cover, url, cover)

    def on_cover(self, url, cover):
        if url == self.cover_url:  # the song may have changed meanwhile
            self.cover = cover
            self.changed()
        return False
