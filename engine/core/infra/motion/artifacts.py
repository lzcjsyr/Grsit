"""Tie rendered artifacts to exact content hashes and per-clip asset dependencies."""
from __future__ import annotations

from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

from .runtime import browser_path, copy_file_cow

CACHE_SCHEMA_VERSION = 2
MAX_CLIP_CACHE_ENTRIES = 200
GENERATED = {'snapshots', 'previews', 'build', 'vendor', '__pycache__', 'alignment'}
# Rendered or mixed media. A folder where several renders run side by side leaves them out of its sources.
MEDIA = {'.mp4', '.mov', '.webm', '.mkv', '.m4v', '.wav', '.mp3', '.m4a', '.aac', '.flac'}

_HEX64 = re.compile(r'^[0-9a-f]{64}$')
_CACHE_KEY_FILE = re.compile(r'^[0-9a-f]{24}\.render\.json$')
_MANAGED_CACHE_FILE = re.compile(r'^[0-9a-f]{24}\.(?:mp4|render\.json)$')
_RUNTIME_FILES = ('renderer.py', 'capture.cjs', 'browser.cjs', 'browser_assets.cjs', 'encoding.py')


def stamp(path: str | os.PathLike[str]) -> str | None:
    p = Path(path)
    return f'{p.stat().st_size}:{p.stat().st_mtime_ns}' if p.is_file() else None


def file_digest(path: str | os.PathLike[str]) -> str:
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _safe_browser_stamp() -> str | None:
    try:
        return stamp(browser_path())
    except (RuntimeError, OSError):
        return None


def runtime_digests() -> list[tuple[str, str | None]]:
    here = Path(__file__).resolve().parent
    items: list[tuple[str, str | None]] = []
    for name in _RUNTIME_FILES:
        target = here / name
        items.append((name, file_digest(target) if target.is_file() else None))
    items.append(('browser', _safe_browser_stamp()))
    return items


def _safe_rel_path(work_root: Path, raw: Any) -> tuple[str, Path] | None:
    if not isinstance(raw, str) or not raw or raw.startswith('/') or '\\' in raw:
        return None
    parts = Path(raw).parts
    if not parts or any(part in {'', '.', '..'} for part in parts):
        return None
    try:
        resolved = (work_root / raw).resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(work_root):
        return None
    return resolved.relative_to(work_root).as_posix(), resolved


def signature(
    work: str | os.PathLike[str],
    payload: dict[str, Any],
    *,
    entry: str = 'index.html',
    fps: int = 30,
    output: str | os.PathLike[str] | None = None,
    ignore_media: bool = False,
) -> str:
    """Conservative whole-folder content signature (SHA-256).

    Used when no verified per-clip dependency manifest is available and preserved
    for standalone callers and backward compatibility.
    """
    work_root = Path(work).resolve()
    output_path = Path(output).resolve() if output else work_root / 'video.mp4'
    sources: list[tuple[str, str]] = []
    for file in sorted(work_root.rglob('*')):
        relative = file.relative_to(work_root)
        if any(p in GENERATED or p.startswith('.') or p.startswith('motion-frames-') for p in relative.parts):
            continue
        if not file.is_file():
            continue
        if file.resolve() == output_path:
            continue
        if file.suffix in {'.log', '.py', '.jsonl'} or file.name.endswith(('-report.json', '.render.json', '.task.json')):
            continue
        if file.name in {'video.mp4', 'preview.mp4', 'capabilities.json', 'render-status.json', 'poster.jpg'}:
            continue
        if ignore_media and file.suffix.lower() in MEDIA:
            continue
        try:
            sources.append((relative.as_posix(), file_digest(file)))
        except OSError:
            continue
    return hashlib.sha256(
        json.dumps([CACHE_SCHEMA_VERSION, payload, entry, int(fps), sources, runtime_digests()], sort_keys=True).encode()
    ).hexdigest()


def extract_dependency_paths(
    work: str | os.PathLike[str],
    dependencies: Any,
    *,
    entry: str,
) -> tuple[list[tuple[str, str | None]], list[str]] | None:
    """Validate a recorded dependency manifest from a complete render run."""
    if not isinstance(dependencies, dict) or dependencies.get('complete') is not True:
        return None
    raw_files = dependencies.get('files')
    raw_missing = dependencies.get('missing', [])
    if not isinstance(raw_files, list) or not raw_files or not isinstance(raw_missing, list):
        return None

    work_root = Path(work).resolve()
    entry_pair = _safe_rel_path(work_root, entry)
    if entry_pair is None:
        return None
    entry_norm = entry_pair[0]

    file_map: dict[str, str | None] = {}
    for item in raw_files:
        if isinstance(item, dict):
            raw_path = item.get('path')
            recorded_hash = item.get('sha256')
        elif isinstance(item, str):
            raw_path = item
            recorded_hash = None
        else:
            return None
        pair = _safe_rel_path(work_root, raw_path)
        if pair is None:
            return None
        rel, _ = pair
        if recorded_hash is not None and (not isinstance(recorded_hash, str) or not _HEX64.match(recorded_hash)):
            return None
        file_map[rel] = recorded_hash

    if entry_norm not in file_map:
        return None

    missing_set: set[str] = set()
    for raw_path in raw_missing:
        pair = _safe_rel_path(work_root, raw_path)
        if pair is None:
            return None
        missing_set.add(pair[0])

    return sorted(file_map.items()), sorted(missing_set)


def verify_served_dependencies_unchanged(
    work: str | os.PathLike[str],
    dependencies: Any,
    *,
    entry: str,
) -> bool:
    """Verify every asset served to Chromium during render still has identical on-disk bytes."""
    parsed = extract_dependency_paths(work, dependencies, entry=entry)
    if parsed is None:
        return False
    files, missing = parsed
    work_root = Path(work).resolve()
    for rel, served_hash in files:
        if not served_hash:
            return False
        target = (work_root / rel).resolve()
        if not target.is_relative_to(work_root) or not target.is_file():
            return False
        try:
            if file_digest(target) != served_hash:
                return False
        except OSError:
            return False
    for rel in missing:
        target = (work_root / rel).resolve()
        if not target.is_relative_to(work_root) or target.exists():
            return False
    return True


def dependency_signature(
    work: str | os.PathLike[str],
    payload: dict[str, Any],
    dependencies: Any,
    *,
    entry: str = 'index.html',
    fps: int = 30,
    caption_zone: bool = True,
    fast_png: bool = True,
) -> str | None:
    """Compute a per-clip SHA-256 signature strictly from its verified runtime dependencies.

    Returns None whenever dependencies are incomplete, missing, escaped outside work, or a
    previously absent probed path now exists — forcing a safe re-render.
    """
    parsed = extract_dependency_paths(work, dependencies, entry=entry)
    if parsed is None:
        return None
    files, missing = parsed
    work_root = Path(work).resolve()
    entry_pair = _safe_rel_path(work_root, entry)
    if entry_pair is None:
        return None
    entry_norm = entry_pair[0]

    current_files: list[tuple[str, str]] = []
    for rel, _ in files:
        target = (work_root / rel).resolve()
        if not target.is_relative_to(work_root) or not target.is_file():
            return None
        try:
            current_files.append((rel, file_digest(target)))
        except OSError:
            return None

    for rel in missing:
        target = (work_root / rel).resolve()
        if not target.is_relative_to(work_root) or target.exists():
            return None

    canonical = {
        'schema': CACHE_SCHEMA_VERSION,
        'entry': entry_norm,
        'fps': int(fps),
        'caption_zone': bool(caption_zone),
        'fast_png': bool(fast_png),
        'payload': payload,
        'files': current_files,
        'missing': missing,
        'runtime': runtime_digests(),
    }
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _output_matches_report(output: Path, report: dict[str, Any]) -> bool:
    if not output.is_file():
        return False
    recorded_digest = report.get('output_digest')
    if isinstance(recorded_digest, str) and _HEX64.match(recorded_digest):
        try:
            return file_digest(output) == recorded_digest
        except OSError:
            return False
    return report.get('output_stamp') == stamp(output)


def current_render(
    work: str | os.PathLike[str],
    payload: dict[str, Any],
    output: str | os.PathLike[str],
    *,
    entry: str = 'index.html',
    fps: int = 30,
    caption_zone: bool = True,
    fast_png: bool | None = None,
    ignore_media: bool = False,
) -> bool:
    """Return True iff *output* is verified, uncorrupted, and matches current inputs."""
    output_path = Path(output)
    try:
        report = json.loads(output_path.with_suffix('.render.json').read_text(encoding='utf-8'))
        if not isinstance(report, dict) or not report.get('verified'):
            return False
        if not _output_matches_report(output_path, report):
            return False

        effective_fast_png = bool(report.get('fastPng', True)) if fast_png is None else bool(fast_png)
        if fast_png is not None and bool(report.get('fastPng', False)) != effective_fast_png:
            return False

        dep_sig = report.get('dependency_signature')
        deps = report.get('dependencies')
        if isinstance(dep_sig, str) and _HEX64.match(dep_sig) and deps is not None:
            computed = dependency_signature(
                work,
                payload,
                deps,
                entry=entry,
                fps=fps,
                caption_zone=caption_zone,
                fast_png=effective_fast_png,
            )
            return computed is not None and computed == dep_sig

        # Conservative whole-folder fallback when a legacy report lacks dependency tracking.
        return report.get('input_signature') == signature(
            work, payload, entry=entry, fps=fps, output=output_path, ignore_media=ignore_media
        )
    except (OSError, ValueError, TypeError):
        return False


def current(
    work: str | os.PathLike[str],
    payload: dict[str, Any],
    output: str | os.PathLike[str],
    *,
    entry: str = 'index.html',
    fps: int = 30,
    ignore_media: bool = False,
) -> bool:
    """Backward-compatible wrapper around current_render()."""
    return current_render(
        work,
        payload,
        output,
        entry=entry,
        fps=fps,
        fast_png=None,
        ignore_media=ignore_media,
    )


def clip_cache_dir(work: str | os.PathLike[str]) -> Path:
    return Path(work).resolve() / 'build' / '.clip_cache'


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, path)
    except Exception:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _prune_clip_cache(cache_dir: Path, keep_key: str | None = None) -> None:
    if not cache_dir.is_dir():
        return
    entries: list[tuple[int, str]] = []
    for item in cache_dir.iterdir():
        if item.is_symlink() or not item.is_file():
            continue
        if _CACHE_KEY_FILE.match(item.name):
            key = item.name[:24]
            try:
                entries.append((item.stat().st_mtime_ns, key))
            except OSError:
                continue
    if len(entries) <= MAX_CLIP_CACHE_ENTRIES:
        return
    entries.sort(key=lambda row: row[0])
    overflow = len(entries) - MAX_CLIP_CACHE_ENTRIES
    removed = 0
    for _, key in entries:
        if removed >= overflow:
            break
        if key == keep_key:
            continue
        for suffix in ('.render.json', '.mp4'):
            target = cache_dir / f'{key}{suffix}'
            if _MANAGED_CACHE_FILE.match(target.name) and not target.is_symlink():
                with suppress(OSError):
                    target.unlink(missing_ok=True)
        removed += 1


def store_clip_cache(
    cache_dir: str | os.PathLike[str],
    dep_sig: str,
    video_path: str | os.PathLike[str],
    report: dict[str, Any],
) -> None:
    """Atomically store a verified clip in the content-addressed cache using CoW copy."""
    if not isinstance(dep_sig, str) or not _HEX64.match(dep_sig):
        return
    src = Path(video_path)
    if not src.is_file() or not report.get('verified'):
        return
    key = dep_sig[:24]
    root = Path(cache_dir)
    root.mkdir(parents=True, exist_ok=True)
    dst_mp4 = root / f'{key}.mp4'
    dst_json = root / f'{key}.render.json'

    digest = report.get('output_digest')
    if not (isinstance(digest, str) and _HEX64.match(digest)):
        try:
            digest = file_digest(src)
        except OSError:
            return

    if dst_mp4.is_file() and dst_json.is_file():
        try:
            if file_digest(dst_mp4) == digest:
                os.utime(dst_json, None)
                return
        except OSError:
            pass

    tmp_mp4 = root / f'.{key}.{os.getpid()}.tmp.mp4'
    try:
        copy_file_cow(src, tmp_mp4)
        os.replace(tmp_mp4, dst_mp4)
        cached_report = dict(report)
        cached_report.update(
            output=str(dst_mp4),
            output_digest=digest,
            output_stamp=stamp(dst_mp4),
        )
        _write_json_atomic(dst_json, cached_report)
    except OSError:
        with suppress(OSError):
            tmp_mp4.unlink(missing_ok=True)
        return
    _prune_clip_cache(root, keep_key=key)


def harvest_existing_clips(
    work: str | os.PathLike[str],
    cache_dir: str | os.PathLike[str],
) -> int:
    """Snapshot already-verified build/clip_*.mp4 files into .clip_cache before concurrent renders.

    Prevents a concurrent worker overwriting build/clip_NNN.mp4 from clobbering a prior verified
    clip that another shifted index is about to reuse.
    """
    build = Path(work).resolve() / 'build'
    if not build.is_dir():
        return 0
    stored = 0
    for meta_path in sorted(build.glob('clip_*.render.json')):
        if meta_path.is_symlink() or not meta_path.is_file():
            continue
        clip_mp4 = meta_path.with_name(meta_path.name[:-len('.render.json')] + '.mp4')
        if not clip_mp4.is_file():
            continue
        try:
            report = json.loads(meta_path.read_text(encoding='utf-8'))
            if not isinstance(report, dict) or not report.get('verified'):
                continue
            dep_sig = report.get('dependency_signature')
            if not (isinstance(dep_sig, str) and _HEX64.match(dep_sig)):
                continue
            if not _output_matches_report(clip_mp4, report):
                continue
            store_clip_cache(cache_dir, dep_sig, clip_mp4, report)
            stored += 1
        except (OSError, ValueError, TypeError):
            continue
    return stored


def find_cached_clip(
    work: str | os.PathLike[str],
    cache_dir: str | os.PathLike[str],
    payload: dict[str, Any],
    *,
    entry: str,
    fps: int,
    caption_zone: bool,
    fast_png: bool,
    browser_mode: str,
    encoder_req: str,
    strict_duration: bool,
) -> tuple[Path, dict[str, Any]] | None:
    """Locate a verified clip in *cache_dir* whose content dependencies match *entry*."""
    root = Path(cache_dir)
    if not root.is_dir():
        return None
    work_root = Path(work).resolve()
    entry_pair = _safe_rel_path(work_root, entry)
    if entry_pair is None:
        return None
    entry_norm = entry_pair[0]
    width = int(payload['width'])
    height = int(payload['height'])
    duration = float(payload['durationSeconds'])

    candidates: list[tuple[int, Path]] = []
    for item in root.iterdir():
        if item.is_symlink() or not item.is_file():
            continue
        if _CACHE_KEY_FILE.match(item.name):
            try:
                candidates.append((item.stat().st_mtime_ns, item))
            except OSError:
                continue
    candidates.sort(key=lambda row: row[0], reverse=True)

    for _, meta_path in candidates:
        clip_mp4 = meta_path.with_name(meta_path.name[:24] + '.mp4')
        if not clip_mp4.is_file() or clip_mp4.is_symlink():
            continue
        try:
            report = json.loads(meta_path.read_text(encoding='utf-8'))
            if not isinstance(report, dict) or not report.get('verified'):
                continue
            if report.get('entry') != entry_norm:
                continue
            if int(report.get('fps') or 0) != int(fps):
                continue
            if (int(report.get('width') or 0), int(report.get('height') or 0)) != (width, height):
                continue
            if bool(report.get('fastPng', False)) != bool(fast_png):
                continue
            if browser_mode != 'auto' and report.get('browserMode') != browser_mode:
                continue
            if encoder_req != 'auto' and report.get('encoder') != ('libx264' if encoder_req == 'software' else encoder_req):
                continue
            if strict_duration and abs(float(report.get('authoredDuration') or 0.0) - duration) > 0.5 / fps:
                continue
            dep_sig = report.get('dependency_signature')
            if not (isinstance(dep_sig, str) and _HEX64.match(dep_sig)):
                continue
            computed = dependency_signature(
                work_root,
                payload,
                report.get('dependencies'),
                entry=entry_norm,
                fps=fps,
                caption_zone=caption_zone,
                fast_png=fast_png,
            )
            if computed is None or computed != dep_sig:
                continue
            if not _output_matches_report(clip_mp4, report):
                continue
            with suppress(OSError):
                os.utime(meta_path, None)
            return clip_mp4, report
        except (OSError, ValueError, TypeError):
            continue
    return None
