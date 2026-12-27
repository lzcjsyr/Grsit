"""Single-pass FFmpeg audio mixing, zero-latency limiting, and fast -c:v copy remux.

Handles heterogeneous narration sample rates/channel layouts safely before concat
demuxing, escapes special paths (including single quotes) for ffconcat, and supports
verify-before-replace atomic remuxing.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
import os
from pathlib import Path
import threading
import time
import wave
from typing import List, Optional, Sequence, Tuple

from core.domain.composition_plan import CompositionPlan
from core.infra.media.ffmpeg import (
    check_cancelled,
    ffmpeg_executable,
    format_ffconcat_path,
    hold_bgm_cache_file,
    normalize_loudness,
    register_temp_file,
    run_cancellable_subprocess,
    unregister_temp_file,
)
from core.shared import VideoProcessingError

# Default lookahead limiter ceiling (~ -1.0 dBFS) leaving headroom for AAC inter-sample peaks.
DEFAULT_ALIMITER_LIMIT = 0.89
_TARGET_SAMPLE_RATE = 48000
_TARGET_CHANNELS = 2
_TARGET_SAMPWIDTH = 2  # pcm_s16le


@dataclass(frozen=True)
class AudioMixResult:
    audio_path: Path
    mix_seconds: float
    used_bgm: bool
    used_limiter: bool
    limiter_limit: float


def _ducking_params(strength: float, smooth_seconds: float) -> Tuple[float, float, float]:
    """Map legacy ducking strength/smoothness to FFmpeg sidechaincompress parameters."""
    s = max(0.05, min(0.95, float(strength or 0.5)))
    ratio = round(2.0 + s * 10.0, 2)  # 0.5 -> 7:1, 0.7 -> 9:1
    smooth_ms = max(10.0, min(500.0, float(smooth_seconds or 0.12) * 1000.0))
    attack_ms = max(5.0, min(80.0, round(smooth_ms * 0.25, 1)))
    release_ms = max(50.0, min(1000.0, round(smooth_ms * 2.0, 1)))
    return ratio, attack_ms, release_ms


def _wav_format_tuple(path: str) -> Optional[Tuple[int, int, int, str]]:
    """Return ``(nchannels, framerate, sampwidth, comptype)`` for standard WAVs, else None."""
    p = Path(path)
    if p.suffix.lower() != ".wav":
        return None
    try:
        with wave.open(str(p), "rb") as wf:
            return (wf.getnchannels(), wf.getframerate(), wf.getsampwidth(), wf.getcomptype())
    except Exception:
        return None


def _prepare_uniform_narration_files(
    narration_files: Sequence[str],
    work_dir: Path,
    *,
    ffmpeg: str,
    cancel_event: Optional[threading.Event],
) -> List[Path]:
    """Ensure all narration segments share identical stream parameters before concat demuxing.

    Fast path: if every segment is a standard PCM WAV with identical
    ``(channels, sample_rate, sample_width)``, zero extra conversion is performed.
    Heterogeneous path: only segments that differ from the common target format
    (48kHz stereo PCM s16le) are converted in parallel into *work_dir*.
    """
    if len(narration_files) <= 1:
        return [Path(p).resolve() for p in narration_files]

    formats = [_wav_format_tuple(p) for p in narration_files]
    if all(fmt is not None for fmt in formats) and len(set(formats)) == 1:
        return [Path(p).resolve() for p in narration_files]

    # Heterogeneous sample rates/channels/codecs detected: normalize non-conforming segments
    # to 48kHz stereo s16le WAV so concat demuxer never shifts pitch or truncates audio.
    target_fmt = (_TARGET_CHANNELS, _TARGET_SAMPLE_RATE, _TARGET_SAMPWIDTH, "NONE")
    norm_dir = work_dir / "narration_uniform"
    norm_dir.mkdir(parents=True, exist_ok=True)

    resolved: List[Optional[Path]] = [None] * len(narration_files)
    to_convert: List[Tuple[int, str, Path]] = []
    for idx, (raw_path, fmt) in enumerate(zip(narration_files, formats)):
        if fmt == target_fmt:
            resolved[idx] = Path(raw_path).resolve()
        else:
            to_convert.append((idx, raw_path, norm_dir / f"seg_{idx:04d}.wav"))

    def _convert_one(item: Tuple[int, str, Path]) -> Tuple[int, Path]:
        idx, src_path, dst_path = item
        check_cancelled(cancel_event)
        run_cancellable_subprocess(
            [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
                "-i", str(src_path),
                "-vn", "-c:a", "pcm_s16le",
                "-ar", str(_TARGET_SAMPLE_RATE),
                "-ac", str(_TARGET_CHANNELS),
                str(dst_path),
            ],
            cancel_event=cancel_event,
            check=True,
        )
        return idx, dst_path

    workers = min(8, os.cpu_count() or 4, max(1, len(to_convert)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for idx, dst_path in ex.map(_convert_one, to_convert):
            resolved[idx] = dst_path

    return [p for p in resolved if p is not None]


def mix_master_audio(
    plan: CompositionPlan,
    work_dir: Path,
    *,
    project_root: Optional[str] = None,
    limiter_limit: float = DEFAULT_ALIMITER_LIMIT,
    use_limiter: bool = True,
    cancel_event: Optional[threading.Event] = None,
) -> AudioMixResult:
    """Mix sequential narration + optional loudnorm BGM into ``master_audio.wav``."""
    check_cancelled(cancel_event)
    t0 = time.perf_counter()
    ffmpeg = ffmpeg_executable()
    if not ffmpeg:
        raise VideoProcessingError("未找到 FFmpeg，无法合成音轨")

    narration_files = [seg.audio_path for seg in plan.segments if seg.audio_path]
    bgm_effective = plan.bgm_path
    if bgm_effective and plan.bgm_normalize_loudness:
        bgm_effective = normalize_loudness(
            bgm_effective,
            project_root or str(work_dir),
            target_loudness=plan.bgm_target_loudness,
            loudness_range=plan.bgm_loudness_range,
            enabled=True,
            cancel_event=cancel_event,
            use_cache=True,
        )

    check_cancelled(cancel_event)
    work_dir.mkdir(parents=True, exist_ok=True)
    master_audio = work_dir / "master_audio.wav"
    expected_samples = (
        max(1, round(plan.total_frames * _TARGET_SAMPLE_RATE / float(plan.fps)))
        if plan.total_frames > 0
        else max(1, round(max(0.001, plan.total_duration) * _TARGET_SAMPLE_RATE))
    )
    limit_val = max(0.5, min(0.99, float(limiter_limit)))
    limiter_clause = f",alimiter=limit={limit_val:.3f}:level=0:latency=1" if use_limiter else ""

    # Pin BGM cache across processes by hardlinking into this job's private work_dir when possible.
    bgm_input = bgm_effective
    if bgm_effective and os.path.isfile(bgm_effective):
        job_bgm_link = work_dir / f"bgm_input{Path(bgm_effective).suffix or '.wav'}"
        with suppress(OSError):
            os.link(bgm_effective, job_bgm_link)
            bgm_input = str(job_bgm_link)

    cmd: List[str] = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin"]

    if narration_files:
        uniform_files = _prepare_uniform_narration_files(
            narration_files, work_dir, ffmpeg=ffmpeg, cancel_event=cancel_event
        )
        narration_concat = work_dir / "narration.ffconcat"
        narration_concat.write_text(
            "ffconcat version 1.0\n"
            + "".join(f"file {format_ffconcat_path(p, resolve=True)}\n" for p in uniform_files),
            encoding="utf-8",
        )
        cmd += ["-f", "concat", "-safe", "0", "-i", str(narration_concat)]
        if bgm_input:
            cmd += ["-stream_loop", "-1", "-i", str(bgm_input)]
            fc = (
                f"[0:a]aresample={_TARGET_SAMPLE_RATE},aformat=channel_layouts=stereo,"
                f"volume={plan.narration_volume:.6f},"
                f"apad=whole_len={expected_samples},atrim=start_sample=0:end_sample={expected_samples},asetpts=PTS-STARTPTS[narr];"
                f"[1:a]aresample={_TARGET_SAMPLE_RATE},aformat=channel_layouts=stereo,"
                f"atrim=start_sample=0:end_sample={expected_samples},asetpts=PTS-STARTPTS,volume={plan.bgm_volume:.6f}[bgm];"
            )
            if plan.audio_ducking_enabled:
                ratio, attack_ms, release_ms = _ducking_params(
                    plan.audio_ducking_strength, plan.audio_ducking_smooth_seconds
                )
                fc += (
                    "[narr]asplit=2[narr_mix][narr_sc];"
                    f"[bgm][narr_sc]sidechaincompress=threshold=0.04:ratio={ratio}:attack={attack_ms}:release={release_ms}[bgm_duck];"
                    f"[narr_mix][bgm_duck]amix=inputs=2:duration=first:normalize=0{limiter_clause}[aout]"
                )
            else:
                fc += f"[narr][bgm]amix=inputs=2:duration=first:normalize=0{limiter_clause}[aout]"
        else:
            fc = (
                f"[0:a]aresample={_TARGET_SAMPLE_RATE},aformat=channel_layouts=stereo,"
                f"volume={plan.narration_volume:.6f},"
                f"apad=whole_len={expected_samples},atrim=start_sample=0:end_sample={expected_samples},asetpts=PTS-STARTPTS"
                f"{limiter_clause}[aout]"
            )
    elif bgm_input:
        cmd += ["-stream_loop", "-1", "-i", str(bgm_input)]
        fc = (
            f"[0:a]aresample={_TARGET_SAMPLE_RATE},aformat=channel_layouts=stereo,"
            f"atrim=start_sample=0:end_sample={expected_samples},asetpts=PTS-STARTPTS,volume={plan.bgm_volume:.6f}"
            f"{limiter_clause}[aout]"
        )
    else:
        cmd += ["-f", "lavfi", "-i", f"anullsrc=r={_TARGET_SAMPLE_RATE}:cl=stereo"]
        fc = f"[0:a]atrim=start_sample=0:end_sample={expected_samples},asetpts=PTS-STARTPTS[aout]"

    cmd += [
        "-filter_complex", fc,
        "-map", "[aout]",
        "-c:a", "pcm_s16le", "-ar", str(_TARGET_SAMPLE_RATE), "-ac", str(_TARGET_CHANNELS),
        str(master_audio),
    ]
    with hold_bgm_cache_file(bgm_effective):
        run_cancellable_subprocess(cmd, cancel_event=cancel_event, check=True)

    # Verify raw mixed PCM sample count directly against CompositionPlan (sample-level precision).
    with wave.open(str(master_audio), "rb") as wf:
        actual_samples = wf.getnframes()
        actual_rate = wf.getframerate()
    if actual_rate != _TARGET_SAMPLE_RATE:
        raise VideoProcessingError(
            f"母版音轨采样率异常：期望 {_TARGET_SAMPLE_RATE}Hz，实际 {actual_rate}Hz"
        )
    max_sample_diff = 48  # <= 1.0 ms at 48 kHz (exact integer atrim normally produces 0)
    if abs(actual_samples - expected_samples) > max_sample_diff:
        raise VideoProcessingError(
            f"母版音轨采样点数校验失败：期望 {expected_samples} 采样点，"
            f"实际 {actual_samples} 采样点（偏差 {actual_samples - expected_samples}）"
        )

    return AudioMixResult(
        audio_path=master_audio,
        mix_seconds=round(time.perf_counter() - t0, 3),
        used_bgm=bool(bgm_effective),
        used_limiter=bool(use_limiter),
        limiter_limit=limit_val,
    )


def remux_audio_to_temp(
    existing_video_path: str | os.PathLike[str],
    audio_wav_path: str | os.PathLike[str],
    temp_output_path: str | os.PathLike[str],
    *,
    audio_bitrate: str = "256k",
    cancel_event: Optional[threading.Event] = None,
) -> float:
    """Remux *existing_video_path* (``-c:v copy``) with *audio_wav_path* into *temp_output_path*.

    Caller is responsible for validating *temp_output_path* before atomically
    replacing the destination file, and cleaning it up on failure.
    """
    check_cancelled(cancel_event)
    t0 = time.perf_counter()
    ffmpeg = ffmpeg_executable()
    if not ffmpeg:
        raise VideoProcessingError("未找到 FFmpeg，无法快速音频重封装")

    tmp_out = Path(temp_output_path)
    tmp_out.parent.mkdir(parents=True, exist_ok=True)
    tmp_out.unlink(missing_ok=True)
    register_temp_file(tmp_out)
    try:
        cmd = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-i", str(existing_video_path),
            "-i", str(audio_wav_path),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", audio_bitrate,
            "-shortest", "-movflags", "+faststart",
            str(tmp_out),
        ]
        run_cancellable_subprocess(cmd, cancel_event=cancel_event, check=True)
        if not tmp_out.is_file():
            raise VideoProcessingError("音频重封装完成但未生成输出文件")
    except Exception:
        unregister_temp_file(tmp_out)
        with suppress(OSError):
            tmp_out.unlink(missing_ok=True)
        raise
    return round(time.perf_counter() - t0, 3)
