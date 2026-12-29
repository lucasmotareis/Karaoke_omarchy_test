"""Prepare a reusable vocal file from a download or a local recording."""

import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from wave import open as open_wave

from karaoke_guide_audio import GuideError
from karaoke_media import probe_audio


VOCAL_MODEL = "UVR_MDXNET_KARA_2.onnx"
SAMPLE_RATE = 44100
AUDIO_VIDEO_FORMATS = "aac,aiff,ape,asf,avi,flac,flv,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,mp3,mpeg,mpegts,ogg,wav"


@dataclass(frozen=True)
class RecordingTime:
    frames: int
    leading_silence: int


def emit(**event) -> None:
    print(json.dumps(event), flush=True)


def separator_environment() -> None:
    data_dir = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    environment = data_dir / "omarchy/voz-guia/separator"
    if Path(sys.prefix) == environment:
        return
    python = environment / "bin/python"
    if not python.is_file():
        raise GuideError("guide.prepare-runtime")
    os.execv(python, [str(python), "-B", str(Path(__file__).resolve()), *sys.argv[1:]])


def cache_folder() -> Path:
    folder = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "omarchy/voz-guia"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def output_folder() -> Path:
    try:
        music = subprocess.check_output(
            ["/usr/bin/xdg-user-dir", "MUSIC"], text=True, stderr=subprocess.DEVNULL, timeout=3,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        music = ""
    return (Path(music) if music and Path(music) != Path.home() else Path.home() / "Music") / "Voz-guia"


def downloads_folder() -> Path:
    try:
        downloads = subprocess.check_output(
            ["/usr/bin/xdg-user-dir", "DOWNLOAD"], text=True, stderr=subprocess.DEVNULL, timeout=3,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        downloads = ""
    return Path(downloads) if downloads and Path(downloads) != Path.home() else Path.home() / "Downloads"


def run_tool(command: list[str], error_key: str, **options) -> None:
    try:
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"karaoke-prepare stage={error_key} tool={Path(command[0]).name} error={type(error).__name__}",
              file=sys.stderr)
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
    # Start at the video's time zero, including silence before a delayed audio stream.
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


def separator_command(cache: Path) -> list[str]:
    binary = Path(sys.executable).with_name("audio-separator")
    if not binary.is_file():
        raise GuideError("guide.prepare-runtime")
    return [str(binary), "--model_filename", VOCAL_MODEL, "--model_file_dir", str(cache), "--log_level", "warning"]


def prepare_model(cache: Path) -> Path:
    models = cache / "models"
    assets = ("vr_model_data.json", "mdx_model_data.json", VOCAL_MODEL)
    with (cache / "model.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if all((models / asset).is_file() for asset in assets):
            return models
        emit(stage="guide.prepare-model")
        with tempfile.TemporaryDirectory(prefix="model-", dir=cache) as folder:
            download = Path(folder)
            run_tool(
                [*separator_command(download), "--download_model_only"],
                "guide.prepare-model-error", timeout=300,
            )
            if not all((download / asset).is_file() for asset in assets):
                raise GuideError("guide.prepare-model-error")
            models.mkdir(exist_ok=True)
            for asset in assets:
                (download / asset).replace(models / asset)
    return models


def separate_voice(pcm: Path, working: Path, cache: Path) -> Path:
    models = prepare_model(cache)
    emit(stage="guide.prepare-separating")
    run_tool(
        [
            *separator_command(models), "--single_stem", "Vocals",
            "--output_format", "WAV", "--output_dir", str(working),
            "--sample_rate", str(SAMPLE_RATE), "--custom_output_names", '{"Vocals":"vocals"}',
            str(pcm),
        ],
        "guide.prepare-separate-error",
        env=dict(os.environ, CUDA_VISIBLE_DEVICES="", OMP_NUM_THREADS="4", MKL_NUM_THREADS="4"),
    )
    voice = working / "vocals.wav"
    if not voice.is_file() or voice.stat().st_size <= 44:
        raise GuideError("guide.prepare-separate-error")
    return voice


def save_voice(
    voice: Path,
    timing: RecordingTime,
    name: str,
    destination: Path,
    *,
    source_path: Path | None = None,
) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    title = re.sub(r'[^\w .()–—-]', "_", name).strip(" .")[:88] or "Áudio"
    with tempfile.TemporaryDirectory(prefix=".voz-guia-", dir=destination) as folder:
        prepared = Path(folder) / "voz.flac"
        # The separator can leave faint noise in a silent intro. Replace just
        # those leading frames, preserving their duration and all cue positions.
        silence = timing.leading_silence
        filter_graph = (
            f"aresample={SAMPLE_RATE},atrim=start_sample={silence},asetpts=N/SR/TB,"
            f"adelay={silence}S:all=1,apad,atrim=end_sample={timing.frames}"
        )
        metadata_args = ["-metadata", f"VOZ_GUIA_SOURCE={source_path.resolve()}"] if source_path else []
        run_tool(
            [
                "/usr/bin/ffmpeg", "-v", "error", "-nostdin", "-i", str(voice),
                "-af", filter_graph,
                *metadata_args,
                "-ac", "2", "-c:a", "flac", str(prepared),
            ],
            "guide.prepare-save-error",
        )
        audio = probe_audio(prepared)
        if audio.codec != "flac" or audio.samples != timing.frames:
            raise GuideError("guide.prepare-save-error")
        suffix = ""
        for index in range(2, 1002):
            result = destination / f"{title} - Voz-guia{suffix}.flac"
            try:
                result.hardlink_to(prepared)
                return result
            except FileExistsError:
                suffix = f" ({index})"
    raise GuideError("guide.prepare-save-error")


def prepare(*, file: Path | None, url: str | None, destination: Path, downloads: Path | None = None) -> Path:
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
        voice = separate_voice(pcm, working, cache)
        emit(stage="guide.prepare-saving")
        return save_voice(voice, timing, name, destination, source_path=source)


def cancel(_signum, _frame) -> None:
    raise SystemExit(130)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--file", type=Path)
    inputs.add_argument("--url")
    parser.add_argument("--download-dir", type=Path)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, cancel)
    try:
        separator_environment()
        path = prepare(
            file=args.file,
            url=args.url,
            destination=(args.output_dir or output_folder()).resolve(),
            downloads=(args.download_dir or downloads_folder()).resolve(),
        )
        emit(result=str(path))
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
