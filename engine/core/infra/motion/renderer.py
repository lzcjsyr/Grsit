"""HTML → exact timestamp screenshots → verified, silent MP4 clips."""
from __future__ import annotations
import argparse
from contextlib import suppress
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from core.infra.media.ffmpeg import (
    ExportCancelledError,
    check_cancelled,
    is_signal_exit,
    register_subprocess,
    unregister_subprocess,
)

from .artifacts import (
    current_render,
    dependency_signature,
    file_digest,
    find_cached_clip,
    signature,
    stamp,
    store_clip_cache,
    verify_served_dependencies_unchanged,
)
from .encoding import encoder_args, select_encoder
from .runtime import browser_path, copy_file_cow, modules_dir, parse_size, prepare_assets, subprocess_env


def _tool(name):
    return os.environ.get('AIGC_' + name.upper() + '_PATH') or shutil.which(name, path=subprocess_env()['PATH']) or name


def fast_png_enabled() -> bool:
    raw = os.environ.get('AIGC_MOTION_FAST_PNG', '1').strip().lower()
    return raw not in {'0', 'false', 'off', 'no'}


def reuse_browser_enabled() -> bool:
    raw = os.environ.get('AIGC_MOTION_REUSE_BROWSER', '1').strip().lower()
    return raw not in {'0', 'false', 'off', 'no'}


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, path)
    except Exception:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _terminate_process_tree(proc: subprocess.Popen, *, grace_seconds: float = 1.2) -> None:
    if proc.poll() is not None:
        return
    if os.name != 'nt':
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGTERM)
    with suppress(OSError):
        proc.terminate()
    deadline = time.monotonic() + grace_seconds
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.03)
    if proc.poll() is None:
        if os.name != 'nt':
            with suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        with suppress(OSError):
            proc.kill()
        with suppress(Exception):
            proc.wait(timeout=2.0)


def run_cancellable(
    cmd: list[str],
    *,
    input_text: str | None = None,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    cancel_event: threading.Event | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess in its own process group with clean cancellation and timeout teardown."""
    check_cancelled(cancel_event)
    popen_kwargs: dict = {
        'stdin': subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        'stdout': subprocess.PIPE,
        'stderr': subprocess.PIPE,
        'text': True,
        'cwd': cwd,
        'env': env,
    }
    if os.name == 'nt':
        popen_kwargs['creationflags'] = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    else:
        popen_kwargs['start_new_session'] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    register_subprocess(proc)

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    def _drain(stream, sink):
        try:
            if stream is not None:
                sink.append(stream.read())
        except OSError:
            pass
        finally:
            if stream is not None:
                with suppress(OSError):
                    stream.close()

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
    t_out.start()
    t_err.start()

    try:
        if input_text is not None and proc.stdin is not None:
            try:
                proc.stdin.write(input_text)
                proc.stdin.close()
            except OSError:
                with suppress(OSError):
                    proc.stdin.close()

        deadline = (time.monotonic() + timeout) if timeout is not None else None
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                _terminate_process_tree(proc)
                t_out.join(timeout=2.0)
                t_err.join(timeout=2.0)
                raise ExportCancelledError('视频合成已取消')
            if deadline is not None and time.monotonic() >= deadline:
                _terminate_process_tree(proc)
                t_out.join(timeout=2.0)
                t_err.join(timeout=2.0)
                raise subprocess.TimeoutExpired(
                    cmd,
                    timeout,
                    output=''.join(stdout_chunks),
                    stderr=''.join(stderr_chunks),
                )
            time.sleep(0.05)

        t_out.join(timeout=5.0)
        t_err.join(timeout=5.0)
        out = ''.join(stdout_chunks)
        err = ''.join(stderr_chunks)
        if is_signal_exit(proc.returncode, cancel_event):
            raise ExportCancelledError('视频合成已取消')
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    finally:
        unregister_subprocess(proc)
        if proc.poll() is None:
            _terminate_process_tree(proc)


def verify_sources(payload):
    guard = payload.get('sourceGuard')
    if not guard:
        return
    script = json.loads(Path(guard['script']).read_text(encoding='utf-8'))
    segment = next((s for s in script.get('segments', []) if s.get('index') == payload.get('segmentIndex')), None)
    if not segment or segment.get('content') != payload.get('content') or stamp(guard['audio']) != guard['audioStamp']:
        raise ValueError('Narration or recording changed. Refresh this motion session before rendering.')


def verify_export(candidate, width, height, fps, frames):
    # Our H.264 MP4 has one packet per encoded frame. Count packets without
    # decoding the whole clip, so a valid long render is not discarded by a
    # short decode timeout and captured all over again.
    probe = subprocess.run(
        [_tool('ffprobe'), '-v', 'error', '-count_packets', '-show_streams', '-show_format',
         '-of', 'json', str(candidate)],
        check=True,
        capture_output=True,
        text=True,
        timeout=max(30, frames / fps),
    )
    metadata = json.loads(probe.stdout)
    videos = [s for s in metadata['streams'] if s['codec_type'] == 'video']
    if len(videos) != 1:
        raise RuntimeError('Export must contain exactly one video stream.')
    video = videos[0]
    if ((video['width'], video['height']) != (width, height) or int(video['nb_read_packets']) != frames
            or abs(float(metadata['format']['duration']) - frames / fps) > 1 / fps + .001
            or video['codec_name'] != 'h264'
            or abs(float(video['avg_frame_rate'].split('/')[0]) / float(video['avg_frame_rate'].split('/')[1]) - fps) > .001
            or any(s['codec_type'] == 'audio' for s in metadata['streams'])):
        raise RuntimeError('Export failed dimensions, frame count, duration or silent-video validation.')
    return metadata


def capture(
    work,
    payload,
    *,
    mode='check',
    fps=30,
    destination=None,
    times=None,
    caption_zone=True,
    entry='index.html',
    fast_png: bool | None = None,
    status_path: str | Path | None = None,
    suppress_status: bool = False,
    check_times: list[float] | None = None,
    check_destination: str | Path | None = None,
    check_report: str | Path | None = None,
    strict_duration: bool = False,
    cancel_event: threading.Event | None = None,
):
    work = Path(work).resolve()
    verify_sources(payload)
    source = (work / entry).resolve()
    if not source.is_relative_to(work) or not source.is_file():
        raise ValueError('HTML entry must exist inside its working folder.')
    entry = source.relative_to(work).as_posix()
    width, height = parse_size(f"{payload['width']}x{payload['height']}")
    duration = float(payload['durationSeconds'])
    if not math.isfinite(duration) or duration <= 0 or not 1 <= int(fps) <= 120:
        raise ValueError('Duration must be positive and fps between 1 and 120.')
    destination = Path(destination or work / 'snapshots').resolve()
    # One report per page, so renders of different pages in the same folder never read each other's.
    stem = 'capture-report' if mode in {'render', 'check_and_render'} else 'check-report'
    report = work / (f'{stem}.json' if entry == 'index.html' else f"{entry.replace('/', '_')}.{stem}.json")
    last_frame = (math.ceil(duration * fps - 1e-9) - 1) / fps
    samples = times if times is not None else [i * last_frame / 4 for i in range(5)]
    if any(not math.isfinite(t) or t < 0 or t >= duration for t in samples):
        raise ValueError('Snapshot timestamps must be inside the clip duration.')
    effective_check_times = check_times if check_times is not None else samples
    if any(not math.isfinite(t) or t < 0 or t >= duration for t in effective_check_times):
        raise ValueError('Check timestamps must be inside the clip duration.')
    if check_report is None and mode == 'check_and_render':
        check_report = work / ('check-report.json' if entry == 'index.html' else f"{entry.replace('/', '_')}.check-report.json")

    use_fast_png = fast_png_enabled() if fast_png is None else bool(fast_png)
    spec = dict(
        work=str(work),
        payload=payload,
        width=width,
        height=height,
        duration=duration,
        fps=int(fps),
        browser=browser_path(),
        modules=str(modules_dir()),
        mode=mode,
        times=samples,
        checkTimes=effective_check_times,
        destination=str(destination),
        checkDestination=str(Path(check_destination).resolve()) if check_destination else None,
        report=str(report),
        checkReport=str(Path(check_report).resolve()) if check_report else None,
        captionZone=caption_zone,
        entry=entry,
        fastPng=use_fast_png,
        strictDuration=bool(strict_duration),
        browserMode=os.environ.get('AIGC_BROWSER_MODE', 'auto'),
    )
    if suppress_status:
        spec['statusPath'] = None
    elif status_path is not None:
        spec['statusPath'] = str(Path(status_path).resolve())

    result = run_cancellable(
        [shutil.which('node', path=subprocess_env()['PATH']) or 'node',
         str(Path(__file__).with_name('capture.cjs'))],
        input_text=json.dumps(spec),
        env=subprocess_env(),
        timeout=max(90, duration * 90),
        cancel_event=cancel_event,
    )
    if result.stdout:
        print(result.stdout.strip(), flush=True)
    if result.returncode:
        stderr_text = result.stderr.strip()
        if 'Custom HTML duration does not match its scene.' in stderr_text:
            raise ValueError('Custom HTML duration does not match its scene.')
        raise RuntimeError('Browser capture failed: ' + stderr_text)
    return json.loads(report.read_text(encoding='utf-8'))


def render_clip(
    work,
    payload,
    output,
    *,
    fps=30,
    caption_zone=True,
    entry='index.html',
    strict_duration=False,
    force=False,
    ignore_media=False,
    prepare_vendor: bool = True,
    selected_encoder: str | None = None,
    write_shared_reports: bool = True,
    cache_dir: str | Path | None = None,
    fast_png: bool | None = None,
    cancel_event: threading.Event | None = None,
):
    """Keep the prior video until browser capture, encoding and FFprobe all succeed.

    ignore_media: other renders may write videos into the same folder meanwhile, so media files are not
    treated as this page's sources.
    """
    t_wall0 = time.monotonic()
    work, output = Path(work).resolve(), Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    width, height = parse_size(f"{payload['width']}x{payload['height']}")
    duration = float(payload['durationSeconds'])
    verify_sources(payload)
    check_cancelled(cancel_event)

    source = (work / entry).resolve()
    if not source.is_relative_to(work) or not source.is_file():
        raise ValueError('HTML entry must exist inside its working folder.')
    entry_norm = source.relative_to(work).as_posix()
    use_fast_png = fast_png_enabled() if fast_png is None else bool(fast_png)
    browser_mode = os.environ.get('AIGC_BROWSER_MODE', 'auto')
    encoder_req = os.environ.get('AIGC_VIDEO_ENCODER', 'auto')

    def reusable(path: Path) -> bool:
        if not current_render(
            work,
            payload,
            path,
            entry=entry_norm,
            fps=fps,
            caption_zone=caption_zone,
            fast_png=use_fast_png,
            ignore_media=ignore_media,
        ):
            return False
        try:
            report = json.loads(path.with_suffix('.render.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return False
        if browser_mode != 'auto' and report.get('browserMode') != browser_mode:
            return False
        if encoder_req != 'auto' and report.get('encoder') != ('libx264' if encoder_req == 'software' else encoder_req):
            return False
        if strict_duration and abs(float(report.get('authoredDuration') or 0.0) - duration) > .5 / fps:
            return False
        return True

    # Check cache BEFORE preparing vendor assets or launching Chrome.
    if not force and reusable(output):
        print(f'Reusing verified render: {output}', flush=True)
        return str(output)

    if not force and cache_dir is not None:
        hit = find_cached_clip(
            work,
            cache_dir,
            payload,
            entry=entry_norm,
            fps=fps,
            caption_zone=caption_zone,
            fast_png=use_fast_png,
            browser_mode=browser_mode,
            encoder_req=encoder_req,
            strict_duration=strict_duration,
        )
        if hit is not None:
            cached_mp4, cached_report = hit
            temporary = output.with_name(f'.{output.name}.{os.getpid()}.tmp')
            try:
                copy_file_cow(cached_mp4, temporary)
                os.replace(temporary, output)
            except Exception:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
                raise
            sidecar_report = dict(cached_report)
            sidecar_report.update(
                output=str(output),
                output_stamp=stamp(output),
                output_digest=cached_report.get('output_digest') or file_digest(output),
                cache_hit=True,
                cache_source='clip_cache',
            )
            _write_json_atomic(output.with_suffix('.render.json'), sidecar_report)
            if write_shared_reports:
                _write_json_atomic(work / 'render-report.json', sidecar_report)
            print(f'Reusing verified cached clip: {cached_mp4.name} -> {output.name}', flush=True)
            return str(output)

    if not force and write_shared_reports:
        for cached in [work / 'video.mp4', work / 'previews/preview.mp4']:
            if cached == output or not reusable(cached):
                continue
            report = json.loads(cached.with_suffix('.render.json').read_text(encoding='utf-8'))
            if strict_duration and abs(float(report.get('authoredDuration') or 0.0) - duration) > .5 / fps:
                continue
            temporary = output.with_name(f'.{output.name}.{os.getpid()}.tmp')
            try:
                copy_file_cow(cached, temporary)
                os.replace(temporary, output)
            except Exception:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
                raise
            report.update(
                output=str(output),
                output_stamp=stamp(output),
                output_digest=report.get('output_digest') or file_digest(output),
                cache_hit=True,
                cache_source='preview',
            )
            _write_json_atomic(output.with_suffix('.render.json'), report)
            _write_json_atomic(work / 'render-report.json', report)
            print(f'Reusing verified preview: {cached}', flush=True)
            return str(output)

    if prepare_vendor:
        prepare_assets(work)

    check_cancelled(cancel_event)
    conservative_revision = None
    # Compute conservative fallback signature only if needed (e.g. if browser reuse or dep capture were unavailable).
    use_combined_browser = reuse_browser_enabled()

    with tempfile.TemporaryDirectory(prefix='motion-frames-', dir=output.parent) as temporary:
        folder = Path(temporary)
        status_kwargs = {'suppress_status': True} if not write_shared_reports else {}

        if use_combined_browser:
            report = capture(
                work,
                payload,
                mode='check_and_render',
                fps=fps,
                destination=folder,
                caption_zone=caption_zone,
                entry=entry_norm,
                fast_png=use_fast_png,
                strict_duration=strict_duration,
                cancel_event=cancel_event,
                **status_kwargs,
            )
        else:
            checked = capture(
                work,
                payload,
                mode='check',
                fps=fps,
                caption_zone=caption_zone,
                entry=entry_norm,
                fast_png=use_fast_png,
                cancel_event=cancel_event,
                **status_kwargs,
            )
            if strict_duration and abs(checked['authoredDuration'] - duration) > .5 / fps:
                raise ValueError('Custom HTML duration does not match its scene.')
            report = capture(
                work,
                payload,
                mode='render',
                fps=fps,
                destination=folder,
                caption_zone=caption_zone,
                entry=entry_norm,
                fast_png=use_fast_png,
                cancel_event=cancel_event,
                **status_kwargs,
            )

        check_cancelled(cancel_event)
        candidate = folder / 'candidate.mp4'
        ffmpeg = _tool('ffmpeg')
        if selected_encoder and encoder_req in {'auto', selected_encoder}:
            encoder = selected_encoder
        else:
            encoder = select_encoder(ffmpeg, 'h264', width, height, sys.platform)

        inputs = [
            ffmpeg, '-nostdin', '-y', '-v', 'error', '-framerate', str(fps), '-i',
            str(folder / 'frame-%06d.png'), '-frames:v', str(report['frames']), '-an',
        ]

        def _encode_with(selected: str) -> None:
            res = run_cancellable(
                [*inputs, *encoder_args(selected, width, height), '-movflags', '+faststart', str(candidate)],
                timeout=max(120, duration * 30),
                cancel_event=cancel_event,
            )
            if res.returncode != 0:
                raise subprocess.CalledProcessError(res.returncode, res.args, output=res.stdout, stderr=res.stderr)

        t_enc0 = time.monotonic()
        try:
            _encode_with(encoder)
        except ExportCancelledError:
            raise
        except subprocess.CalledProcessError as error:
            check_cancelled(cancel_event)
            if encoder == 'libx264':
                raise RuntimeError('Video encoding failed: ' + (error.stderr or '')) from error
            print(f'{encoder} failed; falling back to libx264: {error.stderr}', flush=True)
            encoder = 'libx264'
            _encode_with(encoder)
        encode_ms = round((time.monotonic() - t_enc0) * 1000.0, 1)

        check_cancelled(cancel_event)
        t_ver0 = time.monotonic()
        verify_export(candidate, width, height, fps, report['frames'])
        verify_ms = round((time.monotonic() - t_ver0) * 1000.0, 1)

        deps = report.get('dependencies')
        dep_sig = None
        if isinstance(deps, dict) and deps.get('complete') is True:
            if not verify_served_dependencies_unchanged(work, deps, entry=entry_norm):
                raise RuntimeError('Composition sources changed during rendering; render again.')
            dep_sig = dependency_signature(
                work,
                payload,
                deps,
                entry=entry_norm,
                fps=fps,
                caption_zone=caption_zone,
                fast_png=use_fast_png,
            )
            if dep_sig is None:
                raise RuntimeError('Composition sources changed during rendering; render again.')
        else:
            conservative_revision = signature(work, payload, entry=entry_norm, fps=fps, output=output, ignore_media=ignore_media)

        verify_sources(payload)
        check_cancelled(cancel_event)

        output_digest = file_digest(candidate)
        candidate.replace(output)

        timings = dict(report.get('timings') or {})
        timings.update(
            encodeMs=encode_ms,
            verifyMs=verify_ms,
            wallMs=round((time.monotonic() - t_wall0) * 1000.0, 1),
        )
        report.update(
            entry=entry_norm,
            encoder=encoder,
            output=str(output),
            verified=True,
            fastPng=use_fast_png,
            cache_hit=False,
            cache_source=None,
            dependency_signature=dep_sig,
            input_signature=dep_sig or conservative_revision,
            output_digest=output_digest,
            output_stamp=stamp(output),
            timings=timings,
        )
        _write_json_atomic(output.with_suffix('.render.json'), report)
        if cache_dir is not None and dep_sig is not None:
            store_clip_cache(cache_dir, dep_sig, output, report)
        if write_shared_reports:
            _write_json_atomic(work / 'render-report.json', report)
            _write_json_atomic(
                work / 'render-status.json',
                {'phase': 'verified', 'completed': report['frames'], 'total': report['frames']},
            )
    return str(output)


def main(work=None):
    parser = argparse.ArgumentParser(description='Check, snapshot or export a local HTML motion clip.')
    parser.add_argument('command', choices=['capabilities', 'check', 'snapshot', 'preview', 'render'])
    parser.add_argument('--snapshots', action='store_true')
    parser.add_argument('--at', help='Comma-separated seconds')
    parser.add_argument('--frames', type=int, default=5)
    parser.add_argument('--fps', type=int)
    parser.add_argument('--output', default='video.mp4')
    parser.add_argument('--browser-mode', choices=['auto', 'hardware', 'software'], default='auto')
    parser.add_argument('--encoder', choices=['auto', 'software'], default='auto')
    parser.add_argument('--force', action='store_true')
    args = parser.parse_args()
    work = Path(work or Path.cwd())
    payload = json.loads((work / 'studio-payload.json').read_text(encoding='utf-8'))
    args.fps = int(payload.get('fps', 30)) if args.fps is None else args.fps
    os.environ['AIGC_BROWSER_MODE'] = args.browser_mode
    os.environ['AIGC_VIDEO_ENCODER'] = args.encoder
    if args.command == 'capabilities':
        from .capabilities import inspect_machine
        print(json.dumps(inspect_machine(work, payload, fps=args.fps), indent=2))
        return
    if args.command in {'preview', 'render'}:
        output = work / ('previews/preview.mp4' if args.command == 'preview' and args.output == 'video.mp4' else args.output)
        render_clip(work, payload, output, fps=args.fps, force=args.force)
    else:
        if args.frames < 1:
            parser.error('--frames must be positive')
        if args.fps < 1:
            parser.error('--fps must be positive')
        last_frame = max(0, math.ceil(float(payload['durationSeconds']) * args.fps - 1e-9) - 1) / args.fps
        times = list(map(float, args.at.split(','))) if args.at else [
            i * last_frame / max(1, args.frames - 1) for i in range(args.frames)]
        print(json.dumps(capture(work, payload, mode=args.command, fps=args.fps, times=times), indent=2))
