"""Automatically align karaoke and original/guide tracks via multi-stage audio analysis."""

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import librosa
import numpy as np
from scipy import signal

from karaoke_download import YT_DLP, https_url, parse_metadata, terminate_group
from karaoke_guide_audio import GuideError
from karaoke_media import probe_audio
from karaoke_paths import legacy_downloads_folder, originals_folder
from karaoke_youtube_browser import WatchTrack


SAMPLE_RATE = 22050
HOP_COARSE = 512
HOP_FINE = 128
DT_COARSE = HOP_COARSE / SAMPLE_RATE
DT_FINE = HOP_FINE / SAMPLE_RATE
MAX_ANALYSIS_SECONDS = 900
MAX_CACHE_FILES = 24
AUDIO_VIDEO_FORMATS = "aac,aiff,ape,asf,avi,flac,flv,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,mp3,mpeg,mpegts,ogg,wav"
MEDIA_EXTENSIONS = {".aac", ".flac", ".m4a", ".mkv", ".mov", ".mp3", ".mp4", ".ogg", ".opus", ".wav", ".webm"}


@dataclass(frozen=True)
class SyncResult:
    offset: float
    backing_cue: str
    original_cue: str
    backing_duration: float
    original_duration: float
    confidence: float
    zscore: float
    transposed: int
    tempo_drift: bool
    drift_seconds: float
    used_source: bool
    sync_map: tuple[tuple[float, float], ...] = ()


def format_cue(seconds: float) -> str:
    value = max(0.0, round(seconds, 2))
    if value < 0.015:
        return "0:00"
    whole = int(value)
    frac = round((value - whole) * 100)
    if frac == 100:
        whole += 1
        frac = 0
    hours, rem = divmod(whole, 3600)
    minutes, secs = divmod(rem, 60)
    prefix = f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"
    return f"{prefix}.{frac:02d}" if frac else prefix


def sync_cache_folder() -> Path:
    folder = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "omarchy/voz-guia/sync-cache"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def downloads_folder() -> Path:
    return originals_folder()


def prune_cache(folder: Path, limit: int = MAX_CACHE_FILES) -> None:
    files = sorted(
        (path for path in folder.glob("*.flac") if path.is_file()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for stale in files[limit:]:
        try:
            stale.unlink()
        except OSError:
            pass


def probe_tags_and_duration(path: Path) -> tuple[dict[str, str], float | None]:
    try:
        data = json.loads(subprocess.check_output(
            [
                "/usr/bin/ffprobe", "-v", "error", "-protocol_whitelist", "file",
                "-show_entries", "format=duration:format_tags",
                "-of", "json", str(path.resolve()),
            ],
            stderr=subprocess.DEVNULL, timeout=15,
        ))
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}, None
    fmt = data.get("format", {})
    raw_tags = fmt.get("tags") or {}
    tags = {str(k).lower(): str(v) for k, v in raw_tags.items() if isinstance(v, (str, int, float))}
    raw_duration = fmt.get("duration")
    duration = None
    if raw_duration not in (None, "N/A"):
        try:
            number = float(raw_duration)
            if math.isfinite(number) and number > 0:
                duration = number
        except ValueError:
            pass
    return tags, duration


def durations_compatible(first: float | None, second: float | None, tolerance: float = 2.0) -> bool:
    if first is None or second is None:
        return True
    return abs(first - second) <= tolerance


def resolve_comparison_audio(path: Path, *, search_dirs: tuple[Path, ...] | None = None) -> tuple[Path, bool]:
    """When given an isolated vocal FLAC, prefer its aligned full-mix original for DSP sync."""
    resolved = path.resolve()
    if not resolved.is_file():
        raise GuideError("guide.files")

    tags, guide_duration = probe_tags_and_duration(resolved)
    tagged_source = tags.get("voz_guia_source", "").strip()
    if tagged_source:
        candidate = Path(tagged_source)
        if candidate.is_file():
            try:
                info = probe_audio(candidate, formats=AUDIO_VIDEO_FORMATS)
                if durations_compatible(guide_duration, info.duration):
                    return candidate.resolve(), True
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                pass

    # Fallback for vocal guides prepared before VOZ_GUIA_SOURCE metadata was embedded.
    match = re.match(r"^(.*?) - Voz-guia(?: \(\d+\))?$", resolved.stem)
    if resolved.suffix.lower() == ".flac" and match:
        base_title = match.group(1)
        id_match = re.search(r"_([A-Za-z0-9_-]{11})_", base_title)
        video_id = id_match.group(1) if id_match else ""
        folders = search_dirs if search_dirs is not None else (originals_folder(), legacy_downloads_folder())
        for folder in folders:
            if not folder.is_dir():
                continue
            for entry in folder.iterdir():
                if not entry.is_file() or entry.suffix.lower() not in MEDIA_EXTENSIONS:
                    continue
                stem_no_id = re.sub(r"\s*\[[A-Za-z0-9_-]{11}\]$", "", entry.stem)
                sanitized_full = re.sub(r'[^\w .()–—-]', "_", entry.stem).strip(" .")[:88]
                sanitized_title = re.sub(r'[^\w .()–—-]', "_", stem_no_id).strip(" .")[:88]
                matches_name = sanitized_full == base_title or sanitized_title == base_title
                matches_id = bool(video_id and f"[{video_id}]" in entry.stem)
                if not (matches_name or matches_id):
                    continue
                try:
                    info = probe_audio(entry, formats=AUDIO_VIDEO_FORMATS)
                except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                    continue
                if durations_compatible(guide_duration, info.duration):
                    return entry.resolve(), True

    return resolved, False


def canonical_url_and_key(raw: str) -> tuple[str, str]:
    try:
        watch = WatchTrack.youtube(raw, "")
        video_id = parse_qs(urlsplit(watch.url).query)["v"][0]
        return f"https://www.youtube.com/watch?v={video_id}", f"yt-{video_id}"
    except GuideError:
        url = https_url(raw)
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        return url, f"url-{digest}"


def fetch_url_audio(raw_url: str, *, cache_dir: Path | None = None, yt_dlp: Path = YT_DLP) -> Path:
    """Download audio-only from a URL into a reusable mono 22050 Hz FLAC cache file."""
    url, cache_key = canonical_url_and_key(raw_url)
    cache = cache_dir or sync_cache_folder()
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    cached = cache / f"{cache_key}.flac"
    if cached.is_file() and cached.stat().st_size > 1024:
        try:
            cached.touch()
        except OSError:
            pass
        return cached

    if not yt_dlp.is_file():
        print(f"karaoke-sync stage=download missing={yt_dlp}", file=sys.stderr)
        raise GuideError("guide.sync-download-error")

    with tempfile.TemporaryDirectory(prefix="sync-dl-", dir=cache) as tmp:
        working = Path(tmp)
        metadata_file = working / "yt-dlp.jsonl"
        command = [
            str(yt_dlp),
            "--no-playlist",
            "--playlist-items", "1",
            "--match-filter", "!is_live",
            "--no-simulate",
            "-f", "bestaudio/best",
            "--socket-timeout", "20",
            "--retries", "3",
            "--fragment-retries", "3",
            "--print-to-file", 'after_move:{"filepath":%(filepath)j,"title":%(title)j}',
            str(metadata_file).replace("%", "%%"),
            "-P", f"home:{working}",
            "-P", f"temp:{working}",
            "--",
            url,
        ]
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as error:
            print(f"karaoke-sync stage=download error={type(error).__name__}", file=sys.stderr)
            raise GuideError("guide.sync-download-error") from error

        try:
            _, stderr = process.communicate()
        except BaseException:
            terminate_group(process)
            raise

        if process.returncode != 0:
            summary = next(
                (line.strip() for line in reversed(stderr.splitlines()) if line.strip()),
                f"exit={process.returncode}",
            )
            print(f"karaoke-sync stage=download rc={process.returncode} detail={summary[:240]}", file=sys.stderr)
            if "Unsupported URL" in stderr:
                raise GuideError("guide.youtube-link-error")
            raise GuideError("guide.sync-download-error")

        downloaded, _ = parse_metadata(metadata_file)
        staged = working / "cached.flac"
        try:
            subprocess.run(
                [
                    "/usr/bin/ffmpeg", "-v", "error", "-nostdin", "-copyts", "-start_at_zero",
                    "-protocol_whitelist", "file", "-format_whitelist", AUDIO_VIDEO_FORMATS,
                    "-i", str(downloaded.resolve()), "-map", "0:a:0",
                    "-t", str(MAX_ANALYSIS_SECONDS),
                    "-af", f"aresample={SAMPLE_RATE}:async=1:first_pts=0",
                    "-ac", "1", "-c:a", "flac", str(staged),
                ],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise GuideError("guide.sync-decode-error") from error
        staged.replace(cached)

    prune_cache(cache)
    return cached


def load_mono_audio(path: Path) -> np.ndarray:
    """Decode the first audio stream to mono float32 PCM aligned at time zero."""
    try:
        probe_audio(path, formats=AUDIO_VIDEO_FORMATS)
        raw = subprocess.check_output(
            [
                "/usr/bin/ffmpeg", "-v", "error", "-nostdin", "-copyts", "-start_at_zero",
                "-protocol_whitelist", "file", "-format_whitelist", AUDIO_VIDEO_FORMATS,
                "-i", str(path.resolve()), "-map", "0:a:0",
                "-t", str(MAX_ANALYSIS_SECONDS),
                "-af", f"aresample={SAMPLE_RATE}:async=1:first_pts=0",
                "-ac", "1", "-f", "f32le", "-",
            ],
            stderr=subprocess.DEVNULL, timeout=90,
        )
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        raise GuideError("guide.sync-decode-error") from error

    audio = np.frombuffer(raw, dtype=np.float32)
    if audio.size < SAMPLE_RATE * 3 or not np.any(np.abs(audio) > 1e-4):
        raise GuideError("guide.sync-decode-error")
    return audio


def extract_chroma(audio: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Compute per-frame L2-normalized harmonic chromagram and active-frame mask."""
    stft = np.abs(librosa.stft(audio, n_fft=4096, hop_length=HOP_COARSE)) ** 2
    chroma = librosa.feature.chroma_stft(S=stft, sr=SAMPLE_RATE, n_chroma=12).astype(np.float64)
    rms = np.sqrt(np.mean(stft, axis=0))
    peak_rms = float(np.max(rms)) if rms.size else 0.0
    active = (rms > peak_rms * 0.015).astype(np.float64) if peak_rms > 0 else np.zeros_like(rms)
    if np.sum(active) < 20:
        active = (rms > peak_rms * 0.002).astype(np.float64) if peak_rms > 0 else active

    active_bool = active > 0.5
    if np.any(active_bool):
        norms = np.linalg.norm(chroma[:, active_bool], axis=0, keepdims=True)
        chroma[:, active_bool] /= np.maximum(norms, 1e-8)
        mean = np.mean(chroma[:, active_bool], axis=1, keepdims=True)
        chroma[:, active_bool] -= mean
        norms2 = np.linalg.norm(chroma[:, active_bool], axis=0, keepdims=True)
        chroma[:, active_bool] /= np.maximum(norms2, 1e-8)
    chroma[:, ~active_bool] = 0.0
    return chroma, active


def extract_multiband_onset(audio: np.ndarray) -> np.ndarray:
    """Compute a 3-band z-scored log-mel spectral-flux envelope at ~5.8ms resolution."""
    mel = librosa.feature.melspectrogram(
        y=audio, sr=SAMPLE_RATE, n_fft=1024, hop_length=HOP_FINE, n_mels=36, fmin=40, fmax=8000,
    )
    log_mel = np.log1p(10.0 * mel)
    flux = np.maximum(0.0, np.diff(log_mel, axis=1, prepend=log_mel[:, :1]))
    bands = np.vstack([
        np.mean(flux[0:12], axis=0),
        np.mean(flux[12:24], axis=0),
        np.mean(flux[24:36], axis=0),
    ]).astype(np.float64)
    for row in range(bands.shape[0]):
        std = float(np.std(bands[row]))
        if std > 1e-8:
            bands[row] = (bands[row] - float(np.mean(bands[row]))) / std
        else:
            bands[row] = 0.0
    return bands


def chroma_ncc_curve(
    chroma_a: np.ndarray,
    active_a: np.ndarray,
    chroma_b: np.ndarray,
    active_b: np.ndarray,
    *,
    shift: int = 0,
    min_overlap: int = 40,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute exact cosine similarity over mutually active frames for all lags (B_time - A_time)."""
    shifted_b = np.roll(chroma_b, shift, axis=0) if shift else chroma_b
    dot = np.zeros(chroma_a.shape[1] + chroma_b.shape[1] - 1, dtype=np.float64)
    for pitch in range(12):
        dot += signal.correlate(shifted_b[pitch], chroma_a[pitch], mode="full", method="fft")
    overlap = signal.correlate(active_b, active_a, mode="full", method="fft")
    ncc = np.where(overlap >= min_overlap, dot / np.maximum(overlap, 1.0), -1.0)
    return ncc, overlap


def top_peaks(curve: np.ndarray, valid_mask: np.ndarray, *, count: int = 5, min_sep: int = 86) -> list[tuple[int, float]]:
    masked = np.where(valid_mask, curve, -np.inf)
    order = np.argsort(masked)[::-1]
    peaks: list[tuple[int, float]] = []
    for idx in order:
        value = float(masked[idx])
        if not math.isfinite(value) or value <= -0.5:
            break
        if all(abs(int(idx) - prev_idx) >= min_sep for prev_idx, _ in peaks):
            peaks.append((int(idx), value))
            if len(peaks) >= count:
                break
    return peaks


def parabolic_peak(values: np.ndarray, index: int) -> float:
    if index <= 0 or index >= len(values) - 1:
        return float(index)
    left, center, right = float(values[index - 1]), float(values[index]), float(values[index + 1])
    denom = left - 2.0 * center + right
    if abs(denom) < 1e-12:
        return float(index)
    delta = 0.5 * (left - right) / denom
    return float(index) + max(-0.5, min(0.5, delta))


def global_onset_ncc(
    onset_a: np.ndarray,
    onset_b: np.ndarray,
    *,
    min_overlap: int = 40,
) -> tuple[np.ndarray, np.ndarray, float, int, float]:
    """Compute global 3-band onset cross-correlation at coarse resolution (DT_COARSE).

    For repetitive 2-chord songs (e.g. Arctic Monkeys - 505), harmonic chroma NCC is
    periodic and depresses the chroma z-score, while global rhythmic/dynamic onset
    correlation remains sharply peaked at the unique true alignment.
    """
    stride = max(1, HOP_COARSE // HOP_FINE)
    na_c = onset_a.shape[1] // stride
    nb_c = onset_b.shape[1] // stride
    if na_c < 20 or nb_c < 20:
        empty = np.zeros(0, dtype=np.float64)
        return empty, np.zeros(0, dtype=bool), 0.0, 0, 0.0

    oa = onset_a[:, :na_c * stride].reshape(onset_a.shape[0], na_c, stride).mean(axis=2)
    ob = onset_b[:, :nb_c * stride].reshape(onset_b.shape[0], nb_c, stride).mean(axis=2)
    for row in range(oa.shape[0]):
        sa = float(np.std(oa[row]))
        oa[row] = (oa[row] - float(np.mean(oa[row]))) / sa if sa > 1e-8 else 0.0
        sb = float(np.std(ob[row]))
        ob[row] = (ob[row] - float(np.mean(ob[row]))) / sb if sb > 1e-8 else 0.0

    dot = np.zeros(na_c + nb_c - 1, dtype=np.float64)
    for band in range(oa.shape[0]):
        dot += signal.correlate(ob[band], oa[band], mode="full", method="fft")
    overlap = signal.correlate(np.ones(nb_c, dtype=np.float64), np.ones(na_c, dtype=np.float64), mode="full", method="fft")
    valid = overlap >= min_overlap
    if not np.any(valid):
        return np.zeros_like(dot), valid, 0.0, 0, 0.0

    curve = np.where(valid, dot / np.maximum(3.0 * overlap, 1.0), -1.0)
    valid_vals = curve[valid]
    med = float(np.median(valid_vals))
    mad = float(np.median(np.abs(valid_vals - med)))
    sigma = max(1.4826 * mad, float(np.std(valid_vals)) * 0.25, 1e-6)
    best_idx = int(np.argmax(curve))
    peak = float(curve[best_idx])
    zscore = (peak - med) / sigma
    return curve, valid, zscore, best_idx, (best_idx - (na_c - 1)) * DT_COARSE


def refine_lag_fine(
    onset_a: np.ndarray,
    onset_b: np.ndarray,
    coarse_offset: float,
    window_sec: float = 0.75,
) -> tuple[float, float]:
    """Refine coarse lag to ~5ms precision using 3-band spectral-flux cross-correlation."""
    center_lag = round(coarse_offset / DT_FINE)
    radius = max(4, round(window_sec / DT_FINE))
    na, nb = onset_a.shape[1], onset_b.shape[1]

    # Restrict correlation to the overlapping span for the coarse lag so FFT stays compact.
    start_a = max(0, -center_lag - radius)
    end_a = min(na, nb - center_lag + radius)
    start_b = max(0, center_lag - radius)
    end_b = min(nb, na + center_lag + radius)
    if end_a - start_a < 20 or end_b - start_b < 20:
        return coarse_offset, 0.0

    sub_a = onset_a[:, start_a:end_a]
    sub_b = onset_b[:, start_b:end_b]
    corr = np.zeros(sub_a.shape[1] + sub_b.shape[1] - 1, dtype=np.float64)
    for band in range(sub_a.shape[0]):
        corr += signal.correlate(sub_b[band], sub_a[band], mode="full", method="fft")

    # Local lag index k corresponds to global lag = (start_b - start_a) + (k - (sub_a.shape[1] - 1)).
    base_lag = (start_b - start_a) - (sub_a.shape[1] - 1)
    lo = max(0, center_lag - radius - base_lag)
    hi = min(len(corr) - 1, center_lag + radius - base_lag)
    if lo > hi:
        return coarse_offset, 0.0

    window = corr[lo:hi + 1]
    best_rel = int(np.argmax(window))
    refined_rel = parabolic_peak(window, best_rel)
    best_lag = base_lag + lo + refined_rel
    overlap_frames = max(1, min(na, nb - round(best_lag)) - max(0, -round(best_lag)))
    fine_score = float(window[best_rel]) / (3.0 * overlap_frames)
    return best_lag * DT_FINE, fine_score


def check_segments(
    chroma_a: np.ndarray,
    active_a: np.ndarray,
    chroma_b: np.ndarray,
    active_b: np.ndarray,
    offset: float,
    shift: int,
) -> tuple[list[tuple[float, float, float]], bool, float]:
    """Compare 3-4 segments across the overlapping span to verify consistency and tempo drift."""
    na, nb = chroma_a.shape[1], chroma_b.shape[1]
    lag_frames = round(offset / DT_COARSE)
    ov_start = max(0, -lag_frames)
    ov_end = min(na, nb - lag_frames)

    # Trim leading/trailing silence from the overlap span.
    active_indices = np.flatnonzero(
        (active_a[ov_start:ov_end] > 0.5) & (active_b[ov_start + lag_frames:ov_end + lag_frames] > 0.5)
    )
    if active_indices.size < 80:
        return [], False, 0.0

    span_start = ov_start + int(active_indices[0])
    span_end = ov_start + int(active_indices[-1]) + 1
    span_frames = span_end - span_start
    n_segments = 4 if span_frames * DT_COARSE >= 80.0 else (3 if span_frames * DT_COARSE >= 30.0 else 2)
    seg_len = span_frames // n_segments
    if seg_len < 40:
        return [], False, 0.0

    search_radius = round(2.5 / DT_COARSE)
    shifted_b = np.roll(chroma_b, shift, axis=0) if shift else chroma_b
    measurements: list[tuple[float, float, float]] = []

    for index in range(n_segments):
        s_a0 = span_start + index * seg_len
        s_a1 = span_start + (index + 1) * seg_len if index < n_segments - 1 else span_end
        seg_a = chroma_a[:, s_a0:s_a1]
        seg_act_a = active_a[s_a0:s_a1]
        if np.sum(seg_act_a) < 25:
            continue

        s_b0 = max(0, s_a0 + lag_frames - search_radius)
        s_b1 = min(nb, s_a1 + lag_frames + search_radius)
        if s_b1 - s_b0 < 30:
            continue

        seg_b = shifted_b[:, s_b0:s_b1]
        seg_act_b = active_b[s_b0:s_b1]
        dot = np.zeros(seg_a.shape[1] + seg_b.shape[1] - 1, dtype=np.float64)
        for pitch in range(12):
            dot += signal.correlate(seg_b[pitch], seg_a[pitch], mode="full", method="fft")
        ov = signal.correlate(seg_act_b, seg_act_a, mode="full", method="fft")
        min_ov = max(20.0, 0.5 * float(np.sum(seg_act_a)))
        valid = ov >= min_ov
        if not np.any(valid):
            continue
        local_ncc = np.where(valid, dot / np.maximum(ov, 1.0), -1.0)
        best_idx = int(np.argmax(local_ncc))
        best_val = float(local_ncc[best_idx])
        local_lag = (s_b0 - s_a0) + (best_idx - (seg_a.shape[1] - 1))
        center_sec = ((s_a0 + s_a1) * 0.5) * DT_COARSE
        measurements.append((center_sec, local_lag * DT_COARSE, best_val))

    strong = [item for item in measurements if item[2] >= 0.13]
    if len(strong) < 3:
        return measurements, False, 0.0

    times = np.array([item[0] for item in strong], dtype=np.float64)
    offsets = np.array([item[1] for item in strong], dtype=np.float64)
    span_sec = max(1.0, float(times[-1] - times[0]))
    slope, intercept = np.polyfit(times, offsets, 1)
    drift_seconds = float(slope * (span_frames * DT_COARSE))
    # Linear drift requires >= 3 agreeing segments whose residuals around the line
    # are much smaller than the total drift across the song.
    predicted = slope * times + intercept
    residual = float(np.max(np.abs(offsets - predicted)))
    tempo_drift = bool(
        abs(drift_seconds) >= 0.65
        and abs(slope * span_sec) >= 0.40
        and residual < abs(slope * span_sec) * 0.35
    )
    return measurements, tempo_drift, drift_seconds


def track_sync_curve(
    chroma_a: np.ndarray,
    active_a: np.ndarray,
    chroma_b: np.ndarray,
    active_b: np.ndarray,
    anchor_offset: float,
    shift: int,
) -> tuple[list[tuple[float, float]], bool, float, int]:
    """Track time-varying offset(t_backing) via sliding-window Chroma NCC + Viterbi DP."""
    shifted_b = np.roll(chroma_b, shift, axis=0) if shift else chroma_b
    na, nb = chroma_a.shape[1], chroma_b.shape[1]

    # Use shorter windows on short clips (< 40s) so short test fixtures still track cleanly.
    total_sec = na * DT_COARSE
    win_sec = 16.0 if total_sec >= 40.0 else max(6.0, total_sec * 0.40)
    step_sec = 4.0 if total_sec >= 40.0 else max(2.0, win_sec * 0.25)
    win_frames = round(win_sec / DT_COARSE)
    step_frames = round(step_sec / DT_COARSE)
    half_win = max(1, win_frames // 2)

    stride = 2  # ~46.4ms grid resolution
    dt_grid = stride * DT_COARSE
    anchor_lag = round(anchor_offset / DT_COARSE)
    max_dev = round(10.0 / DT_COARSE)
    lags = np.arange(anchor_lag - max_dev, anchor_lag + max_dev + 1, stride)
    n_lags = len(lags)

    if na <= win_frames:
        centers = np.array([na // 2], dtype=np.int32)
    else:
        centers = np.arange(half_win, na - half_win + 1, step_frames, dtype=np.int32)
    n_win = len(centers)
    scores = np.zeros((n_win, n_lags), dtype=np.float64)
    has_signal = np.zeros(n_win, dtype=bool)

    for m, center in enumerate(centers):
        a0 = max(0, int(center) - half_win)
        a1 = min(na, int(center) + half_win)
        seg_a = chroma_a[:, a0:a1]
        act_a = active_a[a0:a1]
        act_sum = float(np.sum(act_a))
        if act_sum < 30:
            continue

        b0 = max(0, a0 + int(lags[0]))
        b1 = min(nb, a1 + int(lags[-1]))
        if b1 - b0 < 30:
            continue
        seg_b = shifted_b[:, b0:b1]
        act_b = active_b[b0:b1]

        dot = np.zeros(seg_a.shape[1] + seg_b.shape[1] - 1, dtype=np.float64)
        for pitch in range(12):
            dot += signal.correlate(seg_b[pitch], seg_a[pitch], mode="full", method="fft")
        ov = signal.correlate(act_b, act_a, mode="full", method="fft")

        base_lag = (b0 - a0) - (seg_a.shape[1] - 1)
        idx = lags - base_lag
        valid = (idx >= 0) & (idx < len(dot))
        idx_safe = np.clip(idx, 0, len(dot) - 1)
        ov_vals = np.where(valid, ov[idx_safe], 0.0)
        ncc_vals = np.where(ov_vals >= max(25.0, 0.45 * act_sum), dot[idx_safe] / np.maximum(ov_vals, 1.0), 0.0)

        peak = float(np.max(ncc_vals))
        med = float(np.median(ncc_vals))
        if peak >= 0.14 and (peak - med) >= 0.07:
            scores[m] = np.maximum(0.0, ncc_vals)
            has_signal[m] = True

    # Viterbi DP across windows: max +/-8 grid steps per 4s step (~+/-9% tempo change).
    max_step = 8
    dp = np.full((n_win, n_lags), -1e9, dtype=np.float64)
    back = np.zeros((n_win, n_lags), dtype=np.int32)
    prior = -0.002 * ((lags - anchor_lag) * DT_COARSE) ** 2
    dp[0] = scores[0] + prior

    shifts = np.arange(-max_step, max_step + 1)
    penalties = 0.35 * (shifts * dt_grid) ** 2

    for m in range(1, n_win):
        prev = dp[m - 1]
        best_prev = np.full(n_lags, -1e9, dtype=np.float64)
        best_idx = np.zeros(n_lags, dtype=np.int32)
        for s_i, step in enumerate(shifts):
            pen = penalties[s_i]
            j_lo = max(0, int(step))
            j_hi = min(n_lags, n_lags + int(step))
            cand = prev[j_lo - int(step):j_hi - int(step)] - pen
            better = cand > best_prev[j_lo:j_hi]
            best_prev[j_lo:j_hi] = np.where(better, cand, best_prev[j_lo:j_hi])
            best_idx[j_lo:j_hi] = np.where(better, np.arange(j_lo - int(step), j_hi - int(step)), best_idx[j_lo:j_hi])
        dp[m] = scores[m] + best_prev
        back[m] = best_idx

    path = np.zeros(n_win, dtype=np.int32)
    path[-1] = int(np.argmax(dp[-1]))
    for m in range(n_win - 2, -1, -1):
        path[m] = back[m + 1, path[m + 1]]

    times_k = centers * DT_COARSE
    offsets = lags[path] * DT_COARSE

    sig_idx = np.flatnonzero(has_signal)
    if sig_idx.size >= 1:
        offsets[:sig_idx[0]] = offsets[sig_idx[0]]
        offsets[sig_idx[-1] + 1:] = offsets[sig_idx[-1]]

    if len(offsets) >= 3:
        pad = np.pad(offsets, 1, mode="edge")
        offsets = np.convolve(pad, [0.25, 0.5, 0.25], mode="valid")

    # Assess total drift and strong window agreement across the active span.
    active_offsets = offsets[sig_idx] if sig_idx.size >= 2 else offsets
    drift_span = float(active_offsets[-1] - active_offsets[0]) if active_offsets.size >= 2 else 0.0
    max_excursion = float(np.max(active_offsets) - np.min(active_offsets)) if active_offsets.size >= 2 else 0.0
    tempo_drift = bool(sig_idx.size >= 3 and max_excursion >= 0.65)
    agreeing = int(np.sum(np.abs(active_offsets - anchor_offset) <= 0.45)) if sig_idx.size >= 2 else int(sig_idx.size)

    sync_map = [(round(float(t), 2), round(float(o), 3)) for t, o in zip(times_k, offsets)]
    return sync_map, tempo_drift, drift_span, agreeing


def align_signals(backing: np.ndarray, original: np.ndarray, *, used_source: bool = False) -> SyncResult:
    """Align backing (karaoke) and original audio signals and return cues, sync map, and diagnostics."""
    backing_duration = float(backing.size) / SAMPLE_RATE
    original_duration = float(original.size) / SAMPLE_RATE

    chroma_a, active_a = extract_chroma(backing)
    chroma_b, active_b = extract_chroma(original)

    min_active = min(float(np.sum(active_a)), float(np.sum(active_b)))
    min_overlap = max(int(3.0 / DT_COARSE), min(int(45.0 / DT_COARSE), int(0.45 * min_active)))

    best_shift = 0
    best_weighted = -1.0
    best_ncc = np.empty(0)
    best_overlap = np.empty(0)
    for shift in range(12):
        ncc, overlap = chroma_ncc_curve(chroma_a, active_a, chroma_b, active_b, shift=shift, min_overlap=min_overlap)
        peak = float(np.max(ncc)) if ncc.size else -1.0
        weighted = peak if shift == 0 else peak * 0.90
        if weighted > best_weighted:
            best_weighted = weighted
            best_shift = shift
            best_ncc = ncc
            best_overlap = overlap

    valid_mask = best_overlap >= min_overlap
    if not np.any(valid_mask):
        raise GuideError("guide.sync-mismatch")

    candidates = top_peaks(best_ncc, valid_mask, count=5, min_sep=int(2.0 / DT_COARSE))
    if not candidates:
        raise GuideError("guide.sync-mismatch")

    valid_vals = best_ncc[valid_mask]
    median = float(np.median(valid_vals))
    mad = float(np.median(np.abs(valid_vals - median)))
    mad_std = max(1.4826 * mad, float(np.std(valid_vals)) * 0.25, 1e-6)
    zscore = (candidates[0][1] - median) / mad_std
    second_peak = candidates[1][1] if len(candidates) > 1 else median
    dominance = (candidates[0][1] - median) / max(second_peak - median, 1e-6)

    onset_a = extract_multiband_onset(backing)
    onset_b = extract_multiband_onset(original)
    onset_curve, onset_valid, onset_z, onset_best_idx, onset_best_offset = global_onset_ncc(
        onset_a, onset_b, min_overlap=min_overlap,
    )
    onset_na = onset_a.shape[1] // max(1, HOP_COARSE // HOP_FINE)

    # Keep fine onset refinement strictly inside +/-0.09s (< half a musical beat)
    # so cover karaokes never jump onto an adjacent drum hit while identical masters
    # still lock to ~5ms precision.
    na = chroma_a.shape[1]
    candidate_list = list(candidates[:5])
    if onset_curve.size and onset_z >= 4.5 and float(onset_curve[onset_best_idx]) >= 0.18:
        # Also test the global onset peak directly so periodic 2-chord songs never lock
        # onto a 1-bar harmonic alias instead of the true dynamic/rhythmic alignment.
        chroma_idx = round(onset_best_offset / DT_COARSE) + (na - 1)
        if 0 <= chroma_idx < len(best_ncc) and valid_mask[chroma_idx]:
            if all(abs(chroma_idx - prev_idx) >= int(1.0 / DT_COARSE) for prev_idx, _ in candidate_list):
                candidate_list.append((chroma_idx, float(best_ncc[chroma_idx])))

    scored_candidates: list[tuple[float, float, float, float, float, float]] = []
    for idx, coarse_val in candidate_list:
        coarse_offset = (idx - (na - 1)) * DT_COARSE
        refined_offset, fine_val = refine_lag_fine(onset_a, onset_b, coarse_offset, window_sec=0.09)
        cand_onset_z = 0.0
        cand_onset_val = 0.0
        if onset_curve.size:
            oi = round(refined_offset / DT_COARSE) + (onset_na - 1)
            lo_o = max(0, oi - 3)
            hi_o = min(len(onset_curve) - 1, oi + 3)
            if lo_o <= hi_o and np.any(onset_valid[lo_o:hi_o + 1]):
                cand_onset_val = float(np.max(onset_curve[lo_o:hi_o + 1]))
                if onset_z > 0 and onset_curve[onset_best_idx] > 0:
                    cand_onset_z = onset_z * max(0.0, cand_onset_val / float(onset_curve[onset_best_idx]))
        combined = coarse_val + 0.25 * max(0.0, fine_val) + 0.35 * max(0.0, cand_onset_val)
        scored_candidates.append((combined, refined_offset, coarse_val, fine_val, cand_onset_z, cand_onset_val))

    scored_candidates.sort(key=lambda item: item[0], reverse=True)
    _, anchor_offset, best_coarse, _, best_onset_z, best_onset_val = scored_candidates[0]

    sync_map, tempo_drift, drift_seconds, agreeing = track_sync_curve(
        chroma_a, active_a, chroma_b, active_b, anchor_offset, best_shift,
    )

    # Refine the opening offset of the sync map tightly when tempo is steady,
    # or use the Viterbi opening offset when the track drifts over time.
    if sync_map:
        start_offset = sync_map[0][1] if tempo_drift else anchor_offset
        if not tempo_drift:
            # Fine-align the map's mean offset to the sub-10ms onset-refined anchor.
            shift_delta = anchor_offset - float(np.median([o for _, o in sync_map]))
            if abs(shift_delta) <= 0.12:
                sync_map = [(t, round(o + shift_delta, 3)) for t, o in sync_map]
                start_offset = sync_map[0][1]
    else:
        start_offset = anchor_offset

    min_z = 6.5 if best_shift != 0 else 5.5
    onset_backed = (
        (best_onset_z >= 5.0 and best_onset_val >= 0.22 and best_coarse >= 0.25 and (agreeing >= 3 or tempo_drift))
        or (best_onset_z >= 7.5 and best_coarse >= 0.20 and (agreeing >= 2 or tempo_drift))
    )
    confident = (
        (zscore >= min_z and best_coarse >= 0.16 and (agreeing >= 2 or tempo_drift))
        or (zscore >= max(min_z + 1.5, 7.5) and best_coarse >= 0.14 and dominance >= 1.40)
        or onset_backed
    )
    if not confident:
        raise GuideError("guide.sync-mismatch")

    best_offset = start_offset

    # Convert signed opening offset (original_time - backing_time) into non-negative cue points.
    if abs(best_offset) < 0.015:
        backing_cue, original_cue = "0:00", "0:00"
    elif best_offset > 0:
        backing_cue, original_cue = "0:00", format_cue(best_offset)
    else:
        backing_cue, original_cue = format_cue(-best_offset), "0:00"

    if best_offset >= original_duration - 1.0 or -best_offset >= backing_duration - 1.0:
        raise GuideError("guide.sync-mismatch")

    transposed = ((best_shift + 6) % 12) - 6
    return SyncResult(
        offset=round(best_offset, 3),
        backing_cue=backing_cue,
        original_cue=original_cue,
        backing_duration=round(backing_duration, 2),
        original_duration=round(original_duration, 2),
        confidence=round(max(0.0, min(1.0, best_coarse)), 3),
        zscore=round(zscore, 2),
        transposed=transposed,
        tempo_drift=tempo_drift,
        drift_seconds=round(drift_seconds, 2),
        used_source=used_source,
        sync_map=tuple(sync_map),
    )


def align_tracks(
    backing: str,
    original: str,
    *,
    backing_file: bool,
    original_file: bool,
    on_stage=None,
    cache_dir: Path | None = None,
    search_dirs: tuple[Path, ...] | None = None,
    yt_dlp: Path = YT_DLP,
) -> SyncResult:
    """Resolve both tracks (fetching YouTube audio if needed) and compute their alignment."""
    def emit_stage(key: str) -> None:
        if on_stage:
            on_stage(key)

    needs_download = (not backing_file) or (not original_file)
    if needs_download:
        emit_stage("guide.sync-downloading")

    if backing_file:
        backing_path, _ = resolve_comparison_audio(Path(backing), search_dirs=search_dirs)
    else:
        backing_path = fetch_url_audio(backing, cache_dir=cache_dir, yt_dlp=yt_dlp)

    if original_file:
        original_path, used_source = resolve_comparison_audio(Path(original), search_dirs=search_dirs)
    else:
        original_path = fetch_url_audio(original, cache_dir=cache_dir, yt_dlp=yt_dlp)
        used_source = False

    emit_stage("guide.sync-analyzing")
    backing_pcm = load_mono_audio(backing_path)
    original_pcm = load_mono_audio(original_path)
    return align_signals(backing_pcm, original_pcm, used_source=used_source)
