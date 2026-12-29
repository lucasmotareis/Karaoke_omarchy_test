"""Mix a recorded karaoke voice onto its melody and export MP3 recordings."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from karaoke_guide_audio import GuideError
from karaoke_paths import clean_title, ensure_profile_folders, recordings_folder, sanitize_profile_name
from karaoke_profiles import record_session_to_profile


MIX_RATE = 48000
DEFAULT_MIC_LATENCY_MS = 55


def mic_config_path() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home / "omarchy/voz-guia-record.json"


def load_saved_mic_latency(default: int = DEFAULT_MIC_LATENCY_MS) -> int:
    try:
        data = json.loads(mic_config_path().read_text(encoding="utf-8"))
        value = data.get("micLatencyMs")
        if isinstance(value, int) and -300 <= value <= 300:
            return value
    except (OSError, ValueError, TypeError):
        pass
    return default


def save_mic_latency(latency_ms: int) -> None:
    if not isinstance(latency_ms, int) or not -300 <= latency_ms <= 300:
        raise GuideError("guide.settings")
    path = mic_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"micLatencyMs": int(latency_ms)}, indent=2), encoding="utf-8")
    tmp.replace(path)


@dataclass(frozen=True)
class MixOptions:
    mode: str = "mix"              # "mix", "voice", "compare"
    backing_source: str = "youtube"  # "youtube" or "instrumental"
    voice_processing: str = "natural"  # "natural" or "raw"
    voice_volume: int = 110        # 0..200 (%)
    backing_volume: int = 85       # 0..150 (%)
    latency_ms: int = 55           # -300..300 ms (positive shifts voice earlier)


def load_session(session_file: Path) -> dict:
    if not session_file.is_file():
        raise GuideError("guide.record-missing")
    try:
        data = json.loads(session_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise GuideError("guide.record-missing") from error
    if not isinstance(data, dict) or not Path(data.get("voicePath", "")).is_file():
        raise GuideError("guide.record-missing")
    return data


def _decode_mono_envelope(path: Path, sr: int = 8000, max_sec: int = 120) -> np.ndarray:
    raw = subprocess.check_output(
        [
            "/usr/bin/ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file",
            "-i", str(path.resolve()), "-t", str(max_sec),
            "-ar", str(sr), "-ac", "1", "-f", "f32le", "-",
        ],
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    return np.frombuffer(raw, dtype=np.float32)


def refine_original_offset(
    recorded_backing: Path,
    studio_instrumental: Path,
    approx_start_sec: float | None,
) -> float:
    """Align studio_instrumental to recorded_backing using onset-envelope cross-correlation."""
    sr = 8000
    hop = 80  # 10 ms envelope frames
    try:
        rec = _decode_mono_envelope(recorded_backing, sr=sr)
        inst = _decode_mono_envelope(studio_instrumental, sr=sr)
    except (OSError, subprocess.SubprocessError):
        return approx_start_sec or 0.0

    def env(sig: np.ndarray) -> np.ndarray:
        n = (sig.size // hop) * hop
        if n < hop * 20:
            return np.zeros(0, dtype=np.float64)
        rms = np.sqrt(np.mean(sig[:n].reshape(-1, hop) ** 2, axis=1)).astype(np.float64)
        flux = np.maximum(0.0, np.diff(np.log1p(25.0 * rms), prepend=0.0))
        std = float(np.std(flux))
        return (flux - float(np.mean(flux))) / std if std > 1e-8 else np.zeros_like(flux)

    e_rec = env(rec)
    e_inst = env(inst)
    if e_rec.size < 50 or e_inst.size < 50:
        return approx_start_sec or 0.0

    fft_size = 1 << (e_rec.size + e_inst.size - 1).bit_length()
    corr = np.fft.irfft(
        np.fft.rfft(e_inst, fft_size) * np.conj(np.fft.rfft(e_rec, fft_size)),
        fft_size,
    )
    # Signed lag (inst_time - rec_time) in frames.
    dt = hop / float(sr)
    if approx_start_sec is not None:
        center = round(approx_start_sec / dt)
        radius = round(3.0 / dt)
        lags = range(center - radius, center + radius + 1)
    else:
        max_lag = round(30.0 / dt)
        lags = range(-max_lag, max_lag + 1)

    best_lag = round((approx_start_sec or 0.0) / dt)
    best_val = -1e18
    for lag in lags:
        idx = lag % fft_size
        val = float(corr[idx])
        if val > best_val:
            best_val = val
            best_lag = lag
    return round(best_lag * dt, 3)


def _offset_filter(offset_sec: float) -> str:
    samples = round(offset_sec * MIX_RATE)
    if samples > 0:
        return f"atrim=start_sample={samples},asetpts=N/SR/TB"
    if samples < 0:
        return f"adelay={-samples}S:all=1"
    return "anull"


def _voice_chain(options: MixOptions) -> str:
    # Positive latency_ms means the mic arrived late -> trim start so voice moves earlier.
    align_samples = round(options.latency_ms * MIX_RATE / 1000.0)
    if align_samples > 0:
        align = f"atrim=start_sample={align_samples},asetpts=N/SR/TB"
    elif align_samples < 0:
        align = f"adelay={-align_samples}S:all=1"
    else:
        align = "asetpts=N/SR/TB"

    vol = max(0.0, min(2.5, options.voice_volume / 100.0))
    if options.voice_processing == "raw":
        core = f"aformat=sample_rates={MIX_RATE}:channel_layouts=mono,{align}"
    else:
        # Honest vocal cleanup: cut low speaker rumble/plosives, softly reduce room bleed in pauses,
        # smooth level dynamics without any pitch alteration.
        core = (
            f"aformat=sample_rates={MIX_RATE}:channel_layouts=mono,{align},"
            "highpass=f=85,lowpass=f=14500,"
            "agate=threshold=0.015:ratio=2.2:attack=15:release=180:range=0.28,"
            "acompressor=threshold=-18dB:ratio=2.4:attack=12:release=140:makeup=3dB"
        )
    return f"{core},pan=stereo|c0=c0|c1=c0,volume={vol:.4f}"


def render_mix(
    session_file: Path,
    output: Path,
    options: MixOptions,
    *,
    codec: str = "flac",
) -> Path:
    """Render the selected preview or final MP3 mix from a recorded session."""
    session = load_session(session_file)
    rec_backing = Path(session["backingPath"])
    voice = Path(session["voicePath"])
    studio_inst = Path(session["instrumentalPath"]) if session.get("instrumentalPath") else None
    vocal_guide = Path(session["vocalGuidePath"]) if session.get("vocalGuidePath") else None

    use_studio = (
        options.backing_source == "instrumental"
        and studio_inst is not None
        and studio_inst.is_file()
        and bool(session.get("instrumentalCompatible", False))
    )

    # Resolve original offset once and cache inside session.json for snappy preview tweaks.
    orig_offset: float | None = session.get("refinedOriginalStartSec")
    if (use_studio or (options.mode == "compare" and vocal_guide and vocal_guide.is_file())) and orig_offset is None:
        ref_track = studio_inst if (studio_inst and studio_inst.is_file()) else vocal_guide
        if ref_track is not None and ref_track.is_file() and rec_backing.is_file():
            orig_offset = refine_original_offset(rec_backing, ref_track, session.get("originalStartSec"))
            session["refinedOriginalStartSec"] = orig_offset
            try:
                session_file.write_text(json.dumps(session, indent=2, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        else:
            orig_offset = float(session.get("originalStartSec") or 0.0)

    duration = float(session.get("duration") or 0.0)
    backing_path = studio_inst if use_studio else rec_backing
    if not backing_path.is_file():
        raise GuideError("guide.record-missing")

    backing_vol = max(0.0, min(2.0, options.backing_volume / 100.0))
    voice_chain = _voice_chain(options)
    stereo = f"aformat=sample_rates={MIX_RATE}:channel_layouts=stereo"

    inputs = [
        "-protocol_whitelist", "file", "-i", str(backing_path.resolve()),
        "-protocol_whitelist", "file", "-i", str(voice.resolve()),
    ]
    trim_end = f",atrim=end={duration:.3f}" if duration > 0 else ""

    if options.mode == "voice":
        filter_graph = f"[1:a:0]{voice_chain}{trim_end},alimiter=limit=0.95:attack=5:release=50[out]"
    elif options.mode == "compare" and vocal_guide is not None and vocal_guide.is_file():
        inputs.extend(["-protocol_whitelist", "file", "-i", str(vocal_guide.resolve())])
        b_shift = _offset_filter(orig_offset or 0.0) if use_studio else "anull"
        g_shift = _offset_filter(orig_offset or 0.0)
        b_gain = backing_vol * 0.55
        filter_graph = (
            f"[0:a:0]{stereo},{b_shift},asetpts=N/SR/TB,volume={b_gain:.4f},apad{trim_end}[backing];"
            f"[1:a:0]{voice_chain},apad{trim_end}[voice];"
            f"[2:a:0]{stereo},{g_shift},asetpts=N/SR/TB,volume=0.55,apad{trim_end}[guide];"
            "[backing][voice][guide]amix=inputs=3:duration=first:normalize=0,"
            "alimiter=limit=0.95:attack=5:release=50[out]"
        )
    else:
        b_shift = _offset_filter(orig_offset or 0.0) if use_studio else "anull"
        filter_graph = (
            f"[0:a:0]{stereo},{b_shift},asetpts=N/SR/TB,volume={backing_vol:.4f},apad{trim_end}[backing];"
            f"[1:a:0]{voice_chain},apad{trim_end}[voice];"
            "[backing][voice]amix=inputs=2:duration=first:normalize=0,"
            "alimiter=limit=0.95:attack=5:release=50[out]"
        )

    if codec == "mp3":
        encode_args = ["-c:a", "libmp3lame", "-q:a", "0", "-ar", str(MIX_RATE), "-f", "mp3"]
    else:
        encode_args = ["-c:a", "flac", "-compression_level", "1", "-ar", str(MIX_RATE), "-f", "flac"]

    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_name(f".{output.name}.tmp")
    try:
        proc = subprocess.run(
            [
                "/usr/bin/ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y",
                *inputs,
                "-filter_complex", filter_graph,
                "-map", "[out]",
                *encode_args,
                str(tmp),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
            if proc.stderr:
                print(f"karaoke_mix ffmpeg error: {proc.stderr.strip()[:300]}", file=__import__('sys').stderr)
            raise GuideError("guide.record-mix-error")
        tmp.replace(output)
        return output
    finally:
        tmp.unlink(missing_ok=True)


def _unique_mp3_path(folder: Path, base_name: str) -> Path:
    suffix = ""
    for idx in range(2, 1002):
        candidate = folder / f"{base_name}{suffix}.mp3"
        if not candidate.exists():
            return candidate
        suffix = f" ({idx})"
    raise GuideError("guide.record-save-error")


def export_mp3(
    session_file: Path,
    options: MixOptions,
    *,
    output_dir: Path | None = None,
    include_voice_only: bool = False,
    profile_name: str = "",
) -> tuple[Path, Path | None, dict | None]:
    """Export finalized MP3 into Perfis/<Nome>/Gravacoes (or Gravacoes/) and update vocal profile."""
    session = load_session(session_file)
    effective_profile = (profile_name or str(session.get("profileName") or "")).strip()
    if effective_profile:
        effective_profile = sanitize_profile_name(effective_profile)

    if output_dir is not None:
        dest = output_dir.resolve()
    elif effective_profile:
        dest = ensure_profile_folders(effective_profile)["recordings"].resolve()
    else:
        dest = recordings_folder().resolve()
    dest.mkdir(parents=True, exist_ok=True)

    title = clean_title(str(session.get("title") or "Karaokê"), fallback="Karaokê")
    stamp = str(session.get("createdAt") or "").strip()
    base = f"{title} - {stamp}" if stamp else title

    mix_options = MixOptions(
        mode="mix",
        backing_source=options.backing_source,
        voice_processing=options.voice_processing,
        voice_volume=options.voice_volume,
        backing_volume=options.backing_volume,
        latency_ms=options.latency_ms,
    )
    mix_path = _unique_mp3_path(dest, base)
    render_mix(session_file, mix_path, mix_options, codec="mp3")

    voice_path: Path | None = None
    if include_voice_only:
        voice_opts = MixOptions(
            mode="voice",
            backing_source=options.backing_source,
            voice_processing=options.voice_processing,
            voice_volume=options.voice_volume,
            backing_volume=options.backing_volume,
            latency_ms=options.latency_ms,
        )
        voice_path = _unique_mp3_path(dest, f"{base} - Voz")
        render_mix(session_file, voice_path, voice_opts, codec="mp3")

    updated_profile: dict | None = None
    if effective_profile:
        cached_analysis = session.get("analysis") if isinstance(session.get("analysis"), dict) else None
        if cached_analysis and not cached_analysis.get("ok"):
            cached_analysis = None
        # Ensure detected latency reflects the user's chosen latency_ms before saving analysis.
        session_copy = dict(session)
        session_copy["detectedLatencyMs"] = options.latency_ms
        if cached_analysis and cached_analysis.get("latencyMs") != options.latency_ms:
            cached_analysis = None
        _, updated_profile = record_session_to_profile(
            effective_profile,
            session_copy,
            mp3_path=mix_path,
            analysis=cached_analysis,
        )

    return mix_path, voice_path, updated_profile


def discard_session(session_file: Path) -> None:
    folder = session_file.resolve().parent
    if folder.name.startswith("rec-"):
        shutil.rmtree(folder, ignore_errors=True)
