"""Mix aligned stems into a quad stream and route each stereo pair."""

import json
import os
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from karaoke_media import probe_audio
from karaoke_routes import ROUTES, audio_objects


LINE = ROUTES["line"]
STEREO = ["FL", "FR"]
GUIDE_CHANNELS = ["RL", "RR"]
PLAYBACK_RATE = 48000
PINNED_STREAM = {
    "node.dont-fallback": True,
    "node.dont-move": True,
    "node.dont-reconnect": True,
    "stream.dont-remix": True,
}


class GuideError(Exception):
    """A machine-readable status for the audio panel."""


@dataclass(frozen=True)
class GuideTracks:
    instrumental: Path
    vocal: Path
    volume: int
    delay: int
    backing_cue: float = 0
    vocal_cue: float = 0

    def render(self, output: Path) -> None:
        if not self.instrumental.is_file() or not self.vocal.is_file():
            raise GuideError("guide.files")
        # Align the song cues on the instrumental's timeline. Device delay
        # can then shift either output independently of the song's start point.
        offset = round((self.vocal_cue - self.backing_cue) * PLAYBACK_RATE)
        vocal_trim = max(0, offset)
        vocal_delay = max(0, -offset) + max(0, -self.delay) * (PLAYBACK_RATE // 1000)
        stereo = f"aformat=sample_rates={PLAYBACK_RATE}:channel_layouts=stereo"
        filter_graph = (
            f"[0:a:0]{stereo},asetpts=N/SR/TB,adelay={max(0, self.delay)}:all=1[backing];"
            f"[1:a:0]{stereo},atrim=start_sample={vocal_trim},asetpts=N/SR/TB,"
            f"adelay={vocal_delay}S:all=1,"
            f"volume={self.volume / 100},apad[vocal];"
            "[backing][vocal]join=inputs=2:channel_layout=quad:"
            "map=0.FL-FL|0.FR-FR|1.FL-BL|1.FR-BR[out]"
        )
        try:
            for path, cue in ((self.instrumental, self.backing_cue), (self.vocal, self.vocal_cue)):
                if cue:
                    duration = probe_audio(path).duration
                    if duration is not None and cue >= duration:
                        raise GuideError("guide.cue-range")
            subprocess.run(
                [
                    "/usr/bin/ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                    "-protocol_whitelist", "file", "-i", str(self.instrumental.resolve()),
                    "-protocol_whitelist", "file", "-i", str(self.vocal.resolve()),
                    "-filter_complex", filter_graph, "-map", "[out]", "-c:a", "flac", str(output),
                ],
                timeout=90, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except (KeyError, ValueError, subprocess.SubprocessError) as error:
            raise GuideError("guide.decode") from error


CODEC_DEFAULT_DELAY_MS = {
    "aac": 200,
    "sbc": 200,
    "sbc_xq": 200,
    "aptx": 180,
    "aptx_hd": 180,
    "ldac": 180,
    "aptx_ll": 50,
    "lc3": 50,
}


def delay_store_path() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home / "omarchy/voz-guia-delays.json"


def load_saved_delays() -> dict[str, int]:
    path = delay_store_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return {
            str(k): int(v)
            for k, v in data.items()
            if isinstance(k, str) and isinstance(v, int) and -1000 <= v <= 1000
        }
    except (OSError, ValueError, TypeError):
        return {}


def save_headset_delay(headset: str, delay_ms: int) -> None:
    if not headset or not -1000 <= delay_ms <= 1000:
        raise GuideError("guide.settings")
    path = delay_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    delays = load_saved_delays()
    delays[headset] = int(delay_ms)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(delays, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def default_delay_for_codec(codec: str) -> int:
    return CODEC_DEFAULT_DELAY_MS.get(codec.strip().lower(), 180)


def headphones(sinks: list[dict]) -> list[dict]:
    saved = load_saved_delays()
    outputs = []
    for sink in sinks:
        props = sink.get("properties", {})
        if (
            props.get("device.api") == "bluez5"
            and props.get("api.bluez5.profile") == "a2dp-sink"
            and sink.get("channel_map") == "front-left,front-right"
        ):
            name = sink["name"]
            label = " ".join(sink["description"].split())[:128]
            codec = str(props.get("api.bluez5.codec") or "")
            delay = saved[name] if name in saved else default_delay_for_codec(codec)
            outputs.append({"value": name, "label": label, "delay": delay})
    return outputs


def require_headphone(sinks: list[dict], headset: str) -> None:
    if not any(output["value"] == headset for output in headphones(sinks)):
        raise GuideError("guide.headset-lost")


def check_outputs(line: str, headset: str) -> None:
    sinks = audio_objects("sinks")
    require_headphone(sinks, headset)
    if not any(sink["name"] == line and sink["active_port"] == LINE.port for sink in sinks):
        raise GuideError("no-line")


@contextmanager
def child(command: list[str], **kwargs) -> Iterator[subprocess.Popen]:
    process = subprocess.Popen(
        command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs,
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@dataclass(frozen=True)
class GuideRoute:
    virtual: str
    line: str
    headset: str

    @property
    def player_node(self) -> str:
        return f"{self.virtual}-player"

    def check_outputs(self) -> None:
        check_outputs(self.line, self.headset)

    def module_options(self) -> dict:
        # The four channel positions are the only connection between both
        # stems. The two created streams retain just their own stereo pair.
        rules = [
            {
                "matches": [{"media.class": "Audio/Sink", "node.name": name}],
                "actions": {"create-stream": {
                    "combine.audio.position": channels,
                    "audio.position": STEREO,
                }},
            }
            for name, channels in [(self.line, STEREO), (self.headset, GUIDE_CHANNELS)]
        ]
        return {
            "combine.mode": "sink",
            "node.name": self.virtual,
            "node.description": "Karaoke guide",
            "combine.latency-compensate": True,
            "combine.props": {"audio.position": STEREO + GUIDE_CHANNELS, "priority.session": 1},
            "stream.props": PINNED_STREAM,
            "stream.rules": rules,
        }

    def mixer(self):
        return child([
            "/usr/bin/pw-cli", "-m", "load-module", "libpipewire-module-combine-stream",
            json.dumps(self.module_options()),
        ], stdin=subprocess.PIPE)

    def player(self, file: Path, fd: int):
        props = PINNED_STREAM | {"node.name": self.player_node}
        return child(
            [
                "/usr/bin/mpv", "--no-config", "--no-video", "--no-terminal",
                "--audio-client-name=Karaoke guide", "--audio-channels=quad",
                "--ao=pipewire", f"--audio-device=pipewire/{self.virtual}",
                "--pause=yes", f"--input-ipc-client=fd://{fd}", "--", str(file),
            ],
            pass_fds=(fd,), env=dict(os.environ, PIPEWIRE_PROPS=json.dumps(props)),
        )

    def wait_until_linked(self, *processes: subprocess.Popen, playing: bool = False) -> None:
        expected = {
            (f"output.{self.virtual}_{self.line}", self.line): 2,
            (f"output.{self.virtual}_{self.headset}", self.headset): 2,
        }
        if playing:
            expected[self.player_node, self.virtual] = 4
        end = time.monotonic() + 4
        while time.monotonic() < end and all(process.poll() is None for process in processes):
            if links_match(expected):
                return
            time.sleep(0.10)
        raise GuideError("guide.route")


def links_match(expected: dict[tuple[str, str], int]) -> bool:
    objects = json.loads(subprocess.check_output(["/usr/bin/pw-dump"], timeout=3))
    nodes = {
        obj["id"]: obj["info"]["props"].get("node.name")
        for obj in objects if obj["type"] == "PipeWire:Interface:Node"
    }
    actual = {}
    for obj in objects:
        if obj["type"] != "PipeWire:Interface:Link" or obj["info"]["state"] == "error":
            continue
        link = obj["info"]
        source = nodes.get(link["output-node-id"])
        target = nodes.get(link["input-node-id"])
        if any(source == expected_source and target != expected_target
               for expected_source, expected_target in expected):
            return False
        pair = source, target
        actual[pair] = actual.get(pair, 0) + 1
    return all(actual.get(link) == count for link, count in expected.items())
