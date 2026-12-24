# trackrec

Records your session's internal audio — what the speakers are actually playing, through
the PulseAudio/PipeWire **monitor** source — and starts a new file at every track
boundary, so a long sitting ends up as one file per track instead of one huge file.

It works with anything that speaks MPRIS: VLC, mpv, Rhythmbox, Audacious, browsers, and
most desktop music players.

## Why the track id

The boundary is taken from the player's **`mpris:trackid`**, read straight off the
session bus. Not the title (two tracks can share one), not the artwork (a whole album
shares one), and not silence detection (unreliable on gapless material):

| event                                    | what happens                         |
|------------------------------------------|--------------------------------------|
| different `mpris:trackid`                 | close the file, open the next one    |
| same `mpris:trackid` (the track replays)  | nothing: it stays one file           |
| pause / resume                            | nothing: the file stays open         |
| player quits or restarts                  | file closed cleanly, waits for it    |

## Use

    ./trackrec.py                         # one .flac per track into ~/Recordings
    ./trackrec.py --overlay               # plus the persistent NEW/SAME TRACK window
    ./trackrec.py --no-record --overlay   # indicator only, writes nothing
    ./trackrec.py --player vlc -f mp3     # a particular player, mp3 output
    ./trackrec.py --list-sources          # show the audio sources

Ctrl-C ends the run and finalises the current file.

It tells you what it is doing as it goes:

    [15:28:30] NEW SONG: Alpha Band - First Song
    [15:28:30] START 001 - Alpha Band - First Song.flac
    [15:28:35]    ... still recording: Alpha Band - First Song  [0:05]
    [15:28:40]    ... still recording: Alpha Band - First Song  [0:10]
    [15:28:45]    paused - same song, file stays open
    [15:29:35] STOP  001 - Alpha Band - First Song.flac  [1:05]
    [15:29:36] NEW SONG: Beta Crew - Second Song
    [15:29:36] START 002 - Beta Crew - Second Song.flac

The "still recording" line repeats every 5 s so you can see it is alive and on the same
track; `--heartbeat N` changes that interval.

Useful flags: `-o DIR`, `-f flac|wav|opus|mp3`, `-s SOURCE` (force an audio source),
`--min-len SECONDS` (delete finished files shorter than this — handy for skipped
tracks), `--player NAME` (an MPRIS name fragment; the default `auto` takes the first
player it finds).

Files are named `001 - Artist - Title.flac`, sanitised for the filesystem.

## How it works

* **Audio** — `ffmpeg -f pulse -i <sink>.monitor`. The sink is detected from the
  player's own stream (`pactl list sink-inputs`), falling back to the default sink, so
  it records what that player plays rather than the microphone.
* **Rotation** — the next `ffmpeg` starts *before* the previous one is stopped, so no
  audio is lost at the boundary; the outgoing process gets SIGINT so the container is
  finalised properly.
* **Track changes** — `PropertiesChanged` on `org.mpris.MediaPlayer2.Player`, plus
  `NameOwnerChanged` so the player can start or restart while trackrec is running.
  No `playerctl` needed; it is plain GDBus.

## Requires

`ffmpeg`, `pactl` (PulseAudio or PipeWire) and python-gobject. `--overlay` also needs
GTK 4. Linux only. On GNOME Wayland the overlay is an ordinary window — the desktop
does not let applications force always-on-top, so pin it yourself if you want it above
everything else.

## Caveats

* It captures the monitor of a whole sink, so any other sound going to that sink lands
  in the file too. To isolate one player, send it to its own null sink and pass that
  sink's monitor with `-s`.
* Metadata depends on the player. A player that publishes no `mpris:trackid` gives no
  boundaries, and trackrec will simply keep one file open.

## Intended use, and what this is not for

This is a recorder for audio **you have the right to record**: your own recordings and
mixes, material you made or own, public-domain and freely-licensed works, your own
voice or stream output, lectures and calls you have consent to record, game or
application audio you are capturing for your own use.

It is **not** a downloader and not a DRM circumvention tool — it has no access to any
service's files or keys, it only captures audio your own sound card is already playing.
Even so, recording a streaming service's output generally breaches that service's terms
of use, whatever the method, and copyright law differs widely between countries. Please
do not use it for that. Whether a given recording is lawful where you live is your
responsibility, not the author's.

## Licence

MIT — see [LICENSE](LICENSE). Note the capitals in it: the software comes with no
warranty of any kind, and the author is liable for nothing you do with it.
