"""Plays a music file into a channel."""
import os
import subprocess
import time

import audio
import mixer


class FilePlayer:
    def __init__(self, path):
        """Raises OSError with a readable message if the file holds no sound."""
        self.path, self.name = path, os.path.splitext(os.path.basename(path))[0]
        try:
            found = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                 "stream=codec_type:format=duration", "-of", "default=nw=1:nk=1", "file:" + path],
                capture_output=True, text=True, timeout=10).stdout.split()
        except (OSError, subprocess.SubprocessError):
            raise OSError("ffmpeg is needed to play files") from None
        if "audio" not in found:
            raise OSError("this file cannot be played")
        try:
            self.length = float(found[-1])
        except ValueError:
            self.length = 0.0
        self.decoder = self.output = None
        self.start, self.began = 0.0, 0.0
        self.speed = 1.0  # set by beat sync
        self.wanted = True  # playing, or about to once its channel is ready

    def play(self, sink):
        self.stop()
        self.wanted = True
        self.decoder = audio._spawn(
            ["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{self.start:.3f}", "-i",
             "file:" + self.path, "-map", "0:a:0", "-f", "f32le", "-ar", str(audio.RATE),
             "-ac", "2", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.output = audio._spawn(
            ["pacat", "--playback", "--raw", "--format=float32le", f"--rate={audio.RATE}",
             "--channels=2", f"--device={sink}", "--latency-msec=100",
             f"--client-name={mixer.FILE}", "--property=node.dont-reconnect=true"],
            stdin=self.decoder.stdout, stderr=subprocess.DEVNULL)
        self.decoder.stdout.close()
        self.began = time.monotonic()

    def playing(self):
        return self.output is not None and self.output.poll() is None

    def position(self):
        if not self.output:
            return self.start
        now = max(self.start, self.start + (time.monotonic() - self.began - 0.2) * self.speed)
        return min(now, self.length) if self.length else now

    def set_speed(self, speed):
        """Keep the clock right when the speed changes."""
        if speed != self.speed:
            if self.output and time.monotonic() - self.began > 0.2:
                self.start, self.began = self.position(), time.monotonic() - 0.2
            self.speed = speed

    def ended(self):
        """True once, when the file has played to its end."""
        if self.output is None or self.output.poll() is None:
            return False
        self.stop()
        self.start = 0.0
        return True

    def pause(self):
        at = self.position()
        self.stop()
        self.start = at

    def stop(self):
        audio.stop(self.output)
        audio.stop(self.decoder)
        self.output = self.decoder = None
        self.wanted = False
