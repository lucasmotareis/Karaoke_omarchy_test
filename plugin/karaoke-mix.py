"""CLI entry point for previewing, playing, exporting, and discarding karaoke recordings."""

from __future__ import annotations

import argparse
import json
import math
import os
import selectors
import signal
import socket
import subprocess
import sys
from pathlib import Path

from karaoke_guide_audio import GuideError, child
from karaoke_mix import (
    MixOptions,
    discard_session,
    export_mp3,
    load_session,
    render_mix,
    save_mic_latency,
)


def emit(**data) -> None:
    print(json.dumps(data, ensure_ascii=False), flush=True)


def _options_from_args(args: argparse.Namespace) -> MixOptions:
    return MixOptions(
        mode=args.mode,
        backing_source=args.backing_source,
        voice_processing=args.voice_processing,
        voice_volume=args.voice_volume,
        backing_volume=args.backing_volume,
        latency_ms=args.latency_ms,
    )


def _send_ipc(conn: socket.socket, *command) -> None:
    conn.sendall(json.dumps({"command": command}).encode() + b"\n")


class _Lines:
    def __init__(self, fd: int):
        self.fd = fd
        self.tail = b""

    def read(self) -> list[dict] | None:
        chunk = os.read(self.fd, 65536)
        if not chunk:
            return None
        *lines, self.tail = (self.tail + chunk).split(b"\n")
        out = []
        for line in lines:
            try:
                msg = json.loads(line)
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(msg, dict):
                out.append(msg)
        return out


def play_preview(audio_path: Path, start_pos: float = 0.0) -> None:
    conn, endpoint = socket.socketpair()
    with conn:
        with endpoint:
            cmd = [
                "/usr/bin/mpv", "--no-config", "--no-video", "--no-terminal",
                "--audio-client-name=Karaoke preview",
                "--ao=pipewire", "--pause=yes",
                f"--input-ipc-client=fd://{endpoint.fileno()}",
            ]
            if start_pos > 0.05:
                cmd.append(f"--start={start_pos:.3f}")
            cmd.extend(["--", str(audio_path)])
            player_ctx = child(cmd, pass_fds=(endpoint.fileno(),))
            with player_ctx:
                conn.settimeout(2)
                for obs, prop in enumerate(["time-pos", "duration", "pause"], start=1):
                    _send_ipc(conn, "observe_property", obs, prop)
                _send_ipc(conn, "set_property", "pause", False)
                emit(ready=True)
                with selectors.DefaultSelector() as sel:
                    sel.register(conn, selectors.EVENT_READ, _Lines(conn.fileno()))
                    sel.register(sys.stdin, selectors.EVENT_READ, _Lines(sys.stdin.fileno()))
                    while True:
                        for key, _ in sel.select(timeout=0.5):
                            msgs = key.data.read()
                            is_ctrl = key.fileobj is sys.stdin
                            if msgs is None:
                                return
                            for msg in msgs:
                                if is_ctrl:
                                    action = msg.get("action")
                                    if action == "stop":
                                        return
                                    if action == "pause":
                                        _send_ipc(conn, "cycle", "pause")
                                    elif action == "seek":
                                        pos = msg.get("position")
                                        if isinstance(pos, (int, float)) and math.isfinite(pos) and pos >= 0:
                                            _send_ipc(conn, "seek", pos, "absolute+exact")
                                else:
                                    event = msg.get("event")
                                    if event == "end-file":
                                        return
                                    if event == "property-change" and msg.get("data") is not None:
                                        field = {"time-pos": "position", "duration": "duration", "pause": "paused"}.get(msg["name"])
                                        if field:
                                            emit(**{field: msg["data"]})


def _add_mix_flags(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--mode", choices=("mix", "voice", "compare"), default="mix")
    sub.add_argument("--backing-source", choices=("youtube", "instrumental"), default="youtube")
    sub.add_argument("--voice-processing", choices=("natural", "raw"), default="natural")
    sub.add_argument("--voice-volume", type=int, default=110)
    sub.add_argument("--backing-volume", type=int, default=85)
    sub.add_argument("--latency-ms", type=int, default=55)
    sub.add_argument("session", type=Path)


def stop(_signum, _frame) -> None:
    raise SystemExit(0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    info_cmd = sub.add_parser("info")
    info_cmd.add_argument("session", type=Path)

    play_cmd = sub.add_parser("play")
    play_cmd.add_argument("--start", type=float, default=0.0)
    _add_mix_flags(play_cmd)

    export_cmd = sub.add_parser("export")
    export_cmd.add_argument("--output-dir", type=Path)
    export_cmd.add_argument("--include-voice", action="store_true")
    export_cmd.add_argument("--profile", default="")
    _add_mix_flags(export_cmd)

    cal_cmd = sub.add_parser("save-latency")
    cal_cmd.add_argument("latency_ms", type=int)

    disc_cmd = sub.add_parser("discard")
    disc_cmd.add_argument("session", type=Path)

    args = parser.parse_args()
    signal.signal(signal.SIGTERM, stop)

    try:
        if args.action == "info":
            emit(session=load_session(args.session))
        elif args.action == "play":
            session_file = args.session.resolve()
            preview_file = session_file.parent / "preview.flac"
            emit(stage="guide.record-rendering")
            render_mix(session_file, preview_file, _options_from_args(args), codec="flac")
            play_preview(preview_file, start_pos=max(0.0, float(args.start)))
        elif args.action == "export":
            mix_path, voice_path, updated_profile = export_mp3(
                args.session.resolve(),
                _options_from_args(args),
                output_dir=args.output_dir,
                include_voice_only=args.include_voice,
                profile_name=args.profile,
            )
            emit(
                saved=str(mix_path),
                savedVoice=str(voice_path) if voice_path else "",
                profileName=updated_profile["name"] if updated_profile else "",
                profileSongsCount=updated_profile["songsCount"] if updated_profile else 0,
            )
        elif args.action == "save-latency":
            save_mic_latency(args.latency_ms)
            emit(savedLatency=args.latency_ms)
        elif args.action == "discard":
            discard_session(args.session.resolve())
            emit(discarded=True)
    except GuideError as error:
        emit(error=str(error))
        return 1
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"karaoke-mix action={args.action} error={type(error).__name__}", file=sys.stderr)
        emit(error="guide.record-mix-error")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
