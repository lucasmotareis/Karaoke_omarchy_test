"""Singer profile store, cumulative vocal aggregation, offline song ranking, and AI feedback persistence."""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime
from pathlib import Path

import numpy as np

from karaoke_coach import (
    analyze_recording_files,
    classify_voice_type,
    midi_to_hz,
    midi_to_name,
    name_to_midi,
)
from karaoke_paths import (
    clean_title,
    ensure_profile_folders,
    profile_paths,
    profiles_root,
    sanitize_profile_name,
)


CATALOG_PATH = Path(__file__).resolve().with_name("karaoke_catalog.json")


def active_profile_config_path() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home / "omarchy/voz-guia-profile.json"


def load_active_profile() -> str:
    try:
        data = json.loads(active_profile_config_path().read_text(encoding="utf-8"))
        raw = str(data.get("activeProfile") or "").strip()
        if raw:
            safe = sanitize_profile_name(raw)
            if profile_paths(safe)["root"].is_dir():
                return safe
    except (OSError, ValueError, TypeError):
        pass
    existing = list_profiles()
    return existing[0]["name"] if existing else ""


def save_active_profile(name: str) -> str:
    safe = sanitize_profile_name(name) if name.strip() else ""
    path = active_profile_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"activeProfile": safe}, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return safe


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _empty_profile(name: str) -> dict:
    return {
        "version": 1,
        "name": name,
        "createdAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "updatedAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "songsCount": 0,
        "averageScore": None,
        "rangeSource": "none",
        "lowestMidi": None,
        "lowestNote": "",
        "highestMidi": None,
        "highestNote": "",
        "comfortLowMidi": None,
        "comfortLowNote": "",
        "comfortHighMidi": None,
        "comfortHighNote": "",
        "medianMidi": None,
        "medianNote": "",
        "medianHz": None,
        "voiceType": None,
        "timbre": {},
        "vocalTest": None,
        "history": [],
        "offlineRecommendations": [],
        "aiFeedback": None,
    }


def create_profile(name: str) -> dict:
    safe = sanitize_profile_name(name)
    paths = ensure_profile_folders(safe)
    if paths["file"].is_file():
        return get_profile(safe)
    profile = _empty_profile(safe)
    _write_json(paths["file"], profile)
    return profile


def list_profiles() -> list[dict]:
    root = profiles_root()
    if not root.is_dir():
        return []
    items: list[dict] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        pfile = entry / "profile.json"
        if pfile.is_file():
            try:
                data = json.loads(pfile.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = _empty_profile(entry.name)
        else:
            data = _empty_profile(entry.name)
        items.append({
            "name": entry.name,
            "songsCount": int(data.get("songsCount") or 0),
            "averageScore": data.get("averageScore"),
            "rangeSource": data.get("rangeSource") or ("songs" if data.get("songsCount") else ("vocal_test" if data.get("vocalTest") else "none")),
            "hasVocalTest": bool(data.get("vocalTest")),
            "voiceType": data.get("voiceType"),
            "lowestNote": data.get("lowestNote") or "",
            "highestNote": data.get("highestNote") or "",
            "comfortLowNote": data.get("comfortLowNote") or "",
            "comfortHighNote": data.get("comfortHighNote") or "",
            "hasAiFeedback": bool(data.get("aiFeedback")),
        })
    return items


def load_catalog() -> list[dict]:
    if not CATALOG_PATH.is_file():
        return []
    try:
        items = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        return items if isinstance(items, list) else []
    except (OSError, ValueError):
        return []


def _fit_score_for_shift(
    s_min: int,
    s_max: int,
    s_clow: int,
    s_chigh: int,
    u_min: int,
    u_max: int,
    u_clow: float,
    u_chigh: float,
    u_med: float,
    shift: int,
) -> float:
    lo = s_min + shift
    hi = s_max + shift
    clo = s_clow + shift
    chi = s_chigh + shift

    # A single recorded song rarely hits a singer's true floor/ceiling; allow realistic headroom
    # around the observed range while still anchoring strongly to the singer's median and sweet spot.
    obs_span = max(0, u_max - u_min)
    pad_low = max(2.0, (18.0 - obs_span) * 0.55) if obs_span < 18 else 2.0
    pad_high = max(1.5, (18.0 - obs_span) * 0.30) if obs_span < 18 else 1.5
    eff_min = u_min - pad_low
    eff_max = u_max + pad_high
    eff_clow = u_clow - min(3.0, pad_low * 0.5)
    eff_chigh = u_chigh + min(2.0, pad_high * 0.5)

    comfort_over = max(0.0, eff_clow - clo) + max(0.0, chi - eff_chigh)
    extreme_over = max(0.0, eff_min - lo) + max(0.0, hi - eff_max)
    center_dist = abs(((clo + chi) * 0.5) - u_med)

    score = 100.0 - 4.5 * comfort_over - 2.5 * extreme_over - 3.0 * center_dist
    return max(0.0, min(100.0, score))


def recommend_songs_for_profile(profile: dict, *, lang: str = "all", limit: int = 12) -> list[dict]:
    if (
        profile.get("medianMidi") is None
        or profile.get("lowestMidi") is None
        or profile.get("highestMidi") is None
    ):
        return []
    u_min = int(profile["lowestMidi"])
    u_max = int(profile["highestMidi"])
    u_clow = float(profile["comfortLowMidi"])
    u_chigh = float(profile["comfortHighMidi"])
    u_med = float(profile["medianMidi"])

    timbre = profile.get("timbre") or {}
    user_warm = float(timbre.get("h1MinusH2Db", 0.0)) <= -0.8
    user_bright = float(timbre.get("spectralCentroidHz", 1400.0)) >= 1650.0

    sung_titles = {str(h.get("songTitle") or "").lower() for h in (profile.get("history") or [])}
    ranked: list[dict] = []

    for song in load_catalog():
        if lang != "all" and song.get("lang") != lang:
            continue
        try:
            s_min = name_to_midi(song["min"])
            s_max = name_to_midi(song["max"])
            s_clow = name_to_midi(song["comfortLow"])
            s_chigh = name_to_midi(song["comfortHigh"])
        except (KeyError, ValueError):
            continue

        orig_score = _fit_score_for_shift(s_min, s_max, s_clow, s_chigh, u_min, u_max, u_clow, u_chigh, u_med, 0)
        best_shift = 0
        best_score = orig_score
        if orig_score < 82.0:
            for sh in (-2, -1, 1, 2, -3, 3):
                sc = _fit_score_for_shift(s_min, s_max, s_clow, s_chigh, u_min, u_max, u_clow, u_chigh, u_med, sh)
                # Prefer original key unless transposing improves fit meaningfully.
                if sc > best_score + 8.0:
                    best_score = sc
                    best_shift = sh

        timbre_bonus = 0.0
        if song.get("timbre") == "warm" and user_warm:
            timbre_bonus = 3.5
        elif song.get("timbre") == "bright" and user_bright:
            timbre_bonus = 3.5

        already_sung = song["title"].lower() in sung_titles
        final_score = round(min(99.0, best_score + timbre_bonus - (4.0 if already_sung else 0.0)), 1)
        if final_score < 45.0:
            continue

        ranked.append({
            "title": song["title"],
            "artist": song["artist"],
            "lang": song["lang"],
            "genre": song["genre"],
            "range": f"{song['min']}–{song['max']}",
            "matchPct": int(round(final_score)),
            "transposeSemitones": best_shift,
        })

    ranked.sort(key=lambda item: (item["matchPct"], item["transposeSemitones"] == 0), reverse=True)
    return ranked[:limit]


def recompute_profile(name: str) -> dict:
    safe = sanitize_profile_name(name)
    paths = ensure_profile_folders(safe)

    existing: dict = {}
    if paths["file"].is_file():
        try:
            existing = json.loads(paths["file"].read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}

    analyses: list[dict] = []
    for afile in sorted(paths["analyses"].glob("*.json")):
        try:
            rec = json.loads(afile.read_text(encoding="utf-8"))
            if isinstance(rec, dict) and rec.get("ok"):
                analyses.append(rec)
        except (OSError, ValueError):
            continue

    raw_test = existing.get("vocalTest")
    vocal_test = raw_test if isinstance(raw_test, dict) and raw_test.get("ok") else None

    if not analyses:
        profile = _empty_profile(safe)
        profile["createdAt"] = existing.get("createdAt") or profile["createdAt"]
        profile["aiFeedback"] = existing.get("aiFeedback")
        if vocal_test is not None:
            profile.update({
                "rangeSource": "vocal_test",
                "lowestMidi": int(vocal_test["lowestMidi"]),
                "lowestNote": str(vocal_test["lowestNote"]),
                "highestMidi": int(vocal_test["highestMidi"]),
                "highestNote": str(vocal_test["highestNote"]),
                "comfortLowMidi": float(vocal_test["comfortLowMidi"]),
                "comfortLowNote": str(vocal_test["comfortLowNote"]),
                "comfortHighMidi": float(vocal_test["comfortHighMidi"]),
                "comfortHighNote": str(vocal_test["comfortHighNote"]),
                "medianMidi": float(vocal_test["medianMidi"]),
                "medianNote": str(vocal_test["medianNote"]),
                "medianHz": float(vocal_test["medianHz"]),
                "voiceType": vocal_test.get("voiceType"),
                "timbre": vocal_test.get("timbre") or {},
                "vocalTest": vocal_test,
            })
            profile["offlineRecommendations"] = recommend_songs_for_profile(profile, lang="all", limit=16)
        _write_json(paths["file"], profile)
        return profile

    merged_dur: dict[int, float] = {}
    scores: list[float] = []
    centroids: list[float] = []
    h1h2s: list[float] = []
    history: list[dict] = []

    for rec in sorted(analyses, key=lambda r: str(r.get("createdAt") or ""), reverse=True):
        for k, v in (rec.get("durationByMidi") or {}).items():
            try:
                m = int(k)
                merged_dur[m] = merged_dur.get(m, 0.0) + float(v)
            except (ValueError, TypeError):
                continue
        if isinstance(rec.get("score"), (int, float)):
            scores.append(float(rec["score"]))
        t = rec.get("timbre") or {}
        if isinstance(t.get("spectralCentroidHz"), (int, float)) and t["spectralCentroidHz"] > 0:
            centroids.append(float(t["spectralCentroidHz"]))
        if isinstance(t.get("h1MinusH2Db"), (int, float)):
            h1h2s.append(float(t["h1MinusH2Db"]))

        history.append({
            "id": rec.get("id") or "",
            "createdAt": rec.get("createdAt") or "",
            "songTitle": rec.get("songTitle") or "Karaokê",
            "score": rec.get("score"),
            "scoreMode": rec.get("scoreMode") or "chromatic",
            "lowestNote": rec.get("lowestNote") or "",
            "highestNote": rec.get("highestNote") or "",
            "medianNote": rec.get("medianNote") or "",
            "mp3Path": rec.get("mp3Path") or "",
            "voiceFlacPath": rec.get("voiceFlacPath") or "",
        })

    # Weighted percentiles across all sustained sung notes
    midis_sorted = sorted(merged_dur.keys())
    weights = np.array([merged_dur[m] for m in midis_sorted], dtype=np.float64)
    cdf = np.cumsum(weights) / max(float(np.sum(weights)), 1e-9)

    def w_pct(q: float) -> float:
        idx = int(np.searchsorted(cdf, q))
        return float(midis_sorted[min(idx, len(midis_sorted) - 1)])

    p10 = w_pct(0.10)
    p50 = w_pct(0.50)
    p90 = w_pct(0.90)

    min_dur = 0.30 if len(analyses) >= 2 else 0.22
    verified = [m for m in midis_sorted if merged_dur[m] >= min_dur and (p10 - 7.0) <= m <= (p90 + 7.0)]
    if not verified:
        verified = midis_sorted
    low_midi = verified[0]
    high_midi = verified[-1]
    range_source = "songs"
    if vocal_test is not None and len(analyses) == 1:
        vt_lo = int(vocal_test["lowestMidi"])
        vt_hi = int(vocal_test["highestMidi"])
        if vt_lo >= int(round(p10 - 12.0)):
            low_midi = min(low_midi, vt_lo)
        if vt_hi <= int(round(p90 + 12.0)):
            high_midi = max(high_midi, vt_hi)
        range_source = "songs+vocal_test"

    avg_centroid = round(float(np.median(centroids)), 1) if centroids else 1400.0
    avg_h1h2 = round(float(np.median(h1h2s)), 1) if h1h2s else 0.0
    voice_type = classify_voice_type(
        p50, low_midi, high_midi,
        spectral_centroid_hz=avg_centroid,
        songs_count=len(analyses),
    )

    profile = {
        "version": 1,
        "name": safe,
        "createdAt": existing.get("createdAt") or datetime.now().strftime("%Y-%m-%d %H:%M"),
        "updatedAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "songsCount": len(analyses),
        "averageScore": round(float(np.mean(scores)), 1) if scores else None,
        "rangeSource": range_source,
        "lowestMidi": low_midi,
        "lowestNote": midi_to_name(low_midi),
        "highestMidi": high_midi,
        "highestNote": midi_to_name(high_midi),
        "comfortLowMidi": round(p10, 1),
        "comfortLowNote": midi_to_name(int(round(p10))),
        "comfortHighMidi": round(p90, 1),
        "comfortHighNote": midi_to_name(int(round(p90))),
        "medianMidi": round(p50, 1),
        "medianNote": midi_to_name(int(round(p50))),
        "medianHz": round(midi_to_hz(p50), 1),
        "voiceType": voice_type,
        "timbre": {
            "spectralCentroidHz": avg_centroid,
            "h1MinusH2Db": avg_h1h2,
        },
        "vocalTest": vocal_test,
        "history": history[:40],
        "offlineRecommendations": [],
        "aiFeedback": existing.get("aiFeedback"),
    }
    profile["offlineRecommendations"] = recommend_songs_for_profile(profile, lang="all", limit=16)
    _write_json(paths["file"], profile)
    return profile


def get_profile(name: str) -> dict:
    safe = sanitize_profile_name(name)
    paths = profile_paths(safe)
    if not paths["file"].is_file():
        if paths["root"].is_dir():
            return recompute_profile(safe)
        raise FileNotFoundError(f"Profile not found: {safe}")
    data = json.loads(paths["file"].read_text(encoding="utf-8"))
    if data.get("medianMidi") is not None and not data.get("offlineRecommendations"):
        data["offlineRecommendations"] = recommend_songs_for_profile(data, lang="all", limit=16)
    return data


def save_vocal_test_to_profile(
    profile_name: str,
    test_result: dict,
    *,
    audio_samples=None,
    audio_sr: int = 16000,
    flac_writer=None,
) -> tuple[dict, dict]:
    """Persist a 3-step guided vocal baseline test into profile.json (and optional voice FLAC)."""
    safe = sanitize_profile_name(profile_name)
    paths = ensure_profile_folders(safe)
    existing = get_profile(safe) if paths["file"].is_file() else _empty_profile(safe)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    voice_flac_path = ""
    if audio_samples is not None and flac_writer is not None:
        dest = paths["voices"] / f"{stamp}-teste-vocal-voice.flac"
        if flac_writer(audio_samples, dest, audio_sr):
            voice_flac_path = str(dest.resolve())

    saved_test = dict(test_result)
    saved_test["ok"] = True
    saved_test["createdAt"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    if voice_flac_path:
        saved_test["voiceFlacPath"] = voice_flac_path

    existing["vocalTest"] = saved_test
    _write_json(paths["file"], existing)
    updated_profile = recompute_profile(safe)
    return saved_test, updated_profile


def record_session_to_profile(
    profile_name: str,
    session: dict,
    *,
    mp3_path: Path | None = None,
    analysis: dict | None = None,
) -> tuple[dict, dict]:
    """Save clean voice.flac and full DSP analysis under Perfis/<Nome>/ and update profile.json."""
    safe = sanitize_profile_name(profile_name)
    paths = ensure_profile_folders(safe)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    title = clean_title(str(session.get("title") or "Karaokê"), fallback="Karaokê")
    slug = clean_title(f"{stamp}-{title}", fallback=stamp)[:64]

    voice_src = Path(session.get("voicePath") or "")
    saved_voice = paths["voices"] / f"{slug}-voice.flac"
    if voice_src.is_file():
        shutil.copy2(voice_src, saved_voice)

    backing_src = Path(session.get("backingPath") or "")
    guide_src = Path(session.get("vocalGuidePath") or "") if session.get("vocalGuidePath") else None

    if analysis is None:
        analysis = analyze_recording_files(
            saved_voice if saved_voice.is_file() else voice_src,
            backing_path=backing_src if backing_src.is_file() else None,
            vocal_guide_path=guide_src if (guide_src and guide_src.is_file()) else None,
            latency_ms=int(session.get("detectedLatencyMs") or 55),
            original_start_sec=session.get("refinedOriginalStartSec")
            if session.get("refinedOriginalStartSec") is not None
            else session.get("originalStartSec"),
            sync_tempo_drift=bool(session.get("syncTempoDrift")),
            song_title=title,
        )

    enriched = dict(analysis)
    enriched["id"] = slug
    enriched["profile"] = safe
    enriched["createdAt"] = str(session.get("createdAt") or datetime.now().strftime("%Y-%m-%d %H-%M"))
    enriched["mp3Path"] = str(mp3_path.resolve()) if (mp3_path and mp3_path.is_file()) else ""
    enriched["voiceFlacPath"] = str(saved_voice.resolve()) if saved_voice.is_file() else ""
    enriched["vocalGuidePath"] = str(guide_src.resolve()) if (guide_src and guide_src.is_file()) else ""
    enriched["detectedLatencyMs"] = int(session.get("detectedLatencyMs") or 55)

    _write_json(paths["analyses"] / f"{slug}.json", enriched)
    updated_profile = recompute_profile(safe)
    return enriched, updated_profile


def save_ai_feedback(
    profile_name: str,
    *,
    summary: str,
    voice_type_note: str = "",
    strengths: list[str] | None = None,
    tips: list[str] | None = None,
    recommended_songs: list[dict] | None = None,
    recording_id: str = "",
) -> dict:
    """Persist qualitative AI coaching feedback into profile.json for display inside Omarchy."""
    safe = sanitize_profile_name(profile_name)
    paths = ensure_profile_folders(safe)
    profile = get_profile(safe) if paths["file"].is_file() else _empty_profile(safe)
    profile["aiFeedback"] = {
        "updatedAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "recordingId": recording_id,
        "basedOnSongs": int(profile.get("songsCount") or 0),
        "summary": summary.strip(),
        "voiceTypeNote": voice_type_note.strip(),
        "strengths": [str(s).strip() for s in (strengths or []) if str(s).strip()][:8],
        "tips": [str(t).strip() for t in (tips or []) if str(t).strip()][:8],
        "recommendedSongs": [
            {
                "title": str(item.get("title") or "").strip(),
                "artist": str(item.get("artist") or "").strip(),
                "reason": str(item.get("reason") or "").strip(),
            }
            for item in (recommended_songs or [])
            if isinstance(item, dict) and str(item.get("title") or "").strip()
        ][:20],
    }
    _write_json(paths["file"], profile)
    return profile
