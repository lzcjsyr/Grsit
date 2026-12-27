"""Pure serializable audio-driven composition plan and timeline planner.

Architecture invariants:
1. Audio drives the timeline: narration segments concatenate sequentially without
   overlap or truncation; subtitles follow narration strictly.
2. Video frame counts are derived from cumulative absolute frame boundaries
   (``round(cumulative_end * fps) - round(cumulative_start * fps)``), keeping
   mathematical rounding drift bounded within +/-0.5 frame for any segment count.
3. ``visual_signature`` hashes every factor that affects rendered video frames
   or timeline duration (excluding BGM, narration volume, and ducking) so fast
   ``-c:v copy`` audio remux can verify visual & timeline reusability safely.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import threading
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from core.domain.subtitles import (
    calculate_subtitle_durations,
    format_subtitle_display_text,
    split_text_for_subtitle,
)
from core.infra.media.ffmpeg import (
    adjust_audio_speed,
    check_cancelled,
    probe_audio_duration,
    probe_media_info,
)
from core.infra.media.subtitle_renderer import subtitle_style_fingerprint

SUPPORTED_VIDEO_EXTENSIONS = frozenset({".mp4", ".avi", ".mov", ".mkv", ".webm", ".flv", ".m4v"})
# Bump whenever visual rendering algorithms (zoom, subtitles, transitions, color)
# change in a way that should invalidate fast -c:v copy reuse of older exports.
VISUAL_RENDERER_VERSION = 2
_PUNCTUATION_PATTERN = r"[,!?;:，。！？；：…、—]+"


def is_video_path(path: str | os.PathLike[str]) -> bool:
    return Path(path).suffix.lower() in SUPPORTED_VIDEO_EXTENSIONS


def parse_video_size(size_str: str) -> Tuple[int, int]:
    try:
        normalized = str(size_str or "1280x720").lower().replace("×", "x").replace("*", "x").replace(" ", "")
        w_str, h_str = normalized.split("x", 1)
        w, h = int(w_str.strip()), int(h_str.strip())
        if w <= 0 or h <= 0:
            raise ValueError("Dimensions must be positive")
        return w, h
    except (ValueError, AttributeError):
        return (1280, 720)


def file_fingerprint(path: str | os.PathLike[str] | None) -> Optional[Dict[str, Any]]:
    """Cheap file identity (resolved path, byte size, mtime_ns)."""
    if not path:
        return None
    try:
        p = Path(path).resolve()
        st = p.stat()
        return {"path": str(p), "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    except OSError:
        return None


@dataclass
class SegmentPlan:
    index: int
    role: str  # "opening" | "main" | "tail"
    media_path: str
    media_kind: str  # "image" | "video"
    audio_path: Optional[str]
    start_sec: float
    end_sec: float
    start_frame: int
    end_frame: int
    zoom_ratio: float = 1.0
    video_align_mode: str = "crop"  # "freeze_tail" | "crop" | "compress"
    source_duration: float = 0.0
    source_color_space: Optional[str] = None
    media_fingerprint: Optional[Dict[str, Any]] = None

    @property
    def frames(self) -> int:
        return max(0, self.end_frame - self.start_frame)

    @property
    def duration(self) -> float:
        return max(0.0, self.end_sec - self.start_sec)


@dataclass
class SubtitlePlanItem:
    index: int
    text: str
    start_sec: float
    end_sec: float
    start_frame: int
    end_frame: int


@dataclass
class TransitionPlan:
    between_index: int  # boundary after segment index i (into i + 1)
    style: str
    center_frame: int
    start_frame: int
    end_frame: int


@dataclass
class CompositionPlan:
    width: int
    height: int
    fps: int
    total_frames: int
    total_duration: float
    bitrate_mode: str
    quality_level: int
    fade_in_seconds: float
    ending_fade_seconds: float
    narration_volume: float
    narration_speed_factor: float
    bgm_path: Optional[str]
    bgm_volume: float
    bgm_normalize_loudness: bool
    bgm_target_loudness: float
    bgm_loudness_range: float
    audio_ducking_enabled: bool
    audio_ducking_strength: float
    audio_ducking_smooth_seconds: float
    enable_subtitles: bool
    subtitle_style: str
    subtitle_style_hash: str
    visual_signature: str
    segments: List[SegmentPlan] = field(default_factory=list)
    subtitles: List[SubtitlePlanItem] = field(default_factory=list)
    transitions: List[TransitionPlan] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)


def compute_visual_signature(
    *,
    width: int,
    height: int,
    fps: int,
    bitrate_mode: str,
    quality_level: int,
    fade_in_seconds: float,
    ending_fade_seconds: float,
    segments: Sequence[SegmentPlan],
    transitions: Sequence[TransitionPlan],
    enable_subtitles: bool,
    subtitle_style_hash: str,
    subtitles: Sequence[SubtitlePlanItem],
) -> str:
    """Deterministic SHA-256 of everything affecting video frames and timeline length.

    Deliberately excludes BGM track/volume/loudnorm, narration volume, and ducking
    so audio-only changes preserve the same visual_signature and qualify for fast
    ``-c:v copy`` remuxing.
    """
    payload = {
        "schema_version": 1,
        "visual_renderer_version": VISUAL_RENDERER_VERSION,
        "width": width,
        "height": height,
        "fps": fps,
        "bitrate_mode": (bitrate_mode or "auto").lower(),
        "quality_level": int(quality_level),
        "fade_in_seconds": round(float(fade_in_seconds), 4),
        "ending_fade_seconds": round(float(ending_fade_seconds), 4),
        "segments": [
            {
                "index": s.index,
                "role": s.role,
                "media_kind": s.media_kind,
                "media_fp": s.media_fingerprint,
                "start_frame": s.start_frame,
                "end_frame": s.end_frame,
                "zoom_ratio": round(float(s.zoom_ratio), 5),
                "video_align_mode": s.video_align_mode,
                "source_duration": round(float(s.source_duration), 4),
                "source_color_space": s.source_color_space,
            }
            for s in segments
        ],
        "transitions": [
            {
                "between_index": t.between_index,
                "style": t.style,
                "center_frame": t.center_frame,
                "start_frame": t.start_frame,
                "end_frame": t.end_frame,
            }
            for t in transitions
        ],
        "enable_subtitles": bool(enable_subtitles),
        "subtitle_style_hash": subtitle_style_hash if enable_subtitles else "",
        "subtitles": [
            {
                "text": sub.text,
                "start_frame": sub.start_frame,
                "end_frame": sub.end_frame,
            }
            for sub in (subtitles if enable_subtitles else ())
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_composition_plan(
    *,
    image_paths: Sequence[str],
    audio_paths: Sequence[str],
    script_data: Optional[Mapping[str, Any]],
    enable_subtitles: bool,
    subtitle_config: Mapping[str, Any],
    bgm_audio_path: Optional[str],
    bgm_volume: float,
    narration_volume: float,
    opening_image_path: Optional[str],
    opening_narration_audio_path: Optional[str],
    image_size: str,
    opening_quote: bool,
    fps: int,
    bitrate_mode: str,
    quality_level: int,
    zoom_ratio: float,
    narration_speed_factor: float,
    opening_fadein_seconds: float,
    ending_fade_seconds: float,
    enable_transitions: bool,
    transition_style: str,
    transition_duration: float,
    long_video_mode: str,
    bgm_normalize_loudness: bool,
    bgm_target_loudness: float,
    bgm_loudness_range: float,
    audio_ducking_enabled: bool,
    audio_ducking_strength: float,
    audio_ducking_smooth_seconds: float,
    temp_audio_paths: List[str],
    managed_media: Optional[Mapping[str, Any]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> CompositionPlan:
    """Plan the full audio-driven composition timeline before touching any pixels."""
    check_cancelled(cancel_event)
    if len(image_paths) != len(audio_paths):
        raise ValueError("图像文件数量与音频文件数量不匹配")
    if narration_speed_factor <= 0:
        raise ValueError("口播变速系数必须大于0")
    if not math.isfinite(zoom_ratio) or not 1.0 <= zoom_ratio <= 1.15:
        raise ValueError("图片 Zoom In 倍率必须在 1.0-1.15 之间")

    width, height = parse_video_size(image_size)
    fps = max(1, int(fps))

    # 1. Speed-adjust narration audio (parallelized & cancellable when speed != 1.0)
    processed_opening_audio: Optional[str] = None
    if opening_quote and opening_narration_audio_path and os.path.exists(opening_narration_audio_path):
        processed_opening_audio = adjust_audio_speed(
            opening_narration_audio_path,
            narration_speed_factor,
            temp_audio_paths,
            cancel_event=cancel_event,
        )

    processed_audios = list(audio_paths)
    if abs(narration_speed_factor - 1.0) > 1e-3 and audio_paths:
        print(f"⚡️ 正在并行处理 {len(audio_paths)} 个音频片段的变速...")
        temp_lock = threading.Lock()

        def _adjust_one(item: Tuple[int, str]) -> Tuple[int, str]:
            idx, a_path = item
            tlist: List[str] = []
            res = adjust_audio_speed(a_path, narration_speed_factor, tlist, cancel_event=cancel_event)
            # Register immediately so even if another worker fails mid-pool, caller cleanup
            # always deletes every narration_speed_*.wav produced so far.
            if tlist:
                with temp_lock:
                    temp_audio_paths.extend(tlist)
            return idx, res

        workers = min(8, os.cpu_count() or 4)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for idx, res in ex.map(_adjust_one, enumerate(audio_paths)):
                processed_audios[idx] = res

    check_cancelled(cancel_event)

    # 2. Build cumulative audio-driven segment timeline with absolute frame boundaries
    segments: List[SegmentPlan] = []
    cum_sec = 0.0
    seg_seq = 0
    opening_seconds = 0.0

    if opening_quote and processed_opening_audio and opening_image_path and os.path.exists(opening_image_path):
        dur = probe_audio_duration(processed_opening_audio)
        if dur > 1e-3:
            opening_seconds = dur
            sf = round(cum_sec * fps)
            ef = round((cum_sec + dur) * fps)
            kind = "video" if is_video_path(opening_image_path) else "image"
            src_dur = 0.0
            src_cs = None
            if kind == "video":
                info = probe_media_info(opening_image_path, count_packets=False)
                src_dur = float(info["video_duration"])
                src_cs = info.get("color_space")
            segments.append(
                SegmentPlan(
                    index=seg_seq,
                    role="opening",
                    media_path=opening_image_path,
                    media_kind=kind,
                    audio_path=processed_opening_audio,
                    start_sec=cum_sec,
                    end_sec=cum_sec + dur,
                    start_frame=sf,
                    end_frame=ef,
                    zoom_ratio=zoom_ratio if kind == "image" else 1.0,
                    video_align_mode="freeze_tail" if (kind == "video" and src_dur < dur) else long_video_mode,
                    source_duration=src_dur,
                    source_color_space=src_cs,
                    media_fingerprint=file_fingerprint(opening_image_path),
                )
            )
            cum_sec += dur
            seg_seq += 1

    static_indices = [i for i, p in enumerate(image_paths) if not is_video_path(p)]
    last_static_idx = static_indices[-1] if static_indices else None

    main_durations: List[float] = []
    for i, (media_path, audio_path) in enumerate(zip(image_paths, processed_audios)):
        check_cancelled(cancel_event)
        dur = probe_audio_duration(audio_path)
        main_durations.append(dur)
        sf = round(cum_sec * fps)
        ef = round((cum_sec + dur) * fps)
        kind = "video" if is_video_path(media_path) else "image"
        bound = (managed_media or {}).get(str(i + 1))
        src_dur = 0.0
        src_cs = None
        if kind == "video":
            info = probe_media_info(media_path, count_packets=False)
            src_dur = float(info["video_duration"])
            src_cs = info.get("color_space")
            if bound and (
                abs(src_dur - dur) > 0.05
                or (int(info.get("width", 0)), int(info.get("height", 0))) != (width, height)
            ):
                raise ValueError(f"Segment {i+1} changed. Review the original clip in Visuals.")
        seg_align_mode = "crop" if (kind == "video" and bound) else long_video_mode
        seg_zoom = (zoom_ratio if i != last_static_idx and not bound else 1.0) if kind == "image" else 1.0
        segments.append(
            SegmentPlan(
                index=seg_seq,
                role="main",
                media_path=media_path,
                media_kind=kind,
                audio_path=audio_path,
                start_sec=cum_sec,
                end_sec=cum_sec + dur,
                start_frame=sf,
                end_frame=ef,
                zoom_ratio=seg_zoom,
                video_align_mode=seg_align_mode,
                source_duration=src_dur,
                source_color_space=src_cs,
                media_fingerprint=file_fingerprint(media_path),
            )
        )
        cum_sec += dur
        seg_seq += 1

    # Tail freeze frame reuses the exact last rendered frame of the final main segment,
    # avoiding any re-decode or -sseof jump on cropped video tails.
    if image_paths and ending_fade_seconds > 1e-3:
        last_media = image_paths[-1]
        sf = round(cum_sec * fps)
        ef = round((cum_sec + ending_fade_seconds) * fps)
        prev_seg = segments[-1] if segments else None
        segments.append(
            SegmentPlan(
                index=seg_seq,
                role="tail",
                media_path=last_media,
                media_kind=prev_seg.media_kind if prev_seg is not None else ("video" if is_video_path(last_media) else "image"),
                audio_path=None,
                start_sec=cum_sec,
                end_sec=cum_sec + ending_fade_seconds,
                start_frame=sf,
                end_frame=ef,
                zoom_ratio=1.0,
                video_align_mode="freeze_tail",
                source_duration=0.0,
                source_color_space=prev_seg.source_color_space if prev_seg is not None else None,
                media_fingerprint=prev_seg.media_fingerprint if prev_seg is not None else file_fingerprint(last_media),
            )
        )
        cum_sec += ending_fade_seconds
        seg_seq += 1

    total_frames = segments[-1].end_frame if segments else 0
    total_duration = total_frames / float(fps)

    # 3. Subtitles locked strictly to cumulative audio timeline
    sub_style = str(subtitle_config.get("style", "classic") or "classic").strip().lower()
    subtitles: List[SubtitlePlanItem] = []
    if enable_subtitles and script_data:
        max_chars = int(subtitle_config.get("max_chars_per_line", 20) or 20)
        sub_t = opening_seconds
        sub_idx = 0
        for i, seg_data in enumerate(script_data.get("segments", [])):
            dur = main_durations[i] if i < len(main_durations) else float(seg_data.get("estimated_duration", 0))
            texts = split_text_for_subtitle(
                seg_data.get("content", ""),
                max_chars,
                display_formatter=format_subtitle_display_text if sub_style == "editorial" else None,
            )
            line_durs = calculate_subtitle_durations(texts, dur)
            line_t = sub_t
            for raw_txt, ld in zip(texts, line_durs):
                if sub_style == "editorial":
                    disp = format_subtitle_display_text(raw_txt)
                else:
                    disp = re.sub(_PUNCTUATION_PATTERN, "  ", raw_txt)
                    disp = re.sub(r" {3,}", "  ", disp).rstrip()
                sf = round(line_t * fps)
                ef = round((line_t + ld) * fps)
                if ef > sf and disp:
                    subtitles.append(
                        SubtitlePlanItem(
                            index=sub_idx,
                            text=disp,
                            start_sec=line_t,
                            end_sec=line_t + ld,
                            start_frame=sf,
                            end_frame=ef,
                        )
                    )
                    sub_idx += 1
                line_t += ld
            sub_t += dur

    # 4. Audio-driven pure visual transitions centered at content boundaries
    transitions: List[TransitionPlan] = []
    valid_styles = {
        "crossfade", "fade_white", "fade_black",
        "wipe_left", "wipe_right", "slide_left", "slide_right",
        "zoom_in", "zoom_out",
    }
    if enable_transitions and transition_style and transition_style != "cut":
        style_norm = transition_style if transition_style in valid_styles else "crossfade"
        tdur = max(0.1, min(float(transition_duration), 2.0))
        t_frames = max(2, int(round(tdur * fps)))
        half_l = t_frames // 2
        half_r = t_frames - half_l
        content_segs = [s for s in segments if s.role != "tail"]
        prev_end_frame = 0
        for i in range(len(content_segs) - 1):
            a, b = content_segs[i], content_segs[i + 1]
            # Guarantee incoming_transition_frames + outgoing_transition_frames <= seg.frames
            # for every segment; degrade ultra-short boundaries cleanly to a direct cut.
            a_avail = a.end_frame - max(a.start_frame, prev_end_frame)
            a_budget = min(a_avail, int(a.frames * 0.4) if a.frames >= 5 else (a.frames // 2 if i > 0 else a_avail))
            b_has_next = (i + 1) < (len(content_segs) - 1)
            b_budget = int(b.frames * 0.4) if b.frames >= 5 else (b.frames // 2 if b_has_next else b.frames)
            hl = min(half_l, max(0, a_budget))
            hr = min(half_r, max(0, b_budget))
            if hl < 1 or hr < 1:
                continue
            center = a.end_frame
            start_f = center - hl
            end_f = center + hr
            if start_f < prev_end_frame or start_f < a.start_frame or end_f > b.end_frame:
                continue
            transitions.append(
                TransitionPlan(
                    between_index=i,
                    style=style_norm,
                    center_frame=center,
                    start_frame=start_f,
                    end_frame=end_f,
                )
            )
            prev_end_frame = end_f

    sub_hash = subtitle_style_fingerprint(subtitle_config, width, height) if enable_subtitles else ""
    vis_sig = compute_visual_signature(
        width=width,
        height=height,
        fps=fps,
        bitrate_mode=bitrate_mode,
        quality_level=quality_level,
        fade_in_seconds=opening_fadein_seconds,
        ending_fade_seconds=ending_fade_seconds,
        segments=segments,
        transitions=transitions,
        enable_subtitles=enable_subtitles,
        subtitle_style_hash=sub_hash,
        subtitles=subtitles,
    )

    effective_bgm = bgm_audio_path if (bgm_audio_path and os.path.exists(bgm_audio_path)) else None

    return CompositionPlan(
        width=width,
        height=height,
        fps=fps,
        total_frames=total_frames,
        total_duration=total_duration,
        bitrate_mode=bitrate_mode,
        quality_level=quality_level,
        fade_in_seconds=opening_fadein_seconds,
        ending_fade_seconds=ending_fade_seconds,
        narration_volume=narration_volume,
        narration_speed_factor=narration_speed_factor,
        bgm_path=effective_bgm,
        bgm_volume=bgm_volume,
        bgm_normalize_loudness=bgm_normalize_loudness,
        bgm_target_loudness=bgm_target_loudness,
        bgm_loudness_range=bgm_loudness_range,
        audio_ducking_enabled=audio_ducking_enabled,
        audio_ducking_strength=audio_ducking_strength,
        audio_ducking_smooth_seconds=audio_ducking_smooth_seconds,
        enable_subtitles=enable_subtitles,
        subtitle_style=sub_style,
        subtitle_style_hash=sub_hash,
        visual_signature=vis_sig,
        segments=segments,
        subtitles=subtitles,
        transitions=transitions,
    )
