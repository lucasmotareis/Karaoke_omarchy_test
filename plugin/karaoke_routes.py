"""Endpoints shared by the microphone return and the guide player."""

import json
import subprocess
from dataclasses import dataclass


SOURCE = "alsa_input.usb-MV-SILICON_fifine_Microphone_20190808-00.mono-fallback"


@dataclass(frozen=True)
class ReturnRoute:
    sink: str
    label: str
    volume: str
    unavailable: str
    port: str | None = None
    select_output: bool = False
    require_port_available: bool = True
    min_sink_volume: int | None = None


ROUTES = {
    "hdmi": ReturnRoute(
        sink="alsa_output.pci-0000_03_00.1.hdmi-stereo",
        label="Karaoke",
        volume="40%",
        unavailable="no-hdmi",
    ),
    "line": ReturnRoute(
        sink="alsa_output.pci-0000_10_00.6.analog-stereo",
        label="Karaoke-Line",
        volume="50%",
        unavailable="no-line",
        port="analog-output-lineout",
        select_output=True,
    ),
    "fifine": ReturnRoute(
        sink="alsa_output.usb-MV-SILICON_fifine_Microphone_20190808-00.analog-stereo",
        label="Karaoke-Fifine",
        volume="60%",
        unavailable="no-fifine",
        select_output=True,
        require_port_available=False,
        min_sink_volume=85,
    ),
}


def pactl(*args: str) -> str:
    return subprocess.run(
        ["/usr/bin/pactl", *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=3,
    ).stdout.strip()


def audio_objects(kind: str) -> list[dict]:
    return json.loads(pactl("--format=json", "list", kind))
