"""Local DSP vocal coach: bleed cancellation, YIN F0 tracking (C2-C6), melody scoring vs Voz-guia, timbre, and voice classification."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path

import numpy as np
from scipy import signal

from karaoke_paths import clips_cache_folder


ANALYSIS_SR = 16000
HOP = 160           # 10 ms frame step
WIN = 1024          # 64 ms window (covers down to ~62 Hz cleanly)
FMIN_HZ = 65.0      # C2
FMAX_HZ = 1050.0    # C6 (covers deep Bass through high Soprano)
NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


def hz_to_midi(hz: float) -> float:
    return 69.0 + 12.0 * math.log2(hz / 440.0)


def midi_to_hz(midi: float) -> float:
    return 440.0 * (2.0 ** ((midi - 69.0) / 12.0))


def midi_to_name(midi: int) -> str:
    return f"{NOTE_NAMES[midi % 12]}{(midi // 12) - 1}"


def name_to_midi(name: str) -> int:
    text = name.strip()
    if len(text) < 2:
        raise ValueError(f"Invalid note: {name}")
    pitch = text[:-1].upper().replace("DB", "C#").replace("EB", "D#").replace("GB", "F#").replace("AB", "G#").replace("BB", "A#")
    octave = int(text[-1])
    return (octave + 1) * 12 + NOTE_NAMES.index(pitch)


def format_mmss(seconds: float) -> str:
    whole = max(0, int(round(seconds)))
    return f"{whole // 60}:{whole % 60:02d}"


def decode_mono(path: Path, sr: int = ANALYSIS_SR, *, start_sec: float = 0.0, max_sec: float = 420.0) -> np.ndarray:
    cmd = ["/usr/bin/ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file"]
    if start_sec > 0.005:
        cmd.extend(["-ss", f"{start_sec:.3f}"])
    cmd.extend(["-i", str(path.resolve()), "-t", f"{max_sec:.3f}"])
    if start_sec < -0.005:
        delay_ms = round(-start_sec * 1000.0)
        cmd.extend(["-af", f"adelay={delay_ms}:all=1"])
    cmd.extend(["-ar", str(sr), "-ac", "1", "-f", "f32le", "-"])
    raw = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=45)
    return np.frombuffer(raw, dtype=np.float32)


def cancel_room_bleed(voice: np.ndarray, backing: np.ndarray, lag_ms: int, sr: int = ANALYSIS_SR) -> tuple[np.ndarray, float]:
    """Fit a linear FIR room-bleed filter around lag_ms on non-singing blocks and subtract bleed."""
    n = min(voice.size, backing.size)
    if n < sr * 2:
        return voice.astype(np.float32), 0.0

    v = voice[:n].astype(np.float64)
    b = backing[:n].astype(np.float64)

    lag_start = max(0, int(round((lag_ms - 10) * sr / 1000.0)))
    n_taps = int(round(55 * sr / 1000.0))

    block = sr // 10
    n_blocks = n // block
    if n_blocks < 10:
        return voice.astype(np.float32), 0.0

    b_rms = np.array([math.sqrt(float(np.mean(b[i * block:(i + 1) * block] ** 2))) for i in range(n_blocks)])
    v_rms = np.array([math.sqrt(float(np.mean(v[i * block:(i + 1) * block] ** 2))) for i in range(n_blocks)])

    valid_b = b_rms > max(float(np.percentile(b_rms, 30)), 1e-4)
    if int(np.sum(valid_b)) < 8:
        return voice.astype(np.float32), 0.0

    ratios = np.where(valid_b, v_rms / np.maximum(b_rms, 1e-6), np.inf)
    bleed_blocks = np.argsort(ratios)[:max(8, min(40, int(np.sum(valid_b) * 0.25)))]

    xtx = np.eye(n_taps, dtype=np.float64) * 1e-4
    xtv = np.zeros(n_taps, dtype=np.float64)
    for bi in bleed_blocks:
        s0 = max(lag_start + n_taps, int(bi) * block)
        s1 = min(n, (int(bi) + 1) * block)
        if s1 - s0 < n_taps:
            continue
        target = v[s0:s1]
        X = np.empty((s1 - s0, n_taps), dtype=np.float64)
        for k in range(n_taps):
            X[:, k] = b[s0 - lag_start - k:s1 - lag_start - k]
        xtx += X.T @ X
        xtv += X.T @ target

    try:
        h = np.linalg.solve(xtx, xtv)
    except np.linalg.LinAlgError:
        return voice.astype(np.float32), 0.0

    b_shifted = np.zeros(n, dtype=np.float64)
    if lag_start > 0:
        b_shifted[lag_start:] = b[:-lag_start]
    else:
        b_shifted[:] = b
    bleed_est = signal.lfilter(h, [1.0], b_shifted)
    clean = (v - bleed_est).astype(np.float32)

    before = float(np.mean([np.mean(v[int(bi) * block:(int(bi) + 1) * block] ** 2) for bi in bleed_blocks]))
    after = float(np.mean([np.mean(clean[int(bi) * block:(int(bi) + 1) * block] ** 2) for bi in bleed_blocks]))
    reduction_db = 10.0 * math.log10(max(before, 1e-12) / max(after, 1e-12))
    if reduction_db < 0.0:
        return voice.astype(np.float32), 0.0
    return clean, round(reduction_db, 1)


def yin_pitch_track(
    audio: np.ndarray,
    sr: int = ANALYSIS_SR,
    *,
    hop: int = HOP,
    win: int = WIN,
    fmin: float = FMIN_HZ,
    fmax: float = FMAX_HZ,
    thresh: float = 0.14,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """YIN F0 estimator with FFT autocorrelation and parabolic lag interpolation."""
    tau_min = max(2, int(sr / fmax))
    tau_max = min(win // 2, int(sr / fmin))
    n_frames = max(0, (audio.size - win) // hop)
    f0 = np.zeros(n_frames, dtype=np.float64)
    conf = np.ones(n_frames, dtype=np.float64)
    rms = np.zeros(n_frames, dtype=np.float64)
    half = win // 2
    fft_len = 1 << win.bit_length()
    taus = np.arange(tau_max + 2)
    denom_idx = np.arange(1, tau_max + 2, dtype=np.float64)

    for i in range(n_frames):
        frame = audio[i * hop:i * hop + win].astype(np.float64)
        frame = frame - float(np.mean(frame))
        e = math.sqrt(float(np.mean(frame * frame)))
        rms[i] = e
        if e < 0.008:
            continue

        x1 = frame[:half]
        acf = np.fft.irfft(np.fft.rfft(frame, fft_len) * np.conj(np.fft.rfft(x1, fft_len)), fft_len)[:tau_max + 2]
        cs = np.concatenate(([0.0], np.cumsum(frame * frame)))
        d = np.maximum(0.0, cs[half] + (cs[half + taus] - cs[taus]) - 2.0 * acf)
        d[0] = 0.0

        cmnd = np.ones_like(d)
        cmnd[1:] = d[1:] * denom_idx / np.maximum(np.cumsum(d[1:]), 1e-12)

        sub = cmnd[tau_min:tau_max + 1]
        below = np.flatnonzero(sub < thresh)
        if below.size > 0:
            tau = tau_min + int(below[0])
            while tau + 1 <= tau_max and cmnd[tau + 1] < cmnd[tau]:
                tau += 1
        else:
            tau = tau_min + int(np.argmin(sub))

        min_val = float(cmnd[tau])
        conf[i] = min_val
        if min_val < thresh:
            if tau_min < tau < tau_max:
                left, center, right = cmnd[tau - 1], cmnd[tau], cmnd[tau + 1]
                denom = left - 2.0 * center + right
                delta = 0.5 * (left - right) / denom if abs(denom) > 1e-12 else 0.0
                tau_f = tau + max(-0.5, min(0.5, delta))
            else:
                tau_f = float(tau)
            f0[i] = sr / tau_f
    return f0, conf, rms


def _smooth_f0(f0: np.ndarray, rms: np.ndarray, *, rms_floor: float = 0.012) -> np.ndarray:
    if f0.size == 0:
        return f0.copy()
    active_thresh = max(rms_floor, float(np.percentile(rms, 60)) * 0.42)
    gated = np.where(rms >= active_thresh, f0, 0.0)
    out = gated.copy()
    for i in range(2, gated.size - 2):
        if gated[i] > 0:
            neigh = gated[i - 2:i + 3]
            nz = neigh[neigh > 0]
            out[i] = float(np.median(nz)) if nz.size >= 3 else 0.0
    return out


def extract_sustained_notes(f0: np.ndarray, rms: np.ndarray, hop_sec: float = HOP / ANALYSIS_SR) -> list[dict]:
    notes: list[dict] = []
    i = 0
    n = f0.size
    while i < n:
        if f0[i] <= 0:
            i += 1
            continue
        start = i
        midi_vals = [hz_to_midi(float(f0[i]))]
        j = i + 1
        while j < n and f0[j] > 0:
            m = hz_to_midi(float(f0[j]))
            if abs(m - float(np.median(midi_vals))) > 0.85:
                break
            midi_vals.append(m)
            j += 1
        dur = (j - start) * hop_sec
        if dur >= 0.14:
            arr = np.array(midi_vals, dtype=np.float64)
            med_m = float(np.median(arr))
            nearest = int(round(med_m))
            notes.append({
                "start": round(start * hop_sec, 2),
                "dur": round(dur, 2),
                "midi": med_m,
                "nearestMidi": nearest,
                "note": midi_to_name(nearest),
                "centsErr": round((med_m - nearest) * 100.0, 1),
                "stabilityCents": round(float(np.std(arr) * 100.0), 1),
                "rms": float(np.mean(rms[start:j])),
            })
        i = j
    return notes


def analyze_timbre(clean: np.ndarray, f0: np.ndarray, sr: int = ANALYSIS_SR, hop: int = HOP) -> dict:
    n_fft = 2048
    win = np.hanning(n_fft)
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    centroids, rolloffs, h1_h2 = [], [], []

    voiced_idx = np.flatnonzero(f0 > 0)
    if voiced_idx.size > 400:
        voiced_idx = voiced_idx[np.linspace(0, voiced_idx.size - 1, 400, dtype=int)]

    for idx in voiced_idx:
        s = int(idx) * hop
        if s + n_fft > clean.size:
            continue
        spec = np.abs(np.fft.rfft(clean[s:s + n_fft] * win))
        power = spec * spec
        total_p = float(np.sum(power))
        if total_p < 1e-8:
            continue
        centroids.append(float(np.sum(freqs * spec) / (np.sum(spec) + 1e-12)))
        cs = np.cumsum(power) / total_p
        rolloffs.append(float(freqs[min(freqs.size - 1, int(np.searchsorted(cs, 0.85)))]))

        f = float(f0[idx])
        if 70.0 <= f <= 700.0:
            def peak_db(target_hz: float) -> float:
                m = (freqs >= target_hz - 18.0) & (freqs <= target_hz + 18.0)
                return 20.0 * math.log10(float(np.max(spec[m])) + 1e-12) if np.any(m) else -100.0
            h1_h2.append(peak_db(f) - peak_db(2.0 * f))

    return {
        "spectralCentroidHz": round(float(np.median(centroids)), 1) if centroids else 0.0,
        "spectralRolloff85Hz": round(float(np.median(rolloffs)), 1) if rolloffs else 0.0,
        "h1MinusH2Db": round(float(np.median(h1_h2)), 1) if h1_h2 else 0.0,
    }


def _compare_with_guide(
    singer_f0: np.ndarray,
    guide_audio: np.ndarray,
    *,
    latency_ms: int,
    hop_sec: float = HOP / ANALYSIS_SR,
) -> dict | None:
    """Compare singer F0 track frame-by-frame against aligned isolated Voz-guia F0."""
    sos = signal.butter(4, 75.0, btype="highpass", fs=ANALYSIS_SR, output="sos")
    guide_hp = signal.sosfiltfilt(sos, guide_audio).astype(np.float32) if guide_audio.size > 64 else guide_audio
    g_f0_raw, _, g_rms = yin_pitch_track(guide_hp, ANALYSIS_SR)
    g_f0 = _smooth_f0(g_f0_raw, g_rms, rms_floor=0.010)

    # Shift singer track earlier by latency_ms so frames match guide timeline.
    shift_frames = int(round(latency_ms / 1000.0 / hop_sec))
    if shift_frames > 0:
        s_aligned = singer_f0[shift_frames:]
        g_aligned = g_f0[:s_aligned.size]
    elif shift_frames < 0:
        g_aligned = g_f0[-shift_frames:]
        s_aligned = singer_f0[:g_aligned.size]
    else:
        n = min(singer_f0.size, g_f0.size)
        s_aligned, g_aligned = singer_f0[:n], g_f0[:n]

    n = min(s_aligned.size, g_aligned.size)
    if n < 50:
        return None
    s_aligned, g_aligned = s_aligned[:n], g_aligned[:n]

    both = (s_aligned > 0) & (g_aligned > 0)
    overlap_count = int(np.sum(both))
    if overlap_count < 80:  # < 0.8 s of mutual vocal overlap
        return None

    s_midi = np.array([hz_to_midi(float(x)) for x in s_aligned[both]])
    g_midi = np.array([hz_to_midi(float(x)) for x in g_aligned[both]])
    raw_diff = s_midi - g_midi

    # Detect octave transposition (-1, 0, +1); only adopt +/-1 if clearly cleaner (>= 4 semitones better).
    err0 = float(np.median(np.abs(raw_diff)))
    best_oct = 0
    best_med = err0
    for oct_shift in (-1, 1):
        med_err = float(np.median(np.abs(raw_diff - 12.0 * oct_shift)))
        if med_err + 4.0 < best_med:
            best_med = med_err
            best_oct = oct_shift

    err_cents = (raw_diff - 12.0 * best_oct) * 100.0
    abs_cents = np.abs(err_cents)
    # Reject wild outliers (> 450 cents = momentary tracking glitches or ad-libs) from bias, keep in score.
    frame_scores = np.clip(100.0 * (1.0 - np.maximum(0.0, abs_cents - 25.0) / 95.0), 0.0, 100.0)
    melody_score = round(float(np.mean(frame_scores)), 1)
    in_tune_pct = round(100.0 * float(np.mean(abs_cents <= 50.0)), 1)
    reasonable = err_cents[abs_cents <= 250.0]
    bias_cents = round(float(np.median(reasonable)), 1) if reasonable.size >= 20 else 0.0
    mean_abs = round(float(np.mean(np.minimum(abs_cents, 300.0))), 1)

    # Find best and focus 5-second windows
    both_idx = np.flatnonzero(both)
    win_scores: list[tuple[float, float, float]] = []
    win_frames = int(round(5.0 / hop_sec))
    for start in range(0, n - win_frames + 1, win_frames):
        mask = (both_idx >= start) & (both_idx < start + win_frames)
        if int(np.sum(mask)) < 45:
            continue
        w_score = float(np.mean(frame_scores[mask]))
        w_bias = float(np.median(err_cents[mask]))
        win_scores.append((w_score, start * hop_sec, w_bias))

    win_scores.sort(key=lambda item: item[0])
    focus_moments = [
        {"time": format_mmss(t), "score": round(sc, 1), "biasCents": round(b, 1)}
        for sc, t, b in win_scores[:3]
        if sc < 82.0
    ]
    best_moments = [
        {"time": format_mmss(t), "score": round(sc, 1), "biasCents": round(b, 1)}
        for sc, t, b in reversed(win_scores[-3:])
        if sc >= 70.0
    ]

    return {
        "melodyScore": melody_score,
        "inTunePct": in_tune_pct,
        "meanAbsCents": mean_abs,
        "biasCents": bias_cents,
        "octaveShift": best_oct,
        "overlapSeconds": round(overlap_count * hop_sec, 1),
        "bestMoments": best_moments,
        "focusMoments": focus_moments,
    }


def classify_voice_type(
    median_midi: float,
    lowest_midi: int,
    highest_midi: int,
    *,
    spectral_centroid_hz: float = 1400.0,
    songs_count: int = 1,
) -> dict:
    """Classify vocal fach from median pitch, verified range, and spectral brightness."""
    if median_midi < 49.5 and lowest_midi <= 43:
        code, pt, en = "bass", "Baixo", "Bass"
    elif median_midi < 55.5:
        code, pt, en = "baritone", "Barítono", "Baritone"
    elif median_midi < 60.5:
        if lowest_midi <= 49 or spectral_centroid_hz < 1550.0:
            code, pt, en = "tenor", "Tenor", "Tenor"
        else:
            code, pt, en = "contralto", "Contralto", "Contralto"
    elif median_midi < 65.5:
        if lowest_midi <= 53 and spectral_centroid_hz < 1650.0:
            code, pt, en = "contralto", "Contralto", "Contralto"
        else:
            code, pt, en = "mezzo", "Mezzo-Soprano", "Mezzo-Soprano"
    else:
        code, pt, en = "soprano", "Soprano", "Soprano"

    if songs_count >= 3:
        confidence = "high"
    elif songs_count == 2:
        confidence = "medium"
    elif songs_count == 1:
        confidence = "low"
    else:
        confidence = "baseline"

    return {
        "code": code,
        "labelPt": pt,
        "labelEn": en,
        "confidence": confidence,
    }


def _register_breakdown(notes: list[dict]) -> dict:
    if not notes:
        return {}
    midis = sorted(n["nearestMidi"] for n in notes)
    lo = midis[max(0, int(len(midis) * 0.05))]
    hi = midis[min(len(midis) - 1, int(len(midis) * 0.95))]
    span = max(3, hi - lo)
    cut1 = lo + span // 3
    cut2 = lo + (2 * span) // 3

    buckets = [
        ("low", [n for n in notes if n["nearestMidi"] <= cut1]),
        ("mid", [n for n in notes if cut1 < n["nearestMidi"] <= cut2]),
        ("high", [n for n in notes if n["nearestMidi"] > cut2]),
    ]
    result = {}
    for name, subset in buckets:
        if not subset:
            continue
        sub_midis = [x["nearestMidi"] for x in subset]
        result[name] = {
            "range": f"{midi_to_name(min(sub_midis))}–{midi_to_name(max(sub_midis))}",
            "totalSec": round(sum(x["dur"] for x in subset), 1),
            "meanAbsCents": round(float(np.mean([abs(x["centsErr"]) for x in subset])), 1),
            "stabilityCents": round(float(np.median([x["stabilityCents"] for x in subset])), 1),
        }
    return result


def analyze_recording_files(
    voice_path: Path,
    *,
    backing_path: Path | None = None,
    vocal_guide_path: Path | None = None,
    latency_ms: int = 55,
    original_start_sec: float | None = None,
    sync_tempo_drift: bool = False,
    song_title: str = "Karaokê",
) -> dict:
    """Run full local acoustic & melody analysis on a recorded vocal track."""
    voice = decode_mono(voice_path, ANALYSIS_SR)
    if voice.size < ANALYSIS_SR:
        return {
            "songTitle": song_title,
            "ok": False,
            "reason": "too-short",
        }

    bleed_db = 0.0
    clean = voice
    if backing_path is not None and backing_path.is_file():
        backing = decode_mono(backing_path, ANALYSIS_SR)
        clean, bleed_db = cancel_room_bleed(voice, backing, latency_ms, ANALYSIS_SR)

    sos = signal.butter(4, 70.0, btype="highpass", fs=ANALYSIS_SR, output="sos")
    clean_hp = signal.sosfiltfilt(sos, clean).astype(np.float32) if clean.size > 64 else clean

    f0_raw, _, rms = yin_pitch_track(clean_hp, ANALYSIS_SR)
    f0 = _smooth_f0(f0_raw, rms)
    voiced_hz = f0[f0 > 0]
    if voiced_hz.size < 30:
        return {
            "songTitle": song_title,
            "ok": False,
            "reason": "no-voice",
        }

    notes = extract_sustained_notes(f0, rms)
    dur_by_midi: dict[int, float] = {}
    for item in notes:
        m = item["nearestMidi"]
        dur_by_midi[m] = dur_by_midi.get(m, 0.0) + item["dur"]

    # Verified notes (>= 0.22s total sustained across the song, trimming isolated artifacts)
    verified_midis = sorted(m for m, d in dur_by_midi.items() if d >= 0.22)
    voiced_midi = np.array([hz_to_midi(float(x)) for x in voiced_hz], dtype=np.float64)
    p10, p25, p50, p75, p90 = [float(x) for x in np.percentile(voiced_midi, [10, 25, 50, 75, 90])]

    # Trim extreme outliers > 7 semitones beyond p10..p90 when estimating verified range
    filtered_midis = [m for m in verified_midis if (p10 - 7.0) <= m <= (p90 + 7.0)] or verified_midis
    low_midi = filtered_midis[0] if filtered_midis else int(round(p10))
    high_midi = filtered_midis[-1] if filtered_midis else int(round(p90))

    timbre = analyze_timbre(clean_hp, f0, ANALYSIS_SR)
    chromatic_mean_cents = round(float(np.mean([abs(n["centsErr"]) for n in notes])), 1) if notes else 50.0
    chromatic_bias = round(float(np.mean([n["centsErr"] for n in notes])), 1) if notes else 0.0
    chromatic_score = round(max(0.0, min(100.0, 100.0 * (1.0 - max(0.0, chromatic_mean_cents - 14.0) / 38.0))), 1)

    guide_cmp = None
    if (
        vocal_guide_path is not None
        and vocal_guide_path.is_file()
        and not sync_tempo_drift
        and original_start_sec is not None
    ):
        try:
            guide_audio = decode_mono(
                vocal_guide_path,
                ANALYSIS_SR,
                start_sec=original_start_sec,
                max_sec=(voice.size / float(ANALYSIS_SR)) + 2.0,
            )
            guide_cmp = _compare_with_guide(f0, guide_audio, latency_ms=latency_ms)
        except (OSError, subprocess.SubprocessError):
            guide_cmp = None

    overall_score = guide_cmp["melodyScore"] if guide_cmp is not None else chromatic_score
    score_mode = "guide" if guide_cmp is not None else "chromatic"
    voice_type = classify_voice_type(
        p50, low_midi, high_midi,
        spectral_centroid_hz=timbre["spectralCentroidHz"],
        songs_count=1,
    )

    return {
        "ok": True,
        "songTitle": song_title,
        "durationSec": round(voice.size / float(ANALYSIS_SR), 1),
        "voicedSec": round(voiced_hz.size * (HOP / float(ANALYSIS_SR)), 1),
        "bleedCancellationDb": bleed_db,
        "score": overall_score,
        "scoreMode": score_mode,
        "chromaticScore": chromatic_score,
        "chromaticMeanCents": chromatic_mean_cents,
        "chromaticBiasCents": chromatic_bias,
        "guideComparison": guide_cmp,
        "lowestMidi": low_midi,
        "lowestNote": midi_to_name(low_midi),
        "highestMidi": high_midi,
        "highestNote": midi_to_name(high_midi),
        "comfortLowMidi": round(p10, 1),
        "comfortLowNote": midi_to_name(int(round(p10))),
        "comfortHighMidi": round(p90, 1),
        "comfortHighNote": midi_to_name(int(round(p90))),
        "medianMidi": round(p50, 1),
        "medianNote": midi_to_name(int(round(p50))),
        "medianHz": round(midi_to_hz(p50), 1),
        "voiceType": voice_type,
        "timbre": timbre,
        "registers": _register_breakdown(notes),
        "durationByMidi": {str(m): round(d, 2) for m, d in sorted(dur_by_midi.items()) if d >= 0.15},
    }


def create_listen_clips(voice_path: Path, *, slug: str, clip_seconds: int = 45) -> list[dict]:
    """Export 1-2 clean MP3 vocal excerpts (verse + strongest chorus/climax) into ~/.cache/omarchy/voz-guia/clips/."""
    sig = decode_mono(voice_path, ANALYSIS_SR)
    total_sec = sig.size / float(ANALYSIS_SR)
    out_dir = clips_cache_folder()

    # Keep cache bounded to recent 24 clips.
    stale = sorted(out_dir.glob("*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in stale[24:]:
        old.unlink(missing_ok=True)

    if total_sec <= clip_seconds + 10:
        windows = [("full", 0.0, total_sec)]
    else:
        # Compute 1-second RMS envelope to find active singing start and loudest climax.
        n_sec = int(total_sec)
        sec_rms = np.array([
            math.sqrt(float(np.mean(sig[i * ANALYSIS_SR:(i + 1) * ANALYSIS_SR] ** 2)))
            for i in range(n_sec)
        ])
        peak = float(np.max(sec_rms)) if sec_rms.size else 0.0
        active = np.flatnonzero(sec_rms > max(peak * 0.15, 0.01))
        first_start = float(active[0]) if active.size else 0.0

        # Pick strongest 45s window in the second half (chorus / climax)
        half_idx = max(int(first_start + clip_seconds * 0.6), n_sec // 3)
        best_start = half_idx
        best_energy = -1.0
        for s in range(half_idx, max(half_idx + 1, n_sec - clip_seconds + 1)):
            e = float(np.mean(sec_rms[s:s + clip_seconds]))
            if e > best_energy:
                best_energy = e
                best_start = s

        windows = [
            ("verse", first_start, min(clip_seconds, total_sec - first_start)),
            ("climax", float(best_start), min(clip_seconds, total_sec - best_start)),
        ]

    clips: list[dict] = []
    for label, start, dur in windows:
        if dur < 3.0:
            continue
        dest = out_dir / f"{slug}-{label}.mp3"
        subprocess.run(
            [
                "/usr/bin/ffmpeg", "-v", "error", "-nostdin", "-y",
                "-ss", f"{start:.2f}", "-t", f"{dur:.2f}",
                "-i", str(voice_path.resolve()),
                "-af", "highpass=f=80",
                "-c:a", "libmp3lame", "-b:a", "96k",
                str(dest),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        clips.append({
            "label": label,
            "startSec": round(start, 1),
            "durationSec": round(dur, 1),
            "path": str(dest),
        })
    return clips
