"""CLI entry point for automatic audio synchronization between karaoke and original/guide tracks."""

import argparse
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

from karaoke_guide_audio import GuideError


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


def cancel(_signum, _frame) -> None:
    raise SystemExit(130)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backing", required=True)
    parser.add_argument("--original", required=True)
    parser.add_argument("--backing-file", action="store_true")
    parser.add_argument("--original-file", action="store_true")
    parser.add_argument("--cache-dir", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, cancel)

    try:
        separator_environment()
        from karaoke_sync import align_tracks, sync_cache_folder

        result = align_tracks(
            args.backing,
            args.original,
            backing_file=args.backing_file,
            original_file=args.original_file,
            on_stage=lambda stage: emit(stage=stage),
            cache_dir=args.cache_dir,
        )
        map_path = ""
        if result.sync_map:
            cache = args.cache_dir or sync_cache_folder()
            cache.mkdir(mode=0o700, parents=True, exist_ok=True)
            map_file = cache / f"map-{os.getpid()}.json"
            map_file.write_text(
                json.dumps({"baseOffset": result.offset, "points": [list(p) for p in result.sync_map]}),
                encoding="utf-8",
            )
            map_path = str(map_file)
            # Prune stale sync maps so cache stays compact.
            stale = sorted(cache.glob("map-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in stale[12:]:
                try:
                    old.unlink()
                except OSError:
                    pass
        emit(
            backingCue=result.backing_cue,
            originalCue=result.original_cue,
            offset=result.offset,
            backingDuration=result.backing_duration,
            originalDuration=result.original_duration,
            confidence=result.confidence,
            zscore=result.zscore,
            transposed=result.transposed,
            tempoDrift=result.tempo_drift,
            driftSeconds=result.drift_seconds,
            usedSource=result.used_source,
            syncMapPath=map_path,
        )
    except GuideError as error:
        emit(error=str(error))
        return 1
    except (ImportError, KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"karaoke-sync error={type(error).__name__}", file=sys.stderr)
        emit(error="guide.prepare-runtime" if isinstance(error, ImportError) else "guide.sync-error")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
