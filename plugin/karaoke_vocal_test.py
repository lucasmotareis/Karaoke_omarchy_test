"""3-step guided vocal baseline test (comfort center -> comfortable low -> comfortable high) using live YIN pitch tracking."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

import numpy as np
from scipy import signal

from karaoke_coach import (
    FMAX_HZ,
    FMIN_HZ,
    analyze_timbre,
    classify_voice_type,
    hz_to_midi,
    midi_to_hz,
    midi_to_name,
    yin_pitch_track,
)


TEST_SR = 16000
TEST_HOP = 800        # 50 ms step -> 20 live updates/second
TEST_WIN = 1024       # 64 ms window (cleanly resolves down to ~62 Hz / C2)
TONE_SR = 24000
HOLD_FRAMES = 10      # 0.50 s sustained stability required to lock low/high notes
COMFORT_READY_FRAMES = 28  # 1.4 s of valid comfort-zone voicing
MAX_STEP_SAMPLES = TEST_SR * 30
STEPS = ("comfort", "low", "high")


def yin_frame_pitch(
    frame: np.ndarray,
    sr: int = TEST_SR,
    *,
    fmin: float = FMIN_HZ,
    fmax: float = FMAX_HZ,
    rms_gate: float = 0.012,
    thresh: float = 0.14,
) -> tuple[float, float, float]:
    """Estimate single-frame F0 via YIN with parabolic lag interpolation."""
    x = frame.astype(np.float64)
    x = x - float(np.mean(x))
    rms = math.sqrt(float(np.mean(x * x)))
    if rms < rms_gate:
        return 0.0, 1.0, rms

    win = x.size
    half = win // 2
    tau_min = max(2, int(sr / fmax))
    tau_max = min(half - 1, int(sr / fmin))
    if tau_max <= tau_min + 2:
        return 0.0, 1.0, rms

    fft_len = 1 << win.bit_length()
    x1 = x[:half]
    acf = np.fft.irfft(np.fft.rfft(x, fft_len) * np.conj(np.fft.rfft(x1, fft_len)), fft_len)[:tau_max + 2]
    cs = np.concatenate(([0.0], np.cumsum(x * x)))
    taus = np.arange(tau_max + 2)
    d = np.maximum(0.0, cs[half] + (cs[half + taus] - cs[taus]) - 2.0 * acf)
    d[0] = 0.0

    cmnd = np.ones_like(d)
    running = np.cumsum(d[1:])
    denom = np.where(running > 1e-12, running, 1.0)
    cmnd[1:] = d[1:] * np.arange(1, tau_max + 2, dtype=np.float64) / denom

    sub = cmnd[tau_min:tau_max + 1]
    below = np.flatnonzero(sub < thresh)
    if below.size > 0:
        tau = int(below[0]) + tau_min
        while tau + 1 <= tau_max and cmnd[tau + 1] < cmnd[tau]:
            tau += 1
    else:
        tau = int(np.argmin(sub)) + tau_min
        if cmnd[tau] > thresh + 0.04:
            return 0.0, float(cmnd[tau]), rms

    if tau_min < tau < tau_max:
        y0, y1, y2 = cmnd[tau - 1], cmnd[tau], cmnd[tau + 1]
        denom_p = 2.0 * (2.0 * y1 - y2 - y0)
        delta = (y2 - y0) / denom_p if abs(denom_p) > 1e-12 else 0.0
        tau_ref = tau + max(-0.5, min(0.5, delta))
    else:
        tau_ref = float(tau)

    hz = sr / tau_ref
    if fmin <= hz <= fmax:
        return float(hz), float(cmnd[tau]), rms
    return 0.0, float(cmnd[tau]), rms


def synthesize_guide_tone(midi_note: int, *, duration_sec: float = 0.90, sr: int = TONE_SR) -> bytes:
    """Synthesize a soft, warm electric-piano-like reference note as s16le mono PCM bytes."""
    midi_clamped = max(36, min(84, int(midi_note)))
    freq = midi_to_hz(midi_clamped)
    n = int(round(duration_sec * sr))
    t = np.arange(n, dtype=np.float64) / float(sr)

    # Gentle decaying harmonics so the reference sounds musical rather than a harsh buzz.
    sig = (
        1.00 * np.sin(2.0 * np.pi * freq * t) * np.exp(-1.2 * t)
        + 0.30 * np.sin(2.0 * np.pi * 2.0 * freq * t) * np.exp(-2.8 * t)
        + 0.10 * np.sin(2.0 * np.pi * 3.0 * freq * t) * np.exp(-4.5 * t)
    )
    attack = max(1, int(0.025 * sr))
    release = max(1, int(0.100 * sr))
    env = np.ones(n, dtype=np.float64)
    env[:attack] = np.linspace(0.0, 1.0, attack)
    env[-release:] = np.linspace(1.0, 0.0, release)
    sig *= env
    peak = float(np.max(np.abs(sig))) or 1.0
    pcm = np.clip((sig / peak) * 0.28, -1.0, 1.0)
    return (pcm * 32767.0).astype("<i2").tobytes()


@dataclass
class StepFrameUpdate:
    step: str
    mic_level: float
    live_midi: float | None
    live_note: str
    live_cents: int
    stable_progress: float
    just_locked: bool
    step_ready: bool
    comfort_center_midi: float | None
    lowest_midi: int | None
    highest_midi: int | None
    guide_midi: int

    def to_event(self) -> dict:
        center = round(self.comfort_center_midi, 1) if self.comfort_center_midi is not None else None
        return {
            "type": "tick",
            "step": self.step,
            "micLevel": round(self.mic_level, 3),
            "liveNote": self.live_note,
            "liveMidi": round(self.live_midi, 2) if self.live_midi is not None else None,
            "liveCents": self.live_cents,
            "stableProgress": round(self.stable_progress, 2),
            "justLocked": self.just_locked,
            "stepReady": self.step_ready,
            "comfortCenterMidi": center,
            "comfortCenterNote": midi_to_name(int(round(center))) if center is not None else "",
            "lowestMidi": self.lowest_midi,
            "lowestNote": midi_to_name(self.lowest_midi) if self.lowest_midi is not None else "",
            "highestMidi": self.highest_midi,
            "highestNote": midi_to_name(self.highest_midi) if self.highest_midi is not None else "",
            "guideMidi": self.guide_midi,
            "guideNote": midi_to_name(self.guide_midi),
        }


class VocalTestSession:
    """Interactive 3-step vocal baseline test state machine operating on 50 ms mono frames."""

    def __init__(self, sr: int = TEST_SR) -> None:
        self.sr = sr
        self.step = "comfort"
        self._ring = np.zeros(TEST_WIN, dtype=np.float32)
        self._hp_sos = signal.butter(4, 65.0, btype="highpass", fs=sr, output="sos")
        self._hp_zi = signal.sosfilt_zi(self._hp_sos) * 0.0

        self._recent_midis: deque[float] = deque(maxlen=3)
        self._stable_run: list[float] = []
        self._blink_misses = 0
        self._blank_hops = 0

        self._comfort_midis: list[float] = []
        self.comfort_center_midi: float | None = None
        self.comfort_p10_midi: float | None = None
        self.comfort_p90_midi: float | None = None
        self.lowest_midi: int | None = None
        self.highest_midi: int | None = None
        self.guide_midi: int = 53  # F3 default until comfort center is measured

        self._step_audio: dict[str, list[np.ndarray]] = {s: [] for s in STEPS}
        self._step_samples: dict[str, int] = {s: 0 for s in STEPS}

    def set_step(self, step: str) -> None:
        if step not in STEPS:
            raise ValueError(f"Unknown vocal test step: {step}")
        self.step = step
        self._reset_live_tracker()
        anchor = int(round(self.comfort_center_midi)) if self.comfort_center_midi is not None else 53
        if step == "comfort":
            self.guide_midi = anchor
        elif step == "low":
            self.guide_midi = max(36, anchor - 2)
        elif step == "high":
            self.guide_midi = min(84, anchor + 2)

    def retry_step(self) -> None:
        self._reset_live_tracker()
        self._step_audio[self.step] = []
        self._step_samples[self.step] = 0
        if self.step == "comfort":
            self._comfort_midis.clear()
            self.comfort_center_midi = None
            self.comfort_p10_midi = None
            self.comfort_p90_midi = None
        elif self.step == "low":
            self.lowest_midi = None
            anchor = int(round(self.comfort_center_midi)) if self.comfort_center_midi is not None else 53
            self.guide_midi = max(36, anchor - 2)
        elif self.step == "high":
            self.highest_midi = None
            anchor = int(round(self.comfort_center_midi)) if self.comfort_center_midi is not None else 53
            self.guide_midi = min(84, anchor + 2)

    def nudge_guide(self, delta: int) -> int:
        self.guide_midi = max(36, min(84, self.guide_midi + int(delta)))
        return self.guide_midi

    def blank_for_seconds(self, seconds: float) -> None:
        hops = max(1, int(math.ceil(seconds / (TEST_HOP / float(self.sr)))))
        self._blank_hops = max(self._blank_hops, hops)
        self._reset_live_tracker()

    def _reset_live_tracker(self) -> None:
        self._recent_midis.clear()
        self._stable_run.clear()
        self._blink_misses = 0

    def _search_bounds_hz(self) -> tuple[float, float]:
        if self.step == "comfort" or self.comfort_center_midi is None:
            return FMIN_HZ, FMAX_HZ
        anchor = self.comfort_center_midi
        if self.step == "low":
            lo_m = max(36.0, anchor - 18.0)
            hi_m = min(84.0, anchor + 5.0)
            return max(FMIN_HZ, midi_to_hz(lo_m) * 0.96), min(FMAX_HZ, midi_to_hz(hi_m) * 1.04)
        lo_m = max(36.0, anchor - 5.0)
        hi_m = min(84.0, anchor + 22.0)
        return max(FMIN_HZ, midi_to_hz(lo_m) * 0.96), min(FMAX_HZ, midi_to_hz(hi_m) * 1.04)

    def _step_ready(self) -> bool:
        if self.step == "comfort":
            return self.comfort_center_midi is not None and len(self._comfort_midis) >= COMFORT_READY_FRAMES
        if self.step == "low":
            return self.lowest_midi is not None
        return self.highest_midi is not None

    def process_chunk(self, chunk: np.ndarray) -> StepFrameUpdate:
        """Process a mono float32 chunk (typically 800 samples = 50 ms) and return live state."""
        samples = np.asarray(chunk, dtype=np.float32)
        if samples.size == 0:
            return StepFrameUpdate(
                step=self.step, mic_level=0.0, live_midi=None, live_note="", live_cents=0,
                stable_progress=0.0, just_locked=False, step_ready=self._step_ready(),
                comfort_center_midi=self.comfort_center_midi, lowest_midi=self.lowest_midi,
                highest_midi=self.highest_midi, guide_midi=self.guide_midi,
            )

        filtered, self._hp_zi = signal.sosfilt(self._hp_sos, samples.astype(np.float64), zi=self._hp_zi)
        filtered32 = filtered.astype(np.float32)

        if filtered32.size >= TEST_WIN:
            self._ring[:] = filtered32[-TEST_WIN:]
        else:
            shift = filtered32.size
            self._ring[:-shift] = self._ring[shift:]
            self._ring[-shift:] = filtered32

        raw_rms = math.sqrt(float(np.mean(filtered32 * filtered32)))
        mic_level = min(1.0, raw_rms / 0.18)

        if self._blank_hops > 0:
            self._blank_hops -= 1
            return StepFrameUpdate(
                step=self.step, mic_level=mic_level, live_midi=None, live_note="", live_cents=0,
                stable_progress=0.0, just_locked=False, step_ready=self._step_ready(),
                comfort_center_midi=self.comfort_center_midi, lowest_midi=self.lowest_midi,
                highest_midi=self.highest_midi, guide_midi=self.guide_midi,
            )

        # Keep clean audio for timbre estimation and optional MCP listening (exclude reference-tone blanking).
        if self._step_samples[self.step] < MAX_STEP_SAMPLES:
            take = min(filtered32.size, MAX_STEP_SAMPLES - self._step_samples[self.step])
            self._step_audio[self.step].append(filtered32[:take].copy())
            self._step_samples[self.step] += take

        fmin, fmax = self._search_bounds_hz()
        thresh = 0.14 if self.step == "comfort" else 0.13
        hz, _, _ = yin_frame_pitch(self._ring, self.sr, fmin=fmin, fmax=fmax, rms_gate=0.012, thresh=thresh)

        just_locked = False
        live_midi: float | None = None
        live_note = ""
        live_cents = 0
        stable_progress = 0.0

        if hz > 0.0:
            m = hz_to_midi(hz)
            self._recent_midis.append(m)
            smooth_m = float(np.median(self._recent_midis)) if len(self._recent_midis) >= 2 else m
            nearest = int(round(smooth_m))
            live_midi = smooth_m
            live_note = midi_to_name(nearest)
            live_cents = int(round((smooth_m - nearest) * 100.0))

            if self.step == "comfort":
                self._comfort_midis.append(smooth_m)
                if len(self._comfort_midis) >= 8:
                    arr = np.array(self._comfort_midis, dtype=np.float64)
                    med = float(np.median(arr))
                    cluster = arr[np.abs(arr - med) <= 7.0]
                    if cluster.size >= 8:
                        self.comfort_center_midi = float(np.median(cluster))
                        self.comfort_p10_midi = float(np.percentile(cluster, 10))
                        self.comfort_p90_midi = float(np.percentile(cluster, 90))
                        self.guide_midi = int(round(self.comfort_center_midi))
                stable_progress = min(1.0, len(self._comfort_midis) / float(COMFORT_READY_FRAMES))
            else:
                self._blink_misses = 0
                if not self._stable_run:
                    self._stable_run = [smooth_m]
                else:
                    run_med = float(np.median(self._stable_run))
                    if abs(smooth_m - run_med) <= 0.55:
                        self._stable_run.append(smooth_m)
                    else:
                        self._stable_run = [smooth_m]

                stable_progress = min(1.0, len(self._stable_run) / float(HOLD_FRAMES))
                if len(self._stable_run) >= HOLD_FRAMES:
                    locked = int(round(float(np.median(self._stable_run))))
                    anchor = int(round(self.comfort_center_midi)) if self.comfort_center_midi is not None else locked
                    if self.step == "low" and locked <= anchor + 1:
                        if self.lowest_midi is None or locked < self.lowest_midi:
                            self.lowest_midi = locked
                            just_locked = True
                    elif self.step == "high" and locked >= anchor - 1:
                        if self.highest_midi is None or locked > self.highest_midi:
                            self.highest_midi = locked
                            just_locked = True
        else:
            if self.step != "comfort":
                self._blink_misses += 1
                if self._blink_misses > 1:
                    self._stable_run.clear()
                    self._recent_midis.clear()
                stable_progress = min(1.0, len(self._stable_run) / float(HOLD_FRAMES))
            else:
                stable_progress = min(1.0, len(self._comfort_midis) / float(COMFORT_READY_FRAMES))

        return StepFrameUpdate(
            step=self.step,
            mic_level=mic_level,
            live_midi=live_midi,
            live_note=live_note,
            live_cents=live_cents,
            stable_progress=stable_progress,
            just_locked=just_locked,
            step_ready=self._step_ready(),
            comfort_center_midi=self.comfort_center_midi,
            lowest_midi=self.lowest_midi,
            highest_midi=self.highest_midi,
            guide_midi=self.guide_midi,
        )

    def combined_audio(self) -> np.ndarray:
        parts: list[np.ndarray] = []
        gap = np.zeros(int(0.25 * self.sr), dtype=np.float32)
        for step in STEPS:
            if self._step_audio[step]:
                if parts:
                    parts.append(gap)
                parts.append(np.concatenate(self._step_audio[step]))
        return np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)

    def build_result(self) -> dict:
        """Assemble the final baseline vocal assessment payload from captured steps."""
        if self.comfort_center_midi is None and self.lowest_midi is None and self.highest_midi is None:
            return {"ok": False, "reason": "no-voice"}

        if self.comfort_center_midi is not None:
            med = float(self.comfort_center_midi)
        elif self.lowest_midi is not None and self.highest_midi is not None:
            med = 0.5 * (self.lowest_midi + self.highest_midi)
        else:
            med = float(self.lowest_midi if self.lowest_midi is not None else self.highest_midi)

        low = int(self.lowest_midi) if self.lowest_midi is not None else int(round(self.comfort_p10_midi if self.comfort_p10_midi is not None else med - 3))
        high = int(self.highest_midi) if self.highest_midi is not None else int(round(self.comfort_p90_midi if self.comfort_p90_midi is not None else med + 3))
        low = min(low, int(round(med)))
        high = max(high, int(round(med)))

        span = max(0, high - low)
        p10 = float(self.comfort_p10_midi) if self.comfort_p10_midi is not None else med
        p90 = float(self.comfort_p90_midi) if self.comfort_p90_midi is not None else med

        if span >= 8:
            inner_lo = float(low + max(1, round(span * 0.20)))
            inner_hi = float(high - max(1, round(span * 0.20)))
            c_low = max(float(low), max(med - 7.0, min(p10, inner_lo)))
            c_high = min(float(high), min(med + 7.0, max(p90, inner_hi)))
        else:
            c_low = max(float(low), min(p10, med))
            c_high = min(float(high), max(p90, med))

        c_low = min(c_low, med)
        c_high = max(c_high, med)

        audio = self.combined_audio()
        timbre = {"spectralCentroidHz": 1400.0, "spectralRolloff85Hz": 2800.0, "h1MinusH2Db": 0.0}
        if audio.size >= TEST_WIN * 4:
            f0, _, _ = yin_pitch_track(audio, self.sr)
            if np.any(f0 > 0):
                t_est = analyze_timbre(audio, f0, self.sr)
                if t_est.get("spectralCentroidHz", 0.0) > 0:
                    timbre = t_est

        voice_type = classify_voice_type(
            med, low, high,
            spectral_centroid_hz=float(timbre.get("spectralCentroidHz") or 1400.0),
            songs_count=0,
        )

        return {
            "ok": True,
            "lowestMidi": low,
            "lowestNote": midi_to_name(low),
            "highestMidi": high,
            "highestNote": midi_to_name(high),
            "spanSemitones": span,
            "comfortLowMidi": round(c_low, 1),
            "comfortLowNote": midi_to_name(int(round(c_low))),
            "comfortHighMidi": round(c_high, 1),
            "comfortHighNote": midi_to_name(int(round(c_high))),
            "medianMidi": round(med, 1),
            "medianNote": midi_to_name(int(round(med))),
            "medianHz": round(midi_to_hz(med), 1),
            "voiceType": voice_type,
            "timbre": timbre,
        }
