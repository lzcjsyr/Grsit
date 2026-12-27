"""Test-only audio/video analysis utilities (kept out of production media modules)."""
from __future__ import annotations

import math
import os
import subprocess
from typing import Any, Dict

import numpy as np

from core.infra.media.ffmpeg import ffmpeg_executable, run_cancellable_subprocess
from core.shared import VideoProcessingError


def analyze_audio_peaks(media_path: str | os.PathLike[str]) -> Dict[str, Any]:
    """Measure final AAC loudness, ebur128 True Peak, and decoded float32 PCM peaks."""
    ffmpeg = ffmpeg_executable()
    if not ffmpeg:
        raise VideoProcessingError("未找到 FFmpeg，无法分析音频峰值")

    res = run_cancellable_subprocess(
        [ffmpeg, "-hide_banner", "-i", str(media_path), "-af", "volumedetect,ebur128=peak=true", "-f", "null", "-"],
        capture_stderr=True,
        check=False,
    )
    stats: Dict[str, Any] = {}
    for line in (res.stderr or "").splitlines():
        s = line.strip()
        if "max_volume:" in s:
            stats["max_volume_db"] = float(s.split("max_volume:")[1].strip().split()[0])
        elif "mean_volume:" in s:
            stats["mean_volume_db"] = float(s.split("mean_volume:")[1].strip().split()[0])
        elif "histogram_0db:" in s:
            stats["samples_at_0db"] = int(s.split("histogram_0db:")[1].strip().split()[0])
        elif s.startswith("I:") and "LUFS" in s:
            stats["integrated_lufs"] = float(s.split("I:")[1].strip().split()[0])
        elif s.startswith("Peak:") and "dBFS" in s:
            stats["true_peak_dbfs"] = float(s.split("Peak:")[1].strip().split()[0])

    raw = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(media_path), "-vn", "-f", "f32le", "-acodec", "pcm_f32le", "pipe:1"],
        capture_output=True,
        check=True,
        stdin=subprocess.DEVNULL,
    ).stdout
    if raw:
        samples = np.frombuffer(raw, dtype=np.float32)
        abs_samples = np.abs(samples)
        peak_lin = float(np.max(abs_samples)) if abs_samples.size else 0.0
        peak_db = 20.0 * math.log10(peak_lin) if peak_lin > 1e-12 else -120.0
        stats["float_peak_linear"] = round(peak_lin, 5)
        stats["float_peak_dbfs"] = round(peak_db, 2)
        stats["float_samples_over_1_0"] = int(np.sum(abs_samples > 1.0))
        stats["float_samples_over_0_99"] = int(np.sum(abs_samples > 0.99))
    return stats


def extract_frame_rgb_at_index(
    video_path: str | os.PathLike[str],
    frame_index: int,
    width: int,
    height: int,
) -> np.ndarray:
    """Decode exact 0-based frame *frame_index* as ``(height, width, 3)`` uint8 RGB."""
    ffmpeg = ffmpeg_executable()
    raw = subprocess.run(
        [
            ffmpeg, "-v", "error", "-i", str(video_path),
            "-vf", f"select=eq(n\\,{frame_index}),scale={width}:{height}",
            "-fps_mode", "passthrough", "-frames:v", "1",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ],
        capture_output=True,
        check=True,
        stdin=subprocess.DEVNULL,
    ).stdout
    return np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 3)


def dominant_frequency_hz(pcm_mono: np.ndarray, sample_rate: int) -> float:
    """Estimate dominant tone frequency of a 1D PCM slice via real FFT."""
    if pcm_mono.size < 64:
        return 0.0
    windowed = pcm_mono.astype(np.float64) * np.hanning(pcm_mono.size)
    spectrum = np.abs(np.fft.rfft(windowed))
    freqs = np.fft.rfftfreq(pcm_mono.size, d=1.0 / float(sample_rate))
    return float(freqs[int(np.argmax(spectrum))])
