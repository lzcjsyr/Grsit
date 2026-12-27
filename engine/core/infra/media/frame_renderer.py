"""Bounded sliding-window multi-threaded PIL frame renderer + lazy FFmpeg video decoder.

Key guarantees:
- Resolution-adaptive concurrency: 720p/1080p defaults up to 6 workers; >=1440p caps
  at 4 workers with a tighter in-flight window to avoid memory bandwidth contention.
- Strict bounded sliding window (deque of futures, never executor.map) keeps peak RSS
  flat regardless of video length.
- Source-metadata-aware color handling: video decoding only applies ``bt709`` matrix
  conversion when the source video explicitly reports ``color_space == 'bt709'``.
- Tail freeze segments reuse the exact last emitted frame from the final content segment
  so cropped videos never jump to discarded frames at the end.
- Corrupt or unreadable video clips raise ``VideoProcessingError`` immediately instead
  of silently emitting black frames.
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
import os
import subprocess
import tempfile
import threading
from typing import Any, BinaryIO, Dict, Optional, Tuple

import numpy as np
from PIL import Image

from core.domain.composition_plan import CompositionPlan, SegmentPlan, TransitionPlan
from core.infra.media.ffmpeg import (
    check_cancelled,
    ffmpeg_executable,
    register_subprocess,
    unregister_subprocess,
)
from core.shared import VideoProcessingError


def select_render_concurrency(
    width: int,
    height: int,
    *,
    configured_workers: int = 0,
) -> Tuple[int, int]:
    """Select ``(workers, max_in_flight)`` dynamically based on CPU and resolution."""
    env_override = os.environ.get("GRIST_COMPOSER_WORKERS", "").strip()
    if env_override.isdigit() and int(env_override) > 0:
        workers = int(env_override)
    elif configured_workers > 0:
        workers = int(configured_workers)
    else:
        cpu = os.cpu_count() or 4
        pixels = max(1, int(width) * int(height))
        if pixels >= 2560 * 1440:
            # High-res (1440p/4K): Phase 0 confirmed 4 workers beats 6 on memory bandwidth.
            workers = min(4, max(2, cpu))
        else:
            # 720p/1080p: 6 workers saturates Apple Silicon & modern desktops cleanly.
            workers = min(6, max(2, cpu))

    pixels = max(1, int(width) * int(height))
    if pixels >= 3840 * 2160:
        max_in_flight = max(workers + 1, 4)
    elif pixels >= 2560 * 1440:
        max_in_flight = max(workers + 2, 6)
    else:
        max_in_flight = max(workers + 4, 8)
    return workers, max_in_flight


def aspect_fill_resize_pil(img: Image.Image, target_size: Tuple[int, int]) -> Image.Image:
    """Aspect-fill resize + center crop using high-quality Lanczos resampling."""
    tw, th = target_size
    ow, oh = img.size
    if ow == tw and oh == th:
        return img
    sw, sh = tw / ow, th / oh
    if sw > sh:
        nw, nh = tw, int(oh * sw)
        out = img.resize((nw, nh), Image.Resampling.LANCZOS)
        if nh > th:
            y0 = (nh - th) // 2
            out = out.crop((0, y0, tw, y0 + th))
        return out
    nh, nw = th, int(ow * sh)
    out = img.resize((nw, nh), Image.Resampling.LANCZOS)
    if nw > tw:
        x0 = (nw - tw) // 2
        out = out.crop((x0, 0, x0 + tw, th))
    return out


class _ImageFrameSource:
    """PIL bicubic subpixel zoom source (releases GIL in ImagingResample)."""

    def __init__(self, path: str, target_size: Tuple[int, int], duration: float, zoom_ratio: float):
        self.target_size = target_size
        self.duration = max(1e-6, float(duration))
        self.zoom_ratio = float(zoom_ratio or 1.0)
        with Image.open(path) as opened:
            self.source_image: Optional[Image.Image] = opened.convert("RGB").copy()

        if self.zoom_ratio <= 1.0 + 1e-9:
            self.static_bytes: Optional[bytes] = aspect_fill_resize_pil(self.source_image, target_size).tobytes()
            self.source_image.close()
            self.source_image = None
        else:
            self.static_bytes = None
            tw, th = target_size
            sw, sh = self.source_image.size
            t_aspect = tw / th
            s_aspect = sw / sh
            if s_aspect > t_aspect:
                self.crop_h = float(sh)
                self.crop_w = self.crop_h * t_aspect
                cx1, cy1 = (sw - self.crop_w) / 2.0, 0.0
            else:
                self.crop_w = float(sw)
                self.crop_h = self.crop_w / t_aspect
                cx1, cy1 = 0.0, (sh - self.crop_h) / 2.0
            self.center_x = cx1 + self.crop_w / 2.0
            self.center_y = cy1 + self.crop_h / 2.0

    def render_at_time(self, t_sec: float) -> bytes:
        if self.static_bytes is not None:
            return self.static_bytes
        assert self.source_image is not None
        progress = max(0.0, min(1.0, float(t_sec) / self.duration))
        scale = 1.0 + (self.zoom_ratio - 1.0) * progress
        vw = self.crop_w / scale
        vh = self.crop_h / scale
        box = (
            self.center_x - vw / 2.0,
            self.center_y - vh / 2.0,
            self.center_x + vw / 2.0,
            self.center_y + vh / 2.0,
        )
        return self.source_image.resize(self.target_size, Image.Resampling.BICUBIC, box=box).tobytes()

    def close(self) -> None:
        if self.source_image is not None:
            with suppress(Exception):
                self.source_image.close()
            self.source_image = None
        self.static_bytes = None


class _VideoFrameSource:
    """Lazy per-segment FFmpeg decoder producing exact RGB24 frames.

    Captures decoder stderr into a TemporaryFile and fails loudly if the clip
    cannot produce valid frames or FFmpeg exits with a decode error—never
    silently emitting black frames.
    """

    def __init__(
        self,
        seg: SegmentPlan,
        width: int,
        height: int,
        fps: int,
        *,
        extra_pre: int = 0,
        extra_post: int = 0,
    ):
        ffmpeg = ffmpeg_executable()
        if not ffmpeg:
            raise VideoProcessingError("未找到 FFmpeg，无法解码视频素材")

        self.media_path = seg.media_path
        self.frame_bytes = width * height * 3
        self.extra_pre = max(0, int(extra_pre))
        self.first_frame: Optional[bytes] = None
        self.last_frame: Optional[bytes] = None
        self._consumed = 0
        self._eof_reached = False
        self._eof_pad_frames = 0
        # Allow minor container rounding padding (up to ~0.25s, min 3 frames); fail loudly
        # if a truncated video ends far short of its planned duration.
        self._max_eof_pad_frames = max(3, int(round(fps * 0.25)))
        self.proc: Optional[subprocess.Popen] = None
        self._stderr_file = tempfile.TemporaryFile(mode="w+b")

        target_dur = max(1e-3, seg.duration)
        orig_dur = seg.source_duration if seg.source_duration > 1e-3 else target_dur

        vf_parts = [
            f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos",
            f"crop={width}:{height}",
            "setsar=1",
        ]

        if seg.role == "opening" and orig_dur < target_dur - 1e-3:
            vf_parts.append(f"tpad=stop_mode=clone:stop_duration={target_dur - orig_dur + 1.0:.4f}")
        elif orig_dur < target_dur - 1e-3:
            pts_factor = target_dur / orig_dur
            vf_parts.append(f"setpts={pts_factor:.6f}*PTS")
        elif orig_dur > target_dur + 1e-3 and seg.video_align_mode == "compress":
            pts_factor = target_dur / orig_dur
            vf_parts.append(f"setpts={pts_factor:.6f}*PTS")

        if extra_post > 0:
            vf_parts.append(f"tpad=stop_mode=clone:stop_duration={extra_post / float(fps) + 0.5:.4f}")

        vf_parts.append(f"fps={fps}")

        # Only force explicit BT.709 color matrix when source metadata declares bt709.
        if (seg.source_color_space or "").lower() == "bt709":
            vf_parts.append("scale=in_color_matrix=bt709:out_color_matrix=bt709,format=rgb24")
        else:
            vf_parts.append("format=rgb24")

        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-xerror", "-nostdin",
            "-i", seg.media_path,
            "-an",
            "-vf", ",".join(vf_parts),
            "-f", "rawvideo", "-pix_fmt", "rgb24",
            "pipe:1",
        ]
        try:
            self.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=self._stderr_file,
                stdin=subprocess.DEVNULL,
            )
            register_subprocess(self.proc)
        except Exception:
            with suppress(Exception):
                self._stderr_file.close()
            raise

    def _stderr_detail(self) -> str:
        try:
            self._stderr_file.seek(0)
            return self._stderr_file.read().decode("utf-8", "replace").strip()
        except Exception:
            return ""

    def read_next_frame(self) -> bytes:
        if self.extra_pre > 0 and self._consumed < self.extra_pre:
            if self.first_frame is None:
                self.first_frame = self._read_raw()
            self._consumed += 1
            return self.first_frame
        if self.first_frame is not None and self._consumed == self.extra_pre:
            self._consumed += 1
            return self.first_frame
        frame = self._read_raw()
        self._consumed += 1
        return frame

    def _read_raw(self) -> bytes:
        if self._eof_reached:
            assert self.last_frame is not None
            self._eof_pad_frames += 1
            if self._eof_pad_frames > self._max_eof_pad_frames:
                raise VideoProcessingError(
                    f"视频素材提前结束（缺失超过 {self._eof_pad_frames} 帧）: {os.path.basename(self.media_path)}"
                )
            return self.last_frame

        assert self.proc is not None and self.proc.stdout is not None
        chunks = []
        remaining = self.frame_bytes
        while remaining > 0:
            part = self.proc.stdout.read(remaining)
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
        buf = b"".join(chunks)
        if len(buf) == self.frame_bytes:
            self.last_frame = buf
            return buf

        # EOF reached: inspect exit status to distinguish clean tail boundary from decode failure.
        self._eof_reached = True
        rc = self.proc.wait(timeout=5.0)
        detail = self._stderr_detail()

        if len(buf) > 0:
            raise VideoProcessingError(
                f"视频素材解码中断（截断帧）: {os.path.basename(self.media_path)}"
                + (f" — {detail}" if detail else "")
            )
        if rc != 0:
            raise VideoProcessingError(
                f"视频素材解码失败 (rc={rc}): {os.path.basename(self.media_path)}"
                + (f" — {detail}" if detail else "")
            )
        if self.last_frame is None:
            raise VideoProcessingError(
                f"视频素材未解出任何有效画面: {os.path.basename(self.media_path)}"
                + (f" — {detail}" if detail else "")
            )
        self._eof_pad_frames += 1
        return self.last_frame

    def close(self) -> None:
        if self.proc is not None:
            proc = self.proc
            self.proc = None
            try:
                if proc.stdout:
                    with suppress(Exception):
                        proc.stdout.close()
                if proc.poll() is None:
                    with suppress(OSError):
                        proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        with suppress(OSError):
                            proc.kill()
                        with suppress(Exception):
                            proc.wait(timeout=2.0)
            finally:
                unregister_subprocess(proc)
        if self._stderr_file is not None:
            with suppress(Exception):
                self._stderr_file.close()
            self._stderr_file = None  # type: ignore[assignment]


def _blend_transition_frame(
    frame1_bytes: bytes,
    frame2_bytes: bytes,
    width: int,
    height: int,
    progress: float,
    style: str,
) -> bytes:
    """Blend two RGB24 frames inside an audio-driven pure visual transition window."""
    a1 = np.frombuffer(frame1_bytes, dtype=np.uint8).reshape(height, width, 3)
    a2 = np.frombuffer(frame2_bytes, dtype=np.uint8).reshape(height, width, 3)
    p = max(0.0, min(1.0, float(progress)))

    if style == "fade_black":
        if p < 0.5:
            alpha = 1.0 - p * 2.0
            return (a1.astype(np.float32) * alpha + 0.5).astype(np.uint8).tobytes()
        alpha = (p - 0.5) * 2.0
        return (a2.astype(np.float32) * alpha + 0.5).astype(np.uint8).tobytes()

    if style == "fade_white":
        if p < 0.5:
            alpha = p * 2.0
            return (a1.astype(np.float32) * (1.0 - alpha) + 255.0 * alpha + 0.5).astype(np.uint8).tobytes()
        alpha = (p - 0.5) * 2.0
        return (a2.astype(np.float32) * alpha + 255.0 * (1.0 - alpha) + 0.5).astype(np.uint8).tobytes()

    if style == "wipe_left":
        boundary = int(round(width * p))
        if boundary <= 0:
            return frame1_bytes
        if boundary >= width:
            return frame2_bytes
        out = a1.copy()
        out[:, :boundary] = a2[:, :boundary]
        return out.tobytes()

    if style == "wipe_right":
        boundary = int(round(width * (1.0 - p)))
        if boundary >= width:
            return frame1_bytes
        if boundary <= 0:
            return frame2_bytes
        out = a1.copy()
        out[:, boundary:] = a2[:, boundary:]
        return out.tobytes()

    if style == "slide_left":
        # Incoming clip slides in from the right edge as outgoing slides off to the left.
        in_w = int(round(width * p))
        if in_w <= 0:
            return frame1_bytes
        if in_w >= width:
            return frame2_bytes
        out = np.empty_like(a1)
        out[:, : width - in_w] = a1[:, in_w:]
        out[:, width - in_w :] = a2[:, :in_w]
        return out.tobytes()

    if style == "slide_right":
        # Incoming clip slides in from the left edge as outgoing slides off to the right.
        in_w = int(round(width * p))
        if in_w <= 0:
            return frame1_bytes
        if in_w >= width:
            return frame2_bytes
        out = np.empty_like(a1)
        out[:, :in_w] = a2[:, width - in_w :]
        out[:, in_w:] = a1[:, : width - in_w]
        return out.tobytes()

    if style in ("zoom_in", "zoom_out"):
        scale1 = (1.0 + 0.35 * p) if style == "zoom_in" else max(0.5, 1.0 - 0.35 * p)
        img1 = Image.fromarray(a1)
        if scale1 >= 1.0:
            vw, vh = width / scale1, height / scale1
            box = ((width - vw) / 2.0, (height - vh) / 2.0, (width + vw) / 2.0, (height + vh) / 2.0)
            scaled1 = np.asarray(img1.resize((width, height), Image.Resampling.BICUBIC, box=box), dtype=np.float32)
        else:
            nw, nh = max(1, int(round(width * scale1))), max(1, int(round(height * scale1)))
            small = np.asarray(img1.resize((nw, nh), Image.Resampling.BICUBIC), dtype=np.float32)
            scaled1 = np.zeros((height, width, 3), dtype=np.float32)
            y0, x0 = (height - nh) // 2, (width - nw) // 2
            scaled1[y0 : y0 + nh, x0 : x0 + nw] = small
        out = (scaled1 * (1.0 - p) + a2.astype(np.float32) * p + 0.5).astype(np.uint8)
        return out.tobytes()

    # Default crossfade
    out = (a1.astype(np.float32) * (1.0 - p) + a2.astype(np.float32) * p + 0.5).astype(np.uint8)
    return out.tobytes()


def _stream_image_range(
    source: _ImageFrameSource,
    start_local_frame: int,
    end_local_frame: int,
    fps: int,
    stdin_pipe: BinaryIO,
    executor: ThreadPoolExecutor,
    max_in_flight: int,
    cancel_event: Optional[threading.Event],
) -> Tuple[int, Optional[bytes]]:
    """Write ``[start_local_frame, end_local_frame)`` using a bounded sliding window.

    Returns ``(frames_written, last_emitted_frame)``.
    """
    count = end_local_frame - start_local_frame
    if count <= 0:
        return 0, None
    written = 0
    if source.static_bytes is not None:
        raw = source.static_bytes
        for _ in range(count):
            check_cancelled(cancel_event)
            stdin_pipe.write(raw)
            written += 1
        return written, raw

    last_frame: Optional[bytes] = None
    window: deque[Future[bytes]] = deque()
    try:
        for local_f in range(start_local_frame, end_local_frame):
            check_cancelled(cancel_event)
            window.append(executor.submit(source.render_at_time, local_f / float(fps)))
            if len(window) >= max_in_flight:
                last_frame = window.popleft().result()
                stdin_pipe.write(last_frame)
                written += 1
        while window:
            check_cancelled(cancel_event)
            last_frame = window.popleft().result()
            stdin_pipe.write(last_frame)
            written += 1
    except Exception:
        for fut in window:
            fut.cancel()
        raise
    return written, last_frame


def _write_tail_freeze(
    seg: SegmentPlan,
    last_emitted_frame: Optional[bytes],
    width: int,
    height: int,
    fps: int,
    stdin_pipe: BinaryIO,
    cancel_event: Optional[threading.Event],
) -> int:
    """Emit tail freeze frames by directly reusing the final rendered content frame."""
    if seg.frames <= 0:
        return 0
    freeze_bytes = last_emitted_frame
    if freeze_bytes is None:
        # Degenerate fallback if a plan ever has only a tail segment with no prior content.
        if seg.media_kind == "video":
            vsrc = _VideoFrameSource(seg, width, height, fps)
            try:
                freeze_bytes = vsrc.read_next_frame()
            finally:
                vsrc.close()
        else:
            isrc = _ImageFrameSource(seg.media_path, (width, height), seg.duration, 1.0)
            try:
                freeze_bytes = isrc.render_at_time(0.0)
            finally:
                isrc.close()
    written = 0
    for _ in range(seg.frames):
        check_cancelled(cancel_event)
        stdin_pipe.write(freeze_bytes)
        written += 1
    return written


def stream_frames_to_pipe(
    plan: CompositionPlan,
    stdin_pipe: BinaryIO,
    *,
    workers: Optional[int] = None,
    max_in_flight: Optional[int] = None,
    cancel_event: Optional[threading.Event] = None,
) -> int:
    """Stream exact ``plan.total_frames`` RGB24 frames into *stdin_pipe*."""
    auto_w, auto_inflight = select_render_concurrency(plan.width, plan.height)
    eff_workers = max(1, int(workers)) if workers else auto_w
    eff_limit = max(2, int(max_in_flight)) if max_in_flight else auto_inflight

    fps = plan.fps
    w, h = plan.width, plan.height
    frames_written = 0
    last_emitted: Optional[bytes] = None

    if not plan.transitions:
        with ThreadPoolExecutor(max_workers=eff_workers) as executor:
            for seg in plan.segments:
                check_cancelled(cancel_event)
                if seg.frames <= 0:
                    continue
                if seg.role == "tail":
                    frames_written += _write_tail_freeze(seg, last_emitted, w, h, fps, stdin_pipe, cancel_event)
                    continue
                if seg.media_kind == "video":
                    vsrc = _VideoFrameSource(seg, w, h, fps)
                    try:
                        for _ in range(seg.frames):
                            check_cancelled(cancel_event)
                            last_emitted = vsrc.read_next_frame()
                            stdin_pipe.write(last_emitted)
                            frames_written += 1
                    finally:
                        vsrc.close()
                else:
                    isrc = _ImageFrameSource(seg.media_path, (w, h), seg.duration, seg.zoom_ratio)
                    try:
                        w_cnt, seg_last = _stream_image_range(
                            isrc, 0, seg.frames, fps, stdin_pipe, executor, eff_limit, cancel_event
                        )
                        frames_written += w_cnt
                        if seg_last is not None:
                            last_emitted = seg_last
                    finally:
                        isrc.close()
        return frames_written

    # Audio-driven pure visual transition path:
    # Pure segment interiors still run through the bounded multi-threaded sliding window;
    # only the short transition window blends two adjacent sources simultaneously.
    trans_by_boundary: Dict[int, TransitionPlan] = {tr.between_index: tr for tr in plan.transitions}

    def _open_seg(idx: int) -> Tuple[str, Any, SegmentPlan]:
        seg = plan.segments[idx]
        pre = 0
        post = 0
        if (idx - 1) in trans_by_boundary:
            pre = seg.start_frame - trans_by_boundary[idx - 1].start_frame
        if idx in trans_by_boundary:
            post = trans_by_boundary[idx].end_frame - seg.end_frame
        if seg.media_kind == "video":
            return ("video", _VideoFrameSource(seg, w, h, fps, extra_pre=pre, extra_post=post), seg)
        return ("image", _ImageFrameSource(seg.media_path, (w, h), seg.duration, seg.zoom_ratio), seg)

    active: Dict[int, Tuple[str, Any, SegmentPlan]] = {}
    with ThreadPoolExecutor(max_workers=eff_workers) as executor:
        try:
            for idx, seg in enumerate(plan.segments):
                check_cancelled(cancel_event)
                if seg.role == "tail":
                    for old_idx in list(active):
                        active.pop(old_idx)[1].close()
                    frames_written += _write_tail_freeze(seg, last_emitted, w, h, fps, stdin_pipe, cancel_event)
                    continue

                if idx not in active:
                    active[idx] = _open_seg(idx)
                for old_idx in [k for k in active if k < idx]:
                    active.pop(old_idx)[1].close()

                tr_in = trans_by_boundary.get(idx - 1)
                tr_out = trans_by_boundary.get(idx)
                pure_start = tr_in.end_frame if tr_in is not None else seg.start_frame
                pure_end = tr_out.start_frame if tr_out is not None else seg.end_frame

                kind, src, _ = active[idx]
                if pure_end > pure_start:
                    if kind == "video":
                        for _ in range(pure_end - pure_start):
                            check_cancelled(cancel_event)
                            last_emitted = src.read_next_frame()
                            stdin_pipe.write(last_emitted)
                            frames_written += 1
                    else:
                        w_cnt, seg_last = _stream_image_range(
                            src,
                            pure_start - seg.start_frame,
                            pure_end - seg.start_frame,
                            fps,
                            stdin_pipe,
                            executor,
                            eff_limit,
                            cancel_event,
                        )
                        frames_written += w_cnt
                        if seg_last is not None:
                            last_emitted = seg_last

                if tr_out is not None and (idx + 1) < len(plan.segments):
                    if (idx + 1) not in active:
                        active[idx + 1] = _open_seg(idx + 1)
                    k1, s1, seg1 = active[idx]
                    k2, s2, seg2 = active[idx + 1]
                    win_len = tr_out.end_frame - tr_out.start_frame
                    for offset in range(win_len):
                        check_cancelled(cancel_event)
                        gf = tr_out.start_frame + offset
                        f1 = s1.read_next_frame() if k1 == "video" else s1.render_at_time((gf - seg1.start_frame) / float(fps))
                        f2 = s2.read_next_frame() if k2 == "video" else s2.render_at_time((gf - seg2.start_frame) / float(fps))
                        progress = (offset + 0.5) / float(win_len)
                        last_emitted = _blend_transition_frame(f1, f2, w, h, progress, tr_out.style)
                        stdin_pipe.write(last_emitted)
                        frames_written += 1
        finally:
            for _, src, _ in active.values():
                src.close()
    return frames_written
