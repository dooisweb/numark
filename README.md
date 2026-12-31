# Turntable mixer

Mix a USB turntable with Spotify, another app or your own music files on Linux. Made for a touchscreen, and built around the Numark PT01 USB.

![The mixer: VU meters, waveforms, tone knobs, volume faders and crossfader](images/mixer.png)

- **Mix:** tone knobs, volume and crossfader for two channels, played over Bluetooth, headphones or speakers
- **Match:** beat sync and equal loudness between songs
- **See:** VU meters, waveforms, BPM and musical key
- **Play:** loops, samples, filter, echo, reverb and bass swap
- **Record:** the turntable as lossless FLAC, with a speed check and correction
- **Automix:** fades to Spotify when a record side ends

[The manual](MANUAL.md) explains every control.

## What you need

- **Linux with PipeWire** as its sound system. Developed on Ubuntu 24.04; see [Tested on](#tested-on).
- **A USB turntable** that Linux sees as a sound input. Without one you can still mix Spotify with another app or a file.
- **A screen with room for a window of about 880 x 1020 pixels.**
- **Spotify's desktop app**, if you want Spotify. The web player works as "another app" on the left channel.

## Install

These steps are for Ubuntu 24.04 and 26.04.

1. Install the packages it uses:

   ```bash
   sudo apt install git gcc libc6-dev ffmpeg pipewire pipewire-pulse wireplumber pulseaudio-utils python3-gi python3-gi-cairo python3-numpy gir1.2-gtk-4.0
   ```

2. Download the mixer:

   ```bash
   git clone https://github.com/dooisweb/numark.git
   cd numark
   ```

3. Start it:

   ```bash
   /usr/bin/python3 app.py
   ```

   The first start takes a moment, because it compiles three small audio plugins.

4. Optional: add "Turntable mixer" to your app menu. Run this again if you move the folder.

   ```bash
   ./extras/install-launcher.sh
   ```

## First use

1. Plug in the turntable's USB cable. The mixer should say "turntable connected".
2. Press **on** in the turntable channel and play a record.
3. Press **output** to choose where the sound goes.
4. Play a song in Spotify. It joins the right channel by itself.

Closing the mixer gives Spotify its normal output back.

## If something doesn't work

**"turntable not found"**
Run `pactl list short sources` with the turntable plugged in. If it isn't listed, try another cable or USB port. If it is listed, your model has a name the mixer doesn't know: add part of that name to `TURNTABLE` near the top of `audio.py`.

**The turntable became the computer's microphone or speaker**
On systems with WirePlumber 0.4, such as Ubuntu 24.04, this rule prevents it for turntables with the same USB chip as the PT01. Restarting WirePlumber briefly interrupts all sound:

```bash
mkdir -p ~/.config/wireplumber/main.lua.d
cp extras/51-turntable-not-default.lua ~/.config/wireplumber/main.lua.d/
systemctl --user restart wireplumber
```

WirePlumber 0.5 and newer don't read this kind of file.

**The Spotify keys don't work**
Start the mixer from the app menu instead of from inside another program. Spotify's snap version refuses remote control from some programs.

**The effects, loops or levelling are missing**
The plugins could not be compiled. Check that `gcc` and `libc6-dev` are installed, then start the mixer again.

## Update or remove

Update, from the `numark` folder:

```bash
git pull
```

To remove it, delete the `numark` folder and these files:

- `~/.local/share/applications/turntable-mixer.desktop`: the app menu entry
- `~/.config/turntable-mixer.json`: your settings
- `~/.config/wireplumber/main.lua.d/51-turntable-not-default.lua`: the optional rule

Your recordings stay in `Music/Turntable`.

## Privacy

The mixer has no account and no tracking. Its only internet use is downloading the cover of the current song from Spotify's image servers.

## Tested on

| System | What was tested |
|---|---|
| Ubuntu 24.04, PipeWire 1.0.5 | Developed and used with a Numark PT01 USB and Spotify's snap; clean install with a simulated turntable |
| Ubuntu 26.04, PipeWire 1.6.2 | Clean install with a simulated turntable only |

Other distributions with PipeWire, GTK 4.10 or newer and Python 3 may work, but nobody has tried them yet.

## Contributing

Bug reports and pull requests are welcome. For a bug, include your Linux version, your turntable model and any message in the terminal. Run the tests before a pull request:

```bash
/usr/bin/python3 -m unittest
```

`app.py` is the window, `mixer.py` the audio routing, `sync.py` the beat sync, `widgets.py` the knobs and display, and the `.c` files the audio plugins.

## License

Copyright (C) 2026 david (dooisweb). Licensed under the GNU General Public License, version 3: see [LICENSE](LICENSE). It comes without any warranty.

This is an independent project, not made or endorsed by Numark or Spotify.
