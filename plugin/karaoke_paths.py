"""Dedicated folder layout, profile paths, and paired-stem discovery for the Omarchy karaoke plugin."""

import json
import os
import re
import subprocess
from pathlib import Path


def _xdg_user_dir(kind: str, fallback: str) -> Path:
    try:
        resolved = subprocess.check_output(
            ["/usr/bin/xdg-user-dir", kind],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        resolved = ""
    candidate = Path(resolved) if resolved else Path.home() / fallback
    return candidate if candidate != Path.home() else Path.home() / fallback


def karaoke_root() -> Path:
    override = os.environ.get("OMARCHY_KARAOKE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return _xdg_user_dir("MUSIC", "Music") / "Karaoke"


def originals_folder() -> Path:
    return karaoke_root() / "Originais"


def guides_folder() -> Path:
    return karaoke_root() / "Voz-guia"


def recordings_folder() -> Path:
    return karaoke_root() / "Gravacoes"


def profiles_root() -> Path:
    return karaoke_root() / "Perfis"


def sanitize_profile_name(raw: str) -> str:
    """Normalize a singer profile name so it is safe as a single directory component."""
    cleaned = re.sub(r"[^\w \-]", "", raw.strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-_")
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError("Invalid profile name")
    return cleaned[:40]


def profile_paths(name: str) -> dict[str, Path]:
    safe = sanitize_profile_name(name)
    root = profiles_root() / safe
    return {
        "root": root,
        "recordings": root / "Gravacoes",
        "voices": root / "Vozes",
        "analyses": root / "Analises",
        "file": root / "profile.json",
    }


def ensure_profile_folders(name: str) -> dict[str, Path]:
    paths = profile_paths(name)
    for key in ("root", "recordings", "voices", "analyses"):
        paths[key].mkdir(parents=True, exist_ok=True)
    return paths


def legacy_downloads_folder() -> Path:
    return _xdg_user_dir("DOWNLOAD", "Downloads")


def legacy_guides_folder() -> Path:
    return _xdg_user_dir("MUSIC", "Music") / "Voz-guia"


def ensure_karaoke_folders() -> dict[str, Path]:
    folders = {
        "root": karaoke_root(),
        "originals": originals_folder(),
        "guides": guides_folder(),
        "recordings": recordings_folder(),
        "profiles": profiles_root(),
    }
    for folder in folders.values():
        folder.mkdir(parents=True, exist_ok=True)
    return folders


def cache_folder() -> Path:
    folder = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "omarchy/voz-guia"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def migraphx_cache_folder() -> Path:
    folder = cache_folder() / "migraphx-cache"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def recordings_temp_folder() -> Path:
    folder = cache_folder() / "recordings"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def clips_cache_folder() -> Path:
    folder = cache_folder() / "clips"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def clean_title(name: str, *, fallback: str = "Áudio") -> str:
    return re.sub(r"[^\w .()–—-]", "_", name).strip(" .")[:88] or fallback


def probe_format_tags(path: Path) -> dict[str, str]:
    try:
        data = json.loads(subprocess.check_output(
            [
                "/usr/bin/ffprobe", "-v", "error", "-protocol_whitelist", "file",
                "-show_entries", "format_tags", "-of", "json", str(path.resolve()),
            ],
            stderr=subprocess.DEVNULL,
            timeout=10,
        ))
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    raw_tags = data.get("format", {}).get("tags") or {}
    return {str(k).lower(): str(v) for k, v in raw_tags.items() if isinstance(v, (str, int, float))}


def find_paired_instrumental(vocal_path: Path) -> Path | None:
    """Locate the sibling or tagged Instrumental FLAC generated alongside a Voz-guia FLAC."""
    resolved = vocal_path.resolve()
    if not resolved.is_file():
        return None
    tags = probe_format_tags(resolved)
    tagged = tags.get("voz_guia_instrumental", "").strip()
    if tagged:
        candidate = Path(tagged)
        if candidate.is_file():
            return candidate.resolve()
    match = re.match(r"^(.*?) - Voz-guia( \(\d+\))?$", resolved.stem)
    if match:
        base, suffix = match.group(1), match.group(2) or ""
        for cand_name in (f"{base} - Instrumental{suffix}.flac", f"{base} - Instrumental.flac"):
            candidate = resolved.with_name(cand_name)
            if candidate.is_file():
                return candidate.resolve()
    return None
