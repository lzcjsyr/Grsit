"""Comprehensive regression & fault-injection tests for Step 5 Agent mode optimization.

Covers Phase 1A (fast PNG, hoisted vendor/encoder, isolated reports, granular timings),
Phase 1B (single-Chrome isolated BrowserContexts, cancellation without retry/fallback,
project delivery lock & video+SRT rollback), Phase 2A (SHA-256 dependency cache matrix,
206 video same-size mutation, output corruption, mid-render mutation, conservative fallback),
and Phase 2B (cross-index clip reuse under concurrency, CoW revision isolation).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / 'engine'
BACKEND = ROOT / 'backend'
for p in (str(ENGINE), str(BACKEND)):
    if p not in sys.path:
        sys.path.insert(0, p)

from core.infra.media.delivery import (  # noqa: E402
    commit_journal_path,
    composition_lock_path,
    project_delivery_lock,
    recover_interrupted_delivery,
    state_manifest_path,
)
from core.infra.media.ffmpeg import ExportCancelledError  # noqa: E402
from core.shared import VideoProcessingError  # noqa: E402
from core.infra.motion import artifacts, assembly, renderer, runtime  # noqa: E402


def _ffmpeg(*args) -> None:
    exe = renderer._tool('ffmpeg')
    subprocess.run([exe, '-nostdin', '-y', '-v', 'error', *map(str, args)], check=True, timeout=60)


def _ffprobe_first_pixel_rgb(video_path: Path) -> tuple[int, int, int]:
    exe = renderer._tool('ffmpeg')
    out = subprocess.check_output(
        [exe, '-nostdin', '-v', 'error', '-i', str(video_path), '-frames:v', '1',
         '-vf', 'format=rgb24,crop=1:1:16:16', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
        timeout=30,
    )
    return out[0], out[1], out[2]


def _make_png(path: Path, rgb: tuple[int, int, int], size: tuple[int, int] = (32, 32)) -> None:
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', size, rgb).save(path, format='PNG')


def _make_solid_mp4(path: Path, color: str, *, duration: float = 1.0, fps: int = 15, size: str = '64x64') -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ffmpeg(
        '-f', 'lavfi', '-i', f'color=c={color}:s={size}:r={fps}:d={duration}',
        '-c:v', 'libx264', '-preset', 'ultrafast', '-b:v', '120k', '-minrate', '120k', '-maxrate', '120k', '-bufsize', '120k',
        '-pix_fmt', 'yuv420p', '-an', path,
    )


def _scene_html(
    *,
    bg: str = '#224466',
    css_href: str | None = None,
    img_src: str | None = None,
    video_src: str | None = None,
    extra_script: str = '',
) -> str:
    link = f'<link rel="stylesheet" href="{css_href}" />' if css_href else ''
    img = f'<img id="pic" src="{img_src}" style="width:64px;height:64px;position:absolute;left:8px;top:8px" />' if img_src else ''
    vid = (
        f'<video id="vid" src="{video_src}" muted playsinline preload="auto" '
        'style="width:64px;height:64px;position:absolute;left:80px;top:8px"></video>'
        if video_src else ''
    )
    seek = 'const v=document.getElementById("vid"); if(v){await window.clipTools.seekVideo(v, Math.min(t, 0.4));}' if video_src else ''
    return (
        '<!doctype html><meta charset="utf-8">'
        f'{link}'
        f'<style>html,body{{margin:0;width:160px;height:90px;overflow:hidden;background:{bg}}}</style>'
        f'{img}{vid}<div id="t" style="color:#fff;font:14px sans-serif;position:absolute;right:6px;bottom:6px"></div>'
        '<script>const p=window.clipPayload;'
        'window.clip={width:p.width,height:p.height,durationSeconds:p.durationSeconds,'
        'ready:Promise.resolve(),'
        f'async renderAt(t){{{seek}document.getElementById("t").textContent=t.toFixed(2);{extra_script}}}}};'
        '</script>'
    )


class MotionAssemblyOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='grist-motion-opt-')
        self.root = Path(self.tmp.name)
        self.project = self.root / 'proj'
        self.work = self.project / '.studio/edits/sess1'
        (self.work / 'scenes').mkdir(parents=True)
        (self.work / 'build').mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _write_audio_and_ass(self, work: Path, seconds: float, *, subtitle_text: str = '测试字幕') -> None:
        _ffmpeg('-f', 'lavfi', '-i', f'sine=frequency=440:duration={seconds}', '-ac', '1', '-ar', '48000', work / 'build/audio.wav')
        ass = (
            '[Script Info]\nScriptType: v4.00+\nPlayResX: 160\nPlayResY: 90\n\n'
            '[V4+ Styles]\nFormat: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,'
            'Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n'
            'Style: Default,Arial,16,&H00FFFFFF,&H000000FF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,1,0,2,8,8,8,1\n\n'
            '[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n'
            f'Dialogue: 0,0:00:00.00,0:00:0{seconds:.2f},Default,,0,0,0,,{subtitle_text}\n'
        )
        (work / 'build/captions.ass').write_text(ass, encoding='utf-8')
        (work / 'build/captions.srt').write_text(f'1\n00:00:00,000 --> 00:00:01,000\n{subtitle_text}\n', encoding='utf-8')

    def _write_manifest(self, work: Path, clips: list[dict], *, fps: int = 15, workers: int = 2, subtitles: bool = True) -> None:
        manifest: dict = {
            'fps': fps,
            'workers': workers,
            'size': {'width': 160, 'height': 90},
            'audio': 'build/audio.wav',
            'clips': clips,
        }
        if subtitles:
            manifest['subtitles'] = 'build/captions.ass'
        (work / 'render.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')

    # --- Phase 1A + 1B: Fast PNG, single Chrome with isolated contexts, hoisted vendor/encoder, timings ---

    def test_phase1_fast_png_single_browser_isolated_contexts_and_timings(self):
        # Scene records how many page loads happened in this BrowserContext via localStorage.
        # Because check & render run in isolated incognito BrowserContexts, BOTH see runs===1 (GREEN),
        # whereas sharing a BrowserContext would cause render to see runs===2 (RED)!
        isolated_html = (
            '<!doctype html><meta charset="utf-8">'
            '<style>html,body{margin:0;width:160px;height:90px;overflow:hidden;background:#0000ff}</style>'
            '<div id="t" style="color:#fff;font:14px sans-serif"></div>'
            '<script>'
            'const runs = Number(window.localStorage.getItem("ctx_runs") || "0") + 1;'
            'window.localStorage.setItem("ctx_runs", String(runs));'
            'const p = window.clipPayload;'
            'window.clip = {width:p.width,height:p.height,durationSeconds:p.durationSeconds,ready:Promise.resolve(),'
            'renderAt(t){document.body.style.background = runs === 1 ? "#00cc00" : "#ff0000";'
            'document.getElementById("t").textContent = t.toFixed(2);}};'
            '</script>'
        )
        (self.work / 'scenes/001.html').write_text(isolated_html, encoding='utf-8')
        (self.work / 'scenes/002.html').write_text(_scene_html(bg='#223355'), encoding='utf-8')
        self._write_audio_and_ass(self.work, 2.0)
        self._write_manifest(self.work, [
            {'html': 'scenes/001.html', 'frames': 15},
            {'html': 'scenes/002.html', 'frames': 15},
        ])

        delivery = self.project / 'final_video.mp4'
        report = assembly.run_manifest(self.work, delivery=delivery, workers=2)
        self.assertTrue(report['verified'])
        self.assertIn('timings', report)
        for key in ('validate_clips_s', 'concat_s', 'encode_or_remux_s', 'verify_video_s', 'decode_check_s', 'delivery_s', 'total_s'):
            self.assertIn(key, report['timings'])

        # Verify single Chrome launch per clip (Browser GPU printed once, NOT twice)
        log0 = (self.work / 'build/render_000.log').read_text(encoding='utf-8')
        self.assertEqual(log0.count('Browser GPU:'), 1, f'Expected 1 Browser GPU line per clip, got:\n{log0}')

        # Verify isolated render context saw clean state (GREEN, not RED!)
        r, g, b = _ffprobe_first_pixel_rgb(self.work / 'build/clip_000.mp4')
        self.assertGreater(g, 150, f'Expected GREEN frame (isolated from check), got RGB={(r, g, b)}')
        self.assertLess(r, 40, f'Check state leaked into render! RGB={(r, g, b)}')

        # Verify fastPng flag, dependency manifest, timings, and no shared work/render-report.json clobber
        meta0 = json.loads((self.work / 'build/clip_000.render.json').read_text(encoding='utf-8'))
        self.assertTrue(meta0['fastPng'])
        self.assertTrue(meta0['dependencies']['complete'])
        self.assertEqual([f['path'] for f in meta0['dependencies']['files']], ['scenes/001.html'])
        self.assertIsNotNone(meta0['dependency_signature'])
        self.assertIn('screenshotMs', meta0['timings'])
        self.assertIn('checkMs', meta0['timings'])
        self.assertIn('encodeMs', meta0['timings'])
        self.assertFalse((self.work / 'render-report.json').exists())

        render_timings = json.loads((self.work / 'build/render-timings.json').read_text(encoding='utf-8'))
        self.assertEqual(render_timings['total_clips'], 2)
        self.assertEqual(render_timings['rendered_clips'], 2)
        self.assertEqual(render_timings['cache_hits'], 0)

        # Standalone render_clip MUST still write work/render-report.json (Step 4 contract)
        standalone_dir = self.root / 'standalone'
        standalone_dir.mkdir()
        (standalone_dir / 'index.html').write_text(_scene_html(bg='#335577'), encoding='utf-8')
        renderer.render_clip(standalone_dir, {'width': 160, 'height': 90, 'durationSeconds': 0.5, 'fps': 15},
                             standalone_dir / 'video.mp4', fps=15, caption_zone=False)
        self.assertTrue((standalone_dir / 'render-report.json').is_file())
        self.assertTrue(json.loads((standalone_dir / 'render-report.json').read_text(encoding='utf-8'))['verified'])

        # Toggling AIGC_MOTION_FAST_PNG=0 switches fastPng off and triggers clean re-render
        with patch.dict(os.environ, {'AIGC_MOTION_FAST_PNG': '0'}):
            assembly.render_clips(self.work, only=[1], workers=1)
        meta1 = json.loads((self.work / 'build/clip_001.render.json').read_text(encoding='utf-8'))
        self.assertFalse(meta1['fastPng'])

    def test_prepare_assets_is_idempotent_when_vendor_is_current(self):
        runtime.prepare_assets(self.work)
        self.assertTrue((self.work / 'vendor/.vendor_stamp.json').is_file())
        with patch.object(runtime.shutil, 'copytree') as mock_copytree:
            runtime.prepare_assets(self.work)
            mock_copytree.assert_not_called()

    def test_phase1b_non_repeatable_and_strict_duration_rejected_in_combined_mode(self):
        bad_dir = self.root / 'bad_scene'
        bad_dir.mkdir()
        # Use % 3 so call 1 (draw(t0)) -> #ff0000, call 2 (draw(last)) -> #00ff00, call 3 (draw(t0) again) -> #0000ff!
        (bad_dir / 'index.html').write_text(
            _scene_html(extra_script='window.__n=(window.__n||0)+1;document.body.style.background=["#0000ff","#ff0000","#00ff00"][window.__n%3];'),
            encoding='utf-8',
        )
        with self.assertRaisesRegex(RuntimeError, 'Non-repeatable frame'):
            renderer.render_clip(bad_dir, {'width': 160, 'height': 90, 'durationSeconds': 0.5, 'fps': 15},
                                 bad_dir / 'video.mp4', fps=15, caption_zone=False)
        # Also verify assembly._should_retry does NOT retry deterministic non-repeatable failures
        self.assertFalse(assembly._should_retry('Browser capture failed: Error: Non-repeatable frame at 0s', False))

        mismatch_dir = self.root / 'mismatch_scene'
        mismatch_dir.mkdir()
        (mismatch_dir / 'index.html').write_text(
            '<!doctype html><style>html,body{margin:0;width:160px;height:90px;background:#112233}</style>'
            '<script>window.clip={width:160,height:90,durationSeconds:5.0,ready:Promise.resolve(),renderAt(){}};</script>',
            encoding='utf-8',
        )
        with self.assertRaisesRegex(ValueError, 'Custom HTML duration does not match'):
            renderer.render_clip(mismatch_dir, {'width': 160, 'height': 90, 'durationSeconds': 0.5, 'fps': 15},
                                 mismatch_dir / 'video.mp4', fps=15, caption_zone=False, strict_duration=True)

    def test_phase1b_cancellation_aborts_without_retry_or_fallback(self):
        self.assertFalse(assembly._should_retry('terminated by SIGTERM', False))
        self.assertFalse(assembly._should_retry('ExportCancelledError: 视频合成已取消', False))

        (self.work / 'scenes/001.html').write_text(_scene_html(), encoding='utf-8')
        self._write_audio_and_ass(self.work, 1.0)
        self._write_manifest(self.work, [{'html': 'scenes/001.html', 'frames': 15}])

        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(ExportCancelledError):
            assembly.render_clips(self.work, workers=1, cancel_event=cancel)
        self.assertFalse((self.work / 'build/clip_000.mp4').exists())

    def test_phase1b_delivery_lock_rollback_and_state_invalidation(self):
        delivery = self.project / 'final_video.mp4'
        srt_dst = self.project / 'final_video.srt'
        delivery.write_bytes(b'old-master-video')
        srt_dst.write_bytes(b'old-srt-text')

        # Hardlink to old delivery must stay intact on successful delivery
        hardlink = self.project / 'old_hardlink.mp4'
        os.link(delivery, hardlink)

        # Standard-mode reuse manifest should be invalidated upon Agent delivery
        manifest_path = state_manifest_path(delivery, str(self.project))
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text('{"stale": true}', encoding='utf-8')

        candidate = self.work / 'build/candidate_final.mp4'
        srt_src = self.work / 'build/captions.srt'
        candidate.write_bytes(b'new-master-video')
        srt_src.write_bytes(b'new-srt-text')

        # Simulate failure on second os.replace (SRT) -> BOTH video and SRT MUST roll back!
        real_replace = os.replace
        calls = {'n': 0}

        def fail_on_srt(src, dst):
            calls['n'] += 1
            if Path(dst) == srt_dst.resolve():
                raise PermissionError('SRT locked by external app')
            return real_replace(src, dst)

        with patch('core.infra.media.delivery.os.replace', side_effect=fail_on_srt):
            with self.assertRaises(PermissionError):
                assembly._deliver_atomically_with_lock(self.work, candidate, delivery, srt_src)

        self.assertEqual(delivery.read_bytes(), b'old-master-video')
        self.assertEqual(srt_dst.read_bytes(), b'old-srt-text')
        self.assertTrue(manifest_path.exists())  # Not invalidated on failed commit
        journal_path = commit_journal_path(delivery, str(self.project))
        self.assertFalse(journal_path.exists())  # Rollback finished cleanly

        # Simulate secondary failure: SRT replace fails AND master rollback ALSO fails on 1st try!
        # Backups and pending journal MUST be preserved so retry recovers cleanly once unlocked.
        blocked = {'active': True}

        def fail_srt_and_restore(src, dst):
            dst_p = Path(dst)
            if dst_p == srt_dst.resolve():
                raise PermissionError('SRT locked')
            if blocked['active'] and dst_p == delivery.resolve() and '.restore.' in Path(src).name:
                raise PermissionError('Master temporarily locked during rollback')
            return real_replace(src, dst)

        with patch('core.infra.media.delivery.os.replace', side_effect=fail_srt_and_restore):
            with self.assertRaises(VideoProcessingError):
                assembly._deliver_atomically_with_lock(self.work, candidate, delivery, srt_src)

        self.assertTrue(journal_path.is_file())
        journal_data = json.loads(journal_path.read_text(encoding='utf-8'))
        self.assertEqual(journal_data['status'], 'pending')
        bak_files = [p for p in self.project.iterdir() if '.bak.' in p.name]
        self.assertEqual(len(bak_files), 2)

        # Unlock and retry recovery -> BOTH video and SRT restored cleanly, backups & journal removed!
        blocked['active'] = False
        self.assertTrue(recover_interrupted_delivery(delivery, str(self.project)))
        self.assertEqual(delivery.read_bytes(), b'old-master-video')
        self.assertEqual(srt_dst.read_bytes(), b'old-srt-text')
        self.assertFalse(journal_path.exists())
        self.assertEqual([p for p in self.project.iterdir() if '.bak.' in p.name], [])

        # Now succeed -> video & SRT updated, hardlink preserved, standard manifest invalidated, lock exercised!
        lock_file = composition_lock_path(delivery, str(self.project))
        got_video, got_srt = assembly._deliver_atomically_with_lock(self.work, candidate, delivery, srt_src)
        self.assertEqual(Path(got_video), delivery.resolve())
        self.assertEqual(Path(got_srt), srt_dst.resolve())
        self.assertEqual(delivery.read_bytes(), b'new-master-video')
        self.assertEqual(srt_dst.read_bytes(), b'new-srt-text')
        self.assertEqual(hardlink.read_bytes(), b'old-master-video')
        self.assertFalse(manifest_path.exists())
        self.assertTrue(lock_file.exists())

        # Holding project_delivery_lock from ANOTHER thread blocks Agent delivery until cancelled
        lock_acquired = threading.Event()
        release_lock = threading.Event()

        def hold_lock():
            with project_delivery_lock(lock_file):
                lock_acquired.set()
                release_lock.wait(timeout=5.0)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(lock_acquired.wait(timeout=2.0))
        cancel = threading.Event()
        t = threading.Timer(0.15, cancel.set)
        t.start()
        try:
            with self.assertRaises(ExportCancelledError):
                assembly._deliver_atomically_with_lock(self.work, candidate, delivery, srt_src, cancel_event=cancel)
        finally:
            t.cancel()
            release_lock.set()
            holder.join(timeout=2.0)

    def test_phase1b_hard_crash_mid_video_srt_delivery_recovers_consistently(self):
        delivery = self.project / 'final_video.mp4'
        srt_dst = self.project / 'final_video.srt'
        delivery.write_bytes(b'old-consistent-video')
        srt_dst.write_bytes(b'old-consistent-srt')

        candidate = self.work / 'build/candidate_final.mp4'
        srt_src = self.work / 'build/captions.srt'
        candidate.write_bytes(b'new-crashed-video')
        srt_src.write_bytes(b'new-crashed-srt')

        # Spawn a real child Python process that crashes via os._exit(137) right after replacing
        # final_video.mp4 and BEFORE replacing final_video.srt.
        crash_code = (
            'import os, sys\n'
            'from pathlib import Path\n'
            f'sys.path.insert(0, {str(ENGINE)!r})\n'
            'from core.infra.media import delivery as dmod\n'
            'from core.infra.motion import assembly\n'
            'real_replace = os.replace\n'
            f'srt_target = Path({str(srt_dst)!r}).resolve()\n'
            'def crash_before_srt(src, dst):\n'
            '    if Path(dst).resolve() == srt_target:\n'
            '        os._exit(137)\n'
            '    return real_replace(src, dst)\n'
            'dmod.os.replace = crash_before_srt\n'
            f'assembly._deliver_atomically_with_lock(Path({str(self.work)!r}), Path({str(candidate)!r}), Path({str(delivery)!r}), Path({str(srt_src)!r}))\n'
        )
        proc = subprocess.run([sys.executable, '-c', crash_code], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 137)

        # Immediately after crash: video was swapped to new, SRT is still old, journal is pending!
        self.assertEqual(delivery.read_bytes(), b'new-crashed-video')
        self.assertEqual(srt_dst.read_bytes(), b'old-consistent-srt')
        journal_path = commit_journal_path(delivery, str(self.project))
        self.assertTrue(journal_path.is_file())
        self.assertEqual(json.loads(journal_path.read_text(encoding='utf-8'))['status'], 'pending')

        # Startup recovery restores BOTH video and SRT to the exact consistent prior state!
        self.assertTrue(recover_interrupted_delivery(delivery, str(self.project)))
        self.assertEqual(delivery.read_bytes(), b'old-consistent-video')
        self.assertEqual(srt_dst.read_bytes(), b'old-consistent-srt')
        self.assertFalse(journal_path.exists())
        self.assertEqual([p for p in self.project.iterdir() if '.bak.' in p.name], [])

    def test_phase1b_missing_explicit_srt_fails_and_nosub_preserves_existing_srt(self):
        (self.work / 'scenes/001.html').write_text(_scene_html(bg='#224466'), encoding='utf-8')
        self._write_audio_and_ass(self.work, 1.0)
        self._write_manifest(self.work, [{'html': 'scenes/001.html', 'frames': 15}], workers=1, subtitles=False)
        assembly.render_clips(self.work, workers=1)

        delivery = self.project / 'final_video.mp4'
        srt_dst = self.project / 'final_video.srt'
        delivery.write_bytes(b'prior-video')
        srt_dst.write_bytes(b'user-or-agent-authored-srt')

        # 1) Explicit srt= argument pointing to missing file -> MUST raise FileNotFoundError & keep prior files!
        with self.assertRaises(FileNotFoundError):
            assembly.compose(self.work, delivery=delivery, srt='build/missing.srt')
        self.assertEqual(delivery.read_bytes(), b'prior-video')
        self.assertEqual(srt_dst.read_bytes(), b'user-or-agent-authored-srt')

        # 2) Manifest explicitly sets "srt": "missing.srt" -> MUST raise FileNotFoundError & keep prior files!
        manifest = json.loads((self.work / 'render.json').read_text(encoding='utf-8'))
        manifest['srt'] = 'missing.srt'
        (self.work / 'render.json').write_text(json.dumps(manifest), encoding='utf-8')
        with self.assertRaises(FileNotFoundError):
            assembly.compose(self.work, delivery=delivery)
        self.assertEqual(delivery.read_bytes(), b'prior-video')
        self.assertEqual(srt_dst.read_bytes(), b'user-or-agent-authored-srt')

        # 3) No subtitles / no srt specified in Agent mode -> succeeds with srt=None and NEVER silently deletes
        #    an existing user/Agent-authored final_video.srt!
        manifest.pop('srt')
        (self.work / 'render.json').write_text(json.dumps(manifest), encoding='utf-8')
        res = assembly.compose(self.work, delivery=delivery)
        self.assertTrue(res['verified'])
        self.assertIsNone(res['srt'])
        self.assertNotEqual(delivery.read_bytes(), b'prior-video')
        self.assertEqual(srt_dst.read_bytes(), b'user-or-agent-authored-srt')

    # --- Phase 2A: Complete Per-Clip Dependency SHA-256 Cache Matrix ---

    def test_phase2a_dependency_cache_matrix_and_206_video_and_corruption(self):
        (self.work / 'scenes/common.css').write_text('body { outline: 0; }\n', encoding='utf-8')
        _make_png(self.work / 'scenes/img1.png', (200, 40, 40))
        _make_png(self.work / 'scenes/img2.png', (40, 200, 40))
        vid_path = self.work / 'scenes/bg.mp4'
        _make_solid_mp4(vid_path, 'red')

        # Clip 0: common.css + img1.png
        # Clip 1: common.css + img2.png
        # Clip 2: standalone (NO common.css) + <video src="bg.mp4"> (Range 206!)
        (self.work / 'scenes/001.html').write_text(_scene_html(css_href='common.css', img_src='img1.png'), encoding='utf-8')
        (self.work / 'scenes/002.html').write_text(_scene_html(css_href='common.css', img_src='img2.png'), encoding='utf-8')
        (self.work / 'scenes/003.html').write_text(_scene_html(video_src='bg.mp4'), encoding='utf-8')
        (self.work / 'materials.json').write_text('{"video":{"width":160,"height":90}}', encoding='utf-8')
        self._write_audio_and_ass(self.work, 3.0)
        self._write_manifest(self.work, [
            {'html': 'scenes/001.html', 'frames': 15},
            {'html': 'scenes/002.html', 'frames': 15},
            {'html': 'scenes/003.html', 'frames': 15},
        ], workers=2)

        assembly.render_clips(self.work, workers=2)
        mtimes_0 = [((self.work / f'build/clip_{i:03d}.mp4').stat().st_mtime_ns) for i in range(3)]
        meta2 = json.loads((self.work / 'build/clip_002.render.json').read_text(encoding='utf-8'))
        dep2_paths = [f['path'] for f in meta2['dependencies']['files']]
        self.assertIn('scenes/bg.mp4', dep2_paths)

        # 1) Unmodified + mtime touched + identical-byte rewrite + materials.json modified -> 0 re-renders!
        time.sleep(0.02)
        for p in [self.work / 'scenes/001.html', self.work / 'scenes/common.css', self.work / 'scenes/img1.png']:
            os.utime(p, None)
        (self.work / 'scenes/002.html').write_text((self.work / 'scenes/002.html').read_text(encoding='utf-8'), encoding='utf-8')
        (self.work / 'materials.json').write_text('{"video":{"width":160,"height":90},"unrelated":true}', encoding='utf-8')

        assembly.render_clips(self.work, workers=2)
        timings = json.loads((self.work / 'build/render-timings.json').read_text(encoding='utf-8'))
        self.assertEqual(timings['cache_hits'], 3)
        self.assertEqual(timings['rendered_clips'], 0)
        self.assertEqual([((self.work / f'build/clip_{i:03d}.mp4').stat().st_mtime_ns) for i in range(3)], mtimes_0)

        # 2) Edit ONLY 002.html -> ONLY clip 1 re-rendered
        time.sleep(0.02)
        (self.work / 'scenes/002.html').write_text(_scene_html(bg='#552211', css_href='common.css', img_src='img2.png'), encoding='utf-8')
        assembly.render_clips(self.work, workers=2)
        timings = json.loads((self.work / 'build/render-timings.json').read_text(encoding='utf-8'))
        self.assertEqual(timings['cache_hits'], 2)
        self.assertEqual(timings['rendered_clips'], 1)
        mtimes_1 = [((self.work / f'build/clip_{i:03d}.mp4').stat().st_mtime_ns) for i in range(3)]
        self.assertEqual(mtimes_1[0], mtimes_0[0])
        self.assertNotEqual(mtimes_1[1], mtimes_0[1])
        self.assertEqual(mtimes_1[2], mtimes_0[2])

        # 3) Replace ONLY img1.png -> ONLY clip 0 re-rendered
        time.sleep(0.02)
        _make_png(self.work / 'scenes/img1.png', (10, 10, 240))
        assembly.render_clips(self.work, workers=2)
        timings = json.loads((self.work / 'build/render-timings.json').read_text(encoding='utf-8'))
        self.assertEqual(timings['cache_hits'], 2)
        self.assertEqual(timings['rendered_clips'], 1)
        mtimes_2 = [((self.work / f'build/clip_{i:03d}.mp4').stat().st_mtime_ns) for i in range(3)]
        self.assertNotEqual(mtimes_2[0], mtimes_1[0])
        self.assertEqual(mtimes_2[1], mtimes_1[1])
        self.assertEqual(mtimes_2[2], mtimes_1[2])

        # 4) Edit shared common.css -> clips 0 & 1 re-rendered, clip 2 (doesn't load common.css) STILL hits cache!
        time.sleep(0.02)
        (self.work / 'scenes/common.css').write_text('body { outline: 2px solid #fff; }\n', encoding='utf-8')
        assembly.render_clips(self.work, workers=2)
        timings = json.loads((self.work / 'build/render-timings.json').read_text(encoding='utf-8'))
        self.assertEqual(timings['cache_hits'], 1)
        self.assertEqual(timings['rendered_clips'], 2)
        mtimes_3 = [((self.work / f'build/clip_{i:03d}.mp4').stat().st_mtime_ns) for i in range(3)]
        self.assertNotEqual(mtimes_3[0], mtimes_2[0])
        self.assertNotEqual(mtimes_3[1], mtimes_2[1])
        self.assertEqual(mtimes_3[2], mtimes_2[2])

        # 5) Replace bg.mp4 with SAME NAME & EXACT SAME BYTE SIZE (padding trailing zero bytes on a blue clip) -> clip 2 invalidates!
        time.sleep(0.02)
        orig_size = vid_path.stat().st_size
        alt_vid = self.root / 'blue_raw.mp4'
        _make_solid_mp4(alt_vid, 'blue')
        raw = alt_vid.read_bytes()
        if len(raw) < orig_size:
            raw = raw + b'\x00' * (orig_size - len(raw))
        elif len(raw) > orig_size:
            # Pad original instead so both are valid MP4s? Better: regenerate with slightly larger target size
            vid_path.write_bytes(vid_path.read_bytes() + b'\x00' * (len(raw) - orig_size))
            assembly.render_clips(self.work, only=[2], workers=1)
            orig_size = vid_path.stat().st_size
        self.assertEqual(len(raw), orig_size)
        orig_mtime = vid_path.stat().st_mtime_ns
        vid_path.write_bytes(raw)
        os.utime(vid_path, ns=(orig_mtime, orig_mtime))
        self.assertEqual(vid_path.stat().st_size, orig_size)

        assembly.render_clips(self.work, workers=2)
        timings = json.loads((self.work / 'build/render-timings.json').read_text(encoding='utf-8'))
        self.assertEqual(timings['cache_hits'], 2)
        self.assertEqual(timings['rendered_clips'], 1)

        # 6) Corrupt cached clip_000.mp4 in-place (preserving exact size & mtime!) -> detected by output_digest & re-rendered!
        c0 = self.work / 'build/clip_000.mp4'
        c0_bytes = bytearray(c0.read_bytes())
        c0_mtime = c0.stat().st_mtime_ns
        c0_bytes[len(c0_bytes) // 2] ^= 0xFF
        c0.write_bytes(bytes(c0_bytes))
        os.utime(c0, ns=(c0_mtime, c0_mtime))
        # Also remove from clip_cache so we verify clip_000 corruption itself is caught (not masked)
        shutil.rmtree(artifacts.clip_cache_dir(self.work), ignore_errors=True)
        assembly.render_clips(self.work, only=[0], workers=1)
        timings = json.loads((self.work / 'build/render-timings.json').read_text(encoding='utf-8'))
        self.assertEqual(timings['rendered_clips'], 1)
        self.assertEqual(timings['cache_hits'], 0)

    def test_phase2a_mid_render_source_mutation_rejected(self):
        scene = self.work / 'scenes/001.html'
        scene.write_text(_scene_html(bg='#123456'), encoding='utf-8')
        payload = {'width': 160, 'height': 90, 'durationSeconds': 0.5, 'fps': 15}
        output = self.work / 'build/clip_000.mp4'

        real_capture = renderer.capture

        def mutate_after_capture(*args, **kwargs):
            rep = real_capture(*args, **kwargs)
            # Mutate the HTML after Chromium served it, before render_clip commits candidate!
            scene.write_text(_scene_html(bg='#654321'), encoding='utf-8')
            return rep

        with patch.object(renderer, 'capture', side_effect=mutate_after_capture):
            with self.assertRaisesRegex(RuntimeError, 'Composition sources changed during rendering'):
                renderer.render_clip(self.work, payload, output, fps=15, entry='scenes/001.html', caption_zone=False)
        self.assertFalse(output.exists())

    # --- Phase 2B: Cross-Index Reuse Under Concurrency + CoW Revision Isolation ---

    def test_phase2b_cross_index_insert_and_reorder_reuses_cache_safely(self):
        (self.work / 'scenes/a.html').write_text(_scene_html(bg='#aa2222'), encoding='utf-8')
        (self.work / 'scenes/b.html').write_text(_scene_html(bg='#22aa22'), encoding='utf-8')
        self._write_audio_and_ass(self.work, 2.0)
        self._write_manifest(self.work, [
            {'html': 'scenes/a.html', 'frames': 15},
            {'html': 'scenes/b.html', 'frames': 15},
        ], workers=2)
        assembly.render_clips(self.work, workers=2)

        # Insert brand-new scene X at index 0 -> [x, a, b]!
        # Concurrently: idx 0 overwrites old clip_000 (which held a), idx 1 overwrites old clip_001 (which held b),
        # while idx 1 wants a and idx 2 wants b -> BOTH a and b MUST hit clip_cache with ZERO re-renders!
        (self.work / 'scenes/x.html').write_text(_scene_html(bg='#2222aa'), encoding='utf-8')
        self._write_audio_and_ass(self.work, 3.0)
        self._write_manifest(self.work, [
            {'html': 'scenes/x.html', 'frames': 15},
            {'html': 'scenes/a.html', 'frames': 15},
            {'html': 'scenes/b.html', 'frames': 15},
        ], workers=3)
        assembly.render_clips(self.work, workers=3)

        timings = json.loads((self.work / 'build/render-timings.json').read_text(encoding='utf-8'))
        self.assertEqual(timings['rendered_clips'], 1)
        self.assertEqual(timings['cache_hits'], 2)
        by_idx = {c['index']: c for c in timings['clips']}
        self.assertFalse(by_idx[0]['cache_hit'])
        self.assertEqual(by_idx[1]['cache_source'], 'clip_cache')
        self.assertEqual(by_idx[2]['cache_source'], 'clip_cache')

        # Verify actual pixel colors match [blue, red, green]
        self.assertGreater(_ffprobe_first_pixel_rgb(self.work / 'build/clip_000.mp4')[2], 120)
        self.assertGreater(_ffprobe_first_pixel_rgb(self.work / 'build/clip_001.mp4')[0], 120)
        self.assertGreater(_ffprobe_first_pixel_rgb(self.work / 'build/clip_002.mp4')[1], 120)

    def test_phase1b_hardware_encode_failure_falls_back_to_libx264_and_legacy_cache_falls_back_conservatively(self):
        # 1) Hardware encode failure falls back to libx264 cleanly in render_clip
        scene_dir = self.root / 'hw_fallback'
        scene_dir.mkdir()
        (scene_dir / 'index.html').write_text(_scene_html(bg='#334455'), encoding='utf-8')
        out = scene_dir / 'video.mp4'
        real_run = renderer.run_cancellable
        fail_once = {'done': False}

        def fail_hw_ffmpeg(cmd, *args, **kwargs):
            if not fail_once['done'] and any('videotoolbox' in str(a) or 'nvenc' in str(a) for a in cmd):
                fail_once['done'] = True
                return subprocess.CompletedProcess(cmd, 1, '', 'simulated hw encoder error')
            return real_run(cmd, *args, **kwargs)

        with patch.object(renderer, 'run_cancellable', side_effect=fail_hw_ffmpeg), \
             patch.object(renderer, 'select_encoder', return_value='h264_videotoolbox'):
            renderer.render_clip(
                scene_dir,
                {'width': 160, 'height': 90, 'durationSeconds': 0.5, 'fps': 15},
                out,
                fps=15,
                caption_zone=False,
            )
        meta = json.loads(out.with_suffix('.render.json').read_text(encoding='utf-8'))
        self.assertEqual(meta['encoder'], 'libx264')
        self.assertTrue(meta['verified'])

        # 2) Legacy .render.json without dependencies falls back conservatively to whole-folder signature()
        legacy_meta = dict(meta)
        legacy_meta.pop('dependencies', None)
        legacy_meta.pop('dependency_signature', None)
        legacy_meta['input_signature'] = artifacts.signature(
            scene_dir, {'width': 160, 'height': 90, 'durationSeconds': 0.5, 'fps': 15},
            entry='index.html', fps=15, output=out, ignore_media=True,
        )
        out.with_suffix('.render.json').write_text(json.dumps(legacy_meta), encoding='utf-8')
        self.assertTrue(artifacts.current_render(
            scene_dir, {'width': 160, 'height': 90, 'durationSeconds': 0.5, 'fps': 15},
            out, entry='index.html', fps=15, caption_zone=False, ignore_media=True,
        ))
        # Adding an unrelated file in work MUST invalidate legacy whole-folder cache conservatively!
        (scene_dir / 'unrelated.js').write_text('console.log(1);', encoding='utf-8')
        self.assertFalse(artifacts.current_render(
            scene_dir, {'width': 160, 'height': 90, 'durationSeconds': 0.5, 'fps': 15},
            out, entry='index.html', fps=15, caption_zone=False, ignore_media=True,
        ))

    def test_phase2b_cow_revision_copy_isolates_in_place_mutation_and_preserves_unchanged_json(self):
        import editing

        src_dir = self.root / 'rev_old'
        dst_dir = self.root / 'rev_new'
        (src_dir / 'build').mkdir(parents=True)
        old_mp4 = src_dir / 'build/clip_000.mp4'
        old_mp4.write_bytes(b'original-history-video-bytes-0123456789')
        (src_dir / 'materials.json').write_text('{\n  "k": 1\n}', encoding='utf-8')

        shutil.copytree(src_dir, dst_dir, copy_function=runtime.copy_file_cow)
        new_mp4 = dst_dir / 'build/clip_000.mp4'
        self.assertEqual(new_mp4.read_bytes(), b'original-history-video-bytes-0123456789')

        # Simulate Agent's `ffmpeg -y build/clip_000.mp4` truncating & overwriting in-place!
        with new_mp4.open('r+b') as fh:
            fh.truncate(0)
            fh.write(b'overwritten-in-place-by-agent')
        self.assertEqual(old_mp4.read_bytes(), b'original-history-video-bytes-0123456789')

        # editing.write must NOT bump mtime when JSON content is identical!
        mat = dst_dir / 'materials.json'
        before_mtime = mat.stat().st_mtime_ns
        time.sleep(0.02)
        editing.write(mat, {'k': 1})
        self.assertEqual(mat.stat().st_mtime_ns, before_mtime)


if __name__ == '__main__':
    unittest.main()
