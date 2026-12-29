"""Automated tests for Karaoke paths, MDX dual-stem math, PipeWire capture, latency calibration, MP3 mixing, and QML/i18n integrity."""

from __future__ import annotations

import json
import os
import py_compile
import re
import subprocess
import sys
import tempfile
import time
import wave
from contextlib import ExitStack
from pathlib import Path

import numpy as np


REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "plugin"
MODELS = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "omarchy/voz-guia/models"

sys.path.insert(0, str(PLUGIN))
from karaoke_coach import analyze_recording_files, midi_to_hz
from karaoke_mdx import (
    MdxModelParams,
    _demix_array_with_session,
    _overlap_add_norm,
    _periodic_hann,
    istft_mdx,
    load_model_params,
    stft_mdx,
)
from karaoke_media import probe_audio
from karaoke_mix import (
    MixOptions,
    discard_session,
    export_mp3,
    load_saved_mic_latency,
    render_mix,
    save_mic_latency,
)
from karaoke_paths import (
    ensure_karaoke_folders,
    find_paired_instrumental,
    guides_folder,
    originals_folder,
    profile_paths,
    recordings_folder,
)
from karaoke_profiles import (
    create_profile,
    get_profile,
    list_profiles,
    record_session_to_profile,
    save_ai_feedback,
    save_vocal_test_to_profile,
)
from karaoke_record import KaraokeRecorder, RecordingMetadata, estimate_mic_latency_ms
from karaoke_routes import ROUTES
from karaoke_vocal_test import TEST_HOP, TEST_SR, VocalTestSession, synthesize_guide_tone


def test_python_compile_and_i18n() -> None:
    for py_file in sorted(list(PLUGIN.glob("*.py")) + list((REPO / "mcp").glob("*.py"))):
        py_compile.compile(str(py_file), doraise=True)

    pt = json.loads((PLUGIN / "i18n/pt.json").read_text(encoding="utf-8"))
    en = json.loads((PLUGIN / "i18n/en.json").read_text(encoding="utf-8"))
    assert set(pt.keys()) == set(en.keys()), (set(pt) - set(en), set(en) - set(pt))

    key_pattern = re.compile(r'(?:strings|translations)\.t\(\s*"([^"]+)"\s*\)')
    missing: list[tuple[str, str]] = []
    for qml in sorted(PLUGIN.glob("*.qml")):
        text = qml.read_text(encoding="utf-8")
        assert text.count("{") == text.count("}"), f"Unbalanced braces in {qml.name}"
        for match in key_pattern.finditer(text):
            key = match.group(1)
            if key not in pt:
                missing.append((qml.name, key))
    assert not missing, f"Missing i18n keys: {missing}"

    panel = (PLUGIN / "Panel.qml").read_text(encoding="utf-8")
    assert "karaokeReturn.control" not in panel
    assert "karaokeLineReturn.control" in panel
    assert "karaokeFifineReturn.control" in panel
    assert "karaokeGuide.control" in panel
    assert 'name.startsWith("input.karaoke-voice-guide-")' in panel

    assert "fifine" in ROUTES
    assert ROUTES["fifine"].select_output is True
    assert ROUTES["fifine"].require_port_available is False
    assert ROUTES["fifine"].min_sink_volume == 85
    for key in ("fifine-on", "fifine-off", "no-fifine", "guide.vocal-test-start", "guide.profile-conf-baseline"):
        assert key in pt and key in en
    karaoke_return = (PLUGIN / "KaraokeReturn.qml").read_text(encoding="utf-8")
    assert '"no-fifine"' in karaoke_return
    profile_win = (PLUGIN / "KaraokeProfileWindow.qml").read_text(encoding="utf-8")
    assert "karaoke-vocal-test.py" in profile_win
    print("Python compilation, i18n parity, QML key coverage, routes, and Panel.qml checks passed.", flush=True)


def test_karaoke_folders_and_paired_stem(folder: Path) -> None:
    old = os.environ.get("OMARCHY_KARAOKE_DIR")
    os.environ["OMARCHY_KARAOKE_DIR"] = str(folder / "Karaoke")
    try:
        folders = ensure_karaoke_folders()
        assert originals_folder().is_dir() and originals_folder().name == "Originais"
        assert guides_folder().is_dir() and guides_folder().name == "Voz-guia"
        assert recordings_folder().is_dir() and recordings_folder().name == "Gravacoes"
        assert set(folders.keys()) == {"root", "originals", "guides", "recordings", "profiles"}

        v1 = guides_folder() / "Song A - Voz-guia.flac"
        i1 = guides_folder() / "Song A - Instrumental.flac"
        v1.write_bytes(b"fake")
        i1.write_bytes(b"fake")
        assert find_paired_instrumental(v1) == i1.resolve()

        tagged_inst = guides_folder() / "Custom Inst Name.flac"
        tagged_vocal = guides_folder() / "Custom Vocal Name.flac"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:a", "flac", str(tagged_inst),
        ], check=True)
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=880:duration=1",
            "-metadata", f"VOZ_GUIA_INSTRUMENTAL={tagged_inst.resolve()}",
            "-c:a", "flac", str(tagged_vocal),
        ], check=True)
        assert find_paired_instrumental(tagged_vocal) == tagged_inst.resolve()
        print("Dedicated Karaoke folder structure and paired Instrumental discovery passed.", flush=True)
    finally:
        if old is None:
            os.environ.pop("OMARCHY_KARAOKE_DIR", None)
        else:
            os.environ["OMARCHY_KARAOKE_DIR"] = old


def test_mdx_math_and_fixed_batch() -> None:
    if (MODELS / "UVR_MDXNET_KARA_2.onnx").is_file() and (MODELS / "mdx_model_data.json").is_file():
        params = load_model_params(MODELS / "UVR_MDXNET_KARA_2.onnx", MODELS / "mdx_model_data.json")
        assert params.dim_f == 2048 and params.dim_t == 256 and params.n_fft == 5120
        assert params.primary_stem == "Instrumental" and abs(params.compensate - 1.065) < 1e-6
    else:
        params = MdxModelParams(dim_f=2048, dim_t=256, n_fft=5120, hop=1024, compensate=1.065, primary_stem="Instrumental")

    full_p = MdxModelParams(dim_f=2561, dim_t=256, n_fft=5120, hop=1024, compensate=1.0, primary_stem="Instrumental")
    win = _periodic_hann(full_p.n_fft)
    norm = _overlap_add_norm(win, full_p.dim_t, full_p.hop)
    rng = np.random.default_rng(42)
    wave_in = rng.uniform(-0.5, 0.5, size=(1, 2, full_p.chunk_size)).astype(np.float32)
    err = float(np.max(np.abs(istft_mdx(stft_mdx(wave_in, full_p, win), full_p, win, norm) - wave_in)))
    assert err < 1e-5, err

    class FakeInput:
        name = "input"
        shape = ["batch_size", 4, 2048, 256]

    seen_shapes: list[tuple[int, ...]] = []

    class FakeSession:
        def get_inputs(self):
            return [FakeInput()]

        def run(self, _out, feeds):
            arr = feeds["input"]
            seen_shapes.append(tuple(arr.shape))
            return [arr * 0.5]

    t = np.arange(44100 * 15, dtype=np.float32) / 44100.0
    mix = np.stack([0.4 * np.sin(2 * np.pi * 440 * t), 0.3 * np.sin(2 * np.pi * 660 * t)])
    progress_calls: list[tuple[int, int]] = []
    out = _demix_array_with_session(
        mix, params, FakeSession(), batch_size=2, overlap=0.25,
        on_progress=lambda d, tot: progress_calls.append((d, tot)),
    )
    assert out.shape == mix.shape
    assert len(set(seen_shapes)) == 1 and seen_shapes[0] == (2, 4, 2048, 256), seen_shapes
    assert progress_calls[-1][0] == progress_calls[-1][1]
    expected = mix * (0.5 * params.compensate)
    max_mid_err = float(np.max(np.abs(out[:, 44100:-44100] - expected[:, 44100:-44100])))
    assert max_mid_err < 0.005, max_mid_err
    print(f"MDX STFT/iSTFT, fixed-shape batching ({seen_shapes}), and overlap-add verified (err={max_mid_err:.5f}).", flush=True)


def test_mic_latency_calibration() -> None:
    sr = 48000
    rng = np.random.default_rng(7)
    n = sr * 10
    t = np.arange(n, dtype=np.float32) / sr
    beats = np.exp(-((t % 0.5) * 18.0)) * rng.normal(0, 0.35, size=n)
    backing = (beats + 0.25 * np.sin(2 * np.pi * 330 * t)).astype(np.float32)
    singer = (0.45 * np.sin(2 * np.pi * 523.25 * t) * (np.sin(2 * np.pi * 1.5 * t) > 0)).astype(np.float32)

    for true_ms in (42, 87, 145):
        shift = int(round(true_ms * sr / 1000.0))
        bleed = np.zeros(n, dtype=np.float32)
        bleed[shift:] = backing[:-shift] * 0.08
        mic = singer + bleed + rng.normal(0, 0.004, size=n).astype(np.float32)
        est, z = estimate_mic_latency_ms(backing, mic, sr)
        assert est is not None and abs(est - true_ms) <= 2, (true_ms, est, z)

    est_none, _ = estimate_mic_latency_ms(backing, rng.normal(0, 0.05, size=n).astype(np.float32), sr)
    assert est_none is None, est_none
    print("Automatic mic latency calibration verified for +42ms, +87ms, +145ms (+/-2ms) and fallback.", flush=True)


def test_live_pipewire_recording_and_mp3_mix(folder: Path) -> None:
    pid = os.getpid()
    out_sink = f"karaoke-voice-guide-tline-{pid}"
    mic_sink = f"karaoke-voice-guide-tmic-{pid}"
    m1 = subprocess.check_output(
        ["pactl", "load-module", "module-null-sink", f"sink_name={out_sink}", "channel_map=front-left,front-right", "sink_properties=priority.session=1"],
        text=True,
    ).strip()
    m2 = subprocess.check_output(
        ["pactl", "load-module", "module-null-sink", f"sink_name={mic_sink}", "channel_map=mono", "sink_properties=priority.session=1"],
        text=True,
    ).strip()

    old_cfg = os.environ.get("XDG_CONFIG_HOME")
    old_kdir = os.environ.get("OMARCHY_KARAOKE_DIR")
    os.environ["XDG_CONFIG_HOME"] = str(folder / "cfg")
    os.environ["OMARCHY_KARAOKE_DIR"] = str(folder / "Karaoke")
    try:
        ensure_karaoke_folders()
        sr = 48000
        rng = np.random.default_rng(123)
        n = sr * 4
        t = np.arange(n, dtype=np.float32) / sr
        pulse = np.exp(-((t % 0.4) * 20.0)) * rng.normal(0, 0.30, size=n)
        b_l = (pulse + 0.25 * np.sin(2 * np.pi * 261.63 * t)).astype(np.float32)
        b_r = (pulse + 0.25 * np.sin(2 * np.pi * 329.63 * t)).astype(np.float32)
        backing_stereo = np.stack([b_l, b_r], axis=1)

        shift = int(round(0.065 * sr))
        bleed = np.zeros(n, dtype=np.float32)
        bleed[shift:] = (0.5 * (b_l + b_r))[:-shift] * 0.12
        mic_mono = (0.45 * np.sin(2 * np.pi * 523.25 * t) + bleed).astype(np.float32)

        backing_wav = folder / "backing_in.wav"
        mic_wav = folder / "mic_in.wav"
        with wave.open(str(backing_wav), "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(sr)
            w.writeframes((np.clip(backing_stereo, -1, 1) * 32767).astype("<i2").tobytes())
        with wave.open(str(mic_wav), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
            w.writeframes((np.clip(mic_mono, -1, 1) * 32767).astype("<i2").tobytes())

        studio_inst = guides_folder() / "Test Song - Instrumental.flac"
        studio_vocal = guides_folder() / "Test Song - Voz-guia.flac"
        subprocess.run([
            "ffmpeg", "-v", "error", "-i", str(backing_wav),
            "-af", "adelay=500:all=1", "-c:a", "flac", str(studio_inst),
        ], check=True)
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=659.25:duration=4.5",
            "-metadata", f"VOZ_GUIA_INSTRUMENTAL={studio_inst.resolve()}",
            "-ac", "2", "-c:a", "flac", str(studio_vocal),
        ], check=True)

        recorder = KaraokeRecorder(
            out_sink,
            mic_source=mic_sink,
            mic_is_sink_monitor=True,
            default_latency_ms=55,
            metadata=RecordingMetadata(
                song_title="Test Song",
                vocal_path=studio_vocal,
                sync_offset=0.5,
                sync_transposed=0,
                sync_tempo_drift=False,
            ),
            temp_root=folder / "rec-temp",
        )
        with ExitStack() as stack:
            tap = recorder.start(stack)
            recorder.note_position(0.0, playing=True, is_ad=False)
            p_b = subprocess.Popen(["/usr/bin/pw-play", "--target", tap, str(backing_wav)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            p_m = subprocess.Popen(["/usr/bin/pw-play", "--target", mic_sink, str(mic_wav)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            p_b.wait(timeout=10)
            p_m.wait(timeout=10)
            time.sleep(0.25)
            session_file = recorder.finalize()

        assert session_file is not None and session_file.is_file()
        info = json.loads(session_file.read_text(encoding="utf-8"))
        assert info["title"] == "Test Song"
        assert info["duration"] >= 3.2, info
        assert info["instrumentalCompatible"] is True, info
        assert info["micSilent"] is False, info
        assert Path(info["backingPath"]).is_file() and Path(info["voicePath"]).is_file()

        for mode in ("mix", "voice", "compare"):
            for style in ("natural", "raw"):
                out_flac = folder / f"prev-{mode}-{style}.flac"
                render_mix(
                    session_file,
                    out_flac,
                    MixOptions(
                        mode=mode,
                        backing_source="instrumental" if mode == "mix" else "youtube",
                        voice_processing=style,
                        voice_volume=110,
                        backing_volume=85,
                        latency_ms=info["detectedLatencyMs"],
                    ),
                    codec="flac",
                )
                probe = probe_audio(out_flac)
                assert probe.codec == "flac" and probe.duration and probe.duration > 2.5

        res = subprocess.run(
            [
                sys.executable, "-B", str(PLUGIN / "karaoke-mix.py"), "export",
                "--include-voice", "--latency-ms", "60",
                str(session_file),
            ],
            capture_output=True, text=True, timeout=60,
        )
        assert res.returncode == 0, (res.stdout, res.stderr)
        ev = json.loads(res.stdout.splitlines()[-1])
        mp3_mix = Path(ev["saved"])
        mp3_voice = Path(ev["savedVoice"])
        assert mp3_mix.parent == recordings_folder().resolve() and mp3_mix.suffix == ".mp3"
        assert mp3_voice.parent == recordings_folder().resolve() and mp3_voice.suffix == ".mp3"
        assert probe_audio(mp3_mix).codec == "mp3"
        assert probe_audio(mp3_voice).codec == "mp3"

        save_mic_latency(65)
        assert load_saved_mic_latency() == 65
        discard_session(session_file)
        assert not session_file.exists()
        print("Live PipeWire recording, MP3 export, calibration persistence, and discard verified!", flush=True)
    finally:
        if old_cfg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = old_cfg
        if old_kdir is None:
            os.environ.pop("OMARCHY_KARAOKE_DIR", None)
        else:
            os.environ["OMARCHY_KARAOKE_DIR"] = old_kdir
        subprocess.run(["pactl", "unload-module", m1], check=False)
        subprocess.run(["pactl", "unload-module", m2], check=False)


def _synth_melody_wav(path: Path, notes_midis: list[int], *, dur_each: float = 0.6, sr: int = 16000, cents_offset: float = 0.0) -> None:
    chunks = []
    for m in notes_midis:
        n = int(round(dur_each * sr))
        t = np.arange(n, dtype=np.float32) / sr
        f = midi_to_hz(m + cents_offset / 100.0)
        # Harmonic-rich voice-like waveform (f0 + 2*f0 + 3*f0)
        env = np.minimum(1.0, np.minimum(t / 0.03, (dur_each - t) / 0.03))
        sig = env * (0.45 * np.sin(2 * np.pi * f * t) + 0.30 * np.sin(4 * np.pi * f * t) + 0.15 * np.sin(6 * np.pi * f * t))
        chunks.append(sig.astype(np.float32))
    full = np.concatenate(chunks)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes((np.clip(full, -1.0, 1.0) * 32767).astype("<i2").tobytes())


def test_vocal_coach_profiles_and_mcp(folder: Path) -> None:
    old_kdir = os.environ.get("OMARCHY_KARAOKE_DIR")
    old_cfg = os.environ.get("XDG_CONFIG_HOME")
    os.environ["OMARCHY_KARAOKE_DIR"] = str(folder / "Karaoke")
    os.environ["XDG_CONFIG_HOME"] = str(folder / "cfg")
    try:
        # 1. Baritone in-tune vs guide + Soprano 1-octave-up invariance
        baritone_notes = [48, 50, 52, 53, 55, 57, 55, 52]  # C3..A3 (median ~E3)
        soprano_notes = [m + 12 for m in [55, 57, 60, 62, 64, 67, 64, 60]]  # G4..G5

        guide_bar = folder / "guide_bar.wav"
        voice_bar_good = folder / "voice_bar_good.wav"
        voice_bar_off = folder / "voice_bar_off.wav"
        voice_oct_up = folder / "voice_oct_up.wav"
        voice_soprano = folder / "voice_soprano.wav"

        _synth_melody_wav(guide_bar, baritone_notes)
        _synth_melody_wav(voice_bar_good, baritone_notes, cents_offset=8.0)
        _synth_melody_wav(voice_bar_off, baritone_notes, cents_offset=95.0)
        _synth_melody_wav(voice_oct_up, [m + 12 for m in baritone_notes], cents_offset=-5.0)
        _synth_melody_wav(voice_soprano, soprano_notes)

        res_good = analyze_recording_files(
            voice_bar_good, vocal_guide_path=guide_bar, latency_ms=0, original_start_sec=0.0, song_title="Baritone Test",
        )
        assert res_good["ok"] and res_good["scoreMode"] == "guide", res_good
        assert res_good["score"] >= 92.0, res_good
        assert res_good["voiceType"]["code"] == "baritone", res_good["voiceType"]
        assert res_good["guideComparison"]["octaveShift"] == 0

        res_off = analyze_recording_files(
            voice_bar_off, vocal_guide_path=guide_bar, latency_ms=0, original_start_sec=0.0, song_title="Off Pitch",
        )
        assert res_off["ok"] and res_off["score"] < 45.0, res_off

        res_oct = analyze_recording_files(
            voice_oct_up, vocal_guide_path=guide_bar, latency_ms=0, original_start_sec=0.0, song_title="Octave Up",
        )
        assert res_oct["ok"] and res_oct["guideComparison"]["octaveShift"] == 1 and res_oct["score"] >= 92.0, res_oct

        res_sop = analyze_recording_files(voice_soprano, latency_ms=0, song_title="Soprano Test")
        assert res_sop["ok"] and res_sop["voiceType"]["code"] == "soprano", res_sop["voiceType"]

        # 2. Multi-profile CRUD + cumulative aggregation + offline catalog recommendations
        create_profile("Lucas")
        create_profile("Esther")
        create_profile("Kamilla")
        names = [p["name"] for p in list_profiles()]
        assert names == ["Esther", "Kamilla", "Lucas"], names

        session_stub = {
            "title": "Baritone Test",
            "createdAt": "2026-12-29 11-40",
            "voicePath": str(voice_bar_good),
            "vocalGuidePath": str(guide_bar),
            "detectedLatencyMs": 0,
            "originalStartSec": 0.0,
        }
        rec_saved, prof_lucas = record_session_to_profile("Lucas", session_stub, analysis=res_good)
        assert prof_lucas["songsCount"] == 1
        assert prof_lucas["voiceType"]["code"] == "baritone"
        assert len(prof_lucas["offlineRecommendations"]) >= 5
        assert Path(rec_saved["voiceFlacPath"]).is_file()

        record_session_to_profile("Esther", {
            "title": "Soprano Test",
            "createdAt": "2026-12-29 11-41",
            "voicePath": str(voice_soprano),
            "detectedLatencyMs": 0,
        }, analysis=res_sop)
        prof_esther = get_profile("Esther")
        assert prof_esther["voiceType"]["code"] == "soprano"
        assert len(prof_esther["offlineRecommendations"]) >= 5

        # 3. End-to-end Stdio MCP JSON-RPC 2.0 test!
        mcp_script = REPO / "mcp/karaoke_mcp.py"
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_profiles", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "analyze_recording", "arguments": {"profile": "Lucas"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "prepare_listen_clips", "arguments": {"profile": "Lucas"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {
                "name": "save_feedback",
                "arguments": {
                    "profile": "Lucas",
                    "summary": "Timbre quente de barítono com ótima afinação.",
                    "voice_type_note": "Barítono lírico (C3–A3)",
                    "strengths": ["Graves encorpados"],
                    "tips": ["Abrir mais nos agudos"],
                    "recommended_songs": [{"title": "Epitáfio", "artist": "Titãs", "reason": "Encaixa na zona de ouro"}],
                },
            }},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "get_profile", "arguments": {"name": "Lucas", "lang": "pt"}}},
        ]
        stdin_blob = "\n".join(json.dumps(r) for r in requests) + "\n"
        mcp_env = dict(os.environ, KARAOKE_PLUGIN_DIR=str(PLUGIN))
        proc = subprocess.run(
            [sys.executable, "-B", str(mcp_script)],
            input=stdin_blob,
            capture_output=True,
            text=True,
            env=mcp_env,
            timeout=30,
            check=True,
        )
        responses = {msg["id"]: msg for msg in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())}
        assert set(responses.keys()) == {1, 2, 3, 4, 5, 6, 7}, responses.keys()
        assert responses[1]["result"]["serverInfo"]["name"] == "karaoke-coach"
        tool_names = [t["name"] for t in responses[2]["result"]["tools"]]
        assert {"list_profiles", "create_profile", "get_profile", "list_recordings", "analyze_recording", "prepare_listen_clips", "save_feedback"} <= set(tool_names)

        clips_payload = json.loads(responses[5]["result"]["content"][0]["text"])
        assert clips_payload["clips"] and Path(clips_payload["clips"][0]["path"]).is_file()
        # Clean up test clip from user cache
        for c in clips_payload["clips"]:
            Path(c["path"]).unlink(missing_ok=True)

        prof_after = json.loads(responses[7]["result"]["content"][0]["text"])["profile"]
        assert prof_after["aiFeedback"]["summary"].startswith("Timbre quente")
        assert all(r["lang"] == "pt" for r in prof_after["offlineRecommendations"])
        print("DSP vocal coach (baritone/soprano/octave), multi-profile store, catalog ranking, and Stdio MCP JSON-RPC 2.0 verified!", flush=True)
    finally:
        if old_kdir is None:
            os.environ.pop("OMARCHY_KARAOKE_DIR", None)
        else:
            os.environ["OMARCHY_KARAOKE_DIR"] = old_kdir
        if old_cfg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = old_cfg


def _synth_voice_chunk(midi_note: float, dur_sec: float, sr: int = TEST_SR, amp: float = 0.35) -> np.ndarray:
    n = int(round(dur_sec * sr))
    t = np.arange(n, dtype=np.float32) / float(sr)
    f = midi_to_hz(midi_note)
    sig = amp * (
        0.55 * np.sin(2 * np.pi * f * t)
        + 0.30 * np.sin(4 * np.pi * f * t)
        + 0.15 * np.sin(6 * np.pi * f * t)
    )
    return sig.astype(np.float32)


def _feed_session(session: VocalTestSession, audio: np.ndarray):
    last = None
    for i in range(0, audio.size - TEST_HOP + 1, TEST_HOP):
        last = session.process_chunk(audio[i:i + TEST_HOP])
    return last


def test_guided_vocal_test_and_live_pipewire(folder: Path) -> None:
    # 1. Pure DSP state-machine test (stability filter, echo blanking, retry, baritone baseline)
    session = VocalTestSession(TEST_SR)
    # Step 1: comfort around E3 (52)
    upd = _feed_session(session, _synth_voice_chunk(52.0, 2.0))
    assert upd is not None and upd.step_ready and abs(upd.comfort_center_midi - 52.0) <= 0.6, upd

    # Step 2: low note — first feed a too-short 0.2s glitch at C2 (36) which MUST NOT lock!
    session.set_step("low")
    _feed_session(session, _synth_voice_chunk(36.0, 0.20))
    assert session.lowest_midi is None, session.lowest_midi
    # Echo blanking test: simulate reference tone playing -> MUST NOT lock A2 (45)!
    session.blank_for_seconds(0.8)
    _feed_session(session, _synth_voice_chunk(45.0, 0.70))
    assert session.lowest_midi is None, session.lowest_midi
    # Now hold real steady A2 (45) for 0.8s -> MUST lock!
    upd_low = _feed_session(session, _synth_voice_chunk(45.0, 0.85))
    assert session.lowest_midi == 45 and upd_low.step_ready, (session.lowest_midi, upd_low)

    # Test retry clears only Step 2, preserving Step 1
    session.retry_step()
    assert session.lowest_midi is None and session.comfort_center_midi is not None
    _feed_session(session, _synth_voice_chunk(43.0, 0.85))  # G2 (43)
    assert session.lowest_midi == 43

    # Step 3: high note — hold C4 (60) for 0.85s
    session.set_step("high")
    upd_hi = _feed_session(session, _synth_voice_chunk(60.0, 0.85))
    assert session.highest_midi == 60 and upd_hi.step_ready, (session.highest_midi, upd_hi)

    res = session.build_result()
    assert res["ok"] and res["lowestNote"] == "G2" and res["highestNote"] == "C4" and res["medianNote"] == "E3", res
    assert res["voiceType"]["code"] == "baritone" and res["voiceType"]["confidence"] == "baseline", res["voiceType"]
    assert len(synthesize_guide_tone(53)) > 10000

    # 2. Live PipeWire end-to-end test of karaoke-vocal-test.py + profile baseline + MCP clips!
    old_kdir = os.environ.get("OMARCHY_KARAOKE_DIR")
    old_cfg = os.environ.get("XDG_CONFIG_HOME")
    os.environ["OMARCHY_KARAOKE_DIR"] = str(folder / "KaraokeVT")
    os.environ["XDG_CONFIG_HOME"] = str(folder / "cfgVT")
    pid = os.getpid()
    test_sink = f"karaoke-voice-guide-tvt-{pid}"
    mod_id = subprocess.check_output(
        ["pactl", "load-module", "module-null-sink", f"sink_name={test_sink}", "channel_map=mono", "sink_properties=priority.session=1"],
        text=True,
    ).strip()
    try:
        create_profile("Kamilla")
        # Build 3-step Soprano/Mezzo WAV played through null sink monitor
        seg1 = _synth_voice_chunk(64.0, 2.2)  # E4 comfort
        gap = np.zeros(int(0.4 * TEST_SR), dtype=np.float32)
        seg2 = _synth_voice_chunk(57.0, 1.3)  # A3 low
        seg3 = _synth_voice_chunk(74.0, 1.3)  # D5 high
        test_wav = folder / "vt_input.wav"
        for idx, seg in enumerate((seg1, seg2, seg3), start=1):
            p_wav = folder / f"vt_{idx}.wav"
            with wave.open(str(p_wav), "wb") as wf:
                wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(TEST_SR)
                wf.writeframes((np.clip(seg, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())

        proc = subprocess.Popen(
            [sys.executable, "-B", str(PLUGIN / "karaoke-vocal-test.py"), "Kamilla", "--source", test_sink, "--sink-monitor"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdin is not None and proc.stdout is not None

        import threading
        events_q: list[dict] = []
        ev_cond = threading.Condition()

        def drain_stdout() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                text = line.strip()
                if not text:
                    continue
                ev = json.loads(text)
                with ev_cond:
                    events_q.append(ev)
                    ev_cond.notify_all()

        threading.Thread(target=drain_stdout, daemon=True).start()

        def wait_event(predicate, timeout_sec: float = 8.0) -> dict:
            deadline = time.monotonic() + timeout_sec
            cursor = 0
            with ev_cond:
                while True:
                    while cursor < len(events_q):
                        ev = events_q[cursor]
                        cursor += 1
                        if predicate(ev):
                            return ev
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise AssertionError(f"Timed out waiting for vocal test event (last={events_q[-3:]})")
                    ev_cond.wait(timeout=rem)

        wait_event(lambda e: e.get("type") == "ready")

        # Play Step 1 (comfort E4)
        subprocess.run(["/usr/bin/pw-play", "--target", test_sink, str(folder / "vt_1.wav")], check=True, timeout=8)
        wait_event(lambda e: e.get("type") == "tick" and e.get("stepReady") is True)

        # Advance to Step 2 (low A3)
        proc.stdin.write(json.dumps({"action": "step", "step": "low"}) + "\n")
        proc.stdin.flush()
        wait_event(lambda e: e.get("type") == "tick" and e.get("step") == "low")
        subprocess.run(["/usr/bin/pw-play", "--target", test_sink, str(folder / "vt_2.wav")], check=True, timeout=8)
        wait_event(lambda e: e.get("type") == "tick" and e.get("step") == "low" and e.get("lowestNote") != "")

        # Advance to Step 3 (high D5)
        proc.stdin.write(json.dumps({"action": "step", "step": "high"}) + "\n")
        proc.stdin.flush()
        wait_event(lambda e: e.get("type") == "tick" and e.get("step") == "high")
        subprocess.run(["/usr/bin/pw-play", "--target", test_sink, str(folder / "vt_3.wav")], check=True, timeout=8)
        wait_event(lambda e: e.get("type") == "tick" and e.get("step") == "high" and e.get("highestNote") != "")

        # Finish & save baseline
        proc.stdin.write(json.dumps({"action": "finish"}) + "\n")
        proc.stdin.flush()
        done_ev = wait_event(lambda e: e.get("type") == "done", timeout_sec=10.0)
        proc.wait(timeout=5)
        assert proc.returncode == 0, proc.stderr.read()

        prof_k = done_ev["profile"]
        assert prof_k["songsCount"] == 0
        assert prof_k["rangeSource"] == "vocal_test"
        assert prof_k["voiceType"]["confidence"] == "baseline"
        assert abs(prof_k["lowestMidi"] - 57) <= 1 and abs(prof_k["highestMidi"] - 74) <= 1, prof_k
        assert len(prof_k["offlineRecommendations"]) >= 5, prof_k["offlineRecommendations"]
        assert Path(prof_k["vocalTest"]["voiceFlacPath"]).is_file()

        # Verify MCP can inspect and export listening clips from a vocal-test-only profile!
        mcp_reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_recordings", "arguments": {"profile": "Kamilla", "include_cache": False}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "prepare_listen_clips", "arguments": {"profile": "Kamilla"}}},
        ]
        mcp_proc = subprocess.run(
            [sys.executable, "-B", str(REPO / "mcp/karaoke_mcp.py")],
            input="\n".join(json.dumps(r) for r in mcp_reqs) + "\n",
            capture_output=True, text=True,
            env=dict(os.environ, KARAOKE_PLUGIN_DIR=str(PLUGIN)),
            timeout=20, check=True,
        )
        mcp_out = {m["id"]: json.loads(m["result"]["content"][0]["text"]) for m in (json.loads(l) for l in mcp_proc.stdout.splitlines() if l.strip())}
        assert mcp_out[1]["vocalTest"]["hasVoiceFlac"] is True
        assert mcp_out[2]["clips"] and Path(mcp_out[2]["clips"][0]["path"]).is_file()
        for c in mcp_out[2]["clips"]:
            Path(c["path"]).unlink(missing_ok=True)
        print("3-step guided vocal test (DSP + live PipeWire CLI + baseline profile + MCP clips) verified!", flush=True)
    finally:
        if old_kdir is None:
            os.environ.pop("OMARCHY_KARAOKE_DIR", None)
        else:
            os.environ["OMARCHY_KARAOKE_DIR"] = old_kdir
        if old_cfg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = old_cfg
        subprocess.run(["pactl", "unload-module", mod_id], check=False)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="karaoke-test-") as tmp:
        root = Path(tmp)
        test_python_compile_and_i18n()
        test_karaoke_folders_and_paired_stem(root)
        test_mdx_math_and_fixed_batch()
        test_mic_latency_calibration()
        test_vocal_coach_profiles_and_mcp(root)
        test_guided_vocal_test_and_live_pipewire(root)
        test_live_pipewire_recording_and_mp3_mix(root)
        print("ALL TESTS PASSED!", flush=True)
