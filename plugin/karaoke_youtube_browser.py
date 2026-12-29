"""Open each YouTube or local track in its own Chromium and audio session."""

import html
import json
import mimetypes
import os
import re
import secrets
import subprocess
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

from karaoke_guide_audio import PINNED_STREAM, GuideError, child


MICROSECONDS_PER_SECOND = 1_000_000
MAX_CUE = 24 * 60 * 60
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
AUDIO_ONLY_FILES = {".aac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav"}
MEDIA_FILES = AUDIO_ONLY_FILES | {".mp4", ".webm", ".mkv", ".mov"}
MPRIS_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER = "org.mpris.MediaPlayer2.Player"


def parse_cue(value: str) -> float:
    text = value.strip()
    if len(text) > 20 or not re.fullmatch(r"(?:\d+:){0,2}\d+(?:[.,]\d{1,3})?", text, re.ASCII):
        raise GuideError("guide.youtube-cue-error")
    *larger, seconds = text.replace(",", ".").split(":")
    duration = float(seconds)
    if larger and (duration >= 60 or (len(larger) == 2 and int(larger[-1]) >= 60)):
        raise GuideError("guide.youtube-cue-error")
    for exponent, digits in enumerate(reversed(larger), start=1):
        duration += int(digits) * 60**exponent
    if duration >= MAX_CUE:
        raise GuideError("guide.youtube-cue-error")
    return duration


def link_timestamp(value: str) -> float:
    if re.fullmatch(r"\d{1,5}s?", value, re.ASCII):
        return min(int(value.rstrip("s")), MAX_CUE - 1)
    match = re.fullmatch(r"(?:(\d{1,2})h)?(?:(\d{1,4})m)?(?:(\d{1,2})s)?", value, re.ASCII)
    if not match:
        return 0
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return min(hours * 3600 + minutes * 60 + seconds, MAX_CUE - 1)


@dataclass(frozen=True)
class WatchTrack:
    url: str
    timestamp: float = 0

    @classmethod
    def youtube(cls, raw_link: str, cue: str) -> "WatchTrack":
        try:
            link = urlsplit(raw_link.strip())
        except ValueError as error:
            raise GuideError("guide.youtube-link-error") from error
        if link.scheme not in {"http", "https"} or link.netloc.lower() not in YOUTUBE_HOSTS | {"youtu.be"}:
            raise GuideError("guide.youtube-link-error")
        params = parse_qs(link.query)
        parts = link.path.strip("/").split("/")
        if link.netloc.lower() == "youtu.be" and len(parts) == 1:
            video = parts[0]
        elif link.path == "/watch":
            video = params.get("v", [""])[0]
        elif len(parts) == 2 and parts[0] in {"shorts", "live", "embed"}:
            video = parts[1]
        else:
            video = ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
            raise GuideError("guide.youtube-link-error")
        fragment = parse_qs(link.fragment).get("t", [""])[0]
        timestamp = link_timestamp(params.get("t", params.get("start", [fragment]))[0])
        start = parse_cue(cue) if cue.strip() else timestamp
        query = {"v": video}
        if start >= 1:
            query["t"] = f"{int(start)}s"
        return cls("https://www.youtube.com/watch?" + urlencode(query), timestamp)

    @classmethod
    def local(cls, filename: str) -> "WatchTrack":
        path = Path(filename)
        if path.suffix.lower() not in MEDIA_FILES or not path.is_file():
            raise GuideError("guide.youtube-file-error")
        return cls(path.resolve().as_uri())


def private_pulse_config(address: str, sink: str, lane: str) -> dict:
    modules = ("protocol-native", "client-node", "adapter", "metadata", "protocol-pulse")
    return {
        "context.spa-libs": {
            "audio.convert.*": "audioconvert/libspa-audioconvert",
            "support.*": "support/libspa-support",
        },
        "context.modules": [{"name": f"libpipewire-module-{module}"} for module in modules],
        "pulse.properties": {
            "server.address": [address],
            "server.dbus-name": f"org.pulseaudio.Karaoke{os.getpid()}.{lane}",
            "pulse.allow-module-loading": False,
        },
        "stream.properties": PINNED_STREAM | {
            "target.object": sink,
            "node.name": f"karaoke-voice-guide-youtube-{os.getpid()}-{lane}",
        },
    }


@dataclass(frozen=True)
class MediaPosition:
    seconds: float
    length: float | None
    sampled: float
    playing: bool
    rate: float
    track_id: str
    seekable: bool

    def at(self, moment: float) -> float:
        return self.seconds + ((moment - self.sampled) * self.rate if self.playing else 0)


@dataclass(frozen=True)
class BrowserPlayer:
    browser: subprocess.Popen
    pulse_server: subprocess.Popen
    supports_smooth_rate: bool = False

    @property
    def alive(self) -> bool:
        return self.browser.poll() is None and self.pulse_server.poll() is None

    def request(self, interface: str, member: str, *arguments: str) -> str:
        name = f"org.mpris.MediaPlayer2.chromium.instance{self.browser.pid}"
        return subprocess.check_output(
            ["/usr/bin/busctl", "--user", "--json=short", "--timeout=1s", "call", name,
             MPRIS_PATH, interface, member, *arguments],
            text=True, stderr=subprocess.DEVNULL, timeout=2,
        )

    def position(self) -> MediaPosition | None:
        moment = time.monotonic()
        try:
            data = self.request("org.freedesktop.DBus.Properties", "GetAll", "s", MPRIS_PLAYER)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return None
        sampled = (moment + time.monotonic()) / 2
        properties = json.loads(data)["data"][0]
        meta = properties["Metadata"]["data"]
        length = meta.get("mpris:length", {}).get("data")
        track_id = meta.get("mpris:trackid", {}).get("data", "")
        if not track_id:
            return None
        return MediaPosition(
            seconds=properties["Position"]["data"] / MICROSECONDS_PER_SECOND,
            length=length / MICROSECONDS_PER_SECOND if length and length > 0 else None,
            sampled=sampled,
            playing=properties["PlaybackStatus"]["data"] == "Playing",
            rate=properties["Rate"]["data"],
            track_id=track_id,
            seekable=properties["CanSeek"]["data"],
        )

    def seek(self, position: MediaPosition, seconds: float) -> None:
        timestamp = str(round(seconds * MICROSECONDS_PER_SECOND))
        self.request(MPRIS_PLAYER, "SetPosition", "ox", position.track_id, timestamp)

    def playback(self, method: str) -> None:
        self.request(MPRIS_PLAYER, method)

    def set_rate(self, rate: float) -> None:
        pass


def local_player_html(filename: str, audio_url: str, tick_url: str) -> str:
    """Build a loopback HTML5 audio player controlled directly with pitch-preserved playbackRate."""
    safe_title = html.escape(f"Voz-guia · {filename}")
    safe_name = html.escape(filename)
    safe_src = html.escape(audio_url, quote=True)
    safe_tick = json.dumps(tick_url)
    return f"""<!doctype html><meta charset="utf-8"><title>{safe_title}</title>
<body style="margin:0;background:#111;color:#ddd;display:grid;place-items:center;height:100vh;font-family:sans-serif">
<div style="text-align:center;max-width:90vw;padding:16px">
<div style="margin-bottom:10px;font-size:14px;opacity:0.85;word-break:break-word">{safe_name}</div>
<audio id="a" controls preload="auto" src="{safe_src}"></audio>
<div id="st" style="margin-top:8px;font-size:12px;opacity:0.65">1.00x</div>
</div>
<script>
const a = document.getElementById("a");
const st = document.getElementById("st");
a.preservesPitch = true;
const tickUrl = {safe_tick};
let busy = false;
async function poll() {{
  if (busy) return;
  busy = true;
  try {{
    const body = JSON.stringify({{
      currentTime: Number.isFinite(a.currentTime) ? a.currentTime : 0,
      duration: Number.isFinite(a.duration) && a.duration > 0 ? a.duration : null,
      paused: a.paused,
      rate: Number.isFinite(a.playbackRate) ? a.playbackRate : 1,
      ready: a.readyState >= 1
    }});
    const resp = await fetch(tickUrl, {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body
    }});
    if (resp.ok) {{
      const data = await resp.json();
      for (const cmd of (data.commands || [])) {{
        if (cmd.op === "seek" && typeof cmd.time === "number" && Number.isFinite(cmd.time)) {{
          a.currentTime = Math.max(0, cmd.time);
        }} else if (cmd.op === "rate" && typeof cmd.rate === "number" && Number.isFinite(cmd.rate)) {{
          a.preservesPitch = true;
          a.playbackRate = Math.max(0.85, Math.min(1.15, cmd.rate));
          st.textContent = a.playbackRate.toFixed(3) + "x";
        }} else if (cmd.op === "play") {{
          a.play().catch(() => {{}});
        }} else if (cmd.op === "pause") {{
          a.pause();
        }}
      }}
    }}
  }} catch (_err) {{
  }} finally {{
    busy = false;
  }}
}}
setInterval(poll, 80);
a.addEventListener("loadedmetadata", poll);
</script></body>"""


class LocalAudioBridge:
    """Loopback-only HTTP bridge giving sub-10ms position, seek, and playbackRate control."""

    def __init__(self, audio_path: Path):
        self.audio_path = audio_path.resolve()
        self.token = secrets.token_urlsafe(16)
        self._lock = threading.Lock()
        self._state: MediaPosition | None = None
        self._commands: list[dict] = []
        self._mime = mimetypes.guess_type(str(self.audio_path))[0] or "application/octet-stream"
        if self.audio_path.suffix.lower() == ".flac":
            self._mime = "audio/flac"
        elif self.audio_path.suffix.lower() == ".mp3":
            self._mime = "audio/mpeg"

        bridge = self
        player_path = f"/{self.token}/player"
        audio_path_url = f"/{self.token}/audio"
        tick_path = f"/{self.token}/tick"
        html_bytes = local_player_html(self.audio_path.name, audio_path_url, tick_path).encode("utf-8")

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_GET(self):
                if self.path == player_path:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_bytes)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(html_bytes)
                    return

                if self.path == audio_path_url:
                    size = bridge.audio_path.stat().st_size
                    start, end = 0, size - 1
                    status = 200
                    range_hdr = self.headers.get("Range", "")
                    match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_hdr.strip())
                    if match:
                        start = int(match.group(1))
                        end = int(match.group(2)) if match.group(2) else size - 1
                        if start >= size or end < start:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{size}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        end = min(end, size - 1)
                        status = 206
                    length = end - start + 1
                    self.send_response(status)
                    self.send_header("Content-Type", bridge._mime)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(length))
                    if status == 206:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.end_headers()
                    try:
                        with bridge.audio_path.open("rb") as stream:
                            stream.seek(start)
                            remaining = length
                            while remaining > 0:
                                chunk = stream.read(min(65536, remaining))
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                remaining -= len(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    return

                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                if self.path != tick_path:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                content_len = int(self.headers.get("Content-Length", "0") or 0)
                if content_len > 8192:
                    self.send_response(413)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                raw = self.rfile.read(content_len)
                now = time.monotonic()
                try:
                    data = json.loads(raw)
                except ValueError:
                    data = {}
                with bridge._lock:
                    if data.get("ready"):
                        dur = data.get("duration")
                        bridge._state = MediaPosition(
                            seconds=float(data.get("currentTime", 0.0)),
                            length=float(dur) if isinstance(dur, (int, float)) and dur > 0 else None,
                            sampled=now,
                            playing=not bool(data.get("paused", True)),
                            rate=float(data.get("rate", 1.0)),
                            track_id="local-bridge",
                            seekable=True,
                        )
                    commands = bridge._commands
                    bridge._commands = []
                resp = json.dumps({"commands": commands}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(resp)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}{player_path}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def position(self) -> MediaPosition | None:
        with self._lock:
            return self._state

    def queue(self, command: dict) -> None:
        with self._lock:
            # Collapse redundant consecutive commands of the same op so fast loops never build a backlog.
            op = command.get("op")
            self._commands = [c for c in self._commands if c.get("op") != op]
            self._commands.append(command)


@dataclass(frozen=True)
class LocalAudioPlayer:
    browser: subprocess.Popen
    pulse_server: subprocess.Popen
    bridge: LocalAudioBridge
    supports_smooth_rate: bool = True

    @property
    def alive(self) -> bool:
        return self.browser.poll() is None and self.pulse_server.poll() is None

    def position(self) -> MediaPosition | None:
        return self.bridge.position()

    def seek(self, _position: MediaPosition, seconds: float) -> None:
        self.bridge.queue({"op": "seek", "time": max(0.0, float(seconds))})

    def playback(self, method: str) -> None:
        op = "play" if method == "Play" else "pause"
        self.bridge.queue({"op": op})

    def set_rate(self, rate: float) -> None:
        clamped = max(0.88, min(1.12, float(rate)))
        self.bridge.queue({"op": "rate", "rate": round(clamped, 4)})


def start_browser(stack: ExitStack, folder: Path, lane: str, sink: str, track: WatchTrack) -> BrowserPlayer | LocalAudioPlayer:
    sock = folder / f"{lane}.sock"
    address = f"unix:{sock}"
    config = folder / f"{lane}.conf"
    config.write_text(json.dumps(private_pulse_config(address, sink, lane)), encoding="utf-8")
    pulse = stack.enter_context(child(["/usr/bin/pipewire-pulse", "-c", str(config)]))
    for _ in range(30):
        if sock.is_socket() or pulse.poll() is not None:
            break
        time.sleep(0.10)
    if pulse.poll() is not None or not sock.is_socket():
        raise GuideError("guide.youtube-output-error")

    # If the browser cannot open its private Pulse server, the ALSA fallback
    # is silent. The ordinary browser instances and PipeWire server are separate.
    alsa_config = folder / f"{lane}.alsa.conf"
    alsa_config.write_text("pcm.!default { type null }\npcm.null { type null }\n", encoding="utf-8")

    launch_url = track.url
    extra_flags: list[str] = []
    bridge: LocalAudioBridge | None = None
    if lane == "Original":
        extra_flags.append("--autoplay-policy=no-user-gesture-required")
        if track.url.startswith("file://"):
            local_path = Path(unquote(urlsplit(track.url).path))
            if local_path.suffix.lower() in AUDIO_ONLY_FILES and local_path.is_file():
                bridge = LocalAudioBridge(local_path)
                stack.callback(bridge.close)
                launch_url = bridge.url
                extra_flags.append("--proxy-bypass-list=127.0.0.1;localhost")

    browser = stack.enter_context(child(
        ["/usr/bin/chromium", "--no-first-run", "--no-default-browser-check",
         "--disable-background-mode", "--alsa-output-device=null", *extra_flags,
         f"--user-data-dir={folder / lane}", f"--app={launch_url}"],
        env=dict(os.environ, PULSE_SERVER=address, PULSE_SINK=sink, ALSA_CONFIG_PATH=str(alsa_config)),
    ))
    if bridge is not None:
        return LocalAudioPlayer(browser, pulse, bridge)
    return BrowserPlayer(browser, pulse)
