"""Interactive live PipeWire CLI for the 3-step guided vocal baseline test."""

from __future__ import annotations

import argparse
import json
import signal
import subprocess
import sys
import threading
import wave
from pathlib import Path

import numpy as np

from karaoke_profiles import save_vocal_test_to_profile
from karaoke_routes import SOURCE, audio_objects
from karaoke_vocal_test import (
    TEST_HOP,
    TEST_SR,
    TONE_SR,
    VocalTestSession,
    synthesize_guide_tone,
)


def emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def pick_mic_source() -> tuple[str | None, str | None]:
    """Prefer the Fifine mic if connected; fall back to any non-monitor audio source."""
    try:
        sources = audio_objects("sources")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, "audio-error"

    fifine = next((s for s in sources if s.get("name") == SOURCE), None)
    if fifine is not None:
        if fifine.get("mute"):
            return None, "mic-muted"
        return SOURCE, None

    fallback = next(
        (s for s in sources if not str(s.get("name") or "").endswith(".monitor")),
        None,
    )
    if fallback is None:
        return None, "no-mic"
    if fallback.get("mute"):
        return None, "mic-muted"
    return str(fallback["name"]), None


def play_reference_tone(midi_note: int) -> None:
    """Play a soft synthesized guide note via PipeWire in a background thread."""
    pcm = synthesize_guide_tone(midi_note, duration_sec=0.85, sr=TONE_SR)
    try:
        subprocess.run(
            [
                "/usr/bin/pw-cat", "--playback", "--raw",
                "--format=s16", f"--rate={TONE_SR}", "--channels=1",
                "--media-role=Music", "--volume=0.85", "-",
            ],
            input=pcm,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def write_wav_to_flac(audio: np.ndarray, dest: Path, sr: int = TEST_SR) -> bool:
    if audio.size < sr // 2:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = dest.with_suffix(".tmp.wav")
    try:
        with wave.open(str(tmp_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes((np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())
        subprocess.run(
            [
                "/usr/bin/ffmpeg", "-v", "error", "-nostdin", "-y",
                "-i", str(tmp_wav), "-c:a", "flac", str(dest),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        return dest.is_file()
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        tmp_wav.unlink(missing_ok=True)


def run_interactive(
    profile_name: str,
    *,
    target_source: str | None = None,
    capture_sink_monitor: bool = False,
) -> int:
    source = target_source
    if source is None:
        source, err = pick_mic_source()
        if err is not None:
            emit({"type": "error", "error": err})
            return 1

    cmd = [
        "/usr/bin/pw-cat", "--record", "--raw",
        "--format=s16", f"--rate={TEST_SR}", "--channels=1",
        "--latency=50ms",
    ]
    if source:
        cmd.extend(["--target", source])
    if capture_sink_monitor:
        cmd.extend(["-P", "stream.capture.sink=true"])
    cmd.append("-")

    try:
        rec = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        emit({"type": "error", "error": "guide.vocal-test-mic-error"})
        return 1

    session = VocalTestSession(TEST_SR)
    lock = threading.Lock()
    stop_event = threading.Event()
    finish_event = threading.Event()
    emit_lock = threading.Lock()

    def safe_emit(payload: dict) -> None:
        with emit_lock:
            emit(payload)

    def handle_command(msg: dict) -> None:
        action = str(msg.get("action") or "")
        if action == "step":
            with lock:
                try:
                    session.set_step(str(msg.get("step") or ""))
                    upd = session.process_chunk(np.zeros(0, dtype=np.float32)).to_event()
                except ValueError:
                    return
            safe_emit(upd)
        elif action == "retry":
            with lock:
                session.retry_step()
                upd = session.process_chunk(np.zeros(0, dtype=np.float32)).to_event()
            safe_emit(upd)
        elif action == "nudge-guide":
            delta = int(msg.get("delta") or 0)
            with lock:
                session.nudge_guide(delta)
                upd = session.process_chunk(np.zeros(0, dtype=np.float32)).to_event()
            safe_emit(upd)
        elif action == "play-tone":
            with lock:
                note = int(msg.get("midi") if msg.get("midi") is not None else session.guide_midi)
                session.guide_midi = max(36, min(84, note))
                session.blank_for_seconds(1.15)
                target_midi = session.guide_midi
            threading.Thread(target=play_reference_tone, args=(target_midi,), daemon=True).start()
            safe_emit({"type": "tone", "guideMidi": target_midi})
        elif action == "finish":
            finish_event.set()
            stop_event.set()
            rec.terminate()
        elif action == "cancel":
            stop_event.set()
            rec.terminate()

    def stdin_reader() -> None:
        for line in sys.stdin:
            text = line.strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except ValueError:
                continue
            if isinstance(msg, dict):
                handle_command(msg)
                if stop_event.is_set():
                    return
        stop_event.set()
        rec.terminate()

    reader_thread = threading.Thread(target=stdin_reader, daemon=True)
    reader_thread.start()

    def handle_sigterm(_signum, _frame) -> None:
        stop_event.set()
        rec.terminate()

    signal.signal(signal.SIGTERM, handle_sigterm)

    chunk_bytes = TEST_HOP * 2  # s16le mono
    safe_emit({"type": "ready", "step": session.step, "source": source or ""})

    had_error = False
    try:
        assert rec.stdout is not None
        while not stop_event.is_set():
            buf = bytearray()
            while len(buf) < chunk_bytes:
                piece = rec.stdout.read(chunk_bytes - len(buf))
                if not piece:
                    break
                buf.extend(piece)
            if len(buf) < chunk_bytes:
                if not stop_event.is_set():
                    had_error = True
                    safe_emit({"type": "error", "error": "guide.vocal-test-mic-error"})
                break

            chunk = np.frombuffer(buf, dtype="<i2").astype(np.float32) / 32768.0
            with lock:
                update = session.process_chunk(chunk)
            safe_emit(update.to_event())
    finally:
        rec.terminate()
        try:
            rec.wait(timeout=2)
        except subprocess.TimeoutExpired:
            rec.kill()

    if had_error:
        return 1
    if not finish_event.is_set():
        safe_emit({"type": "cancelled"})
        return 0

    with lock:
        result = session.build_result()
        combined = session.combined_audio()
    if not result.get("ok"):
        safe_emit({"type": "error", "error": "guide.vocal-test-no-voice"})
        return 1

    saved_test, updated_profile = save_vocal_test_to_profile(
        profile_name,
        result,
        audio_samples=combined,
        audio_sr=TEST_SR,
        flac_writer=write_wav_to_flac,
    )
    safe_emit({"type": "done", "vocalTest": saved_test, "profile": updated_profile})
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", help="Singer profile name")
    parser.add_argument("--source", default=None, help="Optional PipeWire source override (for testing)")
    parser.add_argument("--sink-monitor", action="store_true", help="Capture the target as a PipeWire sink monitor")
    args = parser.parse_args()
    return run_interactive(
        args.profile,
        target_source=args.source,
        capture_sink_monitor=bool(args.sink_monitor),
    )


if __name__ == "__main__":
    sys.exit(main())
