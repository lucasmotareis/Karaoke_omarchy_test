"""Prepare reusable Voz-guia and Instrumental FLAC stems from a URL or local file."""

import argparse
import fcntl
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from wave import open as open_wave

from karaoke_guide_audio import GuideError
from karaoke_media import probe_audio
from karaoke_paths import (
    cache_folder,
    clean_title,
    guides_folder,
    migraphx_cache_folder,
    originals_folder,
)


VOCAL_MODEL = "UVR_MDXNET_KARA_2.onnx"
SAMPLE_RATE = 44100
AUDIO_VIDEO_FORMATS = "aac,aiff,ape,asf,avi,flac,flv,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,mp3,mpeg,mpegts,ogg,wav"


@dataclass(frozen=True)
class RecordingTime:
    frames: int
    leading_silence: int


@dataclass(frozen=True)
class PreparedStems:
    vocal: Path
    instrumental: Path
    backend: str


def emit(**event) -> None:
    print(json.dumps(event), flush=True)


def has_native_onnx_runtime() -> bool:
    return (
        importlib.util.find_spec("onnxruntime") is not None
        and importlib.util.find_spec("numpy") is not None
    )


def separator_venv_python() -> Path | None:
    data_dir = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    python = data_dir / "omarchy/voz-guia/separator/bin/python"
    return python if python.is_file() else None


def ensure_runtime() -> None:
    """Prefer system Python when ROCm/MIGraphX onnxruntime is installed; otherwise execv the separator venv."""
    if has_native_onnx_runtime():
        return
    python = separator_venv_python()
    if python is None:
        raise GuideError("guide.prepare-runtime")
    if Path(sys.executable).resolve() == python.resolve():
        raise GuideError("guide.prepare-runtime")
    os.execv(python, [str(python), "-B", str(Path(__file__).resolve()), *sys.argv[1:]])


def output_folder() -> Path:
    return guides_folder()


def downloads_folder() -> Path:
    return originals_folder()


def run_tool(command: list[str], error_key: str, **options) -> None:
    try:
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
    except (OSError, subprocess.SubprocessError) as error:
        print(
            f"karaoke-prepare stage={error_key} tool={Path(command[0]).name} error={type(error).__name__}",
            file=sys.stderr,
        )
        raise GuideError(error_key) from error


def recording_time(path: Path) -> RecordingTime:
    """Record the exact PCM length and its leading silent frames."""
    with open_wave(str(path), "rb") as audio:
        frame_size = audio.getsampwidth() * audio.getnchannels()
        silent_frame = bytes(frame_size)
        leading = 0
        while block := audio.readframes(4096):
            if block.strip(b"\0"):
                first = next(
                    i for i in range(0, len(block), frame_size) if block[i:i + frame_size] != silent_frame
                )
                return RecordingTime(audio.getnframes(), leading + first // frame_size)
            leading += len(block) // frame_size
    raise GuideError("guide.prepare-silent")


def extract_audio(source: Path, output: Path) -> RecordingTime:
    try:
        probe_audio(source, formats=AUDIO_VIDEO_FORMATS)
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        raise GuideError("guide.prepare-no-audio") from error
    run_tool(
        [
            "/usr/bin/ffmpeg", "-v", "error", "-nostdin", "-copyts", "-start_at_zero",
            "-protocol_whitelist", "file", "-format_whitelist", AUDIO_VIDEO_FORMATS,
            "-i", str(source.resolve()), "-map", "0:a:0",
            "-af", f"aresample={SAMPLE_RATE}:async=1:first_pts=0", "-ac", "2",
            "-c:a", "pcm_s16le", str(output),
        ],
        "guide.prepare-extract-error",
    )
    return recording_time(output)


def separator_binary() -> Path | None:
    candidate = Path(sys.executable).with_name("audio-separator")
    if candidate.is_file():
        return candidate
    venv_py = separator_venv_python()
    if venv_py is not None:
        venv_bin = venv_py.with_name("audio-separator")
        if venv_bin.is_file():
            return venv_bin
    return None


def prepare_model(cache: Path) -> Path:
    models = cache / "models"
    assets = ("mdx_model_data.json", VOCAL_MODEL)
    with (cache / "model.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if all((models / asset).is_file() for asset in assets):
            return models
        binary = separator_binary()
        if binary is None:
            raise GuideError("guide.prepare-runtime")
        emit(stage="guide.prepare-model")
        with tempfile.TemporaryDirectory(prefix="model-", dir=cache) as folder:
            download = Path(folder)
            run_tool(
                [
                    str(binary), "--model_filename", VOCAL_MODEL,
                    "--model_file_dir", str(download), "--log_level", "warning",
                    "--download_model_only",
                ],
                "guide.prepare-model-error",
                timeout=300,
            )
            if not all((download / asset).is_file() for asset in assets):
                raise GuideError("guide.prepare-model-error")
            models.mkdir(exist_ok=True)
            for asset in ("vr_model_data.json", "mdx_model_data.json", VOCAL_MODEL):
                if (download / asset).is_file():
                    (download / asset).replace(models / asset)
    return models


def separate_stems(pcm: Path, working: Path, cache: Path, *, prefer_gpu: bool = True) -> tuple[Path, Path, str]:
    models = prepare_model(cache)
    vocals = working / "vocals.wav"
    instrumental = working / "instrumental.wav"

    emit(stage="guide.prepare-separating")
    if has_native_onnx_runtime():
        from karaoke_mdx import separate_stems as run_mdx

        last_percent = -1

        def report_backend(name: str) -> None:
            emit(stage="guide.prepare-separating", backend=name)

        def report_progress(done: int, total: int) -> None:
            nonlocal last_percent
            pct = int(round(100 * done / max(1, total)))
            if pct != last_percent:
                last_percent = pct
                emit(stage="guide.prepare-separating", progress=pct)

        try:
            backend = run_mdx(
                pcm,
                models / VOCAL_MODEL,
                models / "mdx_model_data.json",
                vocals,
                instrumental,
                prefer_gpu=prefer_gpu,
                migraphx_cache_dir=migraphx_cache_folder(),
                on_backend=report_backend,
                on_progress=report_progress,
            )
            if (
                vocals.is_file() and vocals.stat().st_size > 44
                and instrumental.is_file() and instrumental.stat().st_size > 44
            ):
                return vocals, instrumental, backend
        except Exception as error:
            print(f"karaoke-prepare direct mdx error={type(error).__name__}: {error}", file=sys.stderr)

    # Fallback to audio-separator CLI outputting both stems in a single pass.
    binary = separator_binary()
    if binary is None:
        raise GuideError("guide.prepare-separate-error")
    run_tool(
        [
            str(binary), "--model_filename", VOCAL_MODEL,
            "--model_file_dir", str(models), "--log_level", "warning",
            "--output_format", "WAV", "--output_dir", str(working),
            "--sample_rate", str(SAMPLE_RATE),
            "--mdx_batch_size", "4",
            "--custom_output_names", '{"Vocals":"vocals","Instrumental":"instrumental"}',
            str(pcm),
        ],
        "guide.prepare-separate-error",
        env=dict(os.environ, CUDA_VISIBLE_DEVICES="", OMP_NUM_THREADS="6", MKL_NUM_THREADS="6"),
    )
    if (
        not vocals.is_file() or vocals.stat().st_size <= 44
        or not instrumental.is_file() or instrumental.stat().st_size <= 44
    ):
        raise GuideError("guide.prepare-separate-error")
    return vocals, instrumental, "cpu-cli"


def _encode_flac(source_wav: Path, output_flac: Path, timing: RecordingTime, metadata: dict[str, str]) -> None:
    silence = timing.leading_silence
    filter_graph = (
        f"aresample={SAMPLE_RATE},atrim=start_sample={silence},asetpts=N/SR/TB,"
        f"adelay={silence}S:all=1,apad,atrim=end_sample={timing.frames}"
    )
    meta_args: list[str] = []
    for key, value in metadata.items():
        if value:
            meta_args.extend(["-metadata", f"{key}={value}"])
    run_tool(
        [
            "/usr/bin/ffmpeg", "-v", "error", "-nostdin", "-i", str(source_wav),
            "-af", filter_graph, *meta_args,
            "-ac", "2", "-c:a", "flac", str(output_flac),
        ],
        "guide.prepare-save-error",
    )
    audio = probe_audio(output_flac)
    if audio.codec != "flac" or audio.samples != timing.frames:
        raise GuideError("guide.prepare-save-error")


def _reserve_stem_pair(destination: Path, title: str) -> tuple[Path, Path]:
    suffix = ""
    for index in range(2, 1002):
        vocal = destination / f"{title} - Voz-guia{suffix}.flac"
        inst = destination / f"{title} - Instrumental{suffix}.flac"
        if not vocal.exists() and not inst.exists():
            return vocal, inst
        suffix = f" ({index})"
    raise GuideError("guide.prepare-save-error")


def save_stems(
    vocal_wav: Path,
    instrumental_wav: Path,
    timing: RecordingTime,
    name: str,
    destination: Path,
    *,
    source_path: Path | None = None,
) -> tuple[Path, Path]:
    destination.mkdir(parents=True, exist_ok=True)
    title = clean_title(name)
    source_str = str(source_path.resolve()) if source_path else ""

    with tempfile.TemporaryDirectory(prefix=".voz-guia-", dir=destination) as folder:
        vocal_target, inst_target = _reserve_stem_pair(destination, title)
        staged_vocal = Path(folder) / "voz.flac"
        staged_inst = Path(folder) / "instrumental.flac"

        _encode_flac(
            vocal_wav,
            staged_vocal,
            timing,
            {"VOZ_GUIA_SOURCE": source_str, "VOZ_GUIA_INSTRUMENTAL": str(inst_target)},
        )
        _encode_flac(
            instrumental_wav,
            staged_inst,
            timing,
            {"VOZ_GUIA_SOURCE": source_str, "VOZ_GUIA_VOCAL": str(vocal_target)},
        )

        # Link atomically; if a concurrent run grabbed the suffix, retry with a fresh pair.
        for _ in range(8):
            try:
                vocal_target.hardlink_to(staged_vocal)
            except FileExistsError:
                vocal_target, inst_target = _reserve_stem_pair(destination, title)
                continue
            try:
                inst_target.hardlink_to(staged_inst)
                return vocal_target, inst_target
            except FileExistsError:
                vocal_target.unlink(missing_ok=True)
                vocal_target, inst_target = _reserve_stem_pair(destination, title)
    raise GuideError("guide.prepare-save-error")


def prepare(
    *,
    file: Path | None,
    url: str | None,
    destination: Path,
    downloads: Path | None = None,
    prefer_gpu: bool = True,
) -> PreparedStems:
    from karaoke_download import download_media

    cache = cache_folder()
    with tempfile.TemporaryDirectory(prefix="prepare-", dir=cache) as directory:
        working = Path(directory)
        if url is not None:
            emit(stage="guide.prepare-downloading")
            source, name = download_media(url, (downloads or downloads_folder()).resolve(), working)
        else:
            assert file is not None
            if not file.is_file():
                raise GuideError("guide.files")
            source, name = file, file.stem
        pcm = working / "original.wav"
        emit(stage="guide.prepare-extracting")
        timing = extract_audio(source, pcm)
        vocal_wav, inst_wav, backend = separate_stems(pcm, working, cache, prefer_gpu=prefer_gpu)
        emit(stage="guide.prepare-saving")
        vocal_flac, inst_flac = save_stems(vocal_wav, inst_wav, timing, name, destination, source_path=source)
        return PreparedStems(vocal=vocal_flac, instrumental=inst_flac, backend=backend)


def cancel(_signum, _frame) -> None:
    raise SystemExit(130)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--file", type=Path)
    inputs.add_argument("--url")
    parser.add_argument("--download-dir", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--cpu", action="store_true", help="Force CPU execution instead of GPU")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, cancel)
    try:
        ensure_runtime()
        prepared = prepare(
            file=args.file,
            url=args.url,
            destination=(args.output_dir or output_folder()).resolve(),
            downloads=(args.download_dir or downloads_folder()).resolve(),
            prefer_gpu=not args.cpu,
        )
        emit(result=str(prepared.vocal), instrumental=str(prepared.instrumental), backend=prepared.backend)
    except GuideError as error:
        emit(error=str(error))
        return 1
    except (ImportError, KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"karaoke-prepare error={type(error).__name__}", file=sys.stderr)
        emit(error="guide.prepare-runtime" if isinstance(error, ImportError) else "guide.prepare-error")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
