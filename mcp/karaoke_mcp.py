#!/usr/bin/env python3
"""Stdio MCP (JSON-RPC 2.0) server exposing karaoke singer profiles, DSP vocal analysis, listening clips, and feedback persistence."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _bootstrap_plugin_imports() -> None:
    candidates: list[Path] = []
    env_dir = os.environ.get("KARAOKE_PLUGIN_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    here = Path(__file__).resolve().parent
    candidates.append(here.parent / "plugin")
    candidates.append(Path.home() / ".config/omarchy/plugins/lucasmotareis.audio")
    for folder in reversed(candidates):
        if folder.is_dir() and str(folder) not in sys.path:
            sys.path.insert(0, str(folder))


_bootstrap_plugin_imports()

from karaoke_coach import analyze_recording_files, create_listen_clips  # noqa: E402
from karaoke_paths import (  # noqa: E402
    clean_title,
    profile_paths,
    recordings_temp_folder,
    sanitize_profile_name,
)
from karaoke_profiles import (  # noqa: E402
    create_profile,
    get_profile,
    list_profiles,
    recommend_songs_for_profile,
    recompute_profile,
    record_session_to_profile,
    save_ai_feedback,
)


SERVER_INFO = {"name": "karaoke-coach", "version": "1.0.0"}
SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")


TOOLS = [
    {
        "name": "list_profiles",
        "description": "List all karaoke singer profiles (e.g. Lucas, Esther, Kamilla) with song counts, vocal types, ranges, and average scores.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "create_profile",
        "description": "Create a new singer profile folder under ~/Music/Karaoke/Perfis/<Name>/.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Singer name (e.g. Lucas, Esther, Kamilla)."},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_profile",
        "description": "Get the full cumulative vocal profile (voice type, range, sweet spot, history, offline recommendations, and saved AI feedback).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Singer profile name."},
                "lang": {
                    "type": "string",
                    "enum": ["all", "pt", "en"],
                    "description": "Optional language filter for offline song recommendations.",
                },
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_recordings",
        "description": "List saved recordings/analyses for a singer profile and optionally recent unsaved sessions from the recording cache.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {"type": "string", "description": "Optional singer profile name."},
                "include_cache": {"type": "boolean", "description": "Include recent unsaved recordings from cache (default true)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "analyze_recording",
        "description": "Run or retrieve detailed DSP vocal analysis (pitch score vs Voz-guia, range, sweet spot, register breakdown, timbre, best/focus timestamps) for a profile's recording or a cached session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {"type": "string", "description": "Singer profile name."},
                "recording_id": {"type": "string", "description": "Recording ID inside the profile (omit to analyze the latest saved recording)."},
                "session_path": {"type": "string", "description": "Optional path to an unsaved session.json in cache (can also import it into profile if save_to_profile=true)."},
                "save_to_profile": {"type": "boolean", "description": "When analyzing an unsaved session_path with a profile name, persist voice + analysis into that profile."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "prepare_listen_clips",
        "description": "Export 1-2 clean 45-second MP3 vocal clips (verse + climax) into ~/.cache/omarchy/voz-guia/clips/ so the agent can listen directly to the singer's voice with read_file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {"type": "string", "description": "Singer profile name."},
                "recording_id": {"type": "string", "description": "Recording ID inside the profile (omit for latest)."},
                "session_path": {"type": "string", "description": "Optional path to an unsaved cache session.json."},
                "clip_seconds": {"type": "integer", "description": "Length of each clip in seconds (15 to 60, default 45)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "save_feedback",
        "description": "Save qualitative AI vocal-coaching feedback and custom song recommendations into the singer's profile.json so it appears in the Omarchy Vocal Profile window.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {"type": "string", "description": "Singer profile name."},
                "summary": {"type": "string", "description": "Concise overall feedback about how the singer sounds and performs."},
                "voice_type_note": {"type": "string", "description": "Nuanced vocal classification note (e.g. lyrical baritone, warm mezzo-soprano, passaggio notes)."},
                "strengths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Key vocal strengths observed.",
                },
                "tips": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Actionable singing or microphone technique tips.",
                },
                "recommended_songs": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "artist": {"type": "string"},
                            "reason": {"type": "string"},
                        },
                        "required": ["title", "artist"],
                    },
                    "description": "Tailored song recommendations matching the singer's range and timbre.",
                },
                "recording_id": {"type": "string", "description": "Optional recording ID this feedback focused on."},
            },
            "required": ["profile", "summary"],
            "additionalProperties": False,
        },
    },
]


def _resolve_profile_recording(profile_name: str, recording_id: str = "") -> tuple[Path, dict]:
    safe = sanitize_profile_name(profile_name)
    paths = profile_paths(safe)
    analyses_dir = paths["analyses"]
    if not analyses_dir.is_dir():
        raise FileNotFoundError(f"No recordings found for profile '{safe}'")

    if recording_id.strip():
        target = analyses_dir / f"{recording_id.strip()}.json"
        if not target.is_file():
            raise FileNotFoundError(f"Recording '{recording_id}' not found in profile '{safe}'")
    else:
        files = sorted(analyses_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not files:
            raise FileNotFoundError(f"No recordings found for profile '{safe}'")
        target = files[0]

    data = json.loads(target.read_text(encoding="utf-8"))
    return target, data


def _handle_list_recordings(args: dict) -> dict:
    profile = str(args.get("profile") or "").strip()
    include_cache = bool(args.get("include_cache", True))
    out: dict[str, object] = {}

    if profile:
        safe = sanitize_profile_name(profile)
        paths = profile_paths(safe)
        saved: list[dict] = []
        if paths["analyses"].is_dir():
            for afile in sorted(paths["analyses"].glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    rec = json.loads(afile.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                saved.append({
                    "id": rec.get("id") or afile.stem,
                    "createdAt": rec.get("createdAt") or "",
                    "songTitle": rec.get("songTitle") or "",
                    "score": rec.get("score"),
                    "scoreMode": rec.get("scoreMode"),
                    "lowestNote": rec.get("lowestNote"),
                    "highestNote": rec.get("highestNote"),
                    "hasVoiceFlac": bool(rec.get("voiceFlacPath") and Path(rec["voiceFlacPath"]).is_file()),
                })
        out["profile"] = safe
        out["savedRecordings"] = saved
        if paths["file"].is_file():
            try:
                pdata = json.loads(paths["file"].read_text(encoding="utf-8"))
                vt = pdata.get("vocalTest")
                if isinstance(vt, dict) and vt.get("ok"):
                    out["vocalTest"] = {
                        "createdAt": vt.get("createdAt") or "",
                        "lowestNote": vt.get("lowestNote") or "",
                        "highestNote": vt.get("highestNote") or "",
                        "medianNote": vt.get("medianNote") or "",
                        "voiceType": vt.get("voiceType"),
                        "hasVoiceFlac": bool(vt.get("voiceFlacPath") and Path(vt["voiceFlacPath"]).is_file()),
                    }
            except (OSError, ValueError):
                pass

    if include_cache:
        cached: list[dict] = []
        temp_root = recordings_temp_folder()
        if temp_root.is_dir():
            for sfile in sorted(temp_root.glob("rec-*/session.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    sess = json.loads(sfile.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                cached.append({
                    "sessionPath": str(sfile),
                    "createdAt": sess.get("createdAt") or "",
                    "title": sess.get("title") or "",
                    "profileName": sess.get("profileName") or "",
                    "duration": sess.get("duration"),
                    "micSilent": sess.get("micSilent"),
                })
        out["cachedSessions"] = cached
    return out


def _handle_analyze_recording(args: dict) -> dict:
    session_path_str = str(args.get("session_path") or "").strip()
    profile = str(args.get("profile") or "").strip()
    recording_id = str(args.get("recording_id") or "").strip()
    save_to_prof = bool(args.get("save_to_profile", False))

    if session_path_str:
        sfile = Path(session_path_str).expanduser().resolve()
        if not sfile.is_file():
            raise FileNotFoundError(f"Session file not found: {sfile}")
        sess = json.loads(sfile.read_text(encoding="utf-8"))
        backing = Path(sess["backingPath"]) if sess.get("backingPath") else None
        guide = Path(sess["vocalGuidePath"]) if sess.get("vocalGuidePath") else None
        analysis = analyze_recording_files(
            Path(sess["voicePath"]),
            backing_path=backing if (backing and backing.is_file()) else None,
            vocal_guide_path=guide if (guide and guide.is_file()) else None,
            latency_ms=int(sess.get("detectedLatencyMs") or 55),
            original_start_sec=sess.get("refinedOriginalStartSec")
            if sess.get("refinedOriginalStartSec") is not None
            else sess.get("originalStartSec"),
            sync_tempo_drift=bool(sess.get("syncTempoDrift")),
            song_title=str(sess.get("title") or "Karaokê"),
        )
        if save_to_prof and profile:
            saved_rec, updated_prof = record_session_to_profile(profile, sess, analysis=analysis)
            return {"analysis": saved_rec, "profile": updated_prof}
        return {"analysis": analysis, "sessionPath": str(sfile)}

    if not profile:
        raise ValueError("Provide either 'profile' or 'session_path'")

    try:
        afile, data = _resolve_profile_recording(profile, recording_id)
    except FileNotFoundError:
        prof = get_profile(profile)
        if not recording_id and isinstance(prof.get("vocalTest"), dict) and prof["vocalTest"].get("ok"):
            return {"vocalTest": prof["vocalTest"], "profile": prof}
        raise
    voice_flac = Path(data.get("voiceFlacPath") or "")
    if not data.get("ok") and voice_flac.is_file():
        guide = Path(data["vocalGuidePath"]) if data.get("vocalGuidePath") else None
        recomputed = analyze_recording_files(
            voice_flac,
            vocal_guide_path=guide if (guide and guide.is_file()) else None,
            latency_ms=int(data.get("detectedLatencyMs") or 55),
            song_title=str(data.get("songTitle") or "Karaokê"),
        )
        data.update(recomputed)
        afile.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        recompute_profile(profile)
    return {"analysis": data}


def _handle_prepare_listen_clips(args: dict) -> dict:
    session_path_str = str(args.get("session_path") or "").strip()
    profile = str(args.get("profile") or "").strip()
    recording_id = str(args.get("recording_id") or "").strip()
    clip_seconds = max(15, min(60, int(args.get("clip_seconds") or 45)))

    if session_path_str:
        sfile = Path(session_path_str).expanduser().resolve()
        if not sfile.is_file():
            raise FileNotFoundError(f"Session file not found: {sfile}")
        sess = json.loads(sfile.read_text(encoding="utf-8"))
        voice_path = Path(sess["voicePath"])
        slug = clean_title(f"cache-{sfile.parent.name}", fallback="clip")[:48]
        title = str(sess.get("title") or "Karaokê")
    else:
        if not profile:
            raise ValueError("Provide either 'profile' or 'session_path'")
        use_vocal_test = recording_id.lower() in ("vocal-test", "teste-vocal", "baseline")
        if not use_vocal_test:
            try:
                _, data = _resolve_profile_recording(profile, recording_id)
                voice_path = Path(data.get("voiceFlacPath") or "")
                if not voice_path.is_file():
                    raise FileNotFoundError("Clean voice FLAC is not available for this recording")
                slug = clean_title(f"{profile}-{data.get('id') or 'latest'}", fallback="clip")[:48]
                title = str(data.get("songTitle") or "Karaokê")
            except FileNotFoundError:
                if recording_id:
                    raise
                use_vocal_test = True
        if use_vocal_test:
            prof = get_profile(profile)
            vt = prof.get("vocalTest")
            if not isinstance(vt, dict) or not vt.get("voiceFlacPath") or not Path(vt["voiceFlacPath"]).is_file():
                raise FileNotFoundError(f"No recordings or vocal test audio found for profile '{profile}'")
            voice_path = Path(vt["voiceFlacPath"])
            slug = clean_title(f"{profile}-vocal-test", fallback="clip")[:48]
            title = "Teste vocal"

    clips = create_listen_clips(voice_path, slug=slug, clip_seconds=clip_seconds)
    return {"songTitle": title, "clips": clips}


def dispatch_tool(name: str, arguments: dict) -> dict:
    if name == "list_profiles":
        return {"profiles": list_profiles()}
    if name == "create_profile":
        return {"profile": create_profile(str(arguments["name"]))}
    if name == "get_profile":
        prof = get_profile(str(arguments["name"]))
        lang = str(arguments.get("lang") or "all")
        if lang in ("pt", "en"):
            prof["offlineRecommendations"] = recommend_songs_for_profile(prof, lang=lang, limit=16)
        return {"profile": prof}
    if name == "list_recordings":
        return _handle_list_recordings(arguments)
    if name == "analyze_recording":
        return _handle_analyze_recording(arguments)
    if name == "prepare_listen_clips":
        return _handle_prepare_listen_clips(arguments)
    if name == "save_feedback":
        prof = save_ai_feedback(
            str(arguments["profile"]),
            summary=str(arguments["summary"]),
            voice_type_note=str(arguments.get("voice_type_note") or ""),
            strengths=arguments.get("strengths") or [],
            tips=arguments.get("tips") or [],
            recommended_songs=arguments.get("recommended_songs") or [],
            recording_id=str(arguments.get("recording_id") or ""),
        )
        return {"saved": True, "profile": prof["name"], "aiFeedback": prof["aiFeedback"]}
    raise KeyError(f"Unknown tool: {name}")


def _send(message: dict) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_request(request: dict) -> dict | None:
    req_id = request.get("id")
    method = request.get("method")
    params = request.get("params") or {}

    if method == "notifications/initialized" or (isinstance(method, str) and method.startswith("notifications/")):
        return None

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or "")
        version = client_ver if client_ver in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") or {}
        try:
            payload = dispatch_tool(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except Exception as error:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"{type(error).__name__}: {error}"}],
                    "isError": True,
                },
            }

    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            message = json.loads(text)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        response = handle_request(message)
        if response is not None:
            _send(response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
