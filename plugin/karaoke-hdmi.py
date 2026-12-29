"""Toggle the Fifine return from Omarchy's audio panel."""

import argparse
import fcntl
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from karaoke_routes import ROUTES, SOURCE, ReturnRoute, audio_objects, pactl


def find_device(kind: str, name: str) -> dict | None:
    return next((device for device in audio_objects(kind) if device["name"] == name), None)


def active_modules(route: ReturnRoute) -> list[int]:
    # The JSON module listing omits the index needed by unload-module.
    modules = []
    for line in pactl("list", "short", "modules").splitlines():
        fields = line.split("\t")
        if len(fields) < 3:
            continue
        index, name, arguments = fields[:3]
        if name != "module-loopback":
            continue
        try:
            options = dict(item.split("=", 1) for item in shlex.split(arguments) if "=" in item)
        except ValueError:
            continue
        if (
            options.get("source") == SOURCE
            and options.get("sink") == route.sink
            and f"media.name={route.label}" in options.get("sink_input_properties", "").split()
        ):
            modules.append(int(index))
    return modules


def find_stream(
    kind: str, endpoint: str, device_index: int, module_index: int, label: str
) -> dict | None:
    return next(
        (
            stream for stream in audio_objects(kind)
            if stream[endpoint] == device_index
            and (
                stream.get("owner_module") == module_index
                or stream.get("properties", {}).get("media.name") == label
            )
        ),
        None,
    )


def select_application_output(sink: dict) -> None:
    node_id = str(sink.get("properties", {}).get("object.id", ""))
    if not node_id.isdecimal():
        raise RuntimeError("The selected output has no PipeWire node ID")
    # Use the audio panel's selector so already-playing applications follow.
    subprocess.run(
        ["omarchy", "audio", "output", "set", "default", node_id, sink["name"]],
        check=True,
        capture_output=True,
        timeout=15,
    )
    if pactl("get-default-sink") != sink["name"]:
        raise RuntimeError("The application audio output could not be selected")


def _sink_volume_percent(sink: dict) -> int | None:
    values: list[int] = []
    for channel in (sink.get("volume") or {}).values():
        if isinstance(channel, dict):
            pct = str(channel.get("value_percent") or "").strip().rstrip("%")
            if pct.isdecimal():
                values.append(int(pct))
    return max(values) if values else None


def start_return(route: ReturnRoute, sink: dict, source: dict) -> None:
    # Keep the output quiet until the new stream's initial volume is applied.
    restore_output = not sink["mute"]
    if restore_output:
        pactl("set-sink-mute", route.sink, "1")

    if route.min_sink_volume is not None:
        current_vol = _sink_volume_percent(sink)
        if current_vol is None or current_vol < route.min_sink_volume:
            pactl("set-sink-volume", route.sink, f"{route.min_sink_volume}%")

    module_index = None
    try:
        # Keep the stream's cycle short without a separate target-delay buffer.
        stream_properties = f"media.name={route.label} node.latency=256/48000"
        module_index = int(pactl(
            "load-module", "module-loopback", f"source={SOURCE}", f"sink={route.sink}",
            "latency_msec=0", "source_dont_move=true", "sink_dont_move=true",
            f'sink_input_properties="{stream_properties}"',
            f'source_output_properties="{stream_properties}"',
        ))
        for _ in range(15):
            playback = find_stream("sink-inputs", "sink", sink["index"], module_index, route.label)
            capture = find_stream("source-outputs", "source", source["index"], module_index, route.label)
            if playback is not None and capture is not None:
                pactl("set-sink-input-volume", str(playback["index"]), route.volume)
                pactl("set-sink-input-mute", str(playback["index"]), "0")
                if route.select_output:
                    select_application_output(sink)
                return
            time.sleep(0.1)
        raise RuntimeError("Timed out waiting for the microphone loopback streams")
    except (KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        try:
            rollback_modules = [module_index] if module_index is not None else active_modules(route)
            for index in rollback_modules:
                pactl("unload-module", str(index))
        except (OSError, ValueError, subprocess.SubprocessError):
            restore_output = False
            raise RuntimeError("Output muted because the incomplete return could not be stopped") from None
        raise
    finally:
        if restore_output:
            pactl("set-sink-mute", route.sink, "0")


def change_return(route: ReturnRoute, *, ensure_on: bool = False) -> str:
    modules = active_modules(route)
    if modules and not ensure_on:
        for module_index in modules:
            pactl("unload-module", str(module_index))
        return "off"

    sink = find_device("sinks", route.sink)
    if sink is None:
        return route.unavailable
    port = route.port or sink["active_port"]
    if route.require_port_available:
        if not any(
            candidate["name"] == port and candidate["availability"] == "available"
            for candidate in sink["ports"]
        ):
            return route.unavailable
    elif port and sink["ports"] and not any(
        candidate["name"] == port and candidate["availability"] != "not available"
        for candidate in sink["ports"]
    ):
        return route.unavailable

    source = find_device("sources", SOURCE)
    if source is None:
        return "no-mic"
    if source["mute"]:
        return "mic-muted"

    previous_port = sink["active_port"]
    try:
        if port != previous_port:
            pactl("set-sink-port", route.sink, port)
            sink = find_device("sinks", route.sink)
            if sink is None or sink["active_port"] != port:
                raise RuntimeError("The requested output port could not be selected")
        if not modules:
            start_return(route, sink, source)
        elif route.select_output and pactl("get-default-sink") != route.sink:
            select_application_output(sink)
    except (KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        if previous_port and port != previous_port and not active_modules(route):
            pactl("set-sink-port", route.sink, previous_port)
        raise
    return "on"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "toggle", "ensure-on"))
    parser.add_argument("--route", choices=ROUTES, default="hdmi")
    args = parser.parse_args()
    route = ROUTES[args.route]

    try:
        if args.action == "status":
            result = "on" if active_modules(route) else "off"
        else:
            lock_path = Path(os.environ["XDG_RUNTIME_DIR"]) / "omarchy-karaoke-hdmi.lock"
            with lock_path.open("a", encoding="utf-8") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                result = change_return(route, ensure_on=args.action == "ensure-on")
    except (KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(
            f"karaoke-return route={args.route} action={args.action} error_type={type(error).__name__}",
            file=sys.stderr,
        )
        return 1

    print(result)
    return 0 if result in ("on", "off") else 1


if __name__ == "__main__":
    sys.exit(main())
