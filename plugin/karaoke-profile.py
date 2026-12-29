"""CLI entry point for managing singer profiles and running local vocal analysis from Omarchy UI."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from karaoke_coach import analyze_recording_files
from karaoke_guide_audio import GuideError
from karaoke_mix import load_session
from karaoke_profiles import (
    create_profile,
    get_profile,
    list_profiles,
    load_active_profile,
    recommend_songs_for_profile,
    recompute_profile,
    save_active_profile,
)


def emit(**data) -> None:
    print(json.dumps(data, ensure_ascii=False), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("list")

    create_cmd = sub.add_parser("create")
    create_cmd.add_argument("name")

    select_cmd = sub.add_parser("select")
    select_cmd.add_argument("name")

    get_cmd = sub.add_parser("get")
    get_cmd.add_argument("--lang", choices=("all", "pt", "en"), default="all")
    get_cmd.add_argument("name")

    recomp_cmd = sub.add_parser("recompute")
    recomp_cmd.add_argument("name")

    analyze_cmd = sub.add_parser("analyze-session")
    analyze_cmd.add_argument("--latency-ms", type=int, default=None)
    analyze_cmd.add_argument("session", type=Path)

    args = parser.parse_args()
    try:
        if args.action == "list":
            emit(profiles=list_profiles(), active=load_active_profile())
        elif args.action == "create":
            prof = create_profile(args.name)
            active = save_active_profile(prof["name"])
            emit(profile=prof, active=active, profiles=list_profiles())
        elif args.action == "select":
            active = save_active_profile(args.name)
            emit(active=active)
        elif args.action == "get":
            prof = get_profile(args.name)
            if args.lang != "all":
                prof["offlineRecommendations"] = recommend_songs_for_profile(prof, lang=args.lang, limit=16)
            emit(profile=prof)
        elif args.action == "recompute":
            emit(profile=recompute_profile(args.name))
        elif args.action == "analyze-session":
            session_file = args.session.resolve()
            session = load_session(session_file)
            cached = session.get("analysis")
            lat = args.latency_ms if args.latency_ms is not None else int(session.get("detectedLatencyMs") or 55)
            if isinstance(cached, dict) and cached.get("ok") and cached.get("latencyMs") == lat:
                emit(analysis=cached)
                return 0
            guide_path = Path(session["vocalGuidePath"]) if session.get("vocalGuidePath") else None
            backing_path = Path(session["backingPath"]) if session.get("backingPath") else None
            result = analyze_recording_files(
                Path(session["voicePath"]),
                backing_path=backing_path if (backing_path and backing_path.is_file()) else None,
                vocal_guide_path=guide_path if (guide_path and guide_path.is_file()) else None,
                latency_ms=lat,
                original_start_sec=session.get("refinedOriginalStartSec")
                if session.get("refinedOriginalStartSec") is not None
                else session.get("originalStartSec"),
                sync_tempo_drift=bool(session.get("syncTempoDrift")),
                song_title=str(session.get("title") or "Karaokê"),
            )
            result["latencyMs"] = lat
            session["analysis"] = result
            try:
                session_file.write_text(json.dumps(session, indent=2, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
            emit(analysis=result)
    except (GuideError, ValueError, FileNotFoundError) as error:
        emit(error=str(error))
        return 1
    except Exception as error:
        print(f"karaoke-profile action={args.action} error={type(error).__name__}: {error}", file=sys.stderr)
        emit(error="guide.profile-error")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
