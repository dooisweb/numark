# Manual

What every control does. For installing, see the [README](README.md).

Drag anywhere on a knob or fader, with several fingers at once if you like. The value shows in the black display. A mouse, its wheel and the arrow keys work too. Close with the close key or Ctrl+Q.

- **on:** turns a channel on or off. The meters show the turntable's input even when it is off.
- **Knobs:** drag up or down; double-tap for 0 dB. **flat** sets all three to 0.
- **Crossfader:** in the middle both play equally. Double-tap to centre. **only turntable / only spotify** glides to one side; press again for both.
- **output:** choose where to play. **meter mix:** show the final mix instead of the turntable input. Tap the display to clear a clip light.
- **sync:** matches the tempo of one source to the other and moves its beats into place, usually within 20 seconds after both BPMs are known. Speed and pitch change together, like the pitch fader of a turntable.
  - A record cannot be changed from here, so Spotify, the app or the file follows it. The same goes for a carried loop. Between two digital sources, the one you hear least when you press the key follows; after a complete fade, the silent one follows.
  - Works up to 8% apart, or at half or double the tempo. Otherwise the message line says "no sync".
  - It cannot know which beat is the first of a bar. If it locks between the beats, press again to move half a beat ("sync +½"); a third press switches it off.
  - The message line shows "syncing", then "in sync" with the speed change. A new Spotify song starts at normal speed until its BPM is known. Closing the app restores the normal speed. Off each time the app opens.
- **normalize:** brings every source to about the same loudness (-13.5 LUFS), measured before the volume faders, so equal faders sound equally loud. Within a song the level changes slowly, so quiet parts stay quieter. Off: only the turntable is levelled. Saved.
- **Spotify** joins by itself when it plays on this computer. Closing the app gives it back its normal output.
- **BPM:** shown for each source after about 11 seconds of music with a clear beat, always between 70 and 140. Tap a number to double it.
- **source:** what the left channel plays: the turntable, another app that is playing (such as a browser), one of your recordings or any music file. Other sources get the neutral sound Spotify has, and their own knob positions. **pause** and **restart** work for files. Starts as the turntable each time the app opens.
- **carry left** (pads page, Spotify): moves a loop of the Spotify song (the one playing, or the last four beats) to the left channel in time, fades to it and skips Spotify to the next song. Then fade to the right when you like. The left channel must be free. Spotify itself plays one song at a time per account.
- **record:** saves the turntable to `Music/Turntable` as lossless FLAC, exactly as it arrives over USB: not affected by volume, tone, levelling or the on key.
- **speed check:** play the same song (same version) on the record and on Spotify, together or one after the other. It compares the BPMs and shows how slow or fast the platter runs.
- **fix speed:** makes a corrected copy of a recording (`... speed fixed +3.0%.flac`), using the last speed check. Pitch and tempo are both corrected, 1 dB quieter to leave room for peaks. The original stays. Check again if you change between 33 and 45.
- **fx:** opens the effects page; the key reads "fx on" while a filter or the bass swap is active. Effects start neutral each time the app opens.
  - **filter:** left removes highs, right removes lows. Double-tap for off.
  - **strips:** hold and slide. Pick the effect in the middle; each source has its own strip, and both can be held at once. Lengths follow the source's BPM (100 if none is found).
    - **roll** repeats the last 2/3 to 1/12 beat. The music keeps running underneath, so letting go lands on the beat.
    - **filter** closes and opens once every 3 to 1/2 beats.
    - **echo** repeats after 1/4 to 1 beat, like a tape: sliding bends the pitch. It rings on after you let go or fade out.
    - **reverb** goes from small to large, and rings on too.
  - **center lock:** the filter knob stops in the middle; lift the finger to go to the other side. Saved.
  - **bass swap:** only one source keeps its bass; press again to swap. **fx off** clears the filters and gives both their bass back.
  - **crossfader smooth / sharp:** sharp keeps both sources up until close to an end, for quick cuts. Saved.
- **isolator:** tone knobs turned fully left remove their band completely instead of lowering it 12 dB. Bands split at 250 Hz and 2.5 kHz. Saved.
- **pads:** opens the loops and samples page; the key reads "pads on" while something loops.
  - **loop:** repeats the last 4 to 1/4 beats you heard, in time. Tap another length to change, or the lit one to return to the live sound, which kept running. Without a BPM, tap a key at the start and again at the end.
  - **build-up:** one beat four times, then 1/2 and 1/4 beats, and after eight beats back to the live sound.
  - **samples:** hold an empty pad to sample what plays (up to 10 s), then tap it to play. They follow the channel's volume, effects and on key, and are gone when the app closes. **clear a pad**, then a pad, empties it.
- **Waveforms:** the last seconds of both sources, newest at the right: bass in orange, beats as lines. Tap that part of the display to switch to the Spotify song and back. Saved.
- **set the 1** (pads page): tap on the first beat of a bar. The row under the waveform then counts eight bars, the last one in orange, and shows bar.beat.
- **Key:** shown beside the BPM after about 20 seconds, as it really sounds (a slow platter lowers it). When both keys are known, the message line says "keys fit" or "keys clash". Can be wrong, mostly between related keys.
- **automix:** when a record side ends (8 seconds without music, after at least 20 seconds of it), starts Spotify and fades to it in 4 seconds. The left channel must be on. Another app or a file counts as ended when it stops. Off each time the app opens. Very quiet passages can look like the end.
- **play / next / back:** control the Spotify app; the display shows the song, cover and progress. Covers are downloaded from Spotify's image servers.
- **Turntable sound:** always levelled to about -13.5 LUFS, so quiet and loud records match. A fixed low-end lift (+6 dB below about 400 Hz) adds body. A limiter stops peaks from distorting. The limiter, effects and loops (`limiter.c`, `fx.c`, `looper.c`) are compiled on first start with `cc`.
- **Tone:** -12 to +12 dB. Spotify: 100 Hz, 1 kHz, 8 kHz. Turntable: 200 Hz, 1.2 kHz, 3.5 kHz.
- **Automatic** output uses Bluetooth if connected, then the system default output. It never uses the turntable's own USB output, which is silent.
- If the turntable or the output disconnects, the turntable stops. It never switches to the laptop mic or speakers by itself.
- 0 VU = -18 dBFS.
- Knob and fader positions are saved in `~/.config/turntable-mixer.json` when the app closes.
