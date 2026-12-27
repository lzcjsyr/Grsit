"""Unit & integration tests for the Phase 1 / 1.1 FFmpeg Step 5 composition pipeline.

Imports the live source `engine/` directly by default so unit tests always
exercise current source changes without depending on a prior stage build.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import wave

import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
ENGINE_DIR = REPO_ROOT / "engine"
BACKEND_DIR = REPO_ROOT / "backend"
TESTS_DIR = BACKEND_DIR / "tests"
for p in (str(ENGINE_DIR), str(BACKEND_DIR), str(TESTS_DIR)):
    if p in sys.path:
        sys.path.remove(p)
    sys.path.insert(0, p)

from core.config import config
from core.domain import composition_plan as plan_mod
from core.domain.composer import VideoComposer
from core.domain.composition_plan import SegmentPlan, build_composition_plan
from core.infra.media import delivery as media_delivery
from core.infra.media import encoding as media_encoding
from core.infra.media import ffmpeg as media_ffmpeg
from core.infra.media import ffmpeg_composer as ffmpeg_composer_mod
from core.infra.media.audio_mixer import mix_master_audio
from core.infra.media.ffmpeg_composer import FFmpegComposer
from core.infra.media.frame_renderer import (
    _VideoFrameSource,
    _blend_transition_frame,
    select_render_concurrency,
)
from core.infra.media.three_by_four import PanelOptions, derive_output_path, export_three_by_four_video
from core.shared import VideoProcessingError
from media_test_utils import analyze_audio_peaks, dominant_frequency_hz, extract_frame_rgb_at_index


def _write_sine_wav(
    path: Path,
    duration_sec: float,
    *,
    freq: float = 440.0,
    amp: float = 0.5,
    sample_rate: int = 48000,
    channels: int = 1,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(round(duration_sec * sample_rate))
    mono = [
        int(max(-32767, min(32767, round(amp * 32767.0 * math.sin(2.0 * math.pi * freq * i / sample_rate)))))
        for i in range(n_frames)
    ]
    if channels == 1:
        interleaved = mono
    else:
        interleaved = []
        for s in mono:
            interleaved.extend([s] * channels)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{len(interleaved)}h", *interleaved))
    return path


def _write_test_image(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (640, 360)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path)
    return path


def _write_two_color_video(path: Path, *, width: int = 160, height: int = 90, fps: int = 24) -> Path:
    """Create a 2-second H.264 MP4: 0..1s pure red, 1..2s pure blue."""
    ffmpeg = media_ffmpeg.ffmpeg_executable()
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg, "-y", "-v", "error", "-nostdin",
            "-f", "lavfi", "-i", f"color=c=red:s={width}x{height}:r={fps}:d=1",
            "-f", "lavfi", "-i", f"color=c=blue:s={width}x{height}:r={fps}:d=1",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0,format=yuv420p[v]",
            "-map", "[v]", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
            str(path),
        ],
        check=True,
        stdin=subprocess.DEVNULL,
    )
    return path


def _default_sub_cfg() -> dict:
    return {
        "style": "editorial",
        "font_size": 48,
        "font_family": "auto",
        "ttc_index": 0,
        "color": "white",
        "stroke_color": "black",
        "stroke_width": 4,
        "position": ("center", "bottom"),
        "margin_bottom": 40,
        "max_chars_per_line": 16,
        "max_lines": 1,
        "line_spacing": 10,
        "letter_spacing": 1,
        "background_color": (0, 0, 0),
        "background_opacity": 0.0,
        "background_horizontal_padding": 16,
        "background_vertical_padding": 8,
        "shadow_enabled": True,
        "shadow_color": "black",
        "shadow_offset": (0, 2),
    }


class CompositionPlanTests(unittest.TestCase):
    def test_cumulative_frame_boundaries_prevent_drift_over_50_segments(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = _write_test_image(root / "img.png", (40, 80, 120), (320, 180))
            wav = _write_sine_wav(root / "v.wav", 1.016)
            plan = build_composition_plan(
                image_paths=[str(img)] * 50,
                audio_paths=[str(wav)] * 50,
                script_data=None,
                enable_subtitles=False,
                subtitle_config=_default_sub_cfg(),
                bgm_audio_path=None,
                bgm_volume=0.1,
                narration_volume=1.0,
                opening_image_path=None,
                opening_narration_audio_path=None,
                image_size="320x180",
                opening_quote=False,
                fps=30,
                bitrate_mode="quality",
                quality_level=70,
                zoom_ratio=1.08,
                narration_speed_factor=1.0,
                opening_fadein_seconds=0.0,
                ending_fade_seconds=0.0,
                enable_transitions=True,
                transition_style="crossfade",
                transition_duration=0.8,
                long_video_mode="crop",
                bgm_normalize_loudness=False,
                bgm_target_loudness=15.0,
                bgm_loudness_range=6.5,
                audio_ducking_enabled=False,
                audio_ducking_strength=0.5,
                audio_ducking_smooth_seconds=0.12,
                temp_audio_paths=[],
            )
            expected_total_frames = round(50 * 1.016 * 30)
            self.assertEqual(plan.total_frames, expected_total_frames)
            self.assertEqual(sum(s.frames for s in plan.segments), expected_total_frames)
            self.assertAlmostEqual(plan.segments[-1].zoom_ratio, 1.0)
            self.assertAlmostEqual(plan.segments[0].zoom_ratio, 1.08)
            self.assertEqual(len(plan.transitions), 49)
            self.assertEqual(plan.transitions[0].center_frame, plan.segments[0].end_frame)

    def test_visual_signature_ignores_bgm_but_detects_visual_or_subtitle_edits(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = _write_test_image(root / "img.png", (10, 20, 30), (320, 180))
            wav = _write_sine_wav(root / "v.wav", 1.5)
            bgm1 = _write_sine_wav(root / "bgm1.wav", 2.0, freq=220.0)
            bgm2 = _write_sine_wav(root / "bgm2.wav", 2.0, freq=330.0)

            def _make(bgm, bgm_vol, narr_vol, sub_text):
                return build_composition_plan(
                    image_paths=[str(img)],
                    audio_paths=[str(wav)],
                    script_data={"segments": [{"index": 1, "content": sub_text}]},
                    enable_subtitles=True,
                    subtitle_config=_default_sub_cfg(),
                    bgm_audio_path=str(bgm),
                    bgm_volume=bgm_vol,
                    narration_volume=narr_vol,
                    opening_image_path=None,
                    opening_narration_audio_path=None,
                    image_size="320x180",
                    opening_quote=False,
                    fps=24,
                    bitrate_mode="quality",
                    quality_level=70,
                    zoom_ratio=1.0,
                    narration_speed_factor=1.0,
                    opening_fadein_seconds=0.0,
                    ending_fade_seconds=0.0,
                    enable_transitions=False,
                    transition_style="cut",
                    transition_duration=0.0,
                    long_video_mode="crop",
                    bgm_normalize_loudness=False,
                    bgm_target_loudness=15.0,
                    bgm_loudness_range=6.5,
                    audio_ducking_enabled=False,
                    audio_ducking_strength=0.5,
                    audio_ducking_smooth_seconds=0.12,
                    temp_audio_paths=[],
                )

            p_a = _make(bgm1, 0.1, 1.0, "第一句话")
            p_b = _make(bgm2, 0.3, 2.0, "第一句话")
            p_c = _make(bgm1, 0.1, 1.0, "改过的字幕")
            self.assertEqual(p_a.visual_signature, p_b.visual_signature)
            self.assertNotEqual(p_a.visual_signature, p_c.visual_signature)


class AudioAndCacheEdgeTests(unittest.TestCase):
    def test_mixed_sample_rate_narration_concat_preserves_pitch_and_duration(self):
        """P0 regression: mixing 48kHz and 24kHz narration must never pitch-shift or truncate."""
        for rates in ((48000, 24000), (24000, 48000)):
            with self.subTest(rates=rates), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                img = _write_test_image(root / "img.png", (30, 30, 30), (160, 90))
                w1 = _write_sine_wav(root / "v1.wav", 1.0, freq=440.0, amp=0.5, sample_rate=rates[0], channels=1)
                w2 = _write_sine_wav(root / "v2.wav", 1.0, freq=440.0, amp=0.5, sample_rate=rates[1], channels=2)
                plan = build_composition_plan(
                    image_paths=[str(img), str(img)],
                    audio_paths=[str(w1), str(w2)],
                    script_data=None,
                    enable_subtitles=False,
                    subtitle_config=_default_sub_cfg(),
                    bgm_audio_path=None,
                    bgm_volume=0.0,
                    narration_volume=1.0,
                    opening_image_path=None,
                    opening_narration_audio_path=None,
                    image_size="160x90",
                    opening_quote=False,
                    fps=24,
                    bitrate_mode="quality",
                    quality_level=70,
                    zoom_ratio=1.0,
                    narration_speed_factor=1.0,
                    opening_fadein_seconds=0.0,
                    ending_fade_seconds=0.0,
                    enable_transitions=False,
                    transition_style="cut",
                    transition_duration=0.0,
                    long_video_mode="crop",
                    bgm_normalize_loudness=False,
                    bgm_target_loudness=15.0,
                    bgm_loudness_range=6.5,
                    audio_ducking_enabled=False,
                    audio_ducking_strength=0.5,
                    audio_ducking_smooth_seconds=0.12,
                    temp_audio_paths=[],
                )
                mix_res = mix_master_audio(plan, root / "work")
                with wave.open(str(mix_res.audio_path), "rb") as wf:
                    sr = wf.getframerate()
                    ch = wf.getnchannels()
                    nframes = wf.getnframes()
                    raw = wf.readframes(nframes)
                self.assertEqual(sr, 48000)
                self.assertAlmostEqual(nframes / float(sr), 2.0, delta=0.02)
                pcm = np.frombuffer(raw, dtype=np.int16).reshape(-1, ch)[:, 0]
                first_half = pcm[int(0.2 * sr) : int(0.8 * sr)]
                second_half = pcm[int(1.2 * sr) : int(1.8 * sr)]
                # Both halves must remain loud and at 440Hz (never 880Hz or silent!)
                self.assertGreater(float(np.max(np.abs(first_half))), 5000.0)
                self.assertGreater(float(np.max(np.abs(second_half))), 5000.0)
                self.assertAlmostEqual(dominant_frequency_hz(first_half, sr), 440.0, delta=10.0)
                self.assertAlmostEqual(dominant_frequency_hz(second_half, sr), 440.0, delta=10.0)

    def test_persistent_bgm_cache_uses_content_hash_and_survives_temp_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_dir = root / "persistent_bgm_cache"
            proj_a = root / "proj_a"
            proj_b = root / "proj_b"
            proj_a.mkdir()
            proj_b.mkdir()
            # Same filename & identical content in two different folders -> MUST share cache
            bgm_a = _write_sine_wav(proj_a / "theme.wav", 1.2, freq=260.0, amp=0.3)
            bgm_b_same = proj_b / "theme.wav"
            bgm_b_same.write_bytes(bgm_a.read_bytes())
            # Same filename with DIFFERENT content -> MUST NOT collide even if size/mtime match!
            proj_c = root / "proj_c"
            proj_c.mkdir()
            bgm_c_diff = _write_sine_wav(proj_c / "theme.wav", 1.2, freq=520.0, amp=0.3)
            st_a = bgm_a.stat()
            os.utime(bgm_c_diff, ns=(st_a.st_atime_ns, st_a.st_mtime_ns))
            temp_wav = _write_sine_wav(proj_a / "temp_speed.wav", 0.5)

            with patch.dict(os.environ, {"GRIST_BGM_CACHE_DIR": str(cache_dir)}):
                out_a = media_ffmpeg.normalize_loudness(
                    str(bgm_a), str(proj_a), target_loudness=15.0, loudness_range=6.5, enabled=True
                )
                self.assertTrue(media_ffmpeg.is_persistent_cache_path(out_a))
                self.assertFalse(Path(out_a).resolve().is_relative_to(proj_a.resolve()))

                with patch.object(media_ffmpeg, "run_cancellable_subprocess", side_effect=AssertionError("should hit cache")):
                    out_b = media_ffmpeg.normalize_loudness(
                        str(bgm_b_same), str(proj_b), target_loudness=15.0, loudness_range=6.5, enabled=True
                    )
                self.assertEqual(out_a, out_b)

                out_c = media_ffmpeg.normalize_loudness(
                    str(bgm_c_diff), str(proj_c), target_loudness=15.0, loudness_range=6.5, enabled=True
                )
                self.assertNotEqual(out_a, out_c)

                # Legacy cleanup must delete real temp file but NEVER delete persistent cache
                VideoComposer()._cleanup_resources([], [], None, [str(temp_wav), out_a])
                self.assertFalse(temp_wav.exists())
                self.assertTrue(Path(out_a).is_file())

    def test_resolution_adaptive_concurrency(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GRIST_COMPOSER_WORKERS", None)
            with patch("os.cpu_count", return_value=12):
                w720, q720 = select_render_concurrency(1280, 720)
                w1440, q1440 = select_render_concurrency(2560, 1440)
                w4k, q4k = select_render_concurrency(3840, 2160)
                self.assertEqual(w720, 6)
                self.assertEqual(w1440, 4)
                self.assertEqual(w4k, 4)
                self.assertGreater(q720, q1440)
                self.assertGreaterEqual(q1440, q4k)

    def test_cross_platform_encoder_selection_and_cancel_no_fallback(self):
        media_encoding.select_video_encoder.cache_clear()
        with patch.object(media_encoding, "run_cancellable_subprocess") as run:
            run.side_effect = [
                subprocess.CompletedProcess([], 1, "", "No NVENC"),
                subprocess.CompletedProcess([], 0, "", ""),
            ]
            enc = media_encoding.select_video_encoder(1920, 1080, fps=30, platform="win32", requested="auto")
            self.assertEqual(enc, "h264_qsv")
            self.assertEqual(run.call_count, 2)

        ev = threading.Event()
        ev.set()
        with self.assertRaises(media_ffmpeg.ExportCancelledError):
            media_encoding.select_video_encoder(1280, 720, fps=30, platform="darwin", cancel_event=ev)


class FFmpegComposerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._saved = {
            k: getattr(config, k)
            for k in (
                "COMPOSER_BACKEND", "VIDEO_OUTPUT_FPS", "VIDEO_BITRATE_MODE", "VIDEO_QUALITY_LEVEL",
                "IMAGE_ZOOM_IN_RATIO", "OPENING_FADEIN_SECONDS", "ENDING_FADE_SECONDS",
                "ENABLE_TRANSITIONS", "TRANSITION_STYLE", "TRANSITION_DURATION",
                "VIDEO_MATERIAL_LONGER_THAN_AUDIO_MODE",
                "BGM_NORMALIZE_LOUDNESS", "BGM_TARGET_LOUDNESS", "BGM_LOUDNESS_RANGE",
                "AUDIO_DUCKING_ENABLED", "THREE_BY_FOUR_ENABLED", "THREE_BY_FOUR_THEME",
                "SUBTITLE_STYLE", "SUBTITLE_FONT_SIZE", "SUBTITLE_FONT_FAMILY", "SUBTITLE_FONT_TTC_INDEX",
                "SUBTITLE_COLOR", "SUBTITLE_STROKE_COLOR", "SUBTITLE_STROKE_WIDTH",
                "SUBTITLE_POSITION", "SUBTITLE_MARGIN_BOTTOM", "SUBTITLE_MAX_CHARS_PER_LINE",
                "SUBTITLE_MAX_LINES", "SUBTITLE_LINE_SPACING", "SUBTITLE_LETTER_SPACING",
                "SUBTITLE_BACKGROUND_COLOR", "SUBTITLE_BACKGROUND_OPACITY",
                "SUBTITLE_BACKGROUND_H_PADDING", "SUBTITLE_BACKGROUND_V_PADDING",
                "SUBTITLE_SHADOW_ENABLED", "SUBTITLE_SHADOW_COLOR", "SUBTITLE_SHADOW_OFFSET",
                "NARRATION_SPEED_FACTOR",
            )
        }
        config.VIDEO_OUTPUT_FPS = 24
        config.VIDEO_BITRATE_MODE = "quality"
        config.VIDEO_QUALITY_LEVEL = 70
        config.IMAGE_ZOOM_IN_RATIO = 1.06
        config.OPENING_FADEIN_SECONDS = 0.2
        config.ENDING_FADE_SECONDS = 0.5
        config.ENABLE_TRANSITIONS = False
        config.VIDEO_MATERIAL_LONGER_THAN_AUDIO_MODE = "crop"
        config.BGM_NORMALIZE_LOUDNESS = False
        config.AUDIO_DUCKING_ENABLED = False
        config.THREE_BY_FOUR_ENABLED = True
        config.THREE_BY_FOUR_THEME = "ink"
        config.NARRATION_SPEED_FACTOR = 1.0
        config.SUBTITLE_STYLE = "editorial"
        config.SUBTITLE_FONT_SIZE = 44
        config.SUBTITLE_FONT_FAMILY = "auto"
        config.SUBTITLE_FONT_TTC_INDEX = 0
        config.SUBTITLE_COLOR = "white"
        config.SUBTITLE_STROKE_COLOR = "black"
        config.SUBTITLE_STROKE_WIDTH = 4
        config.SUBTITLE_POSITION = ("center", "bottom")
        config.SUBTITLE_MARGIN_BOTTOM = 30
        config.SUBTITLE_MAX_CHARS_PER_LINE = 16
        config.SUBTITLE_MAX_LINES = 1
        config.SUBTITLE_LINE_SPACING = 8
        config.SUBTITLE_LETTER_SPACING = 1
        config.SUBTITLE_BACKGROUND_COLOR = (0, 0, 0)
        config.SUBTITLE_BACKGROUND_OPACITY = 0.0
        config.SUBTITLE_BACKGROUND_H_PADDING = 16
        config.SUBTITLE_BACKGROUND_V_PADDING = 8
        config.SUBTITLE_SHADOW_ENABLED = True
        config.SUBTITLE_SHADOW_COLOR = "black"
        config.SUBTITLE_SHADOW_OFFSET = (0, 2)

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(config, k, v)

    def test_dual_engine_resolution_defaults_to_ffmpeg_with_moviepy_fallback(self):
        config.COMPOSER_BACKEND = "ffmpeg"
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GRIST_COMPOSER_BACKEND", None)
            self.assertEqual(VideoComposer.resolve_composer_backend(), "ffmpeg")
            self.assertEqual(VideoComposer.resolve_composer_backend("moviepy"), "moviepy")
        with patch.dict(os.environ, {"GRIST_COMPOSER_BACKEND": "moviepy"}):
            self.assertEqual(VideoComposer.resolve_composer_backend(), "moviepy")
        config.COMPOSER_BACKEND = "moviepy"
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GRIST_COMPOSER_BACKEND", None)
            self.assertEqual(VideoComposer.resolve_composer_backend(), "moviepy")

    def test_cropped_video_tail_reuses_last_rendered_frame_without_jumping(self):
        """P0 regression: 2s red->blue video cropped to 1s narration + 0.5s tail must freeze RED, not BLUE."""
        config.OPENING_FADEIN_SECONDS = 0.0
        config.ENDING_FADE_SECONDS = 0.5
        config.VIDEO_MATERIAL_LONGER_THAN_AUDIO_MODE = "crop"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vid = _write_two_color_video(root / "red_then_blue.mp4", width=160, height=90, fps=24)
            wav = _write_sine_wav(root / "v1.wav", 1.0)
            out_mp4 = root / "final_video.mp4"
            FFmpegComposer().compose(
                image_paths=[str(vid)],
                audio_paths=[str(wav)],
                output_path=str(out_mp4),
                enable_subtitles=False,
                image_size="160x90",
                opening_quote=False,
                project_root=str(root),
                three_by_four_enabled=False,
            )
            # Frame 23 is last main frame (red); frame 26 is inside tail freeze (before fade-out finishes)
            f_main_last = extract_frame_rgb_at_index(out_mp4, 23, 160, 90)
            f_tail_early = extract_frame_rgb_at_index(out_mp4, 26, 160, 90)
            mean_main = f_main_last.mean(axis=(0, 1))
            mean_tail = f_tail_early.mean(axis=(0, 1))
            # Red channel must dominate Blue channel in BOTH main end and tail freeze!
            self.assertGreater(mean_main[0], 180)
            self.assertLess(mean_main[2], 30)
            self.assertGreater(mean_tail[0], 100)
            self.assertLess(mean_tail[2], 30)

    def test_single_quote_in_paths_composes_cleanly(self):
        """P0 regression: folder/file names containing ASCII single quotes must not break ffconcat."""
        with tempfile.TemporaryDirectory() as td:
            quoted_dir = Path(td) / "Cody's Video 项目"
            img = _write_test_image(quoted_dir / "joe's scene.png", (50, 90, 130), (320, 180))
            wav = _write_sine_wav(quoted_dir / "joe's voice.wav", 1.0)
            bgm = _write_sine_wav(quoted_dir / "joe's bgm.wav", 1.5, freq=220.0)
            out_mp4 = quoted_dir / "final_video.mp4"
            res = FFmpegComposer().compose(
                image_paths=[str(img)],
                audio_paths=[str(wav)],
                output_path=str(out_mp4),
                script_data={"segments": [{"index": 1, "content": "单引号路径测试"}]},
                enable_subtitles=True,
                bgm_audio_path=str(bgm),
                image_size="320x180",
                opening_quote=False,
                project_root=str(quoted_dir),
                three_by_four_enabled=False,
            )
            self.assertTrue(out_mp4.is_file())
            self.assertEqual(res["probed"]["video_packets"], res["total_frames"])

    def test_corrupt_video_fails_loudly_without_black_frames_or_software_fallback(self):
        """P0 regression: corrupt video must raise VideoProcessingError (never black frames, never libx264 retry)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad_vid = root / "corrupt.mp4"
            bad_vid.write_bytes(b"NOT_A_VALID_MP4_STREAM" * 100)
            wav = _write_sine_wav(root / "v1.wav", 1.0)
            out_mp4 = root / "final_video.mp4"
            out_mp4.write_bytes(b"EXISTING_GOOD_VIDEO")

            # Bypass plan probe so we directly test frame_renderer decode failure handling
            fake_info = {"video_duration": 1.0, "color_space": None}
            encoders_called = []
            orig_build = media_encoding.build_encoder_args

            def _spy_build(enc, *a, **kw):
                encoders_called.append(enc)
                return orig_build(enc, *a, **kw)

            with patch("core.domain.composition_plan.probe_media_info", return_value=fake_info), \
                 patch("core.infra.media.ffmpeg_composer.select_video_encoder", return_value="h264_videotoolbox"), \
                 patch("core.infra.media.ffmpeg_composer.build_encoder_args", side_effect=_spy_build):
                with self.assertRaises(VideoProcessingError):
                    FFmpegComposer().compose(
                        image_paths=[str(bad_vid)],
                        audio_paths=[str(wav)],
                        output_path=str(out_mp4),
                        enable_subtitles=False,
                        image_size="160x90",
                        opening_quote=False,
                        project_root=str(root),
                        three_by_four_enabled=False,
                    )
            # Non-hardware decode failure must NOT trigger libx264 fallback and must keep old deliverable
            self.assertNotIn("libx264", encoders_called)
            self.assertEqual(out_mp4.read_bytes(), b"EXISTING_GOOD_VIDEO")
            self.assertEqual(list(root.glob(".final_video.tmp*")), [])

    def test_fast_remux_verifies_before_replacing_existing_master_and_3x4(self):
        """P0 regression: if verification fails during fast remux, neither master nor 3:4 may be overwritten."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".studio").mkdir()
            img = _write_test_image(root / "s1.png", (30, 80, 120), (320, 180))
            wav = _write_sine_wav(root / "v1.wav", 1.0)
            bgm1 = _write_sine_wav(root / "b1.wav", 1.5, freq=220.0)
            bgm2 = _write_sine_wav(root / "b2.wav", 1.5, freq=330.0)
            out_mp4 = root / "final_video.mp4"
            out_3x4 = derive_output_path(out_mp4)
            script = {"cover_titles": ["标题"], "segments": [{"index": 1, "content": "测试"}]}

            composer = FFmpegComposer()
            composer.compose(
                image_paths=[str(img)],
                audio_paths=[str(wav)],
                output_path=str(out_mp4),
                script_data=script,
                enable_subtitles=True,
                bgm_audio_path=str(bgm1),
                image_size="320x180",
                opening_quote=False,
                project_root=str(root),
                panel_options=PanelOptions(theme="ink"),
                three_by_four_enabled=True,
            )
            orig_master_bytes = out_mp4.read_bytes()
            orig_3x4_bytes = out_3x4.read_bytes()

            # Simulate verification failure on the second call (3:4 temp verification)
            calls = []
            from core.infra.media import ffmpeg_composer as fc_mod
            real_verify = fc_mod._verify_rendered_video

            def _fail_on_3x4(path, plan, *, check_dimensions=True):
                calls.append(check_dimensions)
                if not check_dimensions:
                    raise VideoProcessingError("Simulated 3:4 verify failure")
                return real_verify(path, plan, check_dimensions=check_dimensions)

            with patch.object(fc_mod, "_verify_rendered_video", side_effect=_fail_on_3x4):
                with self.assertRaises(VideoProcessingError):
                    composer.compose(
                        image_paths=[str(img)],
                        audio_paths=[str(wav)],
                        output_path=str(out_mp4),
                        script_data=script,
                        enable_subtitles=True,
                        bgm_audio_path=str(bgm2),
                        image_size="320x180",
                        opening_quote=False,
                        project_root=str(root),
                        panel_options=PanelOptions(theme="ink"),
                        three_by_four_enabled=True,
                    )

            # BOTH existing deliverables must remain completely untouched, with zero temp leftovers
            self.assertEqual(out_mp4.read_bytes(), orig_master_bytes)
            self.assertEqual(out_3x4.read_bytes(), orig_3x4_bytes)
            self.assertEqual(list(root.glob(".*remux.tmp*")), [])

    def test_full_compose_and_fast_audio_remux_covers_master_and_3x4(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".studio").mkdir()
            img1 = _write_test_image(root / "s1.png", (30, 70, 140), (640, 360))
            img2 = _write_test_image(root / "s2.png", (140, 60, 40), (640, 360))
            wav1 = _write_sine_wav(root / "v1.wav", 1.2, freq=440.0, amp=0.8)
            wav2 = _write_sine_wav(root / "v2.wav", 1.0, freq=520.0, amp=0.8)
            bgm1 = _write_sine_wav(root / "bgm1.wav", 2.0, freq=200.0, amp=0.25)
            bgm2 = _write_sine_wav(root / "bgm2.wav", 2.0, freq=300.0, amp=0.25)
            out_mp4 = root / "final_video.mp4"
            out_3x4 = derive_output_path(out_mp4)
            script = {
                "cover_titles": ["测试标题"],
                "cover_subtitles": ["副标题"],
                "golden_quotes": ["一句测试金句"],
                "segments": [
                    {"index": 1, "content": "第一段测试字幕"},
                    {"index": 2, "content": "第二段测试字幕"},
                ],
            }

            composer = FFmpegComposer()
            r1 = composer.compose(
                image_paths=[str(img1), str(img2)],
                audio_paths=[str(wav1), str(wav2)],
                output_path=str(out_mp4),
                script_data=script,
                enable_subtitles=True,
                bgm_audio_path=str(bgm1),
                bgm_volume=0.15,
                narration_volume=2.0,
                image_size="320x180",
                opening_quote=False,
                project_root=str(root),
                panel_options=PanelOptions(theme="ink"),
                three_by_four_enabled=True,
            )
            self.assertFalse(r1["fast_remux_master"])
            self.assertTrue(out_mp4.is_file())
            self.assertTrue(out_3x4.is_file())
            self.assertTrue((root / ".studio" / "composition_plan.json").is_file())

            peaks = analyze_audio_peaks(out_mp4)
            self.assertLessEqual(peaks["float_peak_linear"], 1.02)
            self.assertLessEqual(peaks.get("true_peak_dbfs", 0.0), 0.1)

            r2 = composer.compose(
                image_paths=[str(img1), str(img2)],
                audio_paths=[str(wav1), str(wav2)],
                output_path=str(out_mp4),
                script_data=script,
                enable_subtitles=True,
                bgm_audio_path=str(bgm2),
                bgm_volume=0.2,
                narration_volume=1.5,
                image_size="320x180",
                opening_quote=False,
                project_root=str(root),
                panel_options=PanelOptions(theme="ink"),
                three_by_four_enabled=True,
            )
            self.assertTrue(r2["fast_remux_master"])
            self.assertTrue(r2["fast_remux_3x4"])
            self.assertEqual(r2["encoder_used"], "copy")

            r3 = composer.compose(
                image_paths=[str(img1), str(img2)],
                audio_paths=[str(wav1), str(wav2)],
                output_path=str(out_mp4),
                script_data=script,
                enable_subtitles=True,
                bgm_audio_path=str(bgm1),
                bgm_volume=0.1,
                narration_volume=1.5,
                image_size="320x180",
                opening_quote=False,
                project_root=str(root),
                panel_options=PanelOptions(theme="paper"),
                three_by_four_enabled=True,
            )
            self.assertTrue(r3["fast_remux_master"])
            self.assertFalse(r3["fast_remux_3x4"])

            script_edited = {
                **script,
                "segments": [
                    {"index": 1, "content": "修改后的字幕文本"},
                    {"index": 2, "content": "第二段测试字幕"},
                ],
            }
            r4 = composer.compose(
                image_paths=[str(img1), str(img2)],
                audio_paths=[str(wav1), str(wav2)],
                output_path=str(out_mp4),
                script_data=script_edited,
                enable_subtitles=True,
                bgm_audio_path=str(bgm1),
                bgm_volume=0.1,
                narration_volume=1.5,
                image_size="320x180",
                opening_quote=False,
                project_root=str(root),
                panel_options=PanelOptions(theme="paper"),
                three_by_four_enabled=True,
            )
            self.assertFalse(r4["fast_remux_master"])
            self.assertNotEqual(r4["encoder_used"], "copy")

    def test_all_nine_pure_visual_transitions_preserve_timeline_and_render_valid_midpoints(self):
        """P1 regression: verify all 9 transition styles keep audio timeline intact and render expected transitions."""
        config.OPENING_FADEIN_SECONDS = 0.0
        config.ENDING_FADE_SECONDS = 0.0
        config.IMAGE_ZOOM_IN_RATIO = 1.0
        config.ENABLE_TRANSITIONS = True
        config.TRANSITION_DURATION = 0.5
        all_styles = [
            "crossfade", "fade_black", "fade_white",
            "wipe_left", "wipe_right", "slide_left", "slide_right",
            "zoom_in", "zoom_out",
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            red_img = _write_test_image(root / "red.png", (240, 20, 20), (160, 90))
            blue_img = _write_test_image(root / "blue.png", (20, 20, 240), (160, 90))
            w1 = _write_sine_wav(root / "w1.wav", 1.0)
            w2 = _write_sine_wav(root / "w2.wav", 1.0)
            for style in all_styles:
                with self.subTest(style=style):
                    config.TRANSITION_STYLE = style
                    out_mp4 = root / f"tr_{style}.mp4"
                    res = FFmpegComposer().compose(
                        image_paths=[str(red_img), str(blue_img)],
                        audio_paths=[str(w1), str(w2)],
                        output_path=str(out_mp4),
                        enable_subtitles=False,
                        image_size="160x90",
                        opening_quote=False,
                        project_root=str(root),
                        three_by_four_enabled=False,
                        allow_fast_audio_remux=False,
                    )
                    # Total frames must ALWAYS be 2.0s * 24fps = 48 (zero shortening!)
                    self.assertEqual(res["total_frames"], 48)
                    self.assertEqual(res["probed"]["video_packets"], 48)
                    # Midpoint frame (index 23 or 24) checks
                    mid = extract_frame_rgb_at_index(out_mp4, 24, 160, 90)
                    if style == "fade_black":
                        self.assertLess(float(mid.mean()), 80.0)
                    elif style == "fade_white":
                        self.assertGreater(float(mid.mean()), 180.0)
                    elif style in ("wipe_left", "slide_right"):
                        # Left half transitioned toward blue, right half still red
                        self.assertGreater(float(mid[:, :40, 2].mean()), float(mid[:, 120:, 2].mean()))
                    elif style in ("wipe_right", "slide_left"):
                        # Right half transitioned toward blue, left half still red
                        self.assertGreater(float(mid[:, 120:, 2].mean()), float(mid[:, :40, 2].mean()))
                    else:
                        # Crossfade / zoom_in / zoom_out blends red and blue
                        self.assertGreater(float(mid[:, :, 0].mean()), 40.0)
                        self.assertGreater(float(mid[:, :, 2].mean()), 40.0)

    def test_explicit_cancel_never_triggers_software_fallback_and_keeps_old_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = _write_test_image(root / "s1.png", (60, 90, 120), (640, 360))
            wav = _write_sine_wav(root / "v1.wav", 3.0)
            out_mp4 = root / "final_video.mp4"
            out_mp4.write_bytes(b"KEEP_EXISTING_GOOD_MASTER")

            cancel_ev = threading.Event()
            encoders_called = []
            orig_build = media_encoding.build_encoder_args

            def _spy_build(encoder, *args, **kwargs):
                encoders_called.append(encoder)
                cancel_ev.set()
                return orig_build(encoder, *args, **kwargs)

            with patch("core.infra.media.ffmpeg_composer.select_video_encoder", return_value="h264_videotoolbox"), \
                 patch("core.infra.media.ffmpeg_composer.build_encoder_args", side_effect=_spy_build):
                with self.assertRaises(media_ffmpeg.ExportCancelledError):
                    FFmpegComposer().compose(
                        image_paths=[str(img)],
                        audio_paths=[str(wav)],
                        output_path=str(out_mp4),
                        enable_subtitles=False,
                        image_size="320x180",
                        opening_quote=False,
                        project_root=str(root),
                        three_by_four_enabled=False,
                        cancel_event=cancel_ev,
                    )

            self.assertNotIn("libx264", encoders_called)
            self.assertEqual(out_mp4.read_bytes(), b"KEEP_EXISTING_GOOD_MASTER")
            self.assertEqual(list(root.glob(".final_video.tmp*")), [])

    def test_three_by_four_cancel_does_not_fallback_or_overwrite(self):
        """P1 regression: cancelling 3:4 export stops cleanly without software fallback or overwriting."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            master = _write_two_color_video(root / "final_video.mp4", width=320, height=180, fps=24)
            out_3x4 = root / "final_video_3x4.mp4"
            out_3x4.write_bytes(b"KEEP_EXISTING_3X4")
            ev = threading.Event()
            ev.set()
            with self.assertRaises(media_ffmpeg.ExportCancelledError):
                export_three_by_four_video(master, out_3x4, {"cover_titles": ["测试"]}, cancel_event=ev)
            self.assertEqual(out_3x4.read_bytes(), b"KEEP_EXISTING_3X4")
            self.assertEqual(list(root.glob(".*tmp*")), [])

    def test_desktop_signal_hook_cancels_registered_media_jobs_without_deleting_bgm_cache(self):
        import headless

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_dir = root / "bgm_cache"
            cache_dir.mkdir()
            cached_bgm = cache_dir / "bgm_abc.wav"
            cached_bgm.write_bytes(b"CACHED")
            job_tmp = root / ".job.tmp.mp4"
            job_tmp.write_bytes(b"TEMP")

            with patch.dict(os.environ, {"GRIST_BGM_CACHE_DIR": str(cache_dir)}):
                ev = threading.Event()
                with media_ffmpeg.active_cancellation_context(ev):
                    media_ffmpeg.register_temp_file(job_tmp)
                    media_ffmpeg.register_temp_file(cached_bgm)
                    headless._cancel_media_operations()
                self.assertTrue(ev.is_set())
                self.assertFalse(job_tmp.exists())
                self.assertTrue(cached_bgm.is_file())

    def test_cancellable_loudnorm_stops_promptly_without_leaving_temp_or_cache(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache_dir = root / "bgm_cache"
            bgm = _write_sine_wav(root / "long_bgm.wav", 12.0, freq=220.0, amp=0.4)
            ev = threading.Event()
            threading.Timer(0.15, ev.set).start()
            t0 = time.perf_counter()
            with patch.dict(os.environ, {"GRIST_BGM_CACHE_DIR": str(cache_dir)}):
                with self.assertRaises(media_ffmpeg.ExportCancelledError):
                    media_ffmpeg.normalize_loudness(
                        str(bgm),
                        str(root),
                        target_loudness=15.0,
                        loudness_range=6.5,
                        enabled=True,
                        cancel_event=ev,
                    )
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 2.5)
            self.assertEqual(list(cache_dir.glob("*")), [])

    # ------------------------------------------------------------------
    # Phase 1.2 boundary regressions
    # ------------------------------------------------------------------

    def test_bgm_cache_pruning_protects_unmanaged_symlinks_pinned_and_uses_true_lru(self):
        """P0 regression: _prune_bgm_cache must only delete oldest managed bgm_<24hex>.wav files."""
        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td)
            unmanaged = cache_dir / "original.wav"
            unmanaged.write_bytes(b"U" * 4096)

            # Symlink that even mimics managed naming must never be deleted
            symlink_target = cache_dir / "external_keep.wav"
            symlink_target.write_bytes(b"E" * 2048)
            managed_symlink = cache_dir / f"bgm_{'f' * 24}.wav"
            managed_symlink.symlink_to(symlink_target)

            # Create 35 managed cache files with strictly increasing mtimes (0 = oldest, 34 = newest)
            managed_files = []
            base_time = 1_700_000_000.0
            for i in range(35):
                p = cache_dir / f"bgm_{i:024x}.wav"
                p.write_bytes(b"X" * 2048)
                t = base_time + i * 10.0
                os.utime(p, (t, t))
                managed_files.append(p)

            # Pin the oldest managed file (#0) as actively in use
            pinned_oldest = managed_files[0]
            with patch.dict(os.environ, {"GRIST_BGM_CACHE_DIR": str(cache_dir)}):
                with media_ffmpeg.hold_bgm_cache_file(pinned_oldest):
                    # First: count-limit pruning (max 32 files => pinned #0 + newest 31 files #4..#34 survive)
                    media_ffmpeg._prune_bgm_cache(cache_dir)

                    self.assertTrue(unmanaged.is_file(), "Unmanaged user WAV was deleted!")
                    self.assertTrue(managed_symlink.is_symlink(), "Symlink was deleted!")
                    self.assertTrue(pinned_oldest.is_file(), "Pinned active cache file was deleted!")
                    for i in (1, 2, 3):
                        self.assertFalse(managed_files[i].exists(), f"Oldest file #{i} should be evicted")
                    for i in range(4, 35):
                        self.assertTrue(managed_files[i].is_file(), f"Newer file #{i} should survive")

                    # Second: byte-limit LRU pruning (cap = 5 * 2048 bytes => pinned #0 + newest 4 files #31..#34)
                    with patch.object(media_ffmpeg, "_BGM_CACHE_MAX_BYTES", 5 * 2048):
                        media_ffmpeg._prune_bgm_cache(cache_dir)

                    self.assertTrue(unmanaged.is_file())
                    self.assertTrue(managed_symlink.is_symlink())
                    self.assertTrue(pinned_oldest.is_file())
                    for i in range(4, 31):
                        self.assertFalse(managed_files[i].exists(), f"Older file #{i} should be evicted under byte cap")
                    for i in range(31, 35):
                        self.assertTrue(managed_files[i].is_file(), f"Newest file #{i} should survive under byte cap")

    def test_fast_audio_remux_rolls_back_master_when_second_replace_fails(self):
        """P0 regression: failing 2nd os.replace (3:4) rolls back 1st deliverable (master) cleanly."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".studio").mkdir()
            img = _write_test_image(root / "s1.png", (80, 120, 160), (320, 180))
            wav = _write_sine_wav(root / "v1.wav", 1.2, freq=440.0)
            bgm1 = _write_sine_wav(root / "bgm1.wav", 1.5, freq=180.0, amp=0.2)
            bgm2 = _write_sine_wav(root / "bgm2.wav", 1.5, freq=320.0, amp=0.2)
            out_mp4 = root / "final_video.mp4"
            out_3x4 = derive_output_path(out_mp4)
            script = {"title": "测试", "segments": [{"index": 1, "content": "回滚测试"}]}

            composer = FFmpegComposer()
            composer.compose(
                image_paths=[str(img)],
                audio_paths=[str(wav)],
                output_path=str(out_mp4),
                script_data=script,
                enable_subtitles=True,
                bgm_audio_path=str(bgm1),
                bgm_volume=0.15,
                narration_volume=1.0,
                image_size="320x180",
                opening_quote=False,
                project_root=str(root),
                panel_options=PanelOptions(theme="ink"),
                three_by_four_enabled=True,
            )
            orig_master = out_mp4.read_bytes()
            orig_3x4 = out_3x4.read_bytes()

            real_replace = os.replace

            def _fail_on_3x4_swap(src, dst):
                if Path(src) == out_3x4 or Path(dst) == out_3x4:
                    raise PermissionError("simulated 3:4 file lock")
                return real_replace(src, dst)

            with patch.object(ffmpeg_composer_mod.os, "replace", side_effect=_fail_on_3x4_swap):
                with self.assertRaises(PermissionError):
                    composer.compose(
                        image_paths=[str(img)],
                        audio_paths=[str(wav)],
                        output_path=str(out_mp4),
                        script_data=script,
                        enable_subtitles=True,
                        bgm_audio_path=str(bgm2),
                        bgm_volume=0.2,
                        narration_volume=1.0,
                        image_size="320x180",
                        opening_quote=False,
                        project_root=str(root),
                        panel_options=PanelOptions(theme="ink"),
                        three_by_four_enabled=True,
                    )

            self.assertEqual(out_mp4.read_bytes(), orig_master, "Master was not rolled back!")
            self.assertEqual(out_3x4.read_bytes(), orig_3x4, "3:4 file should remain untouched!")
            self.assertEqual(list(root.glob(".*.bak*")), [])
            self.assertEqual(list(root.glob(".*.remux.tmp*")), [])

            # Also verify _atomic_replace_files rollback when placing src_tmp -> 2nd dst fails after backup
            a_dst = root / "a.bin"
            b_dst = root / "b.bin"
            a_dst.write_bytes(b"OLD_A")
            b_dst.write_bytes(b"OLD_B")
            a_tmp = root / ".a.tmp"
            b_tmp = root / ".b.tmp"
            a_tmp.write_bytes(b"NEW_A")
            b_tmp.write_bytes(b"NEW_B")

            def _fail_only_second_placement(src, dst):
                if Path(src) == b_tmp and Path(dst) == b_dst:
                    raise PermissionError("simulated placement error")
                return real_replace(src, dst)

            with patch.object(media_delivery.os, "replace", side_effect=_fail_only_second_placement):
                with self.assertRaises(PermissionError):
                    media_delivery.atomic_replace_files([(a_tmp, a_dst), (b_tmp, b_dst)], "job12345")

            self.assertEqual(a_dst.read_bytes(), b"OLD_A")
            self.assertEqual(b_dst.read_bytes(), b"OLD_B")
            self.assertEqual(list(root.glob(".*.bak*")), [])

    def test_directional_transitions_progress_monotonically_with_clean_endpoints(self):
        """P1 regression: slide_left/slide_right/wipe_left/wipe_right grow incoming frame monotonically."""
        w, h = 100, 40
        red = np.zeros((h, w, 3), dtype=np.uint8)
        red[:, :, 0] = 255
        blue = np.zeros((h, w, 3), dtype=np.uint8)
        blue[:, :, 2] = 255
        f1, f2 = red.tobytes(), blue.tobytes()

        progress_steps = [0.0, 0.1, 0.25, 0.5, 0.75, 0.9, 1.0]
        for style in ("slide_left", "slide_right", "wipe_left", "wipe_right"):
            with self.subTest(style=style):
                ratios = []
                for p in progress_steps:
                    out = _blend_transition_frame(f1, f2, w, h, p, style)
                    if p == 0.0:
                        self.assertEqual(out, f1)
                    elif p == 1.0:
                        self.assertEqual(out, f2)
                    arr = np.frombuffer(out, dtype=np.uint8).reshape(h, w, 3)
                    blue_ratio = float((arr[:, :, 2] > 200).mean())
                    red_ratio = float((arr[:, :, 0] > 200).mean())
                    # Every pixel must be initialized (either red or blue, no uninitialized garbage)
                    self.assertAlmostEqual(blue_ratio + red_ratio, 1.0, places=5)
                    self.assertAlmostEqual(blue_ratio, p, delta=0.02)
                    ratios.append(blue_ratio)

                    # Verify incoming edge direction at 25%
                    if abs(p - 0.25) < 1e-6:
                        if style in ("slide_left", "wipe_right"):
                            # Incoming enters from right edge
                            self.assertGreater(float(arr[:, -10:, 2].mean()), 240.0)
                            self.assertGreater(float(arr[:, :10, 0].mean()), 240.0)
                        else:
                            # slide_right / wipe_left: incoming enters from left edge
                            self.assertGreater(float(arr[:, :10, 2].mean()), 240.0)
                            self.assertGreater(float(arr[:, -10:, 0].mean()), 240.0)

                for prev_r, next_r in zip(ratios, ratios[1:]):
                    self.assertGreater(next_r, prev_r)

        # End-to-end slide_left check across early vs late transition frames
        config.OPENING_FADEIN_SECONDS = 0.0
        config.ENDING_FADE_SECONDS = 0.0
        config.IMAGE_ZOOM_IN_RATIO = 1.0
        config.ENABLE_TRANSITIONS = True
        config.TRANSITION_DURATION = 0.5
        config.TRANSITION_STYLE = "slide_left"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            red_img = _write_test_image(root / "r.png", (240, 10, 10), (160, 90))
            blue_img = _write_test_image(root / "b.png", (10, 10, 240), (160, 90))
            w1 = _write_sine_wav(root / "w1.wav", 1.0)
            w2 = _write_sine_wav(root / "w2.wav", 1.0)
            out_mp4 = root / "slide_left_e2e.mp4"
            FFmpegComposer().compose(
                image_paths=[str(red_img), str(blue_img)],
                audio_paths=[str(w1), str(w2)],
                output_path=str(out_mp4),
                enable_subtitles=False,
                image_size="160x90",
                opening_quote=False,
                project_root=str(root),
                three_by_four_enabled=False,
                allow_fast_audio_remux=False,
            )
            # Transition window @24fps is centered at frame 24 (frames 18..30)
            early = extract_frame_rgb_at_index(out_mp4, 20, 160, 90)
            late = extract_frame_rgb_at_index(out_mp4, 28, 160, 90)
            early_blue = float((early[:, :, 2] > early[:, :, 0]).mean())
            late_blue = float((late[:, :, 2] > late[:, :, 0]).mean())
            self.assertLess(early_blue, 0.35)
            self.assertGreater(late_blue, 0.65)
            self.assertLess(early_blue, late_blue)

    def test_ultra_short_middle_segment_with_transitions_keeps_exact_frame_count(self):
        """P1 regression: 1-frame and 2-frame middle segments must never cause overlapping transition windows."""
        config.VIDEO_OUTPUT_FPS = 30
        config.OPENING_FADEIN_SECONDS = 0.0
        config.ENDING_FADE_SECONDS = 0.0
        config.IMAGE_ZOOM_IN_RATIO = 1.0
        config.ENABLE_TRANSITIONS = True
        config.TRANSITION_DURATION = 0.5
        config.TRANSITION_STYLE = "crossfade"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            imgs = [
                str(_write_test_image(root / f"s{i}.png", c, (160, 90)))
                for i, c in enumerate(((220, 40, 40), (40, 220, 40), (40, 40, 220)))
            ]
            for mid_frames in (1, 2):
                with self.subTest(mid_frames=mid_frames):
                    w1 = _write_sine_wav(root / f"w1_{mid_frames}.wav", 1.0)
                    w2 = _write_sine_wav(root / f"w2_{mid_frames}.wav", mid_frames / 30.0)
                    w3 = _write_sine_wav(root / f"w3_{mid_frames}.wav", 1.0)
                    out_mp4 = root / f"ultra_short_{mid_frames}.mp4"
                    res = FFmpegComposer().compose(
                        image_paths=imgs,
                        audio_paths=[str(w1), str(w2), str(w3)],
                        output_path=str(out_mp4),
                        enable_subtitles=False,
                        image_size="160x90",
                        opening_quote=False,
                        project_root=str(root),
                        three_by_four_enabled=False,
                        allow_fast_audio_remux=False,
                    )
                    expected = 60 + mid_frames
                    self.assertEqual(res["total_frames"], expected)
                    self.assertEqual(res["probed"]["video_packets"], expected)

    def test_parallel_narration_speed_partial_failure_cleans_up_temp_wavs(self):
        """P1 regression: partial failure in parallel adjust_audio_speed must not leak narration_speed_*.wav."""
        config.NARRATION_SPEED_FACTOR = 1.15
        tmp_root = Path(tempfile.gettempdir())
        before = set(tmp_root.glob("narration_speed_*.wav"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img1 = _write_test_image(root / "s1.png", (50, 100, 150), (160, 90))
            img2 = _write_test_image(root / "s2.png", (150, 100, 50), (160, 90))
            good_wav = _write_sine_wav(root / "good.wav", 1.0)
            missing_wav = root / "does_not_exist.wav"
            out_mp4 = root / "out.mp4"
            with self.assertRaises(VideoProcessingError):
                FFmpegComposer().compose(
                    image_paths=[str(img1), str(img2)],
                    audio_paths=[str(good_wav), str(missing_wav)],
                    output_path=str(out_mp4),
                    enable_subtitles=False,
                    image_size="160x90",
                    opening_quote=False,
                    project_root=str(root),
                    three_by_four_enabled=False,
                )
        after = set(tmp_root.glob("narration_speed_*.wav"))
        self.assertEqual(after - before, set(), f"Leaked temp speed WAVs: {after - before}")

    def test_non_encoder_ffmpeg_error_does_not_trigger_libx264_fallback(self):
        """Hardening: disk/permission/filtergraph FFmpeg errors must fail directly without libx264 retry."""
        self.assertTrue(ffmpeg_composer_mod._is_non_encoder_ffmpeg_error("Error writing trailer: No space left on device"))
        self.assertTrue(ffmpeg_composer_mod._is_non_encoder_ffmpeg_error("final.mp4: Permission denied"))
        self.assertTrue(ffmpeg_composer_mod._is_non_encoder_ffmpeg_error("Error initializing complex filters"))
        self.assertFalse(ffmpeg_composer_mod._is_non_encoder_ffmpeg_error("Error initializing output stream: h264_videotoolbox"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = _write_test_image(root / "s1.png", (70, 80, 90), (160, 90))
            wav = _write_sine_wav(root / "v1.wav", 0.5)
            out_mp4 = root / "out.mp4"

            encoders_attempted = []
            orig_build = media_encoding.build_encoder_args

            def _record_encoder(enc, *args, **kwargs):
                encoders_attempted.append(enc)
                return orig_build(enc, *args, **kwargs)

            class _FakeFailingProc:
                def __init__(self, stderr_file):
                    self.stdin = open(os.devnull, "wb")
                    self.stdout = open(os.devnull, "rb")
                    stderr_file.write(b"final.mp4: No space left on device\n")
                    stderr_file.flush()

                def wait(self, timeout=None):
                    return 1

                def poll(self):
                    return 1

            real_popen = subprocess.Popen

            def _fake_popen(cmd, *args, **kwargs):
                if isinstance(cmd, (list, tuple)) and "pipe:0" in cmd:
                    return _FakeFailingProc(kwargs["stderr"])
                return real_popen(cmd, *args, **kwargs)

            with patch.object(ffmpeg_composer_mod, "select_video_encoder", return_value="h264_videotoolbox"), \
                 patch.object(ffmpeg_composer_mod, "build_encoder_args", side_effect=_record_encoder), \
                 patch.object(ffmpeg_composer_mod.subprocess, "Popen", side_effect=_fake_popen):
                with self.assertRaises(VideoProcessingError) as ctx:
                    FFmpegComposer().compose(
                        image_paths=[str(img)],
                        audio_paths=[str(wav)],
                        output_path=str(out_mp4),
                        enable_subtitles=False,
                        image_size="160x90",
                        opening_quote=False,
                        project_root=str(root),
                        three_by_four_enabled=False,
                        allow_fast_audio_remux=False,
                    )
            self.assertNotIsInstance(ctx.exception, media_ffmpeg.HardwareEncodeError)
            self.assertEqual(encoders_attempted, ["h264_videotoolbox"])
            self.assertNotIn("libx264", encoders_attempted)

    def test_visual_renderer_version_invalidates_visual_signature(self):
        """Hardening: bumping VISUAL_RENDERER_VERSION invalidates cached fast-remux visual signatures."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = _write_test_image(root / "s1.png", (10, 20, 30), (320, 180))
            wav = _write_sine_wav(root / "v1.wav", 1.0)
            kwargs = dict(
                image_paths=[str(img)],
                audio_paths=[str(wav)],
                script_data=None,
                enable_subtitles=False,
                subtitle_config={},
                bgm_audio_path=None,
                bgm_volume=0.0,
                narration_volume=1.0,
                opening_image_path=None,
                opening_narration_audio_path=None,
                opening_quote=False,
                image_size="320x180",
                fps=24,
                bitrate_mode="quality",
                quality_level=70,
                zoom_ratio=1.0,
                narration_speed_factor=1.0,
                opening_fadein_seconds=0.0,
                ending_fade_seconds=0.0,
                enable_transitions=False,
                transition_style="crossfade",
                transition_duration=0.5,
                long_video_mode="crop",
                bgm_normalize_loudness=False,
                bgm_target_loudness=15.0,
                bgm_loudness_range=6.5,
                audio_ducking_enabled=False,
                audio_ducking_strength=0.4,
                audio_ducking_smooth_seconds=0.35,
                temp_audio_paths=[],
            )
            plan_v2 = build_composition_plan(**kwargs)
            with patch.object(plan_mod, "VISUAL_RENDERER_VERSION", 999):
                plan_v999 = build_composition_plan(**kwargs)
            self.assertNotEqual(plan_v2.visual_signature, plan_v999.visual_signature)

    def test_truncated_video_exceeding_eof_pad_limit_raises_error(self):
        """Hardening: _VideoFrameSource must fail loudly instead of silently freezing when truncated."""
        ffmpeg = media_ffmpeg.ffmpeg_executable()
        with tempfile.TemporaryDirectory() as td:
            short_vid = Path(td) / "short_05s.mp4"
            subprocess.run(
                [
                    ffmpeg, "-y", "-v", "error", "-nostdin",
                    "-f", "lavfi", "-i", "color=c=green:s=160x90:r=24:d=0.5",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    str(short_vid),
                ],
                check=True,
                stdin=subprocess.DEVNULL,
            )
            # Claim source_duration=2.0 so no setpts stretching happens, forcing decoder to run out at ~12 frames
            seg = SegmentPlan(
                index=0,
                role="main",
                media_path=str(short_vid),
                media_kind="video",
                audio_path=None,
                start_sec=0.0,
                end_sec=2.0,
                start_frame=0,
                end_frame=48,
                zoom_ratio=1.0,
                source_duration=2.0,
                video_align_mode="crop",
            )
            src = _VideoFrameSource(seg, 160, 90, 24)
            try:
                with self.assertRaises(VideoProcessingError):
                    for _ in range(48):
                        src.read_next_frame()
            finally:
                src.close()

    # ------------------------------------------------------------------
    # Phase 1.3 delivery-safety regressions (P0-1, P0-2, P0-3, PCM samples)
    # ------------------------------------------------------------------

    def test_sigterm_during_multi_file_commit_preserves_backup_and_recovers_originals(self):
        """P0-1 regression: SIGTERM + os._exit() mid-swap must never delete backups; recovery restores both."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".studio").mkdir()
            master = root / "final_video.mp4"
            copy_3x4 = root / "final_video_3x4.mp4"
            tmp_master = root / ".final_video.sigjob.tmp.mp4"
            tmp_3x4 = root / ".final_video_3x4.sigjob.tmp.mp4"
            journal = media_delivery.commit_journal_path(master, str(root))

            for interrupt_after_first in (True, False):
                with self.subTest(interrupt_after_first=interrupt_after_first):
                    master.write_bytes(b"ORIGINAL_MASTER_BYTES")
                    copy_3x4.write_bytes(b"ORIGINAL_3X4_BYTES")
                    tmp_master.write_bytes(b"NEW_MASTER_BYTES")
                    tmp_3x4.write_bytes(b"NEW_3X4_BYTES")
                    journal.unlink(missing_ok=True)

                    child_code = f"""
import os, signal, sys
from pathlib import Path
sys.path.insert(0, {str(ENGINE_DIR)!r})
sys.path.insert(0, {str(BACKEND_DIR)!r})
import headless
from core.infra.media import delivery as delivery_mod
from core.infra.media import ffmpeg as media_ffmpeg

headless.install_signal_handlers()
master = Path({str(master)!r})
copy_3x4 = Path({str(copy_3x4)!r})
tmp_master = Path({str(tmp_master)!r})
tmp_3x4 = Path({str(tmp_3x4)!r})
journal = Path({str(journal)!r})

media_ffmpeg.register_temp_file(tmp_master)
media_ffmpeg.register_temp_file(tmp_3x4)

real_replace = os.replace
interrupt_after_first = {interrupt_after_first!r}
replace_count = 0

def _hook_replace(src, dst):
    global replace_count
    dst_p = Path(dst)
    if dst_p in (master, copy_3x4):
        if not interrupt_after_first and replace_count == 0:
            os.kill(os.getpid(), signal.SIGTERM)
        res = real_replace(src, dst)
        replace_count += 1
        if interrupt_after_first and replace_count == 1:
            os.kill(os.getpid(), signal.SIGTERM)
        return res
    return real_replace(src, dst)

delivery_mod.os.replace = _hook_replace
delivery_mod.atomic_replace_files([(tmp_master, master), (tmp_3x4, copy_3x4)], "sigjob", journal_path=journal)
"""
                    proc = subprocess.run(
                        [sys.executable, "-c", child_code],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(proc.returncode, 143, f"Expected SIGTERM os._exit(143), stderr={proc.stderr}")
                    # Commit journal and non-temp backup(s) must survive cancel_active_media_operations()!
                    self.assertTrue(journal.is_file(), "Commit journal was lost on SIGTERM!")
                    self.assertFalse(tmp_3x4.exists(), "Build temp tmp_3x4 should be cleaned by SIGTERM hook")

                    # Next job startup recovers cleanly to consistent pre-commit originals.
                    recovered = ffmpeg_composer_mod.recover_interrupted_delivery(master, str(root))
                    self.assertTrue(recovered)
                    self.assertEqual(master.read_bytes(), b"ORIGINAL_MASTER_BYTES")
                    self.assertEqual(copy_3x4.read_bytes(), b"ORIGINAL_3X4_BYTES")
                    self.assertFalse(journal.exists())
                    self.assertEqual(list(root.glob(".*.bak*")), [])

    def test_full_encode_and_partial_remux_keep_master_unchanged_when_3x4_fails(self):
        """P0-2 regression: if 3:4 rendering fails on full encode OR partial remux, master must stay untouched."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".studio").mkdir()
            red_img = _write_test_image(root / "red.png", (230, 20, 20), (320, 180))
            blue_img = _write_test_image(root / "blue.png", (20, 20, 230), (320, 180))
            wav = _write_sine_wav(root / "v1.wav", 1.0, freq=440.0)
            bgm1 = _write_sine_wav(root / "bgm1.wav", 1.5, freq=180.0, amp=0.2)
            bgm2 = _write_sine_wav(root / "bgm2.wav", 1.5, freq=300.0, amp=0.2)
            out_mp4 = root / "final_video.mp4"
            out_3x4 = derive_output_path(out_mp4)
            script = {"cover_titles": ["标题"], "segments": [{"index": 1, "content": "测试"}]}

            composer = FFmpegComposer()
            composer.compose(
                image_paths=[str(red_img)],
                audio_paths=[str(wav)],
                output_path=str(out_mp4),
                script_data=script,
                enable_subtitles=False,
                bgm_audio_path=str(bgm1),
                image_size="320x180",
                opening_quote=False,
                project_root=str(root),
                panel_options=PanelOptions(theme="ink"),
                three_by_four_enabled=True,
            )
            orig_master = out_mp4.read_bytes()
            orig_3x4 = out_3x4.read_bytes()

            # Case A: Full re-encode (blue image) fails during 3:4 render
            with patch.object(
                ffmpeg_composer_mod, "render_three_by_four_to_temp", side_effect=RuntimeError("3x4 full render crash")
            ):
                with self.assertRaises(RuntimeError):
                    composer.compose(
                        image_paths=[str(blue_img)],
                        audio_paths=[str(wav)],
                        output_path=str(out_mp4),
                        script_data=script,
                        enable_subtitles=False,
                        bgm_audio_path=str(bgm1),
                        image_size="320x180",
                        opening_quote=False,
                        project_root=str(root),
                        panel_options=PanelOptions(theme="ink"),
                        three_by_four_enabled=True,
                    )
            self.assertEqual(out_mp4.read_bytes(), orig_master, "Full encode overwrote master despite 3:4 failure!")
            self.assertEqual(out_3x4.read_bytes(), orig_3x4)
            self.assertEqual(list(root.glob(".*.tmp*")), [])
            self.assertEqual(list(root.glob(".*.bak*")), [])

            # Case B: Partial remux (same red image + new BGM2 + changed 3:4 theme) fails during 3:4 render
            with patch.object(
                ffmpeg_composer_mod, "render_three_by_four_to_temp", side_effect=RuntimeError("3x4 partial crash")
            ):
                with self.assertRaises(RuntimeError):
                    composer.compose(
                        image_paths=[str(red_img)],
                        audio_paths=[str(wav)],
                        output_path=str(out_mp4),
                        script_data=script,
                        enable_subtitles=False,
                        bgm_audio_path=str(bgm2),
                        image_size="320x180",
                        opening_quote=False,
                        project_root=str(root),
                        panel_options=PanelOptions(theme="paper"),
                        three_by_four_enabled=True,
                    )
            self.assertEqual(out_mp4.read_bytes(), orig_master, "Partial remux overwrote master despite 3:4 failure!")
            self.assertEqual(out_3x4.read_bytes(), orig_3x4)
            self.assertEqual(list(root.glob(".*.tmp*")), [])
            self.assertEqual(list(root.glob(".*.bak*")), [])

    def test_concurrent_same_project_exports_serialize_and_lock_honors_cancel_and_reentrancy(self):
        """P0-3 regression: same-project concurrent exports serialize cleanly without poisoning reuse state."""
        config.OPENING_FADEIN_SECONDS = 0.0
        config.ENDING_FADE_SECONDS = 0.0
        config.IMAGE_ZOOM_IN_RATIO = 1.0
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".studio").mkdir()
            lock_path = media_ffmpeg.composition_lock_path(root / "final_video.mp4", str(root))

            # 1) Same-thread reentrancy must not deadlock
            with media_ffmpeg.project_delivery_lock(lock_path):
                with media_ffmpeg.project_delivery_lock(lock_path):
                    pass

            # 2) Waiting thread honors cancel_event promptly while another thread holds project lock
            holder_ready = threading.Event()
            release_holder = threading.Event()
            waiter_cancel = threading.Event()

            def _holder():
                with media_ffmpeg.project_delivery_lock(lock_path):
                    holder_ready.set()
                    release_holder.wait(timeout=5.0)

            t_hold = threading.Thread(target=_holder)
            t_hold.start()
            self.assertTrue(holder_ready.wait(timeout=2.0))
            threading.Timer(0.15, waiter_cancel.set).start()
            t0 = time.perf_counter()
            try:
                with self.assertRaises(media_ffmpeg.ExportCancelledError):
                    with media_ffmpeg.project_delivery_lock(lock_path, cancel_event=waiter_cancel):
                        pass
            finally:
                release_holder.set()
                t_hold.join(timeout=2.0)
            self.assertLess(time.perf_counter() - t0, 1.5)

            # 3) Concurrent BLUE and RED exports on same project never poison composition_state.json
            blue_img = _write_test_image(root / "blue.png", (20, 20, 235), (320, 180))
            red_img = _write_test_image(root / "red.png", (235, 20, 20), (320, 180))
            wav = _write_sine_wav(root / "v1.wav", 1.0, freq=440.0)
            out_mp4 = root / "final_video.mp4"
            script = {"cover_titles": ["并发测试"], "segments": [{"index": 1, "content": "并发"}]}

            errors: list[BaseException] = []
            first_started = threading.Event()
            orig_render_master = FFmpegComposer._render_master_to_temp

            def _spy_render(self_obj, *args, **kwargs):
                first_started.set()
                return orig_render_master(self_obj, *args, **kwargs)

            def _run_job(img_path: Path):
                try:
                    FFmpegComposer().compose(
                        image_paths=[str(img_path)],
                        audio_paths=[str(wav)],
                        output_path=str(out_mp4),
                        script_data=script,
                        enable_subtitles=False,
                        image_size="320x180",
                        opening_quote=False,
                        project_root=str(root),
                        panel_options=PanelOptions(theme="ink"),
                        three_by_four_enabled=True,
                    )
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)

            with patch.object(FFmpegComposer, "_render_master_to_temp", _spy_render):
                t_blue = threading.Thread(target=_run_job, args=(blue_img,))
                t_red = threading.Thread(target=_run_job, args=(red_img,))
                t_blue.start()
                self.assertTrue(first_started.wait(timeout=5.0))
                t_red.start()
                t_blue.join(timeout=30.0)
                t_red.join(timeout=30.0)

            self.assertEqual(errors, [])

            # Now request BLUE explicitly: whether fast-remuxed or rebuilt, output pixels MUST be BLUE!
            FFmpegComposer().compose(
                image_paths=[str(blue_img)],
                audio_paths=[str(wav)],
                output_path=str(out_mp4),
                script_data=script,
                enable_subtitles=False,
                image_size="320x180",
                opening_quote=False,
                project_root=str(root),
                panel_options=PanelOptions(theme="ink"),
                three_by_four_enabled=True,
            )
            mid_rgb = extract_frame_rgb_at_index(out_mp4, 10, 320, 180)
            self.assertGreater(float(mid_rgb[:, :, 2].mean()), 180.0, f"Expected BLUE frame, got RGB={mid_rgb.mean(axis=(0,1))}")
            self.assertLess(float(mid_rgb[:, :, 0].mean()), 60.0)

    def test_audio_mixer_enforces_exact_pcm_sample_count(self):
        """Hardening: mix_master_audio trims/pads to exact integer sample count and rejects sample drift."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = _write_test_image(root / "s1.png", (40, 40, 40), (160, 90))
            # 31 frames @ 30fps => 1.033333s => exact 49600 samples @ 48kHz
            wav = _write_sine_wav(root / "v1.wav", 31 / 30.0, freq=440.0, sample_rate=48000)
            bgm = _write_sine_wav(root / "bgm.wav", 2.0, freq=220.0, amp=0.2, sample_rate=44100)
            plan = build_composition_plan(
                image_paths=[str(img)],
                audio_paths=[str(wav)],
                script_data=None,
                enable_subtitles=False,
                subtitle_config={},
                bgm_audio_path=str(bgm),
                bgm_volume=0.15,
                narration_volume=1.5,
                opening_image_path=None,
                opening_narration_audio_path=None,
                opening_quote=False,
                image_size="160x90",
                fps=30,
                bitrate_mode="quality",
                quality_level=70,
                zoom_ratio=1.0,
                narration_speed_factor=1.0,
                opening_fadein_seconds=0.0,
                ending_fade_seconds=0.0,
                enable_transitions=False,
                transition_style="cut",
                transition_duration=0.5,
                long_video_mode="crop",
                bgm_normalize_loudness=False,
                bgm_target_loudness=15.0,
                bgm_loudness_range=6.5,
                audio_ducking_enabled=False,
                audio_ducking_strength=0.4,
                audio_ducking_smooth_seconds=0.35,
                temp_audio_paths=[],
            )
            self.assertEqual(plan.total_frames, 31)
            res = mix_master_audio(plan, root / "work", project_root=str(root))
            with wave.open(str(res.audio_path), "rb") as wf:
                self.assertEqual(wf.getframerate(), 48000)
                self.assertEqual(wf.getnframes(), 49600)

            # Verify sample-level gate rejects a 500-sample (~10.4ms) drift that old 33ms frame check missed
            from core.infra.media import audio_mixer as audio_mixer_mod
            work_bad = root / "work_bad"
            work_bad.mkdir()

            def _emit_short_wav(cmd, *args, **kwargs):
                _write_sine_wav(work_bad / "master_audio.wav", (49600 - 500) / 48000.0, sample_rate=48000, channels=2)
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with patch.object(audio_mixer_mod, "run_cancellable_subprocess", side_effect=_emit_short_wav):
                with self.assertRaises(VideoProcessingError):
                    mix_master_audio(plan, work_bad, project_root=str(root))

    # ------------------------------------------------------------------
    # Phase 1.4 delivery-journal & recovery regressions (P0-1, P0-2, P0-3)
    # ------------------------------------------------------------------

    def test_moviepy_recovers_interrupted_ffmpeg_delivery_before_rendering_new_video(self):
        """P0-1 regression: switching to MoviePy after interrupted FFmpeg commit must never overwrite new video."""
        config.OPENING_FADEIN_SECONDS = 0.0
        config.ENDING_FADE_SECONDS = 0.0
        config.IMAGE_ZOOM_IN_RATIO = 1.0
        config.THREE_BY_FOUR_ENABLED = True
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".studio").mkdir()
            red_img = _write_test_image(root / "red.png", (235, 20, 20), (320, 180))
            blue_img = _write_test_image(root / "blue.png", (20, 20, 235), (320, 180))
            wav = _write_sine_wav(root / "v1.wav", 1.0, freq=440.0)
            out_mp4 = root / "final_video.mp4"
            out_3x4 = derive_output_path(out_mp4)
            script = {"cover_titles": ["跨引擎恢复"], "segments": [{"index": 1, "content": "测试"}]}

            # 1) Create RED deliverables with FFmpeg
            FFmpegComposer().compose(
                image_paths=[str(red_img)],
                audio_paths=[str(wav)],
                output_path=str(out_mp4),
                script_data=script,
                enable_subtitles=False,
                image_size="320x180",
                opening_quote=False,
                project_root=str(root),
                panel_options=PanelOptions(theme="ink"),
                three_by_four_enabled=True,
            )

            # 2) Simulate an interrupted FFmpeg commit leaving a pending journal + RED backups
            job_id = "deadbeef"
            bak_m = out_mp4.with_name(f".{out_mp4.stem}.{job_id}.bak.mp4")
            bak_3 = out_3x4.with_name(f".{out_3x4.stem}.{job_id}.bak.mp4")
            shutil.copy2(out_mp4, bak_m)
            shutil.copy2(out_3x4, bak_3)
            orig_m_fp = media_delivery.compute_content_fingerprint(out_mp4)
            orig_3_fp = media_delivery.compute_content_fingerprint(out_3x4)
            journal = media_delivery.commit_journal_path(out_mp4, str(root))
            media_delivery.write_json_atomic(
                journal,
                {
                    "schema_version": 1,
                    "job_id": job_id,
                    "status": "pending",
                    "entries": [
                        {
                            "role": "master",
                            "action": "replace",
                            "filename": out_mp4.name,
                            "bak_name": bak_m.name,
                            "existed": True,
                            "original_fingerprint": orig_m_fp,
                            "staged_fingerprint": orig_m_fp,
                        },
                        {
                            "role": "three_by_four",
                            "action": "replace",
                            "filename": out_3x4.name,
                            "bak_name": bak_3.name,
                            "existed": True,
                            "original_fingerprint": orig_3_fp,
                            "staged_fingerprint": orig_3_fp,
                        },
                    ],
                },
            )

            # 3) Switch to MoviePy and render BLUE video: recovery MUST run BEFORE MoviePy renders!
            VideoComposer().compose_video(
                [str(blue_img)],
                [str(wav)],
                str(out_mp4),
                script_data=script,
                enable_subtitles=False,
                image_size="320x180",
                opening_quote=False,
                project_root=str(root),
                backend="moviepy",
            )
            self.assertFalse(journal.exists())
            self.assertEqual(list(root.glob(".*.bak*")), [])
            rgb = extract_frame_rgb_at_index(out_mp4, 10, 320, 180)
            self.assertGreater(float(rgb[:, :, 2].mean()), 180.0, f"MoviePy output was overwritten by old RED backup! RGB={rgb.mean(axis=(0,1))}")
            self.assertLess(float(rgb[:, :, 0].mean()), 60.0)

            # 4) Standalone export_three_by_four must NOT silently suppress a corrupt journal
            journal.write_text("{corrupt json", encoding="utf-8")
            with self.assertRaises(VideoProcessingError):
                VideoComposer().export_three_by_four(str(out_mp4), script)

    def test_committed_journal_unlink_failure_never_deletes_deliverables_and_handles_journal_errors(self):
        """P0-2 regression: failed unlink after commit must leave committed status so recovery never deletes outputs."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".studio").mkdir()
            master = root / "final_video.mp4"
            copy_3x4 = root / "final_video_3x4.mp4"
            tmp_m = root / ".final_video.job00001.tmp.mp4"
            tmp_3 = root / ".final_video_3x4.job00001.tmp.mp4"
            journal = media_delivery.commit_journal_path(master, str(root))

            # Case 1: First-time delivery (existed=False) where deleting journal raises PermissionError
            tmp_m.write_bytes(b"FIRST_MASTER")
            tmp_3.write_bytes(b"FIRST_3X4")
            real_unlink = Path.unlink

            def _deny_journal_unlink(self_path, missing_ok=False):
                if self_path.resolve() == journal.resolve():
                    raise PermissionError("simulated AV lock on committed journal")
                return real_unlink(self_path, missing_ok=missing_ok)

            with patch.object(Path, "unlink", _deny_journal_unlink):
                media_delivery.atomic_replace_files([(tmp_m, master), (tmp_3, copy_3x4)], "job00001", journal_path=journal)

            self.assertTrue(journal.is_file())
            self.assertEqual(json.loads(journal.read_text(encoding="utf-8"))["status"], "committed")
            self.assertEqual(master.read_bytes(), b"FIRST_MASTER")
            self.assertEqual(copy_3x4.read_bytes(), b"FIRST_3X4")

            # Subsequent recovery sees status=="committed": MUST preserve both newly created videos!
            self.assertTrue(media_delivery.recover_interrupted_delivery(master, str(root)))
            self.assertEqual(master.read_bytes(), b"FIRST_MASTER")
            self.assertEqual(copy_3x4.read_bytes(), b"FIRST_3X4")
            self.assertFalse(journal.exists())

            # Case 2: Failing to write "committed" status rolls back applied files while backups are intact
            tmp_m.write_bytes(b"SECOND_MASTER")
            tmp_3.write_bytes(b"SECOND_3X4")
            real_write_json = media_delivery.write_json_atomic

            def _fail_committed_write(path, payload):
                if payload.get("status") == "committed":
                    raise OSError("simulated disk error writing committed status")
                return real_write_json(path, payload)

            with patch.object(media_delivery, "write_json_atomic", side_effect=_fail_committed_write):
                with self.assertRaises(OSError):
                    media_delivery.atomic_replace_files([(tmp_m, master), (tmp_3, copy_3x4)], "job00002", journal_path=journal)

            self.assertEqual(master.read_bytes(), b"FIRST_MASTER")
            self.assertEqual(copy_3x4.read_bytes(), b"FIRST_3X4")
            self.assertFalse(journal.exists())
            self.assertEqual(list(root.glob(".*.bak*")), [])

            # Case 3: Failing to write "pending" journal cleans up newly created backups immediately
            tmp_m.write_bytes(b"THIRD_MASTER")
            tmp_3.write_bytes(b"THIRD_3X4")
            with patch.object(media_delivery, "write_json_atomic", side_effect=OSError("pending write failed")):
                with self.assertRaises(OSError):
                    media_delivery.atomic_replace_files([(tmp_m, master), (tmp_3, copy_3x4)], "job00003", journal_path=journal)
            self.assertEqual(master.read_bytes(), b"FIRST_MASTER")
            self.assertEqual(copy_3x4.read_bytes(), b"FIRST_3X4")
            self.assertEqual(list(root.glob(".*.bak*")), [])

            # Case 4: Pending journal missing a required backup refuses to mutate deliverables
            dummy_old_fp = {"size": 999, "mode": "full", "sha256": "a" * 64}
            master_fp = media_delivery.compute_content_fingerprint(master)
            media_delivery.write_json_atomic(
                journal,
                {
                    "schema_version": 1,
                    "job_id": "job00004",
                    "status": "pending",
                    "entries": [
                        {
                            "role": "master",
                            "action": "replace",
                            "filename": master.name,
                            "bak_name": f".{master.stem}.job00004.bak.mp4",
                            "existed": True,
                            "original_fingerprint": dummy_old_fp,
                            "staged_fingerprint": master_fp,
                        },
                    ],
                },
            )
            with self.assertRaises(VideoProcessingError):
                media_delivery.recover_interrupted_delivery(master, str(root))
            self.assertEqual(master.read_bytes(), b"FIRST_MASTER")
            self.assertEqual(copy_3x4.read_bytes(), b"FIRST_3X4")

            # Case 5: Corrupt journal refuses to proceed and preserves deliverables
            journal.write_text("NOT_JSON", encoding="utf-8")
            with self.assertRaises(VideoProcessingError):
                media_delivery.recover_interrupted_delivery(master, str(root))
            self.assertEqual(master.read_bytes(), b"FIRST_MASTER")

    def test_copied_project_recovery_only_recovers_copy_and_never_touches_original(self):
        """P0-3 regression: copying a project with a pending journal must never mutate the original project."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            orig = base / "original"
            (orig / ".studio").mkdir(parents=True)
            orig_m = orig / "final_video.mp4"
            orig_3 = orig / "final_video_3x4.mp4"
            orig_m.write_bytes(b"ORIG_OLD_MASTER")
            orig_3.write_bytes(b"ORIG_OLD_3X4")

            # Simulate an interrupted swap in `original`: master replaced with NEW, 3:4 still OLD, pending journal present
            job_id = "abcd1234"
            bak_m = orig / f".final_video.{job_id}.bak.mp4"
            bak_3 = orig / f".final_video_3x4.{job_id}.bak.mp4"
            media_delivery._create_backup_copy(orig_m, bak_m)
            media_delivery._create_backup_copy(orig_3, bak_3)
            orig_m_fp = media_delivery.compute_content_fingerprint(orig_m)
            orig_3_fp = media_delivery.compute_content_fingerprint(orig_3)
            tmp_half = orig / ".half_new.tmp.mp4"
            tmp_half.write_bytes(b"HALF_COMMITTED_NEW_MASTER")
            staged_m_fp = media_delivery.compute_content_fingerprint(tmp_half)
            orig_journal = media_delivery.commit_journal_path(orig_m, str(orig))
            media_delivery.write_json_atomic(
                orig_journal,
                {
                    "schema_version": 1,
                    "job_id": job_id,
                    "status": "pending",
                    "entries": [
                        {
                            "role": "master",
                            "action": "replace",
                            "filename": orig_m.name,
                            "bak_name": bak_m.name,
                            "existed": True,
                            "original_fingerprint": orig_m_fp,
                            "staged_fingerprint": staged_m_fp,
                        },
                        {
                            "role": "three_by_four",
                            "action": "replace",
                            "filename": orig_3.name,
                            "bak_name": bak_3.name,
                            "existed": True,
                            "original_fingerprint": orig_3_fp,
                            "staged_fingerprint": orig_3_fp,
                        },
                    ],
                },
            )
            # Replace orig_m via os.replace (new inode, just like real commit_deliverables), keeping bak_m on old inode
            os.replace(tmp_half, orig_m)

            # Copy the entire project directory to a new location
            copied = base / "copied_project"
            shutil.copytree(orig, copied)
            copy_m = copied / "final_video.mp4"
            copy_3 = copied / "final_video_3x4.mp4"

            # Recover inside the copied project
            self.assertTrue(media_delivery.recover_interrupted_delivery(copy_m, str(copied)))

            # Copied project recovered its own originals cleanly
            self.assertEqual(copy_m.read_bytes(), b"ORIG_OLD_MASTER")
            self.assertEqual(copy_3.read_bytes(), b"ORIG_OLD_3X4")
            self.assertFalse(media_delivery.commit_journal_path(copy_m, str(copied)).exists())
            self.assertEqual(list(copied.glob(".*.bak*")), [])

            # Original project was NOT touched at all!
            self.assertEqual(orig_m.read_bytes(), b"HALF_COMMITTED_NEW_MASTER")
            self.assertEqual(orig_3.read_bytes(), b"ORIG_OLD_3X4")
            self.assertTrue(orig_journal.is_file())
            self.assertTrue(bak_m.is_file())

            # Tampered journal with path traversal filename must be rejected without touching files
            bad_journal = media_delivery.commit_journal_path(copy_m, str(copied))
            media_delivery.write_json_atomic(
                bad_journal,
                {
                    "schema_version": 1,
                    "job_id": job_id,
                    "status": "pending",
                    "entries": [
                        {"role": "master", "action": "replace", "filename": "../original/final_video.mp4", "bak_name": bak_m.name, "existed": True},
                    ],
                },
            )
            with self.assertRaises(VideoProcessingError):
                media_delivery.recover_interrupted_delivery(copy_m, str(copied))
            self.assertEqual(orig_m.read_bytes(), b"HALF_COMMITTED_NEW_MASTER")

    def test_disabling_three_by_four_removes_stale_copy_transactionally_inside_lock(self):
        """Hardening: disabling 3:4 cleans stale final_video_3x4.mp4 inside commit transaction (rolls back on error)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".studio").mkdir()
            img1 = _write_test_image(root / "s1.png", (60, 120, 180), (320, 180))
            img2 = _write_test_image(root / "s2.png", (180, 120, 60), (320, 180))
            wav = _write_sine_wav(root / "v1.wav", 1.0)
            out_mp4 = root / "final_video.mp4"
            out_3x4 = derive_output_path(out_mp4)
            script = {"cover_titles": ["测试"], "segments": [{"index": 1, "content": "测试"}]}

            composer = FFmpegComposer()
            composer.compose(
                image_paths=[str(img1)],
                audio_paths=[str(wav)],
                output_path=str(out_mp4),
                script_data=script,
                enable_subtitles=False,
                image_size="320x180",
                opening_quote=False,
                project_root=str(root),
                panel_options=PanelOptions(theme="ink"),
                three_by_four_enabled=True,
            )
            self.assertTrue(out_3x4.is_file())
            orig_master = out_mp4.read_bytes()
            orig_3x4 = out_3x4.read_bytes()

            # Simulate unlink failure when removing stale 3:4: master must roll back too!
            real_unlink = Path.unlink

            def _deny_3x4_unlink(self_path, missing_ok=False):
                if self_path.resolve() == out_3x4.resolve():
                    raise PermissionError("simulated lock on stale 3x4")
                return real_unlink(self_path, missing_ok=missing_ok)

            with patch.object(Path, "unlink", _deny_3x4_unlink):
                with self.assertRaises(PermissionError):
                    composer.compose(
                        image_paths=[str(img2)],
                        audio_paths=[str(wav)],
                        output_path=str(out_mp4),
                        script_data=script,
                        enable_subtitles=False,
                        image_size="320x180",
                        opening_quote=False,
                        project_root=str(root),
                        three_by_four_enabled=False,
                    )
            self.assertEqual(out_mp4.read_bytes(), orig_master)
            self.assertEqual(out_3x4.read_bytes(), orig_3x4)

            # Normal run with 3:4 disabled cleans stale 3:4 cleanly inside lock
            composer.compose(
                image_paths=[str(img2)],
                audio_paths=[str(wav)],
                output_path=str(out_mp4),
                script_data=script,
                enable_subtitles=False,
                image_size="320x180",
                opening_quote=False,
                project_root=str(root),
                three_by_four_enabled=False,
            )
            self.assertTrue(out_mp4.is_file())
            self.assertNotEqual(out_mp4.read_bytes(), orig_master)
            self.assertFalse(out_3x4.exists())
            self.assertEqual(list(root.glob(".*.bak*")), [])
            self.assertFalse(media_delivery.commit_journal_path(out_mp4, str(root)).exists())

    # ------------------------------------------------------------------
    # Phase 1.5 recovery reliability regressions (P0, P1, P2)
    # ------------------------------------------------------------------

    def test_recovery_protects_user_manually_replaced_deliverables_and_large_sampled_fingerprints(self):
        """P0 regression: recovery must never delete or overwrite a video manually replaced after interruption."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".studio").mkdir()
            master = root / "final_video.mp4"
            copy_3x4 = root / "final_video_3x4.mp4"
            journal = media_delivery.commit_journal_path(master, str(root))

            # Case 1: First-time export (existed=False) interrupted after master written, then user replaces master
            staged_m = root / ".staged_first.mp4"
            staged_m.write_bytes(b"INTERRUPTED_FIRST_EXPORT")
            staged_m_fp = media_delivery.compute_content_fingerprint(staged_m)
            staged_3_fp = {"size": 12, "mode": "full", "sha256": "b" * 64}
            os.replace(staged_m, master)
            media_delivery.write_json_atomic(
                journal,
                {
                    "schema_version": 1,
                    "job_id": "first001",
                    "status": "pending",
                    "entries": [
                        {
                            "role": "master",
                            "action": "replace",
                            "filename": master.name,
                            "bak_name": None,
                            "existed": False,
                            "original_fingerprint": None,
                            "staged_fingerprint": staged_m_fp,
                        },
                        {
                            "role": "three_by_four",
                            "action": "replace",
                            "filename": copy_3x4.name,
                            "bak_name": None,
                            "existed": False,
                            "original_fingerprint": None,
                            "staged_fingerprint": staged_3_fp,
                        },
                    ],
                },
            )
            # User manually replaces final_video.mp4 with their own video
            master.write_bytes(b"USER_MANUALLY_DROPPED_VIDEO")
            with self.assertRaises(VideoProcessingError):
                media_delivery.recover_interrupted_delivery(master, str(root))
            self.assertEqual(master.read_bytes(), b"USER_MANUALLY_DROPPED_VIDEO")
            self.assertTrue(journal.is_file(), "Pending journal should remain on conflict for inspection")

            # Case 2: Existing export (existed=True) interrupted, then user manually edits master
            bak_m = root / ".final_video.exist002.bak.mp4"
            bak_m.write_bytes(b"ORIGINAL_BEFORE_INTERRUPT")
            orig_fp = media_delivery.compute_content_fingerprint(bak_m)
            media_delivery.write_json_atomic(
                journal,
                {
                    "schema_version": 1,
                    "job_id": "exist002",
                    "status": "pending",
                    "entries": [
                        {
                            "role": "master",
                            "action": "replace",
                            "filename": master.name,
                            "bak_name": bak_m.name,
                            "existed": True,
                            "original_fingerprint": orig_fp,
                            "staged_fingerprint": staged_m_fp,
                        },
                    ],
                },
            )
            with self.assertRaises(VideoProcessingError):
                media_delivery.recover_interrupted_delivery(master, str(root))
            self.assertEqual(master.read_bytes(), b"USER_MANUALLY_DROPPED_VIDEO")
            self.assertTrue(bak_m.is_file())
            self.assertTrue(journal.is_file())

            # Case 3 (P0-1): Full SHA-256 detects single-byte same-size local edits inside >4MB MP4s
            large_staged = root / ".large_staged.mp4"
            payload = bytearray(5 * 1024 * 1024)
            large_staged.write_bytes(payload)
            large_staged_fp = media_delivery.compute_content_fingerprint(large_staged)
            self.assertEqual(large_staged_fp["mode"], "full")
            os.replace(large_staged, master)
            media_delivery.write_json_atomic(
                journal,
                {
                    "schema_version": 1,
                    "job_id": "fullsha3",
                    "status": "pending",
                    "entries": [
                        {
                            "role": "master",
                            "action": "replace",
                            "filename": master.name,
                            "bak_name": None,
                            "existed": False,
                            "original_fingerprint": None,
                            "staged_fingerprint": large_staged_fp,
                        },
                    ],
                },
            )
            # Flip 1 byte at offset 1MB (outside old head/mid/tail 64KB windows) keeping exact same size
            with master.open("r+b") as fh:
                fh.seek(1024 * 1024 + 123)
                fh.write(b"\x7f")
            with self.assertRaises(VideoProcessingError):
                media_delivery.recover_interrupted_delivery(master, str(root))
            self.assertTrue(master.is_file(), "Locally modified >4MB deliverable was wrongly deleted!")
            self.assertEqual(master.stat().st_size, 5 * 1024 * 1024)
            self.assertTrue(journal.is_file())

            # Case 4: Legacy sampled_192k journals are strictly rejected
            bad_fp = {**large_staged_fp, "mode": "sampled_192k"}
            media_delivery.write_json_atomic(
                journal,
                {
                    "schema_version": 1,
                    "job_id": "fullsha4",
                    "status": "pending",
                    "entries": [
                        {
                            "role": "master",
                            "action": "replace",
                            "filename": master.name,
                            "bak_name": None,
                            "existed": False,
                            "original_fingerprint": None,
                            "staged_fingerprint": bad_fp,
                        },
                    ],
                },
            )
            with self.assertRaises(VideoProcessingError):
                media_delivery.recover_interrupted_delivery(master, str(root))
            self.assertTrue(master.is_file())

    def test_interrupted_recovery_and_interrupted_rollback_are_fully_repeatable(self):
        """P1 regression: failing mid-recovery OR mid-rollback preserves backups so retrying succeeds cleanly."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".studio").mkdir()
            master = root / "final_video.mp4"
            copy_3x4 = root / "final_video_3x4.mp4"
            journal = media_delivery.commit_journal_path(master, str(root))

            # Scenario A: Both deliverables were half-swapped; during recovery 3:4 restores OK, master fails (locked)
            master.write_bytes(b"OLD_MASTER_A")
            copy_3x4.write_bytes(b"OLD_3X4_A")
            job_id = "retry001"
            bak_m = root / f".final_video.{job_id}.bak.mp4"
            bak_3 = root / f".final_video_3x4.{job_id}.bak.mp4"
            media_delivery._create_backup_copy(master, bak_m)
            media_delivery._create_backup_copy(copy_3x4, bak_3)
            orig_m_fp = media_delivery.compute_content_fingerprint(master)
            orig_3_fp = media_delivery.compute_content_fingerprint(copy_3x4)

            tmp_m = root / ".m_new.tmp.mp4"
            tmp_3 = root / ".3_new.tmp.mp4"
            tmp_m.write_bytes(b"NEW_MASTER_A")
            tmp_3.write_bytes(b"NEW_3X4_A")
            staged_m_fp = media_delivery.compute_content_fingerprint(tmp_m)
            staged_3_fp = media_delivery.compute_content_fingerprint(tmp_3)
            media_delivery.write_json_atomic(
                journal,
                {
                    "schema_version": 1,
                    "job_id": job_id,
                    "status": "pending",
                    "entries": [
                        {
                            "role": "master",
                            "action": "replace",
                            "filename": master.name,
                            "bak_name": bak_m.name,
                            "existed": True,
                            "original_fingerprint": orig_m_fp,
                            "staged_fingerprint": staged_m_fp,
                        },
                        {
                            "role": "three_by_four",
                            "action": "replace",
                            "filename": copy_3x4.name,
                            "bak_name": bak_3.name,
                            "existed": True,
                            "original_fingerprint": orig_3_fp,
                            "staged_fingerprint": staged_3_fp,
                        },
                    ],
                },
            )
            os.replace(tmp_m, master)
            os.replace(tmp_3, copy_3x4)

            real_replace = os.replace

            def _lock_master_during_recovery(src, dst):
                if Path(dst) == master:
                    raise PermissionError("simulated player locking master during recovery")
                return real_replace(src, dst)

            with patch.object(media_delivery.os, "replace", side_effect=_lock_master_during_recovery):
                with self.assertRaises(VideoProcessingError):
                    media_delivery.recover_interrupted_delivery(master, str(root))

            # 3:4 restored, master still locked; BOTH original backups and pending journal MUST still exist!
            self.assertEqual(copy_3x4.read_bytes(), b"OLD_3X4_A")
            self.assertTrue(bak_m.is_file())
            self.assertTrue(bak_3.is_file())
            self.assertTrue(journal.is_file())

            # Now lock clears: retry recovery succeeds cleanly!
            self.assertTrue(media_delivery.recover_interrupted_delivery(master, str(root)))
            self.assertEqual(master.read_bytes(), b"OLD_MASTER_A")
            self.assertEqual(copy_3x4.read_bytes(), b"OLD_3X4_A")
            self.assertFalse(journal.exists())
            self.assertEqual(list(root.glob(".*.bak*")), [])

            # Scenario B: Commit fails on 2nd deliverable AND rollback fails on 1st deliverable -> later retry succeeds!
            tmp_m2 = root / ".m_new2.tmp.mp4"
            tmp_32 = root / ".3_new2.tmp.mp4"
            tmp_m2.write_bytes(b"NEW_MASTER_B")
            tmp_32.write_bytes(b"NEW_3X4_B")
            master_swapped = False

            def _fail_3x4_then_lock_master_rollback(src, dst):
                nonlocal master_swapped
                if Path(dst) == master and not master_swapped:
                    master_swapped = True
                    return real_replace(src, dst)
                if Path(dst) == copy_3x4:
                    raise PermissionError("3:4 locked during commit")
                if Path(dst) == master and master_swapped:
                    raise PermissionError("master also locked during rollback")
                return real_replace(src, dst)

            with patch.object(media_delivery.os, "replace", side_effect=_fail_3x4_then_lock_master_rollback):
                with self.assertRaises(VideoProcessingError):
                    media_delivery.atomic_replace_files([(tmp_m2, master), (tmp_32, copy_3x4)], "retry002", journal_path=journal)

            self.assertTrue(journal.is_file())
            self.assertEqual(len(list(root.glob(".*.bak*"))), 2)

            # Locks clear: startup recovery succeeds cleanly on retry!
            self.assertTrue(media_delivery.recover_interrupted_delivery(master, str(root)))
            self.assertEqual(master.read_bytes(), b"OLD_MASTER_A")
            self.assertEqual(copy_3x4.read_bytes(), b"OLD_3X4_A")
            self.assertFalse(journal.exists())
            self.assertEqual(list(root.glob(".*.bak*")), [])

    def test_failed_backup_cleanup_keeps_committed_journal_and_retries_across_runs(self):
        """P2 regression: if backup unlink fails post-commit, keep committed journal and retry cleanup next run."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".studio").mkdir()
            master = root / "final_video.mp4"
            copy_3x4 = root / "final_video_3x4.mp4"
            master.write_bytes(b"OLD_M")
            copy_3x4.write_bytes(b"OLD_3")
            tmp_m = root / ".m1.tmp.mp4"
            tmp_3 = root / ".31.tmp.mp4"
            tmp_m.write_bytes(b"NEW_M1")
            tmp_3.write_bytes(b"NEW_31")
            journal = media_delivery.commit_journal_path(master, str(root))

            real_unlink = Path.unlink

            def _lock_all_backups(self_path, missing_ok=False):
                if ".bak." in self_path.name:
                    raise PermissionError("simulated AV lock on backup file")
                return real_unlink(self_path, missing_ok=missing_ok)

            # 1) Commit succeeds, but backup cleanup fails -> committed journal MUST be retained with orphan_backups
            with patch.object(Path, "unlink", _lock_all_backups):
                media_delivery.atomic_replace_files([(tmp_m, master), (tmp_3, copy_3x4)], "clean001", journal_path=journal)

            self.assertEqual(master.read_bytes(), b"NEW_M1")
            self.assertEqual(copy_3x4.read_bytes(), b"NEW_31")
            self.assertTrue(journal.is_file(), "Committed journal was dropped despite remaining backups!")
            jdata = json.loads(journal.read_text(encoding="utf-8"))
            self.assertEqual(jdata["status"], "committed")
            self.assertEqual(len(jdata["orphan_backups"]), 2)
            self.assertEqual(len(list(root.glob(".*.bak*"))), 2)

            # 2) Even if backups stay locked during a subsequent commit, orphan_backups are carried forward!
            tmp_m2 = root / ".m2.tmp.mp4"
            tmp_32 = root / ".32.tmp.mp4"
            tmp_m2.write_bytes(b"NEW_M2")
            tmp_32.write_bytes(b"NEW_32")
            with patch.object(Path, "unlink", _lock_all_backups):
                media_delivery.recover_interrupted_delivery(master, str(root))
                media_delivery.atomic_replace_files([(tmp_m2, master), (tmp_32, copy_3x4)], "clean002", journal_path=journal)
            jdata2 = json.loads(journal.read_text(encoding="utf-8"))
            self.assertEqual(jdata2["status"], "committed")
            self.assertEqual(len(jdata2["orphan_backups"]), 4)

            # 3) Once lock clears, verify orphan backup ownership check: foreign-modified backup is NOT deleted!
            orphan_names = [item["name"] for item in jdata2["orphan_backups"]]
            tampered_bak = root / orphan_names[0]
            tampered_bak.write_bytes(b"USER_STORED_FOREIGN_DATA_IN_BAK")

            self.assertTrue(media_delivery.recover_interrupted_delivery(master, str(root)))
            self.assertEqual(master.read_bytes(), b"NEW_M2")
            self.assertEqual(copy_3x4.read_bytes(), b"NEW_32")
            self.assertFalse(journal.exists())
            # Tampered backup preserved; the 3 genuine managed backups were deleted
            self.assertTrue(tampered_bak.is_file())
            self.assertEqual(tampered_bak.read_bytes(), b"USER_STORED_FOREIGN_DATA_IN_BAK")
            for other_name in orphan_names[1:]:
                self.assertFalse((root / other_name).exists())

    def test_recovery_rejects_corrupted_backup_before_modifying_any_deliverable(self):
        """P0-2 regression: corrupted backup must fail pre-flight full SHA-256 check and leave ALL files intact."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".studio").mkdir()
            master = root / "final_video.mp4"
            copy_3x4 = root / "final_video_3x4.mp4"
            journal = media_delivery.commit_journal_path(master, str(root))

            master.write_bytes(b"ORIGINAL_MASTER_CONTENT")
            copy_3x4.write_bytes(b"ORIGINAL_3X4_CONTENT___")
            job_id = "corrupt1"
            bak_m = root / f".final_video.{job_id}.bak.mp4"
            bak_3 = root / f".final_video_3x4.{job_id}.bak.mp4"
            media_delivery._create_backup_copy(master, bak_m)
            media_delivery._create_backup_copy(copy_3x4, bak_3)
            orig_m_fp = media_delivery.compute_content_fingerprint(master)
            orig_3_fp = media_delivery.compute_content_fingerprint(copy_3x4)

            tmp_m = root / ".cm.tmp.mp4"
            tmp_3 = root / ".c3.tmp.mp4"
            tmp_m.write_bytes(b"STAGED_NEW_MASTER_BYTES")
            tmp_3.write_bytes(b"STAGED_NEW_3X4_BYTES___")
            staged_m_fp = media_delivery.compute_content_fingerprint(tmp_m)
            staged_3_fp = media_delivery.compute_content_fingerprint(tmp_3)
            media_delivery.write_json_atomic(
                journal,
                {
                    "schema_version": 1,
                    "job_id": job_id,
                    "status": "pending",
                    "entries": [
                        {
                            "role": "master",
                            "action": "replace",
                            "filename": master.name,
                            "bak_name": bak_m.name,
                            "existed": True,
                            "original_fingerprint": orig_m_fp,
                            "staged_fingerprint": staged_m_fp,
                        },
                        {
                            "role": "three_by_four",
                            "action": "replace",
                            "filename": copy_3x4.name,
                            "bak_name": bak_3.name,
                            "existed": True,
                            "original_fingerprint": orig_3_fp,
                            "staged_fingerprint": staged_3_fp,
                        },
                    ],
                },
            )
            os.replace(tmp_m, master)
            os.replace(tmp_3, copy_3x4)

            # Corrupt master backup with same byte length while keeping 3:4 backup valid
            bak_m.write_bytes(b"CORRUPTED_MASTER_BYTES!")
            self.assertEqual(bak_m.stat().st_size, orig_m_fp["size"])

            with self.assertRaises(VideoProcessingError):
                media_delivery.recover_interrupted_delivery(master, str(root))

            # Neither deliverable was modified (not even 3:4); both backups and journal remain intact!
            self.assertEqual(master.read_bytes(), b"STAGED_NEW_MASTER_BYTES")
            self.assertEqual(copy_3x4.read_bytes(), b"STAGED_NEW_3X4_BYTES___")
            self.assertEqual(bak_m.read_bytes(), b"CORRUPTED_MASTER_BYTES!")
            self.assertEqual(bak_3.read_bytes(), b"ORIGINAL_3X4_CONTENT___")
            self.assertTrue(journal.is_file())


if __name__ == "__main__":
    unittest.main()
