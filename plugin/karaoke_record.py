"""Synchronized PipeWire dual-track capture (clean backing + Fifine microphone)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
import wave
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np

from karaoke_guide_audio import PINNED_STREAM, GuideError, child, links_match
from karaoke_paths import clean_title, find_paired_instrumental, recordings_temp_folder
from karaoke_routes import SOURCE


def _capture_links_ready(expected: dict[tuple[str, str], int]) -> bool:
    """Verify capture links exist while allowing shared sources (like Fifine loopback) to fan out."""
    objects = json.loads(subprocess.check_output(["/usr/bin/pw-dump"], timeout=3))
    nodes = {
        obj["id"]: obj["info"]["props"].get("node.name")
        for obj in objects if obj["type"] == "PipeWire:Interface:Node"
    }
    actual: dict[tuple[str | None, str | None], int] = {}
    for obj in objects:
        if obj["type"] != "PipeWire:Interface:Link" or obj["info"]["state"] == "error":
            continue
        link = obj["info"]
        source = nodes.get(link["output-node-id"])
        target = nodes.get(link["input-node-id"])
        # Reject only if one of our private capture input streams got linked from an unexpected source.
        if any(target == expected_target and source != expected_source
               for expected_source, expected_target in expected):
            return False
        pair = (source, target)
        actual[pair] = actual.get(pair, 0) + 1
    return all(actual.get(link) == count for link, count in expected.items())


RECORD_RATE = 48000
MAX_TEMP_SESSIONS = 3


def _prune_temp_sessions(root: Path, keep: int = MAX_TEMP_SESSIONS) -> None:
    sessions = sorted(
        (path for path in root.glob("rec-*") if path.is_dir()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for stale in sessions[keep:]:
        shutil.rmtree(stale, ignore_errors=True)


@dataclass
class TimelineSample:
    elapsed: float
    backing_sec: float | None
    playing: bool
    is_ad: bool


def estimate_mic_latency_ms(
    backing_mono: np.ndarray,
    mic_mono: np.ndarray,
    sample_rate: int = RECORD_RATE,
    *,
    min_ms: int = 0,
    max_ms: int = 220,
) -> tuple[int | None, float]:
    """Estimate round-trip speaker->room->mic lag (ms) from faint acoustic bleed via FFT correlation."""
    n = min(backing_mono.size, mic_mono.size)
    if n < sample_rate * 2:
        return None, 0.0

    # Downsample 4x (to 12 kHz) for fast, noise-robust correlation over up to 90s of audio.
    step = 4
    sr = sample_rate // step
    max_samples = min(n, sample_rate * 90)
    b = backing_mono[:max_samples:step].astype(np.float64)
    m = mic_mono[:max_samples:step].astype(np.float64)

    # First-order high-pass pre-emphasis suppresses low room rumble & DC drift.
    b = np.diff(b, prepend=b[:1])
    m = np.diff(m, prepend=m[:1])

    b_energy = float(np.sqrt(np.mean(b * b)))
    m_energy = float(np.sqrt(np.mean(m * m)))
    if b_energy < 1e-4 or m_energy < 1e-4:
        return None, 0.0

    b -= np.mean(b)
    m -= np.mean(m)

    length = b.size
    fft_size = 1 << (2 * length - 1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(m, fft_size) * np.conj(np.fft.rfft(b, fft_size)), fft_size)

    lo = max(0, int(round(min_ms * sr / 1000.0)))
    hi = min(length - 1, int(round(max_ms * sr / 1000.0)))
    if hi <= lo + 4:
        return None, 0.0

    window = np.abs(corr[lo:hi + 1])
    best_rel = int(np.argmax(window))
    peak = float(window[best_rel])

    # Compare against noise floor excluding a +/-10ms neighborhood around the peak.
    guard = max(2, int(round(0.010 * sr)))
    mask = np.ones(window.size, dtype=bool)
    mask[max(0, best_rel - guard):min(window.size, best_rel + guard + 1)] = False
    floor = window[mask]
    if floor.size < 10:
        return None, 0.0

    median = float(np.median(floor))
    mad = float(np.median(np.abs(floor - median)))
    sigma = max(1.4826 * mad, float(np.std(floor)) * 0.25, 1e-12)
    zscore = (peak - median) / sigma
    if zscore < 6.5:
        return None, round(zscore, 2)

    lag_samples = lo + best_rel
    lag_ms = int(round(lag_samples * 1000.0 / sr))
    return lag_ms, round(zscore, 2)


def _trim_bounds(
    backing_stereo: np.ndarray,
    timeline: list[TimelineSample],
    sample_rate: int = RECORD_RATE,
) -> tuple[int, int, float | None]:
    """Compute (start_frame, end_frame, backing_video_start_sec) skipping pre-roll ads and dead silence."""
    total = backing_stereo.shape[0]
    if total == 0:
        return 0, 0, None

    # Find when the real song started (after any detected pre-roll ads).
    ad_end_elapsed = 0.0
    first_song_sample: TimelineSample | None = None
    for entry in timeline:
        if entry.is_ad:
            ad_end_elapsed = max(ad_end_elapsed, entry.elapsed + 0.25)
        elif entry.playing and entry.backing_sec is not None and entry.elapsed >= ad_end_elapsed:
            first_song_sample = entry
            break

    search_start = min(total, max(0, int(round(ad_end_elapsed * sample_rate))))

    # Scan RMS in 50 ms blocks to find first and last audible backing audio.
    block = sample_rate // 20
    mono = 0.5 * (backing_stereo[:, 0] + backing_stereo[:, 1])
    n_blocks = max(1, (total - search_start) // block)
    rms = np.zeros(n_blocks, dtype=np.float32)
    for i in range(n_blocks):
        s0 = search_start + i * block
        seg = mono[s0:s0 + block]
        rms[i] = float(np.sqrt(np.mean(seg * seg))) if seg.size else 0.0

    peak_rms = float(np.max(rms)) if rms.size else 0.0
    if peak_rms < 1e-4:
        return 0, total, first_song_sample.backing_sec if first_song_sample else None

    active = np.flatnonzero(rms > max(peak_rms * 0.012, 1e-4))
    if active.size == 0:
        return 0, total, first_song_sample.backing_sec if first_song_sample else None

    lead_in = int(0.30 * sample_rate)
    tail_out = int(0.60 * sample_rate)
    start_frame = max(search_start, search_start + int(active[0]) * block - lead_in)
    end_frame = min(total, search_start + (int(active[-1]) + 1) * block + tail_out)

    # Estimate backing video timestamp corresponding to start_frame.
    video_start: float | None = None
    if first_song_sample is not None and first_song_sample.backing_sec is not None:
        start_elapsed = start_frame / float(sample_rate)
        video_start = max(0.0, first_song_sample.backing_sec - (first_song_sample.elapsed - start_elapsed))
    return start_frame, end_frame, video_start


def _write_flac_from_array(samples: np.ndarray, output: Path, sample_rate: int = RECORD_RATE) -> None:
    """Encode float32 array (N, C) to lossless FLAC via ffmpeg."""
    channels = 1 if samples.ndim == 1 else samples.shape[1]
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = np.round(clipped * 2147483647.0).astype("<i4")
    proc = subprocess.run(
        [
            "/usr/bin/ffmpeg", "-v", "error", "-nostdin", "-y",
            "-f", "s32le", "-ar", str(sample_rate), "-ac", str(channels), "-i", "pipe:0",
            "-c:a", "flac", str(output),
        ],
        input=pcm.tobytes(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=90,
        check=False,
    )
    if proc.returncode != 0 or not output.is_file():
        raise GuideError("guide.record-save-error")


@dataclass
class RecordingMetadata:
    song_title: str = "Karaokê"
    profile_name: str = ""
    vocal_path: Path | None = None
    sync_offset: float | None = None
    sync_transposed: int = 0
    sync_tempo_drift: bool = False


class KaraokeRecorder:
    """Manage a clean PipeWire backing tap and synchronized 3-channel capture (FL, FR, Mic)."""

    def __init__(
        self,
        line_sink: str,
        *,
        mic_source: str = SOURCE,
        mic_is_sink_monitor: bool = False,
        default_latency_ms: int = 55,
        metadata: RecordingMetadata | None = None,
        temp_root: Path | None = None,
    ):
        self.line_sink = line_sink
        self.mic_source = mic_source
        self.mic_is_sink_monitor = mic_is_sink_monitor
        self.default_latency_ms = default_latency_ms
        self.metadata = metadata or RecordingMetadata()
        self.temp_root = temp_root or recordings_temp_folder()

        token = f"{os.getpid()}-{int(time.time())}"
        self.tap_sink = f"karaoke-voice-guide-tap-{token}"
        self.combine_source = f"karaoke-voice-guide-rec-{token}"
        self.session_dir = self.temp_root / f"rec-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
        self.raw_wav = self.session_dir / "capture.wav"

        self._started_at = 0.0
        self._timeline: list[TimelineSample] = []
        self._recorder_proc: subprocess.Popen | None = None
        self._finalized = False

    def _tap_options(self) -> dict:
        return {
            "combine.mode": "sink",
            "node.name": self.tap_sink,
            "node.description": "Karaoke backing tap",
            "combine.props": {"audio.position": ["FL", "FR"], "priority.session": 1},
            "stream.props": PINNED_STREAM,
            "stream.rules": [{
                "matches": [{"media.class": "Audio/Sink", "node.name": self.line_sink}],
                "actions": {"create-stream": {
                    "combine.audio.position": ["FL", "FR"],
                    "audio.position": ["FL", "FR"],
                }},
            }],
        }

    def _combine_source_options(self) -> dict:
        mic_match: dict[str, str] = {
            "media.class": "Audio/Sink" if self.mic_is_sink_monitor else "Audio/Source",
            "node.name": self.mic_source,
        }
        mic_action: dict[str, object] = {
            "combine.audio.position": ["FC"],
            "audio.position": ["MONO"],
        }
        if self.mic_is_sink_monitor:
            mic_action["stream.capture.sink"] = True
        return {
            "combine.mode": "source",
            "node.name": self.combine_source,
            "node.description": "Karaoke recording source",
            "combine.props": {"audio.position": ["FL", "FR", "FC"], "priority.session": 1},
            "stream.props": PINNED_STREAM,
            "stream.rules": [
                {
                    "matches": [{"media.class": "Audio/Sink", "node.name": self.tap_sink}],
                    "actions": {"create-stream": {
                        "combine.audio.position": ["FL", "FR"],
                        "audio.position": ["FL", "FR"],
                        "stream.capture.sink": True,
                    }},
                },
                {
                    "matches": [mic_match],
                    "actions": {"create-stream": mic_action},
                },
            ],
        }

    def start(self, stack: ExitStack) -> str:
        """Start the transparent backing tap and synchronized recorder. Returns the backing sink name."""
        self.temp_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _prune_temp_sessions(self.temp_root, keep=MAX_TEMP_SESSIONS)
        self.session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        tap_proc = stack.enter_context(child([
            "/usr/bin/pw-cli", "-m", "load-module", "libpipewire-module-combine-stream",
            json.dumps(self._tap_options()),
        ], stdin=subprocess.PIPE))

        expected_tap = {(f"output.{self.tap_sink}_{self.line_sink}", self.line_sink): 2}
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and tap_proc.poll() is None:
            if links_match(expected_tap):
                break
            time.sleep(0.08)
        else:
            raise GuideError("guide.record-start-error")

        rec_src_proc = stack.enter_context(child([
            "/usr/bin/pw-cli", "-m", "load-module", "libpipewire-module-combine-stream",
            json.dumps(self._combine_source_options()),
        ], stdin=subprocess.PIPE))

        expected_rec = {
            (self.tap_sink, f"input.{self.combine_source}_{self.tap_sink}"): 2,
            (self.mic_source, f"input.{self.combine_source}_{self.mic_source}"): 1,
        }
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and rec_src_proc.poll() is None:
            if _capture_links_ready(expected_rec):
                break
            time.sleep(0.08)
        else:
            raise GuideError("guide.record-start-error")

        self._started_at = time.monotonic()
        self._recorder_proc = stack.enter_context(child([
            "/usr/bin/pw-record",
            "--target", self.combine_source,
            "--rate", str(RECORD_RATE),
            "--channels", "3",
            "--channel-map", "FL,FR,FC",
            "--format", "s32",
            str(self.raw_wav),
        ]))
        time.sleep(0.15)
        if self._recorder_proc.poll() is not None:
            raise GuideError("guide.record-start-error")
        return self.tap_sink

    @property
    def elapsed(self) -> float:
        return max(0.0, time.monotonic() - self._started_at) if self._started_at else 0.0

    def note_position(self, backing_sec: float | None, *, playing: bool, is_ad: bool) -> None:
        if self._started_at:
            self._timeline.append(TimelineSample(self.elapsed, backing_sec, playing, is_ad))

    def _stop_recorder(self) -> None:
        proc = self._recorder_proc
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()

    def finalize(self) -> Path | None:
        """Flush capture, split into clean backing + mic FLACs, estimate latency, and write session.json."""
        if self._finalized:
            return None
        self._finalized = True
        self._stop_recorder()

        if not self.raw_wav.is_file() or self.raw_wav.stat().st_size <= 44:
            shutil.rmtree(self.session_dir, ignore_errors=True)
            return None

        try:
            with wave.open(str(self.raw_wav), "rb") as audio:
                channels = audio.getnchannels()
                sampwidth = audio.getsampwidth()
                rate = audio.getframerate()
                nframes = audio.getnframes()
                raw_bytes = audio.readframes(nframes)
        except (OSError, wave.Error):
            shutil.rmtree(self.session_dir, ignore_errors=True)
            return None

        if channels != 3 or sampwidth != 4 or nframes < rate:
            shutil.rmtree(self.session_dir, ignore_errors=True)
            return None

        data = np.frombuffer(raw_bytes, dtype="<i4").reshape(-1, 3).astype(np.float32) / 2147483648.0
        backing_full = data[:, :2]
        mic_full = data[:, 2]

        start_f, end_f, video_start = _trim_bounds(backing_full, self._timeline, rate)
        if end_f - start_f < rate:
            shutil.rmtree(self.session_dir, ignore_errors=True)
            return None

        backing_trim = backing_full[start_f:end_f]
        mic_trim = mic_full[start_f:end_f]

        mic_peak = float(np.max(np.abs(mic_trim))) if mic_trim.size else 0.0
        backing_peak = float(np.max(np.abs(backing_trim))) if backing_trim.size else 0.0
        duration = round((end_f - start_f) / float(rate), 2)

        backing_mono = 0.5 * (backing_trim[:, 0] + backing_trim[:, 1])
        auto_ms, zscore = estimate_mic_latency_ms(backing_mono, mic_trim, rate)
        latency_ms = auto_ms if auto_ms is not None else self.default_latency_ms
        latency_source = "auto" if auto_ms is not None else "default"

        backing_flac = self.session_dir / "backing.flac"
        voice_flac = self.session_dir / "voice.flac"
        _write_flac_from_array(backing_trim, backing_flac, rate)
        _write_flac_from_array(mic_trim, voice_flac, rate)
        self.raw_wav.unlink(missing_ok=True)

        vocal_path = self.metadata.vocal_path
        paired_inst = find_paired_instrumental(vocal_path) if vocal_path and vocal_path.is_file() else None
        inst_compatible = bool(
            paired_inst is not None
            and self.metadata.sync_transposed == 0
            and not self.metadata.sync_tempo_drift
        )

        # Estimate initial original-track alignment relative to recording sample 0.
        original_start_sec: float | None = None
        if video_start is not None and self.metadata.sync_offset is not None:
            original_start_sec = round(video_start + self.metadata.sync_offset, 3)

        title = clean_title(self.metadata.song_title, fallback="Karaokê")
        session_info = {
            "version": 1,
            "createdAt": datetime.now().strftime("%Y-%m-%d %H-%M"),
            "title": title,
            "profileName": self.metadata.profile_name.strip(),
            "duration": duration,
            "sampleRate": rate,
            "backingPath": str(backing_flac),
            "voicePath": str(voice_flac),
            "vocalGuidePath": str(vocal_path.resolve()) if vocal_path and vocal_path.is_file() else "",
            "instrumentalPath": str(paired_inst) if paired_inst else "",
            "instrumentalCompatible": inst_compatible,
            "syncTransposed": self.metadata.sync_transposed,
            "syncTempoDrift": self.metadata.sync_tempo_drift,
            "originalStartSec": original_start_sec,
            "detectedLatencyMs": latency_ms,
            "latencySource": latency_source,
            "latencyZScore": zscore,
            "micPeak": round(mic_peak, 4),
            "backingPeak": round(backing_peak, 4),
            "micSilent": mic_peak < 0.005,
        }
        session_file = self.session_dir / "session.json"
        session_file.write_text(json.dumps(session_info, indent=2, ensure_ascii=False), encoding="utf-8")
        return session_file
