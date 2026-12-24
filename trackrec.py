#!/usr/bin/env python3
"""trackrec - record the internal audio of a media player, one file per track.

Works with any player that speaks MPRIS (VLC, mpv, Rhythmbox, browsers, ...).
The trigger is the player's MPRIS track id, not artwork and not the title:

  * different mpris:trackid  -> a new song: close the file, open the next one
  * same trackid             -> the same song, even if it restarts: keep recording
  * pause / resume           -> not a new song: the file stays open

MPRIS is read straight off the session bus, so playerctl is not needed.
Audio comes from the monitor source of a sink, i.e. exactly what is played.
"""

import argparse
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime

import gi

from gi.repository import Gio, GLib  # noqa: E402

MPRIS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_PATH = "/org/mpris/MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"

CODECS = {
    "flac": ["-c:a", "flac", "-compression_level", "5"],
    "wav": ["-c:a", "pcm_s16le"],
    "opus": ["-c:a", "libopus", "-b:a", "160k"],
    "mp3": ["-c:a", "libmp3lame", "-q:a", "2"],
}


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def clock(seconds):
    m, sec = divmod(int(seconds), 60)
    return f"{m}:{sec:02d}"


def safe(text, limit=70):
    text = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "-", text).strip(" .-")
    text = re.sub(r"\s+", " ", text)
    return text[:limit] or "unknown"


# --------------------------------------------------------------------------
# audio
# --------------------------------------------------------------------------
def default_monitor():
    sink = subprocess.run(
        ["pactl", "get-default-sink"], capture_output=True, text=True, check=True
    ).stdout.strip()
    return sink + ".monitor"


def sink_of_player(player_name):
    """Monitor source of the sink the player's own stream is on, if we can see it."""
    try:
        dump = subprocess.run(
            ["pactl", "list", "sink-inputs"], capture_output=True, text=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    app = player_name.rsplit(".", 1)[-1].lower()
    sink_index, hit = None, False
    for block in dump.split("Sink Input #"):
        if app in block.lower():
            m = re.search(r"^\s*Sink: (\d+)", block, re.M)
            if m:
                sink_index, hit = m.group(1), True
                break
    if not hit:
        return None
    for line in subprocess.run(
        ["pactl", "list", "short", "sinks"], capture_output=True, text=True, check=True
    ).stdout.splitlines():
        f = line.split("\t")
        if f and f[0] == sink_index:
            return f[1] + ".monitor"
    return None


def list_sources():
    out = subprocess.run(
        ["pactl", "list", "short", "sources"], capture_output=True, text=True, check=True
    ).stdout
    for line in out.splitlines():
        f = line.split("\t")
        if len(f) > 1:
            kind = "monitor (internal audio)" if f[1].endswith(".monitor") else "microphone/input"
            print(f"  {f[1]}\n      {kind}")


class Segment:
    """One ffmpeg process writing one file."""

    def __init__(self, source, path, codec_args):
        self.path = path
        self.proc = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
             "-f", "pulse", "-i", source, "-ac", "2", *codec_args, path],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            # own process group: Ctrl-C hits the terminal's group, and ffmpeg must
            # not get that interrupt as well. A second signal makes it abort before
            # it writes the trailer, which leaves an unreadable file behind.
            start_new_session=True,
        )
        self.started = time.monotonic()

    @property
    def alive(self):
        return self.proc.poll() is None

    def stop(self):
        if self.alive:
            self.proc.send_signal(signal.SIGINT)   # finalises the container
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        return time.monotonic() - self.started


# --------------------------------------------------------------------------
# overlay (optional)
# --------------------------------------------------------------------------
CSS = b"""
window.trackrec { background: #11131a; }
.wrap { padding: 18px 24px; }
.badge-new  { background:#1db954; color:#04120a; border-radius:6px;
              padding:3px 10px; font-weight:800; letter-spacing:.09em; }
.badge-same { background:#5c6475; color:#0e1016; border-radius:6px;
              padding:3px 10px; font-weight:800; letter-spacing:.09em; }
.badge-idle { background:#2a2f3c; color:#9aa3b4; border-radius:6px;
              padding:3px 10px; font-weight:800; letter-spacing:.09em; }
.title  { color:#f3f5f9; font-size:20px; font-weight:800; }
.artist { color:#aeb6c6; font-size:14px; }
.prev   { color:#737c8d; font-size:12px; }
.file   { color:#5f6778; font-size:12px; }
.rec    { color:#ff6b6b; font-size:12px; font-weight:700; }
.dim    { color:#6b7383; font-size:11px; letter-spacing:.06em; }
"""


class Overlay:
    """Small persistent window: current track, NEW/SAME TRACK, previous track."""

    def __init__(self, app):
        from gi.repository import Gtk, Gdk

        self.Gtk = Gtk
        css = Gtk.CssProvider()
        css.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        self.win = Gtk.ApplicationWindow(application=app, title="trackrec")
        self.win.add_css_class("trackrec")
        self.win.set_default_size(460, 190)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.add_css_class("wrap")
        self.badge = Gtk.Label(label="WAITING", xalign=0)
        self.badge.add_css_class("badge-idle")
        badge_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        badge_holder = Gtk.Box()
        badge_holder.append(self.badge)
        badge_row.append(badge_holder)
        self.rec = Gtk.Label(label="", xalign=0)
        self.rec.add_css_class("rec")
        badge_row.append(self.rec)

        self.title = Gtk.Label(label="no player", xalign=0, wrap=True)
        self.title.add_css_class("title")
        self.artist = Gtk.Label(label="", xalign=0, wrap=True)
        self.artist.add_css_class("artist")
        self.prev = Gtk.Label(label="previous: -", xalign=0, wrap=True)
        self.prev.add_css_class("prev")
        self.file = Gtk.Label(label="", xalign=0, wrap=True)
        self.file.add_css_class("file")

        for w in (badge_row, self.title, self.artist, self.prev, self.file):
            box.append(w)
        self.win.set_child(box)
        self.win.present()

    def update(self, state, title, artist, previous, filename, recording):
        kind = {"new": "badge-new", "same": "badge-same"}.get(state, "badge-idle")
        for c in ("badge-new", "badge-same", "badge-idle"):
            self.badge.remove_css_class(c)
        self.badge.add_css_class(kind)
        self.badge.set_label(
            {"new": "NEW TRACK", "same": "SAME TRACK"}.get(state, "WAITING")
        )
        self.title.set_label(title or "-")
        self.artist.set_label(artist or "")
        self.prev.set_label(f"previous: {previous or '-'}")
        self.file.set_label(filename or "")
        self.rec.set_label("● REC" if recording else "")


# --------------------------------------------------------------------------
# the watcher
# --------------------------------------------------------------------------
class TrackWatcher:
    def __init__(self, args):
        self.args = args
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.name = None
        self.sub = None
        self.trackid = None
        self.title = ""
        self.artist = ""
        self.previous = ""
        self.segment = None
        self.index = 0
        self.overlay = None
        self.source = None
        self.status = ""

    # ---- d-bus ----------------------------------------------------------
    def _names(self):
        reply = self.bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
            "ListNames", None, GLib.VariantType("(as)"),
            Gio.DBusCallFlags.NONE, -1, None,
        )
        return [n for n in reply.unpack()[0] if n.startswith(MPRIS_PREFIX)]

    def find_player(self):
        want = self.args.player.lower()
        for n in self._names():
            if want in ("auto", "any") or want in n.lower():
                return n
        return None

    def attach(self, name):
        self.name = name
        log(f"player: {name}")
        self.sub = self.bus.signal_subscribe(
            name, "org.freedesktop.DBus.Properties", "PropertiesChanged",
            MPRIS_PATH, None, Gio.DBusSignalFlags.NONE, self._on_props,
        )
        if not self.args.source:
            self.source = sink_of_player(name) or default_monitor()
            log(f"audio source: {self.source}")
        self.poll_metadata()

    def detach(self):
        if self.sub is not None:
            self.bus.signal_unsubscribe(self.sub)
            self.sub = None
        self.name = None
        log("player went away; waiting for it to come back")
        self.refresh_overlay("idle")

    def poll_metadata(self):
        try:
            reply = self.bus.call_sync(
                self.name, MPRIS_PATH, "org.freedesktop.DBus.Properties", "GetAll",
                GLib.Variant("(s)", (PLAYER_IFACE,)), GLib.VariantType("(a{sv})"),
                Gio.DBusCallFlags.NONE, 2000, None,
            )
        except GLib.Error:
            return
        self._handle(reply.unpack()[0])

    def _on_props(self, _c, _s, _o, _i, _sig, payload):
        iface, changed, _inv = payload.unpack()
        if iface == PLAYER_IFACE:
            self._handle(changed)

    def _handle(self, props):
        if "PlaybackStatus" in props:
            new = props["PlaybackStatus"]
            if new != self.status:
                self.status = new
                log(f"   {new.lower()} - same song, file stays open")
                self.refresh_overlay()
        meta = props.get("Metadata")
        if not meta:
            return
        trackid = str(meta.get("mpris:trackid", "") or "")
        title = str(meta.get("xesam:title", "") or "")
        artists = meta.get("xesam:artist") or []
        artist = ", ".join(a for a in artists if a) if isinstance(artists, list) else str(artists)
        if not trackid:
            return                      # nothing to key on: ignore

        if trackid == self.trackid:
            log(f"   same song (track id unchanged) - file stays open")
            self.refresh_overlay("same")
            return

        self.previous = f"{self.artist} - {self.title}".strip(" -") or self.previous
        self.trackid, self.title, self.artist = trackid, title, artist
        log(f"NEW SONG: {artist} - {title}")
        if self.args.record:
            self.rotate()
        self.refresh_overlay("new")

    # ---- recording ------------------------------------------------------
    def rotate(self):
        self.index += 1
        name = f"{self.index:03d} - {safe(self.artist)} - {safe(self.title)}"
        if not self.title:
            name = f"{self.index:03d} - {datetime.now():%Y%m%d-%H%M%S}"
        path = os.path.join(self.args.outdir, f"{name}.{self.args.format}")
        source = self.args.source or self.source or default_monitor()
        new = Segment(source, path, CODECS[self.args.format])   # start before stopping
        old, self.segment = self.segment, new
        if old:
            secs = old.stop()
            log(f"STOP  {os.path.basename(old.path)}  [{clock(secs)}]")
            if self.args.min_len and secs < self.args.min_len:
                try:
                    os.remove(old.path)
                    log(f"removed {os.path.basename(old.path)}: shorter than "
                        f"{self.args.min_len:g}s")
                except OSError:
                    pass
        log(f"START {os.path.basename(path)}")

    def stop_recording(self):
        if self.segment:
            secs = self.segment.stop()
            log(f"STOP  {os.path.basename(self.segment.path)}  [{clock(secs)}]")
            self.segment = None

    # ---- ui -------------------------------------------------------------
    def refresh_overlay(self, state=None):
        if not self.overlay:
            return
        if state is None:
            state = "new" if self.trackid else "idle"
        self.overlay.update(
            state, self.title, self.artist, self.previous,
            os.path.basename(self.segment.path) if self.segment else "",
            bool(self.segment and self.segment.alive),
        )

    # ---- lifecycle ------------------------------------------------------
    def watch_names(self):
        def on_owner(_c, _s, _o, _i, _sig, payload):
            name, old_owner, new_owner = payload.unpack()
            if not name.startswith(MPRIS_PREFIX):
                return
            want = self.args.player.lower()
            if new_owner and not self.name and (want in ("auto", "any") or want in name.lower()):
                self.attach(name)
            elif old_owner and not new_owner and name == self.name:
                self.detach()

        self.bus.signal_subscribe(
            "org.freedesktop.DBus", "org.freedesktop.DBus", "NameOwnerChanged",
            "/org/freedesktop/DBus", None, Gio.DBusSignalFlags.NONE, on_owner,
        )

    def heartbeat(self):
        """Every few seconds, show that the same song is still being recorded."""
        if self.segment and self.segment.alive:
            log(f"   ... still recording: {self.artist} - {self.title}"
                f"  [{clock(time.monotonic() - self.segment.started)}]")
        elif not self.args.record and self.trackid:
            log(f"   ... still playing: {self.artist} - {self.title}")
        return True

    def tick(self):
        """Safety net: ffmpeg died, or a player we missed appeared."""
        if not self.name:
            found = self.find_player()
            if found:
                self.attach(found)
        elif self.args.record and self.segment and not self.segment.alive:
            log("ffmpeg stopped unexpectedly; opening a fresh file")
            self.segment = None
            self.rotate()
            self.refresh_overlay()
        return True


# --------------------------------------------------------------------------
def main():
    p = argparse.ArgumentParser(
        description="Record internal audio, one file per track, keyed on the "
                    "player's MPRIS track id.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  trackrec.py                         record the running player, one flac per track
  trackrec.py --overlay               plus the persistent NEW/SAME TRACK window
  trackrec.py --no-record --overlay   indicator only, nothing is written
  trackrec.py --player vlc -f mp3     a particular player, mp3 output
  trackrec.py --list-sources          show the audio sources

You are responsible for having the right to record what you record; see the README.
""",
    )
    p.add_argument("--player", default="auto",
                   help="MPRIS name fragment (e.g. vlc, mpv), or 'auto' for the "
                        "first player found (default: auto)")
    p.add_argument("-o", "--outdir", default=os.path.expanduser("~/Recordings"))
    p.add_argument("-s", "--source", help="audio source (default: monitor of the "
                                          "sink the player uses)")
    p.add_argument("-f", "--format", default="flac", choices=sorted(CODECS))
    p.add_argument("--min-len", type=float, default=0.0,
                   help="delete a finished file shorter than this many seconds")
    p.add_argument("--overlay", action="store_true", help="show the indicator window")
    p.add_argument("--no-record", dest="record", action="store_false",
                   help="indicator only, write nothing")
    p.add_argument("--heartbeat", type=int, default=5, metavar="SECONDS",
                   help="how often to repeat the 'still recording' line (default 5)")
    p.add_argument("--list-sources", action="store_true")
    args = p.parse_args()

    if args.list_sources:
        list_sources()
        return 0

    if args.record:
        os.makedirs(args.outdir, exist_ok=True)

    w = TrackWatcher(args)
    w.watch_names()
    found = w.find_player()
    if found:
        w.attach(found)
    else:
        log(f"no MPRIS player matching '{args.player}' yet; waiting for one")

    if args.record:
        log(f"writing {args.format} files to {args.outdir}")
    GLib.timeout_add_seconds(2, w.tick)
    GLib.timeout_add_seconds(args.heartbeat, w.heartbeat)

    def add_signal(sig, handler):
        try:
            gi.require_version("GLibUnix", "2.0")
            from gi.repository import GLibUnix
            GLibUnix.signal_add(GLib.PRIORITY_DEFAULT, sig, handler)
        except (ValueError, ImportError):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, handler)

    def quit_all(*_):
        w.stop_recording()
        loop_quit()
        return GLib.SOURCE_REMOVE

    if args.overlay:
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk

        app = Gtk.Application(application_id="org.trackrec.Indicator",
                              flags=Gio.ApplicationFlags.NON_UNIQUE)

        def on_activate(a):
            w.overlay = Overlay(a)
            w.refresh_overlay()

        app.connect("activate", on_activate)
        app.connect("shutdown", lambda *_: w.stop_recording())
        loop_quit = app.quit
        add_signal(signal.SIGINT, quit_all)
        add_signal(signal.SIGTERM, quit_all)
        return app.run([])

    loop = GLib.MainLoop()
    loop_quit = loop.quit
    add_signal(signal.SIGINT, quit_all)
    add_signal(signal.SIGTERM, quit_all)
    try:
        loop.run()
    finally:
        w.stop_recording()
    return 0


if __name__ == "__main__":
    sys.exit(main())
