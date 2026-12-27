"""Shared cross-platform H.264 hardware-first encoding strategy for Step 5 media export.

Extends the platform probing contract from ``core.infra.motion.encoding`` with
real output fps, Step 5 quality/auto bitrate modes, profile/level selection,
and cancellation-safe fallback semantics.
"""
from __future__ import annotations

from functools import lru_cache
import os
import subprocess
import sys
import threading
from typing import List, Optional

from core.infra.media.ffmpeg import ExportCancelledError, check_cancelled, ffmpeg_executable, run_cancellable_subprocess


def hardware_candidates(platform: Optional[str] = None) -> List[str]:
    """Return ordered H.264 hardware encoder candidates for *platform*."""
    plat = platform or sys.platform
    if plat == "darwin":
        return ["h264_videotoolbox"]
    if plat.startswith("linux"):
        return ["h264_nvenc", "h264_qsv", "h264_amf", "h264_vaapi"]
    return ["h264_nvenc", "h264_qsv", "h264_amf"]


def h264_profile_level_params(width: int, height: int) -> List[str]:
    """Select compatible H.264 profile/level flags based on frame size."""
    if width and height:
        if width > 2560 or height > 1440:
            return ["-profile:v", "high", "-level", "5.2"]
        if width > 1920 or height > 1080:
            return ["-profile:v", "high", "-level", "5.1"]
        if width > 1280 or height > 720:
            return ["-profile:v", "main", "-level", "4.1"]
        return ["-profile:v", "main", "-level", "3.1"]
    return ["-profile:v", "main"]


def _quality_to_cq(quality_level: int) -> int:
    """Map Step 5 quality_level (0..100, higher=better) to CQ/QP (lower=better)."""
    q = max(0, min(100, int(quality_level)))
    # quality 70 -> ~20, quality 86 -> ~17, quality 50 -> ~24
    return max(14, min(32, int(round(34 - q * 0.2))))


def _auto_bitrate_values(width: int, height: int, fps: int) -> tuple[str, str]:
    """Match legacy Step 5 bitrate policy and scale cleanly above 1080p."""
    pixels = max(1, int(width) * int(height))
    if pixels > 1920 * 1080:
        return ("18M", "27M") if fps >= 24 else ("10M", "15M")
    if pixels > 1280 * 720:
        return ("12M", "18M") if fps >= 24 else ("6M", "9M")
    if fps >= 24:
        return ("8M", "12M")
    return ("3M", "6M")


def build_encoder_args(
    encoder: str,
    width: int,
    height: int,
    *,
    fps: int = 30,
    bitrate_mode: str = "auto",
    quality_level: int = 65,
) -> List[str]:
    """Build FFmpeg video encoder arguments for *encoder* using Step 5 settings."""
    mode = (bitrate_mode or "auto").strip().lower()
    quality = max(0, min(100, int(quality_level)))

    if encoder == "libx264":
        crf = str(_quality_to_cq(quality)) if mode == "quality" else ("20" if fps >= 24 else "25")
        return ["-c:v", "libx264", "-preset", "medium", "-crf", crf, "-pix_fmt", "yuv420p"]

    if encoder == "h264_videotoolbox":
        args = ["-c:v", "h264_videotoolbox", *h264_profile_level_params(width, height), "-pix_fmt", "yuv420p"]
        if mode == "quality":
            args.extend(["-q:v", str(quality)])
        else:
            bitrate, bufsize = _auto_bitrate_values(width, height, fps)
            args.extend(["-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize])
        return args

    if encoder == "h264_nvenc":
        args = ["-c:v", "h264_nvenc", "-preset", "p4", "-pix_fmt", "yuv420p"]
        if mode == "quality":
            args.extend(["-rc", "vbr", "-cq", str(_quality_to_cq(quality)), "-b:v", "0"])
        else:
            bitrate, bufsize = _auto_bitrate_values(width, height, fps)
            args.extend(["-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize])
        return args

    if encoder == "h264_qsv":
        args = ["-c:v", "h264_qsv", "-pix_fmt", "yuv420p"]
        if mode == "quality":
            args.extend(["-global_quality", str(_quality_to_cq(quality))])
        else:
            bitrate, bufsize = _auto_bitrate_values(width, height, fps)
            args.extend(["-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize])
        return args

    if encoder == "h264_amf":
        args = ["-c:v", "h264_amf", "-pix_fmt", "yuv420p"]
        if mode == "quality":
            qp = str(_quality_to_cq(quality))
            args.extend(["-rc", "cqp", "-qp_i", qp, "-qp_p", qp])
        else:
            bitrate, bufsize = _auto_bitrate_values(width, height, fps)
            args.extend(["-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize])
        return args

    if encoder == "h264_vaapi":
        args = ["-c:v", "h264_vaapi"]
        if mode == "quality":
            args.extend(["-qp", str(_quality_to_cq(quality))])
        else:
            bitrate, bufsize = _auto_bitrate_values(width, height, fps)
            args.extend(["-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize])
        return args

    raise ValueError(f"Unsupported H.264 encoder: {encoder}")


def select_video_encoder(
    width: int,
    height: int,
    *,
    fps: int = 30,
    bitrate_mode: str = "auto",
    quality_level: int = 65,
    executable: Optional[str] = None,
    platform: Optional[str] = None,
    requested: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
) -> str:
    """Probe and select the best usable H.264 encoder at the real target dimensions."""
    check_cancelled(cancel_event)
    exe = executable or ffmpeg_executable() or "ffmpeg"
    plat = platform or sys.platform
    req = (requested if requested is not None else os.environ.get("AIGC_VIDEO_ENCODER", "auto")).strip().lower()
    if cancel_event is None:
        return _select_video_encoder_cached(exe, int(width), int(height), int(fps), bitrate_mode, int(quality_level), plat, req)
    return _probe_video_encoder(exe, int(width), int(height), int(fps), bitrate_mode, int(quality_level), plat, req, cancel_event)


@lru_cache(maxsize=32)
def _select_video_encoder_cached(
    executable: str,
    width: int,
    height: int,
    fps: int,
    bitrate_mode: str,
    quality_level: int,
    platform: str,
    requested: str,
) -> str:
    return _probe_video_encoder(executable, width, height, fps, bitrate_mode, quality_level, platform, requested, None)


def _probe_video_encoder(
    executable: str,
    width: int,
    height: int,
    fps: int,
    bitrate_mode: str,
    quality_level: int,
    platform: str,
    requested: str,
    cancel_event: Optional[threading.Event],
) -> str:
    if requested == "software":
        return "libx264"

    allowed = {"auto", "libx264", *hardware_candidates(platform)}
    if requested not in allowed:
        raise ValueError(f"Unsupported video encoder for {platform}: {requested}")

    if requested == "libx264":
        return "libx264"

    to_try = hardware_candidates(platform) if requested == "auto" else [requested]
    failures: List[str] = []
    for encoder in to_try:
        check_cancelled(cancel_event)
        try:
            probe_cmd = [
                executable, "-nostdin", "-v", "error",
                "-f", "lavfi", "-i", f"color=s={width}x{height}:r={max(1, fps)}",
                "-frames:v", "1", "-an",
                *build_encoder_args(
                    encoder, width, height, fps=fps, bitrate_mode=bitrate_mode, quality_level=quality_level
                ),
                "-f", "null", "-",
            ]
            res = run_cancellable_subprocess(
                probe_cmd,
                cancel_event=cancel_event,
                timeout=15,
                capture_stderr=True,
                check=False,
            )
            if res.returncode == 0:
                return encoder
            lines = (res.stderr or "").strip().splitlines()
            failures.append(f"{encoder}: {lines[-1] if lines else 'probe failed'}")
        except ExportCancelledError:
            raise
        except (OSError, subprocess.TimeoutExpired) as exc:
            failures.append(f"{encoder}: {exc}")

    if failures:
        print("硬件编码探测不可用，回退 libx264；原因：" + "; ".join(failures), flush=True)
    return "libx264"


select_video_encoder.cache_clear = _select_video_encoder_cached.cache_clear  # type: ignore[attr-defined]
