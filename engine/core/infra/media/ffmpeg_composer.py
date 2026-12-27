"""End-to-end FFmpeg Step 5 composer: audio-driven timeline, single-pass master encode,
unified verify-before-commit delivery for both landscape master and 3:4 copy,
non-destructive hardlink backups with crash recovery, and task-level project locking.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from core.config import config
from core.domain.composition_plan import (
    CompositionPlan,
    build_composition_plan,
    file_fingerprint,
    is_video_path,
)
from core.infra.media.audio_mixer import (
    AudioMixResult,
    DEFAULT_ALIMITER_LIMIT,
    mix_master_audio,
    remux_audio_to_temp,
)
from core.infra.media.delivery import (
    DeliveryOperation,
    commit_deliverables,
    commit_journal_path as _commit_journal_path,
    composition_lock_path,
    project_delivery_lock,
    recover_interrupted_delivery,
    state_manifest_path as _state_manifest_path,
    write_json_atomic as _write_json_atomic,
)
from core.infra.media.encoding import build_encoder_args, select_video_encoder
from core.infra.media.ffmpeg import (
    CliProgressBar,
    ExportCancelledError,
    HardwareEncodeError,
    active_cancellation_context,
    check_cancelled,
    ffmpeg_executable,
    is_persistent_cache_path,
    is_signal_exit,
    probe_media_info,
    register_subprocess,
    register_temp_file,
    terminate_process,
    unregister_subprocess,
    unregister_temp_file,
)
from core.infra.media.frame_renderer import select_render_concurrency, stream_frames_to_pipe
from core.infra.media.subtitle_renderer import (
    SubtitleBandResult,
    render_subtitle_band_concat,
    resolve_subtitle_font,
)
from core.infra.media.three_by_four import (
    PanelOptions,
    derive_output_path,
    render_three_by_four_to_temp,
    select_panel_copy,
)
from core.shared import VideoProcessingError, logger


_NON_ENCODER_ERROR_MARKERS = (
    "no space left on device",
    "permission denied",
    "read-only file system",
    "operation not permitted",
    "no such file or directory",
    "invalid data found",
    "no such filter",
    "error initializing complex filters",
    "error reinitializing filters",
    "filtergraph",
    "could not write header",
    "moov atom not found",
    "cannot allocate memory",
    "out of memory",
)


def _is_non_encoder_ffmpeg_error(stderr_detail: str) -> bool:
    """Return True when FFmpeg failed due to I/O, filtergraph, input, or muxing—not the HW encoder."""
    lower = (stderr_detail or "").lower()
    return any(marker in lower for marker in _NON_ENCODER_ERROR_MARKERS)


def _duration_tolerance_seconds(fps: int) -> float:
    """Container duration / A/V sync gate (~1.5 frames, 50ms at 30fps for AAC 1024-sample priming)."""
    return max(0.05, 1.5 / max(1, int(fps)))


def _panel_signature(
    panel: PanelOptions,
    script_data: Optional[Mapping[str, Any]],
    *,
    font_path: Optional[str],
    font_ttc_index: int,
    quality_level: int,
) -> str:
    title, subtitle, bottom = select_panel_copy(script_data, panel)
    payload = {
        "theme": panel.theme,
        "top_share": round(float(panel.top_share), 4),
        "top_content": panel.top_content,
        "bottom_content": panel.bottom_content,
        "accent_color": panel.accent_color,
        "title": title,
        "subtitle": subtitle,
        "bottom": bottom,
        "font_path": font_path,
        "font_ttc_index": int(font_ttc_index or 0),
        "quality_level": int(quality_level),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _read_state_manifest(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_state_manifest(path: Path, state: Mapping[str, Any]) -> None:
    try:
        _write_json_atomic(path, state)
    except OSError as exc:
        logger.warning(f"保存合成状态清单失败（不影响成片）: {exc}")


def record_three_by_four_state(
    master_path: str | os.PathLike[str],
    three_by_four_path: str | os.PathLike[str],
    script_data: Optional[Mapping[str, Any]],
    *,
    panel: PanelOptions,
    font_path: Optional[str],
    font_ttc_index: int,
    quality_level: int,
    cancel_event: Optional[threading.Event] = None,
) -> None:
    """Update existing composition state manifest when 3:4 is rebuilt standalone."""
    master = Path(master_path)
    project_root = str(master.parent) if (master.parent / ".studio").is_dir() else None
    state_path = _state_manifest_path(master, project_root)
    lock_path = composition_lock_path(master, project_root)
    with project_delivery_lock(lock_path, cancel_event=cancel_event):
        state = _read_state_manifest(state_path)
        if state is None:
            return
        fp = file_fingerprint(three_by_four_path)
        if not fp:
            return
        state["three_by_four"] = fp
        state["three_by_four_signature"] = _panel_signature(
            panel,
            script_data,
            font_path=font_path,
            font_ttc_index=font_ttc_index,
            quality_level=quality_level,
        )
        _write_state_manifest(state_path, state)


def _verify_video_reusable(
    video_path: Path,
    expected_fp: Optional[Mapping[str, Any]],
    *,
    expected_frames: int,
    expected_duration: float,
    expected_width: Optional[int] = None,
    expected_height: Optional[int] = None,
    fps: int,
) -> bool:
    """Confirm an existing rendered video still matches its recorded fingerprint and timeline."""
    if not video_path.is_file() or not expected_fp:
        return False
    actual_fp = file_fingerprint(video_path)
    if not actual_fp:
        return False
    if actual_fp["size"] != expected_fp.get("size") or actual_fp["mtime_ns"] != expected_fp.get("mtime_ns"):
        return False
    try:
        info = probe_media_info(video_path, count_packets=True)
    except Exception:
        return False
    if not info.get("has_video") or info.get("codec_name") != "h264":
        return False
    if expected_width is not None and info["width"] != expected_width:
        return False
    if expected_height is not None and info["height"] != expected_height:
        return False
    if expected_frames > 0 and info["video_packets"] != expected_frames:
        return False
    if abs(info["video_duration"] - expected_duration) > _duration_tolerance_seconds(fps):
        return False
    return True


def _verify_rendered_video(
    video_path: Path,
    plan: CompositionPlan,
    *,
    check_dimensions: bool = True,
) -> Dict[str, Any]:
    """Validate an encoded or remuxed video BEFORE atomically replacing destination."""
    info = probe_media_info(video_path, count_packets=True)
    if not info.get("has_video"):
        raise VideoProcessingError("导出校验失败：输出文件不包含视频流")
    if check_dimensions and (info["width"], info["height"]) != (plan.width, plan.height):
        raise VideoProcessingError(
            f"导出校验失败：期望分辨率 {plan.width}x{plan.height}，实际 {info['width']}x{info['height']}"
        )
    if plan.total_frames > 0 and info["video_packets"] != plan.total_frames:
        raise VideoProcessingError(
            f"导出校验失败：期望 {plan.total_frames} 帧，实际 {info['video_packets']} 帧"
        )
    tol = _duration_tolerance_seconds(plan.fps)
    if abs(info["video_duration"] - plan.total_duration) > tol:
        raise VideoProcessingError(
            f"导出校验失败：期望时长 {plan.total_duration:.3f}s，实际 {info['video_duration']:.3f}s"
        )
    if not info.get("has_audio"):
        raise VideoProcessingError("导出校验失败：输出文件缺少音频流")
    if abs(info["video_duration"] - info["audio_duration"]) > tol:
        raise VideoProcessingError(
            f"导出校验失败：音画时长不一致（视频 {info['video_duration']:.3f}s vs 音频 {info['audio_duration']:.3f}s）"
        )
    return info


class FFmpegComposer:
    """High-performance single-pass FFmpeg + bounded multi-threaded PIL composer."""

    def _prepare_plan(
        self,
        *,
        image_paths: Sequence[str],
        audio_paths: Sequence[str],
        script_data: Optional[Mapping[str, Any]],
        enable_subtitles: bool,
        subtitle_config: Optional[Mapping[str, Any]],
        bgm_audio_path: Optional[str],
        bgm_volume: float,
        narration_volume: float,
        opening_image_path: Optional[str],
        opening_narration_audio_path: Optional[str],
        image_size: str,
        opening_quote: bool,
        project_root: Optional[str],
        managed_media: Optional[Mapping[str, Any]],
        panel_options: Optional[PanelOptions],
        three_by_four_enabled: Optional[bool],
        temp_audio_paths: List[str],
        cancel_event: threading.Event,
        save_plan: bool,
    ) -> Tuple[CompositionPlan, Dict[str, Any], Dict[str, Any]]:
        has_videos = any(is_video_path(p) for p in image_paths) or bool(
            opening_image_path and is_video_path(opening_image_path)
        )
        configured_fps = int(getattr(config, "VIDEO_OUTPUT_FPS", 0) or 0)
        target_fps = configured_fps if configured_fps > 0 else (30 if has_videos else 15)

        long_video_mode = str(getattr(config, "VIDEO_MATERIAL_LONGER_THAN_AUDIO_MODE", "crop") or "crop").strip().lower()
        if long_video_mode not in {"crop", "compress"}:
            long_video_mode = "crop"

        effective_sub_cfg = dict(subtitle_config) if subtitle_config is not None else {
            "style": getattr(config, "SUBTITLE_STYLE", "classic"),
            "font_size": config.SUBTITLE_FONT_SIZE,
            "font_family": config.SUBTITLE_FONT_FAMILY,
            "ttc_index": config.SUBTITLE_FONT_TTC_INDEX,
            "color": config.SUBTITLE_COLOR,
            "stroke_color": config.SUBTITLE_STROKE_COLOR,
            "stroke_width": config.SUBTITLE_STROKE_WIDTH,
            "position": config.SUBTITLE_POSITION,
            "margin_bottom": config.SUBTITLE_MARGIN_BOTTOM,
            "max_chars_per_line": config.SUBTITLE_MAX_CHARS_PER_LINE,
            "max_lines": config.SUBTITLE_MAX_LINES,
            "line_spacing": config.SUBTITLE_LINE_SPACING,
            "letter_spacing": config.SUBTITLE_LETTER_SPACING,
            "background_color": config.SUBTITLE_BACKGROUND_COLOR,
            "background_opacity": config.SUBTITLE_BACKGROUND_OPACITY,
            "background_horizontal_padding": config.SUBTITLE_BACKGROUND_H_PADDING,
            "background_vertical_padding": config.SUBTITLE_BACKGROUND_V_PADDING,
            "shadow_enabled": config.SUBTITLE_SHADOW_ENABLED,
            "shadow_color": config.SUBTITLE_SHADOW_COLOR,
            "shadow_offset": config.SUBTITLE_SHADOW_OFFSET,
        }

        export_3x4 = bool(
            getattr(config, "THREE_BY_FOUR_ENABLED", True)
            if three_by_four_enabled is None
            else three_by_four_enabled
        )
        panel = panel_options or PanelOptions.from_mapping(
            {
                "theme": getattr(config, "THREE_BY_FOUR_THEME", "ink"),
                "top_share": getattr(config, "THREE_BY_FOUR_TOP_SHARE", 0.5),
                "top_content": getattr(config, "THREE_BY_FOUR_TOP_CONTENT", "title_subtitle"),
                "title_text": getattr(config, "THREE_BY_FOUR_TITLE_TEXT", ""),
                "subtitle_text": getattr(config, "THREE_BY_FOUR_SUBTITLE_TEXT", ""),
                "bottom_content": getattr(config, "THREE_BY_FOUR_BOTTOM_CONTENT", "quote"),
                "bottom_text": getattr(config, "THREE_BY_FOUR_BOTTOM_TEXT", ""),
                "accent_color": getattr(config, "THREE_BY_FOUR_ACCENT_COLOR", "#C45A47"),
            }
        )
        panel_quality = int(getattr(config, "THREE_BY_FOUR_QUALITY_LEVEL", 86) or 86)
        panel_font, panel_ttc = resolve_subtitle_font(
            getattr(config, "SUBTITLE_FONT_FAMILY", "auto"),
            int(getattr(config, "SUBTITLE_FONT_TTC_INDEX", 0) or 0),
        )
        panel_ctx = {
            "enabled": export_3x4,
            "panel": panel,
            "quality": panel_quality,
            "font": panel_font,
            "ttc": panel_ttc,
            "signature": _panel_signature(
                panel,
                script_data,
                font_path=panel_font,
                font_ttc_index=panel_ttc,
                quality_level=panel_quality,
            ),
        }

        plan = build_composition_plan(
            image_paths=image_paths,
            audio_paths=audio_paths,
            script_data=script_data,
            enable_subtitles=enable_subtitles,
            subtitle_config=effective_sub_cfg,
            bgm_audio_path=bgm_audio_path,
            bgm_volume=bgm_volume,
            narration_volume=narration_volume,
            opening_image_path=opening_image_path,
            opening_narration_audio_path=opening_narration_audio_path,
            opening_quote=opening_quote,
            image_size=image_size,
            fps=target_fps,
            bitrate_mode=str(getattr(config, "VIDEO_BITRATE_MODE", "auto") or "auto").lower(),
            quality_level=int(getattr(config, "VIDEO_QUALITY_LEVEL", 65) or 65),
            zoom_ratio=float(getattr(config, "IMAGE_ZOOM_IN_RATIO", 1.0) or 1.0),
            narration_speed_factor=float(getattr(config, "NARRATION_SPEED_FACTOR", 1.0) or 1.0),
            opening_fadein_seconds=float(getattr(config, "OPENING_FADEIN_SECONDS", 0.0) or 0.0),
            ending_fade_seconds=float(getattr(config, "ENDING_FADE_SECONDS", 2.5) or 0.0),
            enable_transitions=bool(getattr(config, "ENABLE_TRANSITIONS", False)),
            transition_style=str(getattr(config, "TRANSITION_STYLE", "cut") or "cut"),
            transition_duration=float(getattr(config, "TRANSITION_DURATION", 0.8) or 0.8),
            long_video_mode=long_video_mode,
            bgm_normalize_loudness=bool(getattr(config, "BGM_NORMALIZE_LOUDNESS", False)),
            bgm_target_loudness=float(getattr(config, "BGM_TARGET_LOUDNESS", 20.0) or 20.0),
            bgm_loudness_range=float(getattr(config, "BGM_LOUDNESS_RANGE", 7.0) or 7.0),
            audio_ducking_enabled=bool(getattr(config, "AUDIO_DUCKING_ENABLED", False)),
            audio_ducking_strength=float(getattr(config, "AUDIO_DUCKING_STRENGTH", 0.5) or 0.5),
            audio_ducking_smooth_seconds=float(getattr(config, "AUDIO_DUCKING_SMOOTH_SECONDS", 0.12) or 0.12),
            managed_media=managed_media,
            temp_audio_paths=temp_audio_paths,
            cancel_event=cancel_event,
        )

        if save_plan and project_root and (Path(project_root) / ".studio").is_dir():
            with suppress(OSError):
                (Path(project_root) / ".studio" / "composition_plan.json").write_text(
                    plan.to_json(), encoding="utf-8"
                )

        return plan, effective_sub_cfg, panel_ctx

    def _remux_master_to_temp(
        self,
        dest: Path,
        audio_res: AudioMixResult,
        tmp_master: Path,
        plan: CompositionPlan,
        *,
        cancel_event: threading.Event,
    ) -> Dict[str, Any]:
        remux_audio_to_temp(dest, audio_res.audio_path, tmp_master, cancel_event=cancel_event)
        return _verify_rendered_video(tmp_master, plan, check_dimensions=True)

    def _render_master_to_temp(
        self,
        *,
        ffmpeg: str,
        plan: CompositionPlan,
        audio_res: AudioMixResult,
        sub_res: Optional[SubtitleBandResult],
        tmp_master: Path,
        workers: int,
        cancel_event: threading.Event,
    ) -> Tuple[str, bool, Dict[str, Any]]:
        selected_encoder = select_video_encoder(
            plan.width,
            plan.height,
            fps=plan.fps,
            bitrate_mode=plan.bitrate_mode,
            quality_level=plan.quality_level,
            executable=ffmpeg,
            cancel_event=cancel_event,
        )
        eff_workers, eff_inflight = select_render_concurrency(
            plan.width, plan.height, configured_workers=workers
        )

        def _encode_with(enc_name: str) -> int:
            check_cancelled(cancel_event)
            tmp_master.unlink(missing_ok=True)
            register_temp_file(tmp_master)
            cmd = [
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
                "-f", "rawvideo", "-pix_fmt", "rgb24",
                "-s", f"{plan.width}x{plan.height}", "-r", str(plan.fps),
                "-i", "pipe:0",
                "-i", str(audio_res.audio_path),
            ]
            if sub_res is not None:
                cmd += ["-f", "concat", "-safe", "0", "-i", str(sub_res.concat_path)]

            vf_chain: List[str] = []
            if sub_res is not None:
                fc_head = (
                    f"[2:v]fps={plan.fps},format=rgba[sub];"
                    f"[0:v][sub]overlay=0:{sub_res.y_min}:eof_action=pass"
                )
            else:
                fc_head = "[0:v]null"

            if plan.fade_in_seconds > 1e-3:
                vf_chain.append(f"fade=t=in:st=0:d={plan.fade_in_seconds:.6f}")
            if plan.ending_fade_seconds > 1e-3 and plan.total_duration > 0.0:
                fade_out_st = max(0.0, plan.total_duration - plan.ending_fade_seconds)
                vf_chain.append(f"fade=t=out:st={fade_out_st:.6f}:d={plan.ending_fade_seconds:.6f}")
            vf_chain.append("format=yuv420p")

            fc = fc_head + "," + ",".join(vf_chain) + "[vout]"
            enc_args = build_encoder_args(
                enc_name,
                plan.width,
                plan.height,
                fps=plan.fps,
                bitrate_mode=plan.bitrate_mode,
                quality_level=plan.quality_level,
            )
            cmd += [
                "-filter_complex", fc,
                "-map", "[vout]", "-map", "1:a:0",
                *enc_args,
                "-c:a", "aac", "-b:a", "256k",
                "-movflags", "+faststart",
                "-progress", "pipe:1", "-nostats",
                str(tmp_master),
            ]

            print(f"🎞️ 使用 FFmpeg ({enc_name}, {eff_workers} 线程) 导出视频...")
            progress = CliProgressBar(plan.total_duration, label=f"导出母版({enc_name})")

            with tempfile.TemporaryFile(mode="w+b") as err_f:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=err_f,
                )
                register_subprocess(proc)
                assert proc.stdin is not None and proc.stdout is not None

                def _drain_progress() -> None:
                    try:
                        for raw_line in proc.stdout:
                            progress.feed_line(raw_line.decode("utf-8", "replace"))
                    except ValueError:
                        pass

                progress_thread = threading.Thread(target=_drain_progress, daemon=True)
                progress_thread.start()
                frames_written = 0
                render_error: Optional[BaseException] = None
                try:
                    frames_written = stream_frames_to_pipe(
                        plan,
                        proc.stdin,
                        workers=eff_workers,
                        max_in_flight=eff_inflight,
                        cancel_event=cancel_event,
                    )
                except BrokenPipeError:
                    pass
                except BaseException as exc:
                    render_error = exc
                    with suppress(Exception):
                        proc.stdin.close()
                    terminate_process(proc, grace_seconds=1.0)
                finally:
                    with suppress(Exception):
                        proc.stdin.close()
                    rc = proc.wait()
                    unregister_subprocess(proc)
                    progress_thread.join(timeout=2.0)
                    with suppress(Exception):
                        proc.stdout.close()

                if render_error is not None:
                    progress.abort()
                    raise render_error

                if is_signal_exit(rc, cancel_event):
                    progress.abort()
                    raise ExportCancelledError("视频合成已取消")

                if rc != 0:
                    progress.abort()
                    err_f.seek(0)
                    detail = err_f.read().decode("utf-8", "replace").strip()
                    msg = f"{enc_name} 编码失败 (rc={rc}): {detail[:400]}"
                    if enc_name != "libx264" and not _is_non_encoder_ffmpeg_error(detail):
                        raise HardwareEncodeError(msg)
                    raise VideoProcessingError(msg)

                progress.finish()
                return frames_written

        fallback_triggered = False
        try:
            encoded_frames = _encode_with(selected_encoder)
            encoder_used = selected_encoder
        except HardwareEncodeError as hw_exc:
            if cancel_event.is_set():
                raise ExportCancelledError("视频合成已取消") from hw_exc
            print(f"⚠️ 硬件编码 ({selected_encoder}) 失败，自动回退软件编码 libx264: {hw_exc}")
            tmp_master.unlink(missing_ok=True)
            fallback_triggered = True
            encoded_frames = _encode_with("libx264")
            encoder_used = "libx264"

        check_cancelled(cancel_event)
        if encoded_frames != plan.total_frames:
            raise VideoProcessingError(
                f"导出帧数不完整：计划 {plan.total_frames} 帧，实际写入 {encoded_frames} 帧"
            )
        if not tmp_master.is_file():
            raise VideoProcessingError("视频编码完成但未生成输出文件")
        master_info = _verify_rendered_video(tmp_master, plan, check_dimensions=True)
        return encoder_used, fallback_triggered, master_info

    def _prepare_three_by_four_to_temp(
        self,
        *,
        tmp_master: Path,
        existing_3x4: Path,
        tmp_3x4: Path,
        audio_res: AudioMixResult,
        plan: CompositionPlan,
        can_reuse_3x4: bool,
        script_data: Optional[Mapping[str, Any]],
        panel_ctx: Mapping[str, Any],
        cancel_event: threading.Event,
    ) -> bool:
        check_cancelled(cancel_event)
        if can_reuse_3x4:
            print("⚡️ 3:4 贴片画面未变化，同步快速音频重导 3:4 贴片版（-c:v copy）...")
            remux_audio_to_temp(existing_3x4, audio_res.audio_path, tmp_3x4, cancel_event=cancel_event)
        else:
            # Always render 3:4 directly from this job's staged master temp so master & 3:4 commit atomically.
            render_three_by_four_to_temp(
                tmp_master,
                tmp_3x4,
                script_data,
                font_path=panel_ctx["font"],
                font_ttc_index=panel_ctx["ttc"],
                quality_level=panel_ctx["quality"],
                panel=panel_ctx["panel"],
                cancel_event=cancel_event,
            )
        _verify_rendered_video(tmp_3x4, plan, check_dimensions=False)
        return can_reuse_3x4

    def _commit_outputs(
        self,
        *,
        operations: Sequence[DeliveryOperation],
        job_id: str,
        journal_path: Path,
        dest: Path,
        three_by_four_path: Path,
        state_path: Path,
        plan: CompositionPlan,
        panel_ctx: Mapping[str, Any],
        cancel_event: threading.Event,
    ) -> None:
        check_cancelled(cancel_event)
        commit_deliverables(operations, job_id, journal_path=journal_path)
        new_state: Dict[str, Any] = {
            "schema_version": 1,
            "visual_signature": plan.visual_signature,
            "total_frames": plan.total_frames,
            "total_duration": plan.total_duration,
            "fps": plan.fps,
            "master": file_fingerprint(dest),
        }
        if panel_ctx["enabled"] and three_by_four_path.is_file():
            new_state["three_by_four"] = file_fingerprint(three_by_four_path)
            new_state["three_by_four_signature"] = panel_ctx["signature"]
        _write_state_manifest(state_path, new_state)

    def compose(
        self,
        *,
        image_paths: Sequence[str],
        audio_paths: Sequence[str],
        output_path: str,
        script_data: Optional[Mapping[str, Any]] = None,
        enable_subtitles: bool = False,
        subtitle_config: Optional[Mapping[str, Any]] = None,
        bgm_audio_path: Optional[str] = None,
        bgm_volume: float = 0.15,
        narration_volume: float = 1.0,
        opening_image_path: Optional[str] = None,
        opening_narration_audio_path: Optional[str] = None,
        image_size: str = "1280x720",
        opening_quote: bool = True,
        project_root: Optional[str] = None,
        managed_media: Optional[Mapping[str, Any]] = None,
        panel_options: Optional[PanelOptions] = None,
        three_by_four_enabled: Optional[bool] = None,
        allow_fast_audio_remux: bool = True,
        limiter_limit: float = DEFAULT_ALIMITER_LIMIT,
        cancel_event: Optional[threading.Event] = None,
        workers: int = 0,
        save_plan: bool = True,
    ) -> Dict[str, Any]:
        """Execute full composition or fast audio remux with unified crash-safe delivery."""
        t_start = time.perf_counter()
        ffmpeg = ffmpeg_executable()
        if not ffmpeg:
            raise VideoProcessingError("未找到 FFmpeg，无法使用 ffmpeg 合成后端")

        job_id = uuid.uuid4().hex[:8]
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        three_by_four_path = derive_output_path(dest)
        tmp_master = dest.with_name(f".{dest.stem}.{job_id}.tmp{dest.suffix or '.mp4'}")
        tmp_3x4 = three_by_four_path.with_name(
            f".{three_by_four_path.stem}.{job_id}.tmp{three_by_four_path.suffix or '.mp4'}"
        )
        lock_path = composition_lock_path(dest, project_root)
        journal_path = _commit_journal_path(dest, project_root)
        state_path = _state_manifest_path(dest, project_root)
        temp_audio_paths: List[str] = []

        with active_cancellation_context(cancel_event) as active_cancel:
            try:
                with project_delivery_lock(lock_path, cancel_event=active_cancel):
                    recover_interrupted_delivery(dest, project_root)

                    plan, effective_sub_cfg, panel_ctx = self._prepare_plan(
                        image_paths=image_paths,
                        audio_paths=audio_paths,
                        script_data=script_data,
                        enable_subtitles=enable_subtitles,
                        subtitle_config=subtitle_config,
                        bgm_audio_path=bgm_audio_path,
                        bgm_volume=bgm_volume,
                        narration_volume=narration_volume,
                        opening_image_path=opening_image_path,
                        opening_narration_audio_path=opening_narration_audio_path,
                        image_size=image_size,
                        opening_quote=opening_quote,
                        project_root=project_root,
                        managed_media=managed_media,
                        panel_options=panel_options,
                        three_by_four_enabled=three_by_four_enabled,
                        temp_audio_paths=temp_audio_paths,
                        cancel_event=active_cancel,
                        save_plan=save_plan,
                    )

                    prev_state = _read_state_manifest(state_path) if allow_fast_audio_remux else None
                    can_reuse_master = (
                        allow_fast_audio_remux
                        and prev_state is not None
                        and prev_state.get("visual_signature") == plan.visual_signature
                        and _verify_video_reusable(
                            dest,
                            prev_state.get("master"),
                            expected_frames=plan.total_frames,
                            expected_duration=plan.total_duration,
                            expected_width=plan.width,
                            expected_height=plan.height,
                            fps=plan.fps,
                        )
                    )
                    can_reuse_3x4 = (
                        can_reuse_master
                        and panel_ctx["enabled"]
                        and prev_state is not None
                        and prev_state.get("three_by_four_signature") == panel_ctx["signature"]
                        and _verify_video_reusable(
                            three_by_four_path,
                            prev_state.get("three_by_four"),
                            expected_frames=plan.total_frames,
                            expected_duration=plan.total_duration,
                            fps=plan.fps,
                        )
                    )

                    fast_remux_master = False
                    fast_remux_3x4 = False
                    encoder_used = "copy"
                    fallback_triggered = False

                    with tempfile.TemporaryDirectory(prefix="grist-ffmpeg-compose-") as td:
                        work_dir = Path(td)

                        if can_reuse_master:
                            print("⚡️ 画面与时间轴未变化，启用快速音频重导（-c:v copy 复用现有视频流）...")
                            audio_res = mix_master_audio(
                                plan,
                                work_dir,
                                project_root=project_root,
                                limiter_limit=limiter_limit,
                                use_limiter=True,
                                cancel_event=active_cancel,
                            )
                            master_info = self._remux_master_to_temp(
                                dest, audio_res, tmp_master, plan, cancel_event=active_cancel
                            )
                            fast_remux_master = True
                        else:
                            print(f"目标视频尺寸: {plan.width}x{plan.height} @ {plan.fps}fps（共 {plan.total_frames} 帧）")
                            with ThreadPoolExecutor(max_workers=2) as prep_ex:
                                audio_fut = prep_ex.submit(
                                    mix_master_audio,
                                    plan,
                                    work_dir,
                                    project_root=project_root,
                                    limiter_limit=limiter_limit,
                                    use_limiter=True,
                                    cancel_event=active_cancel,
                                )
                                sub_fut = prep_ex.submit(
                                    render_subtitle_band_concat,
                                    plan.subtitles,
                                    width=plan.width,
                                    height=plan.height,
                                    fps=plan.fps,
                                    total_frames=plan.total_frames,
                                    subtitle_config=effective_sub_cfg,
                                    work_dir=work_dir,
                                    cancel_event=active_cancel,
                                )
                                audio_res = audio_fut.result()
                                sub_res = sub_fut.result()

                            encoder_used, fallback_triggered, master_info = self._render_master_to_temp(
                                ffmpeg=ffmpeg,
                                plan=plan,
                                audio_res=audio_res,
                                sub_res=sub_res,
                                tmp_master=tmp_master,
                                workers=workers,
                                cancel_event=active_cancel,
                            )

                        operations: List[DeliveryOperation] = [
                            DeliveryOperation(
                                role="master",
                                action="replace",
                                destination=dest,
                                temp_source=tmp_master,
                            )
                        ]
                        if panel_ctx["enabled"]:
                            fast_remux_3x4 = self._prepare_three_by_four_to_temp(
                                tmp_master=tmp_master,
                                existing_3x4=three_by_four_path,
                                tmp_3x4=tmp_3x4,
                                audio_res=audio_res,
                                plan=plan,
                                can_reuse_3x4=can_reuse_3x4,
                                script_data=script_data,
                                panel_ctx=panel_ctx,
                                cancel_event=active_cancel,
                            )
                            operations.append(
                                DeliveryOperation(
                                    role="three_by_four",
                                    action="replace",
                                    destination=three_by_four_path,
                                    temp_source=tmp_3x4,
                                )
                            )
                        elif three_by_four_path.exists():
                            # Clean stale 3:4 copy transactionally under the same project lock & commit.
                            operations.append(
                                DeliveryOperation(
                                    role="three_by_four",
                                    action="remove",
                                    destination=three_by_four_path,
                                )
                            )

                        self._commit_outputs(
                            operations=operations,
                            job_id=job_id,
                            journal_path=journal_path,
                            dest=dest,
                            three_by_four_path=three_by_four_path,
                            state_path=state_path,
                            plan=plan,
                            panel_ctx=panel_ctx,
                            cancel_event=active_cancel,
                        )

                print(f"最终视频已保存: {dest}")
                return {
                    "output_path": str(dest),
                    "backend": "ffmpeg",
                    "encoder_used": encoder_used,
                    "fallback_triggered": fallback_triggered,
                    "fast_remux_master": fast_remux_master,
                    "fast_remux_3x4": fast_remux_3x4,
                    "total_frames": plan.total_frames,
                    "total_seconds": round(time.perf_counter() - t_start, 3),
                    "probed": master_info,
                }
            finally:
                for cand in (tmp_master, tmp_3x4):
                    unregister_temp_file(cand)
                    with suppress(OSError):
                        cand.unlink(missing_ok=True)
                for tp in temp_audio_paths:
                    if tp and not is_persistent_cache_path(tp) and os.path.exists(tp):
                        with suppress(OSError):
                            os.remove(tp)
