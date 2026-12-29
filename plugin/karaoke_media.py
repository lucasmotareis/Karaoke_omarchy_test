"""Probe the first audio stream of a local media file."""

import json
import math
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path


@dataclass(frozen=True)
class AudioInfo:
    codec: str
    sample_rate: int
    samples: int | None
    duration: float | None


def probe_audio(path: Path, *, formats: str | None = None) -> AudioInfo:
    """Raise ValueError when the file has no usable audio stream."""
    format_option = ["-format_whitelist", formats] if formats else []
    data = json.loads(subprocess.check_output(
        [
            "/usr/bin/ffprobe", "-v", "error", "-protocol_whitelist", "file",
            *format_option, "-select_streams", "a:0",
            "-show_entries", "stream=codec_name,sample_rate,duration,duration_ts,time_base:format=duration",
            "-of", "json", str(path.resolve()),
        ],
        stderr=subprocess.DEVNULL, timeout=15,
    ))
    streams = data.get("streams", [])
    if not streams:
        raise ValueError("Missing audio stream")
    track = streams[0]
    rate = int(track.get("sample_rate", 0))
    if rate <= 0:
        raise ValueError("Missing sample rate")

    samples = None
    if "duration_ts" in track and "time_base" in track:
        samples = round(int(track["duration_ts"]) * Fraction(track["time_base"]) * rate)
    for value in (track.get("duration"), data.get("format", {}).get("duration")):
        if value not in (None, "N/A"):
            number = float(value)
            if math.isfinite(number) and number > 0:
                return AudioInfo(track["codec_name"], rate, samples, number)
    return AudioInfo(track["codec_name"], rate, samples, None)
