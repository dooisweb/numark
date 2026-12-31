"""Record the turntable, untouched by volume or tone, to a lossless FLAC file."""
import os
import shutil
import subprocess
import time

from gi.repository import GLib

import audio

MIN_FREE = 1_000_000_000  # bytes; an hour takes roughly 0.4 GB


def folder():
    music = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_MUSIC) \
        or os.path.expanduser("~/Music")
    return os.path.join(music, "Turntable")


class Recorder:
    def __init__(self, source):
        """Start recording. Raises OSError with a readable message if it cannot."""
        os.makedirs(folder(), exist_ok=True)
        if shutil.disk_usage(folder()).free < MIN_FREE:
            raise OSError("not enough disk space to record")
        self.path = os.path.join(folder(), time.strftime("turntable %Y-%m-%d %H-%M-%S.flac"))
        # dont-reconnect: unplugging ends the recording instead of switching to the mic.
        self.capture = audio._spawn(
            ["parec", "-d", source, "--raw", "--format=s16le", "--rate=%d" % audio.RATE,
             # Without this, up to 2 s still in the buffer is lost when stopping.
             "--channels=2", "--latency-msec=60", "--client-name=turntable-record",
             "--property=node.dont-reconnect=true"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            # Not tied to this app: if it crashes, ffmpeg still finishes the file.
            self.encoder = subprocess.Popen(
                ["ffmpeg", "-v", "error", "-n", "-f", "s16le", "-ar", str(audio.RATE), "-ac", "2",
                 "-i", "pipe:0", "-c:a", "flac", self.path],
                stdin=self.capture.stdout, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            audio.stop(self.capture)
            raise OSError("ffmpeg is needed to record") from None
        self.capture.stdout.close()
        self.started = time.monotonic()

    def seconds(self):
        return time.monotonic() - self.started

    def alive(self):
        return self.capture.poll() is None and self.encoder.poll() is None

    def finish(self):
        """Close the file properly. Returns True if it was saved."""
        audio.stop(self.capture)
        try:
            self.encoder.wait(10)
        except subprocess.TimeoutExpired:
            return False  # still writing in the background
        return self.encoder.returncode == 0 and os.path.getsize(self.path) > 0


MARK = " speed fixed "


def recordings(skip=None):
    """Original recordings, newest first."""
    try:
        names = sorted((n for n in os.listdir(folder()) if n.startswith("turntable ")
                        and n.endswith(".flac") and MARK not in n), reverse=True)
    except FileNotFoundError:
        return []
    return [p for n in names if (p := os.path.join(folder(), n)) != skip]


class SpeedFix:
    """Write a copy with pitch and tempo corrected; the original is never touched."""

    def __init__(self, source, error):
        """error: how far off the platter ran, in percent (negative = slow)."""
        self.path = f"{source.removesuffix('.flac')}{MARK}{-error:+.1f}%.flac"
        if os.path.exists(self.path):
            raise OSError("this recording already has a corrected copy")
        if shutil.disk_usage(folder()).free < MIN_FREE:
            raise OSError("not enough disk space to correct the speed")
        self.partial = self.path + ".part"
        # Played at the true speed, then resampled. 1 dB lower, because resampling
        # can push peaks that were at full scale slightly over it.
        rate = round(audio.RATE / (1 + error / 100))
        chain = f"asetrate={rate},aresample={audio.RATE}:resampler=soxr:precision=28,volume=-1dB"
        try:
            self.proc = audio._spawn(
                ["nice", "ffmpeg", "-v", "error", "-nostdin", "-y", "-i", source, "-af", chain,
                 "-c:a", "flac", "-sample_fmt", "s32", "-f", "flac", self.partial],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            raise OSError("ffmpeg is needed to correct the speed") from None

    def running(self):
        return self.proc.poll() is None

    def finish(self):
        """Put the finished copy in place. Returns True if it worked."""
        if self.proc.wait() == 0:
            os.rename(self.partial, self.path)
            return True
        self.cancel()
        return False

    def cancel(self):
        audio.stop(self.proc)
        try:
            os.unlink(self.partial)
        except FileNotFoundError:
            pass
