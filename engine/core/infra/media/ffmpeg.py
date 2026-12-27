"""FFmpeg-backed media operations, cancellation registry, shared progress reporting,
and content-addressed persistent BGM loudnorm cache.

This module owns command construction, cancellable process execution, media probing,
ffconcat escaping, and persistent BGM loudness caching so domain code can stay
focused on timeline decisions.
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from typing import Any, Dict, List, Optional, Sequence, TextIO

from core.shared import VideoProcessingError, logger

# Persistent BGM cache limits (strictly separated from per-job temporary files).
_BGM_CACHE_MAX_FILES = 32
_BGM_CACHE_MAX_BYTES = 512 * 1024 * 1024  # 512 MB
_BGM_CACHE_ACTIVE_GRACE_SECONDS = 30.0
_BGM_CACHE_FILE_PATTERN = re.compile(r"^bgm_[0-9a-f]{24}\.wav$")

_registry_lock = threading.RLock()
_active_cancel_events: set[threading.Event] = set()
_active_subprocesses: set[subprocess.Popen] = set()
_active_temp_files: set[Path] = set()
_active_bgm_cache_refs: Dict[Path, int] = {}


class ExportCancelledError(VideoProcessingError):
    """Raised when an active video/audio composition is explicitly cancelled."""


class HardwareEncodeError(VideoProcessingError):
    """Raised when a hardware FFmpeg encoder itself fails (eligible for libx264 fallback)."""


def ffmpeg_executable() -> str:
    """Resolve the FFmpeg binary path."""
    return os.environ.get("AIGC_FFMPEG_PATH") or shutil.which("ffmpeg") or ""


def ffprobe_executable() -> str:
    """Resolve the FFprobe binary path."""
    return os.environ.get("AIGC_FFPROBE_PATH") or shutil.which("ffprobe") or ""


def format_ffconcat_path(path: str | os.PathLike[str], *, resolve: bool = False) -> str:
    """Format a filesystem path safely for an FFmpeg ``ffconcat`` ``file '...'`` directive.

    FFmpeg concat demuxer single-quoted strings require escaping embedded single
    quotes as ``'\\''``. Using POSIX slashes also works cleanly on Windows builds.
    """
    p = Path(path).resolve() if resolve else Path(path)
    raw = p.as_posix()
    escaped = raw.replace("'", r"'\''")
    return f"'{escaped}'"


def parse_ffmpeg_progress_seconds(line: str) -> Optional[float]:
    """Parse completed output seconds from an FFmpeg ``-progress pipe:1`` key=value line."""
    key, separator, value = line.strip().partition("=")
    if not separator:
        return None
    try:
        if key in {"out_time_us", "out_time_ms"}:
            return float(value) / 1_000_000.0
        if key == "out_time":
            hours, minutes, seconds = value.split(":", 2)
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except (TypeError, ValueError):
        return None
    return None


def _format_clock(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


class CliProgressBar:
    """Shared single-line CLI progress bar driven by FFmpeg ``-progress pipe:1``."""

    def __init__(
        self,
        total_seconds: float,
        *,
        label: str = "导出视频",
        stream: Optional[TextIO] = None,
        width: int = 28,
        show_clock: bool = True,
    ) -> None:
        self.total_seconds = max(0.001, float(total_seconds))
        self.label = label
        self.stream = stream or sys.stdout
        self.width = max(10, int(width))
        self.show_clock = show_clock
        self._last_percent = -1
        self._wrote = False
        self.update(0.0)

    def feed_line(self, line: str) -> None:
        completed = parse_ffmpeg_progress_seconds(line)
        if completed is not None:
            self.update(completed)

    def update(self, completed_seconds: float) -> None:
        completed = max(0.0, min(float(completed_seconds), self.total_seconds))
        ratio = completed / self.total_seconds
        percent = min(100, int(ratio * 100))
        if percent == self._last_percent:
            return
        self._last_percent = percent
        filled = min(self.width, int(round(ratio * self.width)))
        bar = "█" * filled + "·" * (self.width - filled)
        suffix = f" {_format_clock(completed)}/{_format_clock(self.total_seconds)}" if self.show_clock else ""
        self.stream.write(f"\r🎞️ {self.label} [{bar}] {percent:3d}%{suffix}")
        self.stream.flush()
        self._wrote = True

    def finish(self) -> None:
        self.update(self.total_seconds)
        if self._wrote:
            self.stream.write("\n")
            self.stream.flush()

    def abort(self) -> None:
        if self._wrote:
            self.stream.write("\n")
            self.stream.flush()


def get_bgm_cache_dir() -> Path:
    """Return the dedicated persistent cache directory for loudnorm-processed BGM files.

    Strictly separated from project folders and per-job temporary files so job
    cleanup logic never deletes cached loudness results.
    """
    override = os.environ.get("GRIST_BGM_CACHE_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches" / "Grist"
    elif os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        base = Path(local) / "Grist" / "Cache"
    else:
        xdg = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
        base = Path(xdg) / "grist"
    return (base / "bgm_loudnorm").resolve()


def is_persistent_cache_path(path: str | os.PathLike[str] | None) -> bool:
    """Return True if *path* lives inside the persistent BGM cache directory."""
    if not path:
        return False
    try:
        candidate = Path(path).resolve()
        cache_dir = get_bgm_cache_dir()
        return candidate == cache_dir or candidate.is_relative_to(cache_dir)
    except (OSError, ValueError):
        return False


def register_temp_file(path: str | os.PathLike[str]) -> None:
    """Track an active per-job temporary file for cleanup on cancellation.

    Persistent BGM cache files are deliberately refused here.
    """
    if not path or is_persistent_cache_path(path):
        return
    with _registry_lock:
        _active_temp_files.add(Path(path))


def unregister_temp_file(path: str | os.PathLike[str]) -> None:
    if not path:
        return
    with _registry_lock:
        _active_temp_files.discard(Path(path))


def register_subprocess(proc: subprocess.Popen) -> None:
    with _registry_lock:
        _active_subprocesses.add(proc)


def unregister_subprocess(proc: subprocess.Popen) -> None:
    with _registry_lock:
        _active_subprocesses.discard(proc)


@contextmanager
def active_cancellation_context(cancel_event: Optional[threading.Event] = None):
    """Register a cancellation event with the process-wide desktop signal hook."""
    event = cancel_event if cancel_event is not None else threading.Event()
    with _registry_lock:
        _active_cancel_events.add(event)
    try:
        yield event
    finally:
        with _registry_lock:
            _active_cancel_events.discard(event)


def terminate_process(proc: subprocess.Popen, grace_seconds: float = 1.5) -> None:
    if proc.poll() is not None:
        return
    with suppress(OSError):
        proc.terminate()
    deadline = time.monotonic() + grace_seconds
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.03)
    if proc.poll() is None:
        with suppress(OSError):
            proc.kill()
        with suppress(Exception):
            proc.wait(timeout=2.0)


def cancel_active_media_operations() -> None:
    """Cancel all active FFmpeg/media jobs in this process and remove in-flight temp files.

    Called by desktop signal handlers (SIGTERM) so active loudnorm/atempo/encode/3:4
    subprocesses stop immediately without triggering software fallback or touching
    persistent BGM cache files.
    """
    with _registry_lock:
        events = list(_active_cancel_events)
        procs = list(_active_subprocesses)
        temps = list(_active_temp_files)

    for ev in events:
        ev.set()

    for proc in procs:
        terminate_process(proc, grace_seconds=0.8)

    for temp_path in temps:
        if not is_persistent_cache_path(temp_path):
            with suppress(OSError):
                temp_path.unlink(missing_ok=True)


def check_cancelled(cancel_event: Optional[threading.Event]) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise ExportCancelledError("视频合成已取消")


def is_signal_exit(returncode: int, cancel_event: Optional[threading.Event] = None) -> bool:
    """Return True if *returncode* indicates explicit cancellation or OS termination signal."""
    if cancel_event is not None and cancel_event.is_set():
        return True
    if returncode < 0:
        return True
    if returncode in (130, 143):
        return True
    return False


def run_cancellable_subprocess(
    command: Sequence[str],
    *,
    cancel_event: Optional[threading.Event] = None,
    timeout: Optional[float] = None,
    capture_stderr: bool = False,
    capture_stdout: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess:
    """Run a child process using TemporaryFile sinks (avoiding 64KB PIPE deadlocks)
    while polling *cancel_event* every 50ms for responsive cancellation.
    """
    check_cancelled(cancel_event)
    stdout_f = tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") if capture_stdout else None
    stderr_f = tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") if capture_stderr else None
    proc: Optional[subprocess.Popen] = None
    try:
        proc = subprocess.Popen(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=stdout_f if stdout_f is not None else subprocess.DEVNULL,
            stderr=stderr_f if stderr_f is not None else subprocess.DEVNULL,
        )
        register_subprocess(proc)
        deadline = (time.monotonic() + timeout) if timeout is not None else None
        while True:
            rc = proc.poll()
            if rc is not None:
                break
            if cancel_event is not None and cancel_event.is_set():
                terminate_process(proc)
                raise ExportCancelledError("视频合成已取消")
            if deadline is not None and time.monotonic() >= deadline:
                terminate_process(proc)
                raise subprocess.TimeoutExpired(command, timeout)
            time.sleep(0.05)

        out_text = ""
        err_text = ""
        if stdout_f is not None:
            stdout_f.seek(0)
            out_text = stdout_f.read()
        if stderr_f is not None:
            stderr_f.seek(0)
            err_text = stderr_f.read()

        if is_signal_exit(rc, cancel_event):
            raise ExportCancelledError("视频合成已取消")
        if check and rc != 0:
            raise subprocess.CalledProcessError(rc, command, output=out_text, stderr=err_text)
        return subprocess.CompletedProcess(list(command), rc, out_text, err_text)
    finally:
        if proc is not None:
            unregister_subprocess(proc)
            if proc.poll() is None:
                terminate_process(proc)
        if stdout_f is not None:
            with suppress(Exception):
                stdout_f.close()
        if stderr_f is not None:
            with suppress(Exception):
                stderr_f.close()


def probe_audio_duration(path: str | os.PathLike[str]) -> float:
    """Read exact audio duration in seconds (fast wave path for WAV, ffprobe fallback)."""
    file_path = Path(path)
    if file_path.suffix.lower() == ".wav":
        with suppress(Exception):
            with wave.open(str(file_path), "rb") as wf:
                rate = wf.getframerate()
                if rate > 0:
                    return wf.getnframes() / float(rate)

    ffprobe = ffprobe_executable()
    if not ffprobe:
        raise VideoProcessingError(f"未找到 FFprobe，无法读取音频时长: {file_path}")

    res = run_cancellable_subprocess(
        [ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type,duration", "-of", "json", str(file_path)],
        capture_stdout=True,
        capture_stderr=True,
        timeout=30,
    )
    payload = json.loads(res.stdout or "{}")
    raw = (payload.get("format") or {}).get("duration")
    if raw is None:
        for stream in payload.get("streams") or []:
            if stream.get("codec_type") == "audio" and stream.get("duration") is not None:
                raw = stream["duration"]
                break
    if raw is None:
        raise VideoProcessingError(f"无法读取音频时长: {file_path}")
    return float(raw)


def probe_media_info(path: str | os.PathLike[str], *, count_packets: bool = False) -> Dict[str, Any]:
    """Probe video/audio stream metadata (dimensions, packets, durations, color space)."""
    ffprobe = ffprobe_executable()
    if not ffprobe:
        raise VideoProcessingError(f"未找到 FFprobe，无法检测媒体信息: {path}")

    cmd = [ffprobe, "-v", "error"]
    if count_packets:
        cmd.append("-count_packets")
    cmd += ["-show_streams", "-show_format", "-of", "json", str(path)]
    res = run_cancellable_subprocess(cmd, capture_stdout=True, capture_stderr=True, timeout=60)
    data = json.loads(res.stdout or "{}")
    streams = data.get("streams") or []
    videos = [s for s in streams if s.get("codec_type") == "video"]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    fmt = data.get("format") or {}
    v = videos[0] if videos else {}
    a = audios[0] if audios else {}

    fmt_dur = float(fmt["duration"]) if fmt.get("duration") is not None else 0.0
    v_dur = float(v["duration"]) if v.get("duration") is not None else fmt_dur
    a_dur = float(a["duration"]) if a.get("duration") is not None else (fmt_dur if a else 0.0)
    raw_fps = str(v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1")
    fps = 0.0
    if "/" in raw_fps:
        num, den = raw_fps.split("/", 1)
        with suppress(ValueError, ZeroDivisionError):
            fps = float(num) / float(den)

    return {
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "codec_name": v.get("codec_name"),
        "pix_fmt": v.get("pix_fmt"),
        "color_space": v.get("color_space"),
        "color_primaries": v.get("color_primaries"),
        "color_transfer": v.get("color_transfer"),
        "video_packets": int(v.get("nb_read_packets") or 0),
        "video_duration": v_dur,
        "audio_duration": a_dur,
        "format_duration": fmt_dur,
        "fps": fps,
        "has_video": bool(videos),
        "has_audio": bool(audios),
        "audio_codec": a.get("codec_name"),
    }


def build_atempo_filter_chain(speed_factor: float) -> str:
    """Build an FFmpeg atempo filter chain for any positive speed factor."""
    if abs(speed_factor - 1.0) <= 1e-3:
        return ""

    factors: List[float] = []
    remaining = speed_factor

    while remaining > 2.0:
        factors.append(2.0)
        remaining /= 2.0

    while remaining < 0.5:
        factors.append(0.5)
        remaining /= 0.5

    factors.append(remaining)

    normalized = [f for f in factors if abs(f - 1.0) > 1e-6]
    if not normalized:
        return ""

    filter_parts = []
    for factor in normalized:
        factor = min(max(factor, 0.5), 2.0)
        filter_parts.append(f"atempo={factor:.6f}".rstrip("0").rstrip("."))

    return ",".join(filter_parts)


def adjust_audio_speed(
    audio_path: str,
    speed_factor: float,
    temp_audio_paths: Optional[List[str]] = None,
    *,
    cancel_event: Optional[threading.Event] = None,
) -> str:
    """Use FFmpeg to change audio speed while preserving pitch (cancellable)."""
    check_cancelled(cancel_event)

    if not audio_path or not os.path.exists(audio_path):
        raise VideoProcessingError(f"口播音频不存在: {audio_path}")

    if speed_factor <= 0:
        raise VideoProcessingError("口播变速系数必须大于0")

    if abs(speed_factor - 1.0) <= 1e-3:
        return audio_path

    ffmpeg_path = ffmpeg_executable()
    if not ffmpeg_path:
        raise VideoProcessingError("未找到FFmpeg，无法执行口播变速。请将变速系数设为1.0后重试。")

    filter_chain = build_atempo_filter_chain(speed_factor)
    if not filter_chain:
        return audio_path

    fd, temp_output = tempfile.mkstemp(suffix=".wav", prefix="narration_speed_")
    os.close(fd)
    register_temp_file(temp_output)

    command = [
        ffmpeg_path,
        "-y",
        "-hide_banner",
        "-loglevel", "error",
        "-i", audio_path,
        "-vn",
        "-filter:a", filter_chain,
        temp_output,
    ]

    try:
        run_cancellable_subprocess(command, cancel_event=cancel_event, check=True)
        unregister_temp_file(temp_output)
        if temp_audio_paths is not None:
            temp_audio_paths.append(temp_output)
        return temp_output
    except ExportCancelledError:
        unregister_temp_file(temp_output)
        with suppress(Exception):
            os.remove(temp_output)
        raise
    except subprocess.CalledProcessError as exc:
        unregister_temp_file(temp_output)
        with suppress(Exception):
            os.remove(temp_output)
        raise VideoProcessingError("口播变速处理失败，请将变速系数设为1.0后重试。") from exc


def _file_content_sha256(path: Path) -> Optional[str]:
    """Stream-hash file contents (1MB chunks) to prevent cross-project filename collisions."""
    try:
        hasher = hashlib.sha256()
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
        return hasher.hexdigest()
    except OSError:
        return None


def _bgm_cache_key(bgm_audio_path: str, target_loudness: float, loudness_range: float) -> Optional[str]:
    content_hash = _file_content_sha256(Path(bgm_audio_path))
    if not content_hash:
        return None
    payload = json.dumps(
        {
            "v": 2,
            "content_sha256": content_hash,
            "target_lufs": round(float(target_loudness), 3),
            "lra": round(float(loudness_range), 3),
            "tp": -2.0,
        },
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:24]


@contextmanager
def hold_bgm_cache_file(path: str | os.PathLike[str] | None):
    """Pin an in-use persistent BGM cache file so concurrent pruning will not evict it."""
    if not path or not is_persistent_cache_path(path):
        yield
        return
    resolved = Path(path).resolve()
    with _registry_lock:
        _active_bgm_cache_refs[resolved] = _active_bgm_cache_refs.get(resolved, 0) + 1
    try:
        yield
    finally:
        with _registry_lock:
            count = _active_bgm_cache_refs.get(resolved, 0) - 1
            if count <= 0:
                _active_bgm_cache_refs.pop(resolved, None)
            else:
                _active_bgm_cache_refs[resolved] = count


def composition_lock_path(
    output_path: str | os.PathLike[str],
    project_root: Optional[str] = None,
) -> Path:
    """Backward-compatible re-export from ``core.infra.media.delivery``."""
    from core.infra.media.delivery import composition_lock_path as _lock_path
    return _lock_path(output_path, project_root)


def project_delivery_lock(
    lock_path: str | os.PathLike[str],
    *,
    cancel_event: Optional[threading.Event] = None,
    poll_interval: float = 0.05,
):
    """Backward-compatible re-export from ``core.infra.media.delivery``."""
    from core.infra.media.delivery import project_delivery_lock as _lock
    return _lock(lock_path, cancel_event=cancel_event, poll_interval=poll_interval)


def _prune_bgm_cache(
    cache_dir: Path,
    keep_path: Optional[Path] = None,
    *,
    active_grace_seconds: float = _BGM_CACHE_ACTIVE_GRACE_SECONDS,
) -> None:
    """True-LRU pruning strictly restricted to managed ``bgm_<24hex>.wav`` files.

    Never deletes unmanaged user WAV files, symlinks, *keep_path*, files pinned by
    active jobs in this process, or freshly touched files within *active_grace_seconds*
    (protecting concurrent worker processes reading recently materialized cache files).
    """
    try:
        keep_resolved = keep_path.resolve() if keep_path is not None else None
        with _registry_lock:
            pinned = set(_active_bgm_cache_refs.keys())
        if keep_resolved is not None:
            pinned.add(keep_resolved)

        now_sec = time.time()
        grace = max(0.0, float(active_grace_seconds))
        protected_entries: List[tuple[int, int, Path]] = []
        evictable_entries: List[tuple[int, int, Path]] = []

        for item in cache_dir.iterdir():
            if item.is_symlink():
                continue
            if not _BGM_CACHE_FILE_PATTERN.fullmatch(item.name):
                continue
            try:
                st = item.stat()
            except OSError:
                continue
            if not item.is_file():
                continue
            resolved = item.resolve()
            row = (st.st_mtime_ns, st.st_size, item)
            if resolved in pinned or (grace > 0.0 and (now_sec - st.st_mtime) < grace):
                protected_entries.append(row)
            else:
                evictable_entries.append(row)

        # Newest first: keep protected files plus the most recently used entries
        # that fit within both file-count and byte-size budgets; evict oldest overflow.
        evictable_entries.sort(key=lambda r: r[0], reverse=True)
        kept_count = len(protected_entries)
        kept_bytes = sum(r[1] for r in protected_entries)

        for _, size, item in evictable_entries:
            if kept_count < _BGM_CACHE_MAX_FILES and (kept_bytes + size) <= _BGM_CACHE_MAX_BYTES:
                kept_count += 1
                kept_bytes += size
                continue
            with suppress(OSError):
                item.unlink(missing_ok=True)
    except OSError:
        pass


def normalize_loudness(
    bgm_audio_path: str,
    project_root: str,
    *,
    target_loudness: float,
    loudness_range: float,
    enabled: bool,
    cancel_event: Optional[threading.Event] = None,
    use_cache: bool = True,
) -> str:
    """Normalize BGM loudness with FFmpeg loudnorm + content-addressed persistent cache.

    The persistent cache lives outside *project_root* and per-job temporary paths
    (see ``get_bgm_cache_dir`` / ``is_persistent_cache_path``), so job temp cleanup
    will never delete cached loudness results.
    """
    check_cancelled(cancel_event)

    if not enabled:
        return bgm_audio_path

    ffmpeg_path = ffmpeg_executable()
    if not ffmpeg_path:
        logger.warning("未找到FFmpeg，跳过BGM响度标准化")
        return bgm_audio_path

    if target_loudness > 0:
        target_loudness = -target_loudness

    cache_target: Optional[Path] = None
    tmp_output: Optional[Path] = None

    if use_cache:
        cache_key = _bgm_cache_key(bgm_audio_path, target_loudness, loudness_range)
        if cache_key:
            cache_dir = get_bgm_cache_dir()
            with suppress(OSError):
                cache_dir.mkdir(parents=True, exist_ok=True)
                candidate = cache_dir / f"bgm_{cache_key}.wav"
                if candidate.is_file() and candidate.stat().st_size > 1024:
                    with suppress(OSError):
                        os.utime(candidate, None)
                    print(f"🎵 命中 BGM 响度标准化缓存: {candidate.name}")
                    return str(candidate)
                cache_target = candidate

    try:
        print(f"🎵 开始BGM响度标准化（目标: {target_loudness} LUFS，范围: {loudness_range} LU）")

        if cache_target is not None:
            tmp_output = cache_target.with_name(f".{cache_target.stem}.{os.getpid()}.{threading.get_ident()}.tmp.wav")
        else:
            os.makedirs(project_root, exist_ok=True)
            tmp_output = Path(project_root) / "bgm_normalized.wav"
        register_temp_file(tmp_output)

        print("🎵 步骤1/2: 分析BGM响度参数...")
        analysis_command = [
            ffmpeg_path,
            "-hide_banner",
            "-i", bgm_audio_path,
            "-af", f"loudnorm=I={target_loudness}:TP=-2.0:LRA={loudness_range}:print_format=json",
            "-f", "null",
            "-",
        ]

        result = run_cancellable_subprocess(
            analysis_command,
            cancel_event=cancel_event,
            timeout=60,
            capture_stderr=True,
            check=False,
        )

        stderr_output = result.stderr or ""
        json_match = re.search(r'\{[^{}]*"input_i"[^{}]*\}', stderr_output, re.DOTALL)

        if not json_match:
            logger.warning("无法解析loudnorm分析结果，使用单步标准化")
            normalize_command = [
                ffmpeg_path,
                "-y",
                "-hide_banner",
                "-loglevel", "error",
                "-i", bgm_audio_path,
                "-af", f"loudnorm=I={target_loudness}:TP=-2.0:LRA={loudness_range}",
                str(tmp_output),
            ]
            run_cancellable_subprocess(normalize_command, cancel_event=cancel_event, timeout=120, check=True)
            print("🎵 BGM响度标准化完成（单步模式）")
        else:
            loudness_data = json.loads(json_match.group(0))
            input_i = loudness_data.get("input_i")
            input_tp = loudness_data.get("input_tp")
            input_lra = loudness_data.get("input_lra")
            input_thresh = loudness_data.get("input_thresh")

            print(f"🎵 原始响度: {input_i} LUFS, 峰值: {input_tp} dB, 范围: {input_lra} LU")
            print("🎵 步骤2/2: 应用响度标准化...")

            normalize_command = [
                ffmpeg_path,
                "-y",
                "-hide_banner",
                "-loglevel", "error",
                "-i", bgm_audio_path,
                "-af", (
                    f"loudnorm=I={target_loudness}:TP=-2.0:LRA={loudness_range}:"
                    f"measured_I={input_i}:measured_TP={input_tp}:"
                    f"measured_LRA={input_lra}:measured_thresh={input_thresh}:"
                    f"linear=true:print_format=summary"
                ),
                str(tmp_output),
            ]
            run_cancellable_subprocess(normalize_command, cancel_event=cancel_event, timeout=120, check=True)

        if cache_target is not None:
            os.replace(tmp_output, cache_target)
            unregister_temp_file(tmp_output)
            tmp_output = None
            _prune_bgm_cache(cache_target.parent, keep_path=cache_target)
            print(f"🎵 BGM响度标准化完成并写入缓存: {cache_target.name}")
            return str(cache_target)

        unregister_temp_file(tmp_output)
        result_path = str(tmp_output)
        tmp_output = None
        print(f"🎵 BGM响度标准化完成！标准化文件: {Path(result_path).name}")
        return result_path

    except ExportCancelledError:
        raise
    except subprocess.TimeoutExpired:
        logger.warning("BGM响度标准化超时，使用原始音频")
        return bgm_audio_path
    except subprocess.CalledProcessError as exc:
        logger.warning(f"BGM响度标准化失败: {exc}，使用原始音频")
        return bgm_audio_path
    except Exception as exc:
        logger.warning(f"BGM响度标准化异常: {exc}，使用原始音频")
        return bgm_audio_path
    finally:
        if tmp_output is not None:
            unregister_temp_file(tmp_output)
            with suppress(OSError):
                tmp_output.unlink(missing_ok=True)
