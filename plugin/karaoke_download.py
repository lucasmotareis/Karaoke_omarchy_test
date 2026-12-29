"""Download a user-supplied media URL into the dedicated Karaoke originals folder using yt-dlp."""

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from karaoke_guide_audio import GuideError


YT_DLP = Path("/usr/bin/yt-dlp")


def https_url(raw: str) -> str:
    url = raw.strip()
    if not url or any(ord(char) < 32 or ord(char) == 127 for char in url):
        raise GuideError("guide.prepare-link")
    try:
        link = urlsplit(url)
        if link.scheme == "https" and link.hostname and link.username is None and link.password is None:
            return url
    except ValueError:
        pass
    raise GuideError("guide.prepare-link")


def parse_metadata(metadata_file: Path) -> tuple[Path, str]:
    if not metadata_file.is_file():
        raise GuideError("guide.prepare-download-error")
    lines = [line for line in metadata_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        raise GuideError("guide.prepare-download-error")
    try:
        record = json.loads(lines[-1])
    except ValueError as error:
        raise GuideError("guide.prepare-download-error") from error
    filepath = record.get("filepath")
    if not isinstance(filepath, str) or not filepath:
        raise GuideError("guide.prepare-download-error")
    downloaded = Path(filepath).resolve()
    if not downloaded.is_file() or downloaded.stat().st_size == 0:
        raise GuideError("guide.prepare-download-error")
    title = record.get("title")
    if isinstance(title, str):
        cleaned = title.strip()
        if cleaned and cleaned != "NA":
            return downloaded, cleaned
    return downloaded, downloaded.stem or "Áudio"


def terminate_group(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def download_media(url: str, downloads: Path, working: Path, *, yt_dlp: Path = YT_DLP) -> tuple[Path, str]:
    """Download a single track's audio as MP3 into downloads with yt-dlp and return its path and title."""
    url = https_url(url)
    if not yt_dlp.is_file():
        print(f"karaoke-prepare stage=download missing={yt_dlp}", file=sys.stderr)
        raise GuideError("guide.prepare-download-error")

    downloads.mkdir(parents=True, exist_ok=True)
    metadata_file = working / "yt-dlp.jsonl"
    command = [
        str(yt_dlp),
        "--no-playlist",
        "--playlist-items", "1",
        "--match-filter", "!is_live",
        "--no-simulate",
        "-f", "bestaudio/best",
        "--extract-audio",
        "--audio-format", "mp3",
        "--audio-quality", "0",
        "--postprocessor-args", "ExtractAudio+ffmpeg_i:-copyts -start_at_zero",
        "--postprocessor-args", "ExtractAudio+ffmpeg_o:-af aresample=async=1:first_pts=0",
        "--socket-timeout", "20",
        "--retries", "3",
        "--fragment-retries", "3",
        "--print-to-file", 'after_move:{"filepath":%(filepath)j,"title":%(title)j}',
        str(metadata_file).replace("%", "%%"),
        "-P", f"home:{downloads}",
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
        print(f"karaoke-prepare stage=download tool=yt-dlp error={type(error).__name__}", file=sys.stderr)
        raise GuideError("guide.prepare-download-error") from error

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
        print(
            f"karaoke-prepare stage=download tool=yt-dlp returncode={process.returncode} detail={summary[:240]}",
            file=sys.stderr,
        )
        if "Unsupported URL" in stderr:
            raise GuideError("guide.prepare-link")
        if "unable to obtain file audio codec" in stderr:
            raise GuideError("guide.prepare-no-audio")
        raise GuideError("guide.prepare-download-error")

    return parse_metadata(metadata_file)
