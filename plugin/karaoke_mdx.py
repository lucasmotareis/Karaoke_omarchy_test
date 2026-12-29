"""Direct ONNX Runtime MDX-Net dual-stem separator with AMD ROCm/MIGraphX GPU and CPU multi-worker support."""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import wave
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np


SAMPLE_RATE = 44100
HOP_LENGTH = 1024
DEFAULT_OVERLAP = 0.25
GPU_BATCH_SIZE = 2
CPU_BATCH_SIZE = 2
CPU_CHUNK_MIN_SECONDS = 45.0
CPU_CHUNK_OVERLAP_SECONDS = 4.0


@dataclass(frozen=True)
class MdxModelParams:
    dim_f: int
    dim_t: int
    n_fft: int
    hop: int
    compensate: float
    primary_stem: str

    @property
    def n_bins(self) -> int:
        return self.n_fft // 2 + 1

    @property
    def trim(self) -> int:
        return self.n_fft // 2

    @property
    def chunk_size(self) -> int:
        return self.hop * (self.dim_t - 1)

    @property
    def gen_size(self) -> int:
        return self.chunk_size - 2 * self.trim


def model_tail_md5(model_path: Path) -> str:
    """Compute the exact 10,000 KiB tail MD5 hash used by UVR / audio-separator."""
    tail_bytes = 10000 * 1024
    with model_path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(max(0, size - tail_bytes), os.SEEK_SET)
        return hashlib.md5(stream.read()).hexdigest()


def load_model_params(model_path: Path, model_data_path: Path) -> MdxModelParams:
    metadata = json.loads(model_data_path.read_text(encoding="utf-8"))
    digest = model_tail_md5(model_path)
    entry = metadata.get(digest)
    if not isinstance(entry, dict):
        raise ValueError(f"Unknown MDX model hash: {digest}")
    return MdxModelParams(
        dim_f=int(entry["mdx_dim_f_set"]),
        dim_t=2 ** int(entry["mdx_dim_t_set"]),
        n_fft=int(entry["mdx_n_fft_scale_set"]),
        hop=HOP_LENGTH,
        compensate=float(entry.get("compensate", 1.0)),
        primary_stem=str(entry.get("primary_stem", "Instrumental")),
    )


def _periodic_hann(n_fft: int) -> np.ndarray:
    return (0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(n_fft, dtype=np.float32) / n_fft)).astype(np.float32)


def _overlap_add_norm(window: np.ndarray, n_frames: int, hop: int) -> np.ndarray:
    n_fft = window.shape[0]
    total = n_fft + (n_frames - 1) * hop
    norm = np.zeros(total, dtype=np.float32)
    win_sq = window * window
    for frame in range(n_frames):
        offset = frame * hop
        norm[offset:offset + n_fft] += win_sq
    return np.maximum(norm, 1e-8)


def stft_mdx(waves: np.ndarray, params: MdxModelParams, window: np.ndarray) -> np.ndarray:
    """Compute torch-equivalent centered unnormalized STFT packed as (B, 4, dim_f, dim_t)."""
    batch, channels, length = waves.shape
    assert channels == 2 and length == params.chunk_size
    pad = params.n_fft // 2
    padded = np.pad(waves, ((0, 0), (0, 0), (pad, pad)), mode="reflect")
    frames = np.lib.stride_tricks.sliding_window_view(padded, params.n_fft, axis=-1)[..., ::params.hop, :]
    frames = frames[:, :, :params.dim_t, :]
    windowed = frames * window[None, None, None, :]
    spec = np.fft.rfft(windowed, axis=-1)  # (B, 2, dim_t, n_bins)
    spec = np.transpose(spec[:, :, :, :params.dim_f], (0, 1, 3, 2))  # (B, 2, dim_f, dim_t)
    packed = np.empty((batch, 4, params.dim_f, params.dim_t), dtype=np.float32)
    packed[:, 0] = spec[:, 0].real
    packed[:, 1] = spec[:, 0].imag
    packed[:, 2] = spec[:, 1].real
    packed[:, 3] = spec[:, 1].imag
    return packed


def istft_mdx(packed: np.ndarray, params: MdxModelParams, window: np.ndarray, ola_norm: np.ndarray) -> np.ndarray:
    """Invert (B, 4, dim_f, dim_t) packed spectrogram to stereo time-domain (B, 2, chunk_size)."""
    batch = packed.shape[0]
    full = np.zeros((batch, 2, params.n_bins, params.dim_t), dtype=np.complex64)
    full[:, 0, :params.dim_f, :] = packed[:, 0] + 1j * packed[:, 1]
    full[:, 1, :params.dim_f, :] = packed[:, 2] + 1j * packed[:, 3]
    frames = np.fft.irfft(np.transpose(full, (0, 1, 3, 2)), n=params.n_fft, axis=-1).astype(np.float32)
    frames *= window[None, None, None, :]

    pad = params.n_fft // 2
    total = params.n_fft + (params.dim_t - 1) * params.hop
    out = np.zeros((batch, 2, total), dtype=np.float32)
    for frame in range(params.dim_t):
        offset = frame * params.hop
        out[:, :, offset:offset + params.n_fft] += frames[:, :, frame, :]
    out /= ola_norm[None, None, :]
    return out[:, :, pad:pad + params.chunk_size]


def read_stereo_wav(path: Path) -> tuple[np.ndarray, int]:
    """Read a 16-bit PCM WAV into float32 stereo shape (2, N) normalized to [-1, 1]."""
    with wave.open(str(path), "rb") as audio:
        channels = audio.getnchannels()
        sampwidth = audio.getsampwidth()
        rate = audio.getframerate()
        raw = audio.readframes(audio.getnframes())
    if sampwidth != 2:
        raise ValueError(f"Expected 16-bit PCM WAV, got {sampwidth * 8}-bit")
    data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if channels == 1:
        stereo = np.vstack([data, data])
    elif channels == 2:
        stereo = data.reshape(-1, 2).T
    else:
        raise ValueError(f"Expected 1 or 2 channels, got {channels}")
    return np.ascontiguousarray(stereo), rate


def write_stereo_wav(path: Path, stereo: np.ndarray, sample_rate: int = SAMPLE_RATE) -> None:
    """Write float32 stereo shape (2, N) to a 16-bit PCM WAV without hard-clipping peaks."""
    peak = float(np.max(np.abs(stereo))) if stereo.size else 0.0
    scaled = stereo * (0.98 / peak) if peak > 0.98 else stereo
    pcm = np.round(np.clip(scaled, -1.0, 1.0) * 32767.0).astype("<i2").T.reshape(-1)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(2)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        audio.writeframes(pcm.tobytes())


def _create_onnx_session(
    model_path: Path,
    *,
    prefer_gpu: bool,
    migraphx_cache_dir: Path | None,
    cpu_threads: int,
):
    import onnxruntime as ort

    available = ort.get_available_providers()
    ort.set_default_logger_severity(3)

    if prefer_gpu and "MIGraphXExecutionProvider" in available:
        try:
            sess_opts = ort.SessionOptions()
            sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            sess_opts.log_severity_level = 3
            provider_opts: dict[str, object] = {"device_id": 0}
            if migraphx_cache_dir is not None:
                migraphx_cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                provider_opts["migraphx_model_cache_dir"] = str(migraphx_cache_dir)
            if os.environ.get("KARAOKE_MIGRAPHX_FP16", "0") == "1":
                provider_opts["migraphx_fp16_enable"] = 1
            session = ort.InferenceSession(
                str(model_path),
                sess_options=sess_opts,
                providers=[("MIGraphXExecutionProvider", provider_opts), "CPUExecutionProvider"],
            )
            if "MIGraphXExecutionProvider" in session.get_providers():
                return session, "gpu-migraphx"
        except Exception as error:
            print(f"karaoke_mdx migraphx init fallback error={type(error).__name__}: {error}", file=sys.stderr)

    if prefer_gpu and "ROCMExecutionProvider" in available:
        try:
            sess_opts = ort.SessionOptions()
            sess_opts.log_severity_level = 3
            session = ort.InferenceSession(
                str(model_path),
                sess_options=sess_opts,
                providers=["ROCMExecutionProvider", "CPUExecutionProvider"],
            )
            if "ROCMExecutionProvider" in session.get_providers():
                return session, "gpu-rocm"
        except Exception as error:
            print(f"karaoke_mdx rocm init fallback error={type(error).__name__}: {error}", file=sys.stderr)

    sess_opts = ort.SessionOptions()
    sess_opts.intra_op_num_threads = max(1, int(cpu_threads))
    sess_opts.inter_op_num_threads = 1
    sess_opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    sess_opts.log_severity_level = 3
    session = ort.InferenceSession(
        str(model_path),
        sess_options=sess_opts,
        providers=["CPUExecutionProvider"],
    )
    return session, "cpu"


def _effective_batch_size(session, requested: int) -> int:
    shape = session.get_inputs()[0].shape
    if shape and isinstance(shape[0], int) and shape[0] > 0:
        return shape[0]
    return max(1, int(requested))


def _apply_output_layout(arr: np.ndarray, layout: tuple[int, int, int, int]) -> np.ndarray:
    if layout == (0, 1, 2, 3):
        return arr
    dims = arr.shape
    phys_shape = tuple(dims[i] for i in layout)
    inv = tuple(int(i) for i in np.argsort(layout))
    return np.ascontiguousarray(arr.ravel().reshape(phys_shape).transpose(inv))


def _verify_gpu_layout(
    session,
    model_path: Path,
    params: MdxModelParams,
    *,
    batch_size: int,
    cache_dir: Path | None,
) -> tuple[int, int, int, int] | None:
    """Verify GPU output matches CPU (handling MIGraphX non-contiguous output strides) and cache per ORT version."""
    import onnxruntime as ort

    fixed_batch = _effective_batch_size(session, batch_size)
    cache_key = {
        "ortVersion": ort.__version__,
        "modelMd5": model_tail_md5(model_path),
        "batch": fixed_batch,
        "providers": session.get_providers(),
    }
    cache_file = cache_dir / "layout.json" if cache_dir is not None else None
    if cache_file is not None and cache_file.is_file():
        try:
            saved = json.loads(cache_file.read_text(encoding="utf-8"))
            if all(saved.get(k) == v for k, v in cache_key.items()):
                layout = saved.get("layout")
                if isinstance(layout, list) and len(layout) == 4:
                    return tuple(int(i) for i in layout)
        except (OSError, ValueError, TypeError):
            pass

    rng = np.random.default_rng(1337)
    probe = rng.normal(0.0, 0.15, size=(fixed_batch, 4, params.dim_f, params.dim_t)).astype(np.float32)
    input_name = session.get_inputs()[0].name
    y_gpu = session.run(None, {input_name: probe})[0]

    cpu_sess, _ = _create_onnx_session(
        model_path, prefer_gpu=False, migraphx_cache_dir=None, cpu_threads=min(6, os.cpu_count() or 4),
    )
    y_cpu = cpu_sess.run(None, {cpu_sess.get_inputs()[0].name: probe})[0]

    candidates = ((0, 1, 2, 3), (0, 1, 3, 2), (0, 2, 3, 1), (0, 3, 1, 2))
    best_layout: tuple[int, int, int, int] | None = None
    for cand in candidates:
        adjusted = _apply_output_layout(y_gpu, cand)
        if float(np.max(np.abs(adjusted - y_cpu))) < 1e-2:
            best_layout = cand
            break

    if best_layout is not None and cache_file is not None:
        try:
            cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            cache_file.write_text(
                json.dumps(cache_key | {"layout": list(best_layout)}, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass
    return best_layout


def _demix_array_with_session(
    mix: np.ndarray,
    params: MdxModelParams,
    session,
    *,
    batch_size: int,
    overlap: float = DEFAULT_OVERLAP,
    output_layout: tuple[int, int, int, int] = (0, 1, 2, 3),
    on_progress: Callable[[int, int], None] | None = None,
) -> np.ndarray:
    """Run MDX-Net inference over stereo float32 (2, N) and return primary stem (2, N)."""
    total_samples = mix.shape[1]
    if total_samples == 0:
        return np.zeros_like(mix)

    trim = params.trim
    gen_size = params.gen_size
    chunk_size = params.chunk_size
    step = max(1, int(round(gen_size * (1.0 - max(0.0, min(0.75, overlap))))))

    # Build chunk start offsets covering [0, total_samples) cleanly.
    starts: list[int] = [0]
    while starts[-1] + gen_size < total_samples:
        starts.append(starts[-1] + step)
    padded_inner = starts[-1] + gen_size
    pad_right = padded_inner - total_samples

    mix_padded = np.pad(mix, ((0, 0), (trim, pad_right + trim)), mode="constant")
    window = _periodic_hann(params.n_fft)
    ola_norm = _overlap_add_norm(window, params.dim_t, params.hop)

    # Raised-cosine fade on overlapped edges gives unit-sum blending with zero seams.
    fade = gen_size - step
    chunk_weight = np.ones(gen_size, dtype=np.float32)
    if fade > 0 and len(starts) > 1:
        ramp = 0.5 - 0.5 * np.cos(np.pi * np.arange(fade, dtype=np.float32) / fade)
        chunk_weight[:fade] = ramp
        chunk_weight[-fade:] = ramp[::-1]

    accum = np.zeros((2, padded_inner), dtype=np.float32)
    weight_sum = np.zeros(padded_inner, dtype=np.float32)

    input_name = session.get_inputs()[0].name
    fixed_batch = _effective_batch_size(session, batch_size)
    total_chunks = len(starts)

    for idx in range(0, total_chunks, fixed_batch):
        batch_starts = starts[idx:idx + fixed_batch]
        real_count = len(batch_starts)
        # Always pad to fixed_batch so MIGraphX compiles a single static tensor shape.
        wave_batch = np.zeros((fixed_batch, 2, chunk_size), dtype=np.float32)
        for bi, start in enumerate(batch_starts):
            wave_batch[bi] = mix_padded[:, start:start + chunk_size]

        spec_in = stft_mdx(wave_batch, params, window)
        spec_out = _apply_output_layout(session.run(None, {input_name: spec_in})[0], output_layout)
        wave_out = istft_mdx(spec_out, params, window, ola_norm)

        for bi, start in enumerate(batch_starts):
            interior = wave_out[bi, :, trim:chunk_size - trim]
            w = chunk_weight.copy()
            if idx + bi == 0 and fade > 0:
                w[:fade] = 1.0
            if idx + bi == total_chunks - 1 and fade > 0:
                w[-fade:] = 1.0
            accum[:, start:start + gen_size] += interior * w[None, :]
            weight_sum[start:start + gen_size] += w

        if on_progress is not None:
            on_progress(min(total_chunks, idx + real_count), total_chunks)

    primary = accum[:, :total_samples] / np.maximum(weight_sum[:total_samples], 1e-8)[None, :]
    return (primary * params.compensate).astype(np.float32)


def _cpu_worker_slice(args: tuple[str, str, np.ndarray, int, float]) -> tuple[int, np.ndarray]:
    model_str, data_str, segment, threads, overlap = args
    os.environ["OMP_NUM_THREADS"] = str(threads)
    os.environ["MKL_NUM_THREADS"] = str(threads)
    params = load_model_params(Path(model_str), Path(data_str))
    session, _ = _create_onnx_session(
        Path(model_str), prefer_gpu=False, migraphx_cache_dir=None, cpu_threads=threads,
    )
    return 0, _demix_array_with_session(segment, params, session, batch_size=CPU_BATCH_SIZE, overlap=overlap)


def _separate_cpu_multiworker(
    mix: np.ndarray,
    model_path: Path,
    model_data_path: Path,
    *,
    overlap: float,
    on_progress: Callable[[int, int], None] | None,
) -> np.ndarray:
    total = mix.shape[1]
    cpus = os.cpu_count() or 4
    n_workers = max(2, min(4, cpus // 2))
    threads_per_worker = max(1, cpus // n_workers)
    ov_samples = int(round(CPU_CHUNK_OVERLAP_SECONDS * SAMPLE_RATE))

    base_len = math.ceil(total / n_workers)
    ranges: list[tuple[int, int]] = []
    for index in range(n_workers):
        core_start = index * base_len
        core_end = min(total, (index + 1) * base_len)
        if core_start >= total:
            break
        ext_start = max(0, core_start - ov_samples)
        ext_end = min(total, core_end + ov_samples)
        ranges.append((ext_start, ext_end))

    results: dict[int, np.ndarray] = {}
    with ProcessPoolExecutor(max_workers=len(ranges)) as pool:
        future_map = {
            pool.submit(
                _cpu_worker_slice,
                (str(model_path), str(model_data_path), mix[:, s:e].copy(), threads_per_worker, overlap),
            ): idx
            for idx, (s, e) in enumerate(ranges)
        }
        done = 0
        for future in as_completed(future_map):
            idx = future_map[future]
            _, seg_out = future.result()
            results[idx] = seg_out
            done += 1
            if on_progress is not None:
                on_progress(done, len(ranges))

    accum = np.zeros_like(mix)
    weight = np.zeros(total, dtype=np.float32)
    for idx, (s, e) in enumerate(ranges):
        seg = results[idx]
        length = e - s
        w = np.ones(length, dtype=np.float32)
        if idx > 0:
            fade_l = min(ov_samples * 2, length)
            w[:fade_l] = 0.5 - 0.5 * np.cos(np.pi * np.arange(fade_l, dtype=np.float32) / fade_l)
        if idx < len(ranges) - 1:
            fade_r = min(ov_samples * 2, length)
            w[-fade_r:] = (0.5 - 0.5 * np.cos(np.pi * np.arange(fade_r, dtype=np.float32) / fade_r))[::-1]
        accum[:, s:e] += seg * w[None, :]
        weight[s:e] += w

    return (accum / np.maximum(weight, 1e-8)[None, :]).astype(np.float32)


def separate_stems(
    pcm_path: Path,
    model_path: Path,
    model_data_path: Path,
    vocals_out: Path,
    instrumental_out: Path,
    *,
    prefer_gpu: bool = True,
    migraphx_cache_dir: Path | None = None,
    overlap: float = DEFAULT_OVERLAP,
    on_backend: Callable[[str], None] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> str:
    """Separate PCM WAV into paired Vocals and Instrumental WAV files. Returns backend name."""
    params = load_model_params(model_path, model_data_path)
    mix, rate = read_stereo_wav(pcm_path)
    if rate != SAMPLE_RATE:
        raise ValueError(f"Expected {SAMPLE_RATE} Hz WAV, got {rate} Hz")

    duration = mix.shape[1] / float(SAMPLE_RATE)
    cpus = os.cpu_count() or 4

    primary: np.ndarray | None = None
    backend = "cpu"

    if prefer_gpu:
        session, backend = _create_onnx_session(
            model_path,
            prefer_gpu=True,
            migraphx_cache_dir=migraphx_cache_dir,
            cpu_threads=min(6, cpus),
        )
        if backend.startswith("gpu"):
            try:
                layout = _verify_gpu_layout(
                    session, model_path, params, batch_size=GPU_BATCH_SIZE, cache_dir=migraphx_cache_dir,
                )
                if layout is None:
                    print("karaoke_mdx gpu parity check failed, falling back to CPU", file=sys.stderr)
                    backend = "cpu"
                else:
                    if on_backend is not None:
                        on_backend(backend)
                    primary = _demix_array_with_session(
                        mix, params, session, batch_size=GPU_BATCH_SIZE, overlap=overlap,
                        output_layout=layout, on_progress=on_progress,
                    )
            except Exception as error:
                print(f"karaoke_mdx gpu inference fallback error={type(error).__name__}: {error}", file=sys.stderr)
                primary = None
                backend = "cpu"
        elif duration < CPU_CHUNK_MIN_SECONDS:
            if on_backend is not None:
                on_backend("cpu")
            primary = _demix_array_with_session(
                mix, params, session, batch_size=CPU_BATCH_SIZE, overlap=overlap, on_progress=on_progress,
            )

    if primary is None:
        if duration >= CPU_CHUNK_MIN_SECONDS and cpus >= 4:
            backend = "cpu-workers"
            if on_backend is not None:
                on_backend(backend)
            primary = _separate_cpu_multiworker(
                mix, model_path, model_data_path, overlap=overlap, on_progress=on_progress,
            )
        else:
            backend = "cpu"
            if on_backend is not None:
                on_backend(backend)
            session, _ = _create_onnx_session(
                model_path, prefer_gpu=False, migraphx_cache_dir=None, cpu_threads=min(6, cpus),
            )
            primary = _demix_array_with_session(
                mix, params, session, batch_size=CPU_BATCH_SIZE, overlap=overlap, on_progress=on_progress,
            )

    secondary = (mix - primary).astype(np.float32)
    if params.primary_stem.lower() == "vocals":
        vocals, instrumental = primary, secondary
    else:
        instrumental, vocals = primary, secondary

    write_stereo_wav(vocals_out, vocals, SAMPLE_RATE)
    write_stereo_wav(instrumental_out, instrumental, SAMPLE_RATE)
    return backend
