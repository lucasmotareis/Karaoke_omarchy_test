"""Run the local and YouTube karaoke sessions controlled by Omarchy."""

import argparse
import fcntl
import json
import math
import os
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from karaoke_guide_audio import (
    LINE, GuideError, GuideRoute, GuideTracks, check_outputs, headphones, require_headphone, save_headset_delay,
)
from karaoke_mix import load_saved_mic_latency
from karaoke_paths import ensure_karaoke_folders, guides_folder
from karaoke_profiles import list_profiles, load_active_profile
from karaoke_record import KaraokeRecorder, RecordingMetadata
from karaoke_routes import audio_objects
from karaoke_youtube_browser import WatchTrack, parse_cue, start_browser
from karaoke_youtube_session import CuePoints, SyncCurve, YouTubePair


YOUTUBE_POLL_INTERVAL = 0.20
YOUTUBE_POLL_FINE = 0.10
OUTPUT_CHECK_INTERVAL = 1.0


def emit(**data) -> None:
    print(json.dumps(data), flush=True)


def ensure_line() -> None:
    script = Path(__file__).with_name("karaoke-hdmi.py")
    stopping = False

    def finish_return_then_stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    # Let the return helper restore the speaker mute state if Stop is pressed
    # while it is creating and setting the initial volume of the loopback.
    previous_handler = signal.signal(signal.SIGTERM, finish_return_then_stop)
    try:
        result = subprocess.run(
            [sys.executable, "-B", str(script), "ensure-on", "--route", "line"],
            capture_output=True, text=True, timeout=30,
        )
    finally:
        signal.signal(signal.SIGTERM, previous_handler)
    if stopping:
        raise SystemExit(0)
    status = result.stdout.strip()
    if status in {"no-line", "no-mic", "mic-muted"}:
        raise GuideError(status)
    if result.returncode or status != "on":
        raise GuideError("audio-error")


def send_ipc(connection: socket.socket, *command) -> None:
    connection.sendall(json.dumps({"command": command}).encode() + b"\n")


class Messages:
    """Read newline-delimited IPC messages without blocking on a partial line."""

    def __init__(self, fd: int):
        self.fd = fd
        self.tail = b""

    def read(self) -> list[dict] | None:
        chunk = os.read(self.fd, 65536)
        if not chunk:
            return None
        *lines, self.tail = (self.tail + chunk).split(b"\n")
        messages = []
        for line in lines:
            try:
                message = json.loads(line)
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(message, dict):
                messages.append(message)
        return messages


def forward_control(connection: socket.socket, message: dict) -> bool:
    action = message.get("action")
    if action == "stop":
        return False
    if action == "pause":
        send_ipc(connection, "cycle", "pause")
    if action == "seek":
        position = message.get("position")
        if isinstance(position, (float, int)) and math.isfinite(position) and position >= 0:
            send_ipc(connection, "seek", position, "absolute+exact")
    return True


def forward_player_event(message: dict) -> bool:
    event = message.get("event")
    if event == "end-file":
        if message.get("reason") == "error":
            raise GuideError("guide.playback")
        return False
    if event == "property-change" and message.get("data") is not None:
        field = {"time-pos": "position", "duration": "duration", "pause": "paused"}.get(message["name"])
        if field:
            emit(**{field: message["data"]})
    return True


def transport(connection: socket.socket, route: GuideRoute) -> None:
    connection.settimeout(2)
    for observer, name in enumerate(["time-pos", "duration", "pause"], start=1):
        send_ipc(connection, "observe_property", observer, name)
    send_ipc(connection, "set_property", "pause", False)
    emit(ready=True)

    next_check = time.monotonic() + 1
    with selectors.DefaultSelector() as selector:
        selector.register(connection, selectors.EVENT_READ, Messages(connection.fileno()))
        selector.register(sys.stdin, selectors.EVENT_READ, Messages(sys.stdin.fileno()))
        while True:
            for key, _ in selector.select(timeout=max(0, next_check - time.monotonic())):
                messages = key.data.read()
                is_control = key.fileobj is sys.stdin
                if messages is None:
                    if not is_control:
                        raise GuideError("guide.playback")
                    return
                for message in messages:
                    if is_control and not forward_control(connection, message):
                        return
                    if not is_control and not forward_player_event(message):
                        return
            if time.monotonic() >= next_check:
                route.check_outputs()
                next_check = time.monotonic() + 1


@contextmanager
def session(headset: str):
    require_headphone(audio_objects("sinks"), headset)
    with ExitStack() as stack:
        runtime = Path(os.environ["XDG_RUNTIME_DIR"])
        lock = stack.enter_context((runtime / "omarchy-karaoke-guide.lock").open("a", encoding="utf-8"))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise GuideError("guide.busy") from error
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="omarchy-karaoke-guide-")))
        yield stack, folder


def play(tracks: GuideTracks, headset: str) -> None:
    with session(headset) as (stack, folder):
        file = folder / "stems.flac"
        tracks.render(file)
        ensure_line()
        route = GuideRoute(f"karaoke-voice-guide-{os.getpid()}", LINE.sink, headset)
        route.check_outputs()

        mixer = stack.enter_context(route.mixer())
        route.wait_until_linked(mixer)
        connection, endpoint = socket.socketpair()
        stack.enter_context(connection)
        with endpoint:
            player = stack.enter_context(route.player(file, endpoint.fileno()))
        # Start only when the actual links agree with the intended routes.
        route.wait_until_linked(mixer, player, playing=True)
        transport(connection, route)


def youtube_transport(pair: YouTubePair, headset: str, *, recorder: KaraokeRecorder | None = None) -> None:
    emit(ready=True, recordingActive=recorder is not None)
    next_poll = 0.0
    next_output_check = 0.0
    last_notice: str | None = None
    with selectors.DefaultSelector() as selector:
        selector.register(sys.stdin, selectors.EVENT_READ, Messages(sys.stdin.fileno()))
        while pair.alive:
            for key, _ in selector.select(timeout=max(0.0, next_poll - time.monotonic())):
                messages = key.data.read()
                if messages is None:
                    return
                for message in messages:
                    if message.get("action") == "stop":
                        return
                    try:
                        notice = pair.control(message)
                        if notice or message.get("action") != "youtube-config":
                            emit(webNotice=notice)
                            last_notice = notice
                    except GuideError as error:
                        emit(webNotice=str(error))
                        last_notice = str(error)
            now = time.monotonic()
            if now >= next_output_check:
                check_outputs(LINE.sink, headset)
                next_output_check = now + OUTPUT_CHECK_INTERVAL
            if now >= next_poll:
                backing, original = pair.positions()
                auto_notice = pair.step_auto_sync(backing, original, now=now)
                if recorder is not None:
                    is_ad = bool(backing and pair._is_likely_ad(backing))
                    recorder.note_position(
                        backing.at(now) if backing else None,
                        playing=bool(backing and backing.playing),
                        is_ad=is_ad,
                    )
                payload = dict(
                    webBacking=backing.seconds if backing else None,
                    webOriginal=original.seconds if original else None,
                    webCanSync=bool(backing and original and backing.seekable and original.seekable),
                    paused=not ((backing and backing.playing) or (original and original.playing)),
                )
                if recorder is not None:
                    payload["recordingSeconds"] = int(recorder.elapsed)
                if auto_notice is not None and auto_notice != last_notice:
                    payload["webNotice"] = auto_notice
                    last_notice = auto_notice
                emit(**payload)
                poll_interval = YOUTUBE_POLL_INTERVAL
                if backing and backing.playing and pair.auto_sync_enabled:
                    target, _ = pair.target_at(backing.at(now))
                    if -2.0 <= target <= 1.0:
                        poll_interval = YOUTUBE_POLL_FINE
                next_poll = now + poll_interval


def _infer_song_title(args: argparse.Namespace) -> str:
    if getattr(args, "song_title", "").strip():
        return args.song_title.strip()
    if args.original_file:
        stem = Path(args.original).stem
        for suffix in (" - Voz-guia", " - Instrumental"):
            if suffix in stem:
                stem = stem.split(suffix, 1)[0]
        if stem.strip():
            return stem.strip()
    if args.backing_file:
        stem = Path(args.backing).stem.strip()
        if stem:
            return stem
    return "Karaokê"


def play_youtube(args: argparse.Namespace) -> None:
    if not -1000 <= args.delay <= 1000:
        raise GuideError("guide.settings")
    auto_sync = not args.no_auto_sync
    if args.backing_file:
        backing = WatchTrack.local(args.backing)
    else:
        # With auto-sync enabled, open the karaoke video from 0:00 (or its own URL
        # timestamp) so the user watches the full intro while the original track
        # waits or jumps ahead automatically.
        backing = WatchTrack.youtube(args.backing, "" if auto_sync else args.backing_cue)
    if args.original_file:
        original = WatchTrack.local(args.original)
    else:
        original = WatchTrack.youtube(args.original, "" if auto_sync else args.original_cue)
    backing_cue = parse_cue(args.backing_cue) if args.backing_cue.strip() else backing.timestamp
    original_cue = parse_cue(args.original_cue) if args.original_cue.strip() else original.timestamp
    initial_cues = CuePoints(backing_cue, original_cue, args.delay)
    expected_duration = args.backing_duration if args.backing_duration and args.backing_duration > 0 else None
    sync_curve = SyncCurve.from_file(args.sync_map) if args.sync_map else None

    recorder: KaraokeRecorder | None = None
    if args.record:
        vocal_path = Path(args.original).resolve() if args.original_file else None
        offset_val = args.sync_offset if args.sync_offset is not None else (original_cue - backing_cue)
        recorder = KaraokeRecorder(
            LINE.sink,
            default_latency_ms=load_saved_mic_latency(),
            metadata=RecordingMetadata(
                song_title=_infer_song_title(args),
                profile_name=args.profile,
                vocal_path=vocal_path,
                sync_offset=offset_val,
                sync_transposed=args.sync_transposed,
                sync_tempo_drift=args.sync_tempo_drift,
            ),
        )

    session_file: Path | None = None
    with session(args.headset) as (stack, folder):
        ensure_line()
        check_outputs(LINE.sink, args.headset)
        backing_sink = recorder.start(stack) if recorder is not None else LINE.sink
        pair = YouTubePair(
            start_browser(stack, folder, "Backing", backing_sink, backing),
            start_browser(stack, folder, "Original", args.headset, original),
            backing,
            original,
            cues=initial_cues,
            auto_sync=auto_sync,
            expected_backing_duration=expected_duration,
            sync_curve=sync_curve,
        )
        try:
            youtube_transport(pair, args.headset, recorder=recorder)
        except SystemExit:
            pass
        finally:
            if recorder is not None:
                # Ignore repeated SIGTERM while flushing the recorded FLAC files.
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                emit(recordingStage="guide.record-finalizing")
                try:
                    session_file = recorder.finalize()
                except GuideError as error:
                    emit(webNotice=str(error))
    if session_file is not None:
        emit(recording=str(session_file))


def stop(_signum, _frame) -> None:
    raise SystemExit(0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("devices")
    delay_cmd = commands.add_parser("save-delay")
    delay_cmd.add_argument("headset")
    delay_cmd.add_argument("delay", type=int)
    player = commands.add_parser("play")
    player.add_argument("--volume", type=int, required=True)
    player.add_argument("--delay", type=int, required=True)
    player.add_argument("--backing-cue", default="")
    player.add_argument("--original-cue", default="")
    player.add_argument("headset")
    player.add_argument("instrumental", type=Path)
    player.add_argument("vocal", type=Path)
    web_player = commands.add_parser("youtube")
    web_player.add_argument("--backing-file", action="store_true")
    web_player.add_argument("--original-file", action="store_true")
    web_player.add_argument("--backing-cue", default="")
    web_player.add_argument("--original-cue", default="")
    web_player.add_argument("--delay", type=int, default=0)
    web_player.add_argument("--backing-duration", type=float, default=0.0)
    web_player.add_argument("--sync-map", type=Path)
    web_player.add_argument("--no-auto-sync", action="store_true")
    web_player.add_argument("--record", action="store_true")
    web_player.add_argument("--profile", default="")
    web_player.add_argument("--song-title", default="")
    web_player.add_argument("--sync-offset", type=float, default=None)
    web_player.add_argument("--sync-transposed", type=int, default=0)
    web_player.add_argument("--sync-tempo-drift", action="store_true")
    web_player.add_argument("headset")
    web_player.add_argument("backing")
    web_player.add_argument("original")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, stop)

    try:
        if args.action == "devices":
            try:
                ensure_karaoke_folders()
            except OSError:
                pass
            emit(
                devices=headphones(audio_objects("sinks")),
                guidesFolder=str(guides_folder()),
                profiles=list_profiles(),
                activeProfile=load_active_profile(),
            )
        elif args.action == "save-delay":
            save_headset_delay(args.headset, args.delay)
            emit(saved=True)
        elif args.action == "youtube":
            play_youtube(args)
        else:
            if not (0 <= args.volume <= 100 and -1000 <= args.delay <= 1000):
                raise GuideError("guide.settings")
            backing_cue = parse_cue(args.backing_cue) if args.backing_cue.strip() else 0
            vocal_cue = parse_cue(args.original_cue) if args.original_cue.strip() else 0
            play(GuideTracks(args.instrumental, args.vocal, args.volume, args.delay, backing_cue, vocal_cue),
                 args.headset)
    except GuideError as error:
        emit(error=str(error))
        return 1
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"karaoke-guide action={args.action} error_type={type(error).__name__}", file=sys.stderr)
        emit(error="guide.playback")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
