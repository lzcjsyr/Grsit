"""Unified crash-safe deliverable locking, backup, journaled commit, and idempotent recovery.

Shared by both FFmpeg and MoviePy composition paths as well as standalone 3:4
rebuilds so same-project exports serialize cleanly, multi-file commits never
diverge on error or SIGTERM, user-modified deliverables are protected via fast
content fingerprints, and interrupted recoveries can be retried safely.
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from core.infra.media.ffmpeg import check_cancelled, unregister_temp_file
from core.infra.media.three_by_four import derive_output_path
from core.shared import VideoProcessingError, logger

JOURNAL_SCHEMA_VERSION = 1
_VALID_ROLES = frozenset({"master", "three_by_four", "srt"})
_VALID_ACTIONS = frozenset({"replace", "remove"})
_VALID_STATUSES = frozenset({"pending", "committed"})
_VALID_FP_MODES = frozenset({"full"})
_SAFE_JOB_ID_PATTERN = re.compile(r"^[0-9a-zA-Z_-]{4,32}$")
_MANAGED_BAK_PATTERN = re.compile(r"^\..+\.[0-9a-zA-Z_-]{4,32}\.bak\.[^/\\]+$")
_HEX64_PATTERN = re.compile(r"^[0-9a-f]{64}$")

_HASH_CHUNK_BYTES = 1024 * 1024  # 1 MB streaming chunks for full-file SHA-256

_path_locks_guard = threading.Lock()
_path_locks: Dict[Path, threading.Lock] = {}
_thread_lock_state = threading.local()


@dataclass(frozen=True)
class DeliveryOperation:
    """One filesystem mutation participating in an atomic project delivery."""

    role: str  # "master" | "three_by_four"
    action: str  # "replace" | "remove"
    destination: Path
    temp_source: Optional[Path] = None


def _project_meta_path(
    output_path: str | os.PathLike[str],
    project_root: Optional[str],
    studio_filename: str,
    fallback_suffix: str,
) -> Path:
    target = Path(output_path)
    root = Path(project_root) if project_root else target.parent
    studio_dir = root / ".studio"
    if studio_dir.is_dir():
        return studio_dir / studio_filename
    return target.with_name(f".{target.stem}{fallback_suffix}")


def composition_lock_path(
    output_path: str | os.PathLike[str],
    project_root: Optional[str] = None,
) -> Path:
    """Resolve the shared per-project lock file used by FFmpeg, MoviePy, and 3:4 exports."""
    return _project_meta_path(output_path, project_root, ".composition.lock", ".composition.lock")


def commit_journal_path(
    output_path: str | os.PathLike[str],
    project_root: Optional[str] = None,
) -> Path:
    """Resolve the per-project delivery transaction journal path."""
    return _project_meta_path(output_path, project_root, ".composition_commit.json", ".composition_commit.json")


def state_manifest_path(
    output_path: str | os.PathLike[str],
    project_root: Optional[str] = None,
) -> Path:
    """Resolve the per-project reusable composition state manifest path."""
    return _project_meta_path(output_path, project_root, "composition_state.json", ".composition_state.json")


def invalidate_state_manifest(
    output_path: str | os.PathLike[str],
    project_root: Optional[str] = None,
) -> None:
    """Drop stale FFmpeg reuse state when another backend (e.g. MoviePy) writes the deliverable."""
    with suppress(OSError):
        state_manifest_path(output_path, project_root).unlink(missing_ok=True)


def _in_process_path_lock(resolved: Path) -> threading.Lock:
    with _path_locks_guard:
        lock = _path_locks.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _path_locks[resolved] = lock
        return lock


def _thread_held_lock_depths() -> Dict[Path, int]:
    depths = getattr(_thread_lock_state, "depths", None)
    if depths is None:
        depths = {}
        _thread_lock_state.depths = depths
    return depths


@contextmanager
def project_delivery_lock(
    lock_path: str | os.PathLike[str],
    *,
    cancel_event: Optional[threading.Event] = None,
    poll_interval: float = 0.05,
):
    """Cross-platform, reentrant, cancellable exclusive project composition lock.

    - Reentrant on the same thread (prevents self-deadlock when e.g. compose calls 3:4).
    - Serializes both threads in the same process and concurrent OS processes on the
      same project, while allowing different projects to run in parallel.
    - Uses non-blocking polling (``LOCK_NB`` / ``LK_NBLCK``) so waiting tasks honor
      *cancel_event* promptly and never hit Windows ``LK_LOCK``'s 10-second timeout.
    """
    target = Path(lock_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    resolved = target.resolve()
    depths = _thread_held_lock_depths()

    current_depth = depths.get(resolved, 0)
    if current_depth > 0:
        check_cancelled(cancel_event)
        depths[resolved] = current_depth + 1
        try:
            yield
        finally:
            depths[resolved] = current_depth
        return

    step = max(0.01, float(poll_interval))
    in_proc_lock = _in_process_path_lock(resolved)
    while True:
        check_cancelled(cancel_event)
        if in_proc_lock.acquire(timeout=step):
            break

    try:
        with target.open("a+b") as lock_file:
            fd = lock_file.fileno()
            if os.name == "nt":
                import msvcrt

                while True:
                    check_cancelled(cancel_event)
                    try:
                        if lock_file.seek(0, os.SEEK_END) == 0:
                            lock_file.write(b"\0")
                            lock_file.flush()
                        lock_file.seek(0)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as exc:
                        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or isinstance(exc, PermissionError):
                            time.sleep(step)
                            continue
                        raise
                depths[resolved] = 1
                try:
                    yield
                finally:
                    depths.pop(resolved, None)
                    with suppress(OSError):
                        lock_file.seek(0)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                while True:
                    check_cancelled(cancel_event)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError as exc:
                        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                            time.sleep(step)
                            continue
                        raise
                depths[resolved] = 1
                try:
                    yield
                finally:
                    depths.pop(resolved, None)
                    with suppress(OSError):
                        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        in_proc_lock.release()


def write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write a JSON file via a unique same-directory temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def compute_content_fingerprint(path: str | os.PathLike[str]) -> Dict[str, Any]:
    """Compute a complete, copy-invariant full-file SHA-256 fingerprint (no mtime dependency)."""
    target = Path(path)
    size = target.stat().st_size
    hasher = hashlib.sha256()
    with target.open("rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return {"size": int(size), "mode": "full", "sha256": hasher.hexdigest()}


def _is_valid_fingerprint(raw: Any) -> bool:
    return (
        isinstance(raw, dict)
        and isinstance(raw.get("size"), int)
        and not isinstance(raw.get("size"), bool)
        and raw["size"] >= 0
        and raw.get("mode") in _VALID_FP_MODES
        and isinstance(raw.get("sha256"), str)
        and bool(_HEX64_PATTERN.fullmatch(raw["sha256"]))
    )


def _matches_fingerprint(path: Path, expected_fp: Optional[Mapping[str, Any]]) -> bool:
    if expected_fp is None or not path.is_file():
        return False
    try:
        if path.stat().st_size != expected_fp["size"]:
            return False
        actual = compute_content_fingerprint(path)
    except OSError:
        return False
    return (
        actual["size"] == expected_fp["size"]
        and actual["mode"] == expected_fp["mode"]
        and actual["sha256"] == expected_fp["sha256"]
    )


def _backup_filename(dst: Path, job_id: str) -> str:
    return f".{dst.stem}.{job_id}.bak{dst.suffix or '.mp4'}"


def _is_safe_basename(name: Any) -> bool:
    if not isinstance(name, str) or not name:
        return False
    if "/" in name or "\\" in name or name in {".", ".."}:
        return False
    return Path(name).name == name


def _create_backup_copy(src: Path, dst: Path) -> None:
    """Create a non-destructive copy/hardlink of *src* at *dst* without registering as temp.

    Uses an instant O(1) hardlink when supported, falling back to an atomic copy
    on filesystems without hardlinks (e.g. exFAT/FAT32/network shares).
    """
    with suppress(OSError):
        dst.unlink(missing_ok=True)
    try:
        os.link(src, dst)
        return
    except OSError:
        pass
    copy_tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:6]}.copying")
    try:
        shutil.copy2(src, copy_tmp)
        os.replace(copy_tmp, dst)
    finally:
        with suppress(OSError):
            copy_tmp.unlink(missing_ok=True)


def _restore_from_backup_non_destructively(bak: Path, dst: Path, job_id: str) -> None:
    """Restore *dst* from *bak* WITHOUT consuming *bak*, keeping recovery repeatable."""
    if dst.is_file():
        with suppress(OSError):
            if os.path.samefile(dst, bak):
                return
    restore_tmp = dst.with_name(f".{dst.stem}.{job_id}.restore.{uuid.uuid4().hex[:6]}.tmp{dst.suffix or '.mp4'}")
    try:
        _create_backup_copy(bak, restore_tmp)
        os.replace(restore_tmp, dst)
    finally:
        with suppress(OSError):
            restore_tmp.unlink(missing_ok=True)


def _serialize_orphan_backups(backup_records: Sequence[Tuple[Path, Mapping[str, Any]]]) -> List[Dict[str, Any]]:
    seen: set[str] = set()
    items: List[Dict[str, Any]] = []
    for bak, fp in backup_records:
        if bak.name in seen:
            continue
        seen.add(bak.name)
        items.append({"name": bak.name, "fingerprint": dict(fp)})
    return items


def _entry_backup_records(entries: Sequence[Mapping[str, Any]]) -> List[Tuple[Path, Mapping[str, Any]]]:
    records: List[Tuple[Path, Mapping[str, Any]]] = []
    for entry in entries:
        bak = entry.get("bak")
        orig_fp = entry.get("original_fingerprint")
        if bak is not None and _is_valid_fingerprint(orig_fp):
            records.append((bak, orig_fp))
    return records


def _unlink_managed_backups(
    backup_records: Sequence[Tuple[Path, Mapping[str, Any]]],
) -> List[Tuple[Path, Mapping[str, Any]]]:
    """Delete managed backup files ONLY after verifying content ownership via full SHA-256.

    Returns the subset of verified backups whose ``unlink()`` failed with ``OSError``
    (e.g. transiently locked by AV/indexer) so callers can persist them for retry.
    Never deletes symlinks or files whose content no longer matches their recorded fingerprint.
    """
    seen: set[Path] = set()
    remaining: List[Tuple[Path, Mapping[str, Any]]] = []
    for bak, expected_fp in backup_records:
        if bak in seen:
            continue
        seen.add(bak)
        if not bak.exists() and not bak.is_symlink():
            continue
        if bak.is_symlink():
            logger.warning(f"拒绝清理符号链接备份文件，已保留 ({bak})")
            continue
        if not _matches_fingerprint(bak, expected_fp):
            logger.warning(f"备份文件内容与记录的完整指纹不匹配，拒绝自动删除 ({bak})")
            continue
        try:
            bak.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(f"清理备份受阻，已保留清理记录待下次重试 ({bak}): {exc}")
            remaining.append((bak, expected_fp))
    return remaining


def _cleanup_committed_delivery(
    journal_path: Optional[Path],
    job_id: str,
    backup_records: Sequence[Tuple[Path, Mapping[str, Any]]],
) -> bool:
    """Remove verified post-commit backup links; only remove *journal_path* once ALL are gone.

    If any verified backup cannot be unlinked right now (e.g. AV/indexer lock), preserves a
    ``committed`` journal listing only the remaining backups (with full fingerprints) so the
    next run retries cleanup cleanly without ever touching formal deliverables.
    """
    remaining = _unlink_managed_backups(backup_records)

    if journal_path is None:
        return not remaining

    if remaining:
        try:
            write_json_atomic(
                journal_path,
                {
                    "schema_version": JOURNAL_SCHEMA_VERSION,
                    "job_id": job_id,
                    "status": "committed",
                    "entries": [],
                    "orphan_backups": _serialize_orphan_backups(remaining),
                },
            )
        except OSError as exc:
            logger.warning(f"更新残留备份清理日志失败 ({journal_path}): {exc}")
        return False

    try:
        journal_path.unlink(missing_ok=True)
        return True
    except OSError as exc:
        logger.warning(f"清理已提交交付日志失败（不影响成品，下次运行自动重试）({journal_path}): {exc}")
        return False


def _validate_and_resolve_journal(
    journal_path: Path,
    output_path: Path,
) -> Tuple[str, str, List[Dict[str, Any]], List[Tuple[Path, Dict[str, Any]]]]:
    """Parse and strictly validate a project-local commit journal.

    Rejects corrupt JSON, missing fields, unknown roles/statuses, invalid job IDs,
    absolute/escaping paths, or mismatched filenames without modifying any deliverable.
    """
    try:
        data = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise VideoProcessingError(
            f"交付恢复日志无法读取或已损坏，已保留全部现有文件，请人工检查：{journal_path} ({exc})"
        ) from exc

    if not isinstance(data, dict):
        raise VideoProcessingError(f"交付恢复日志格式无效，已保留全部现有文件：{journal_path}")
    if data.get("schema_version") != JOURNAL_SCHEMA_VERSION:
        raise VideoProcessingError(
            f"交付恢复日志版本不支持 ({data.get('schema_version')})，已保留全部现有文件：{journal_path}"
        )

    status = data.get("status")
    if status not in _VALID_STATUSES:
        raise VideoProcessingError(
            f"交付恢复日志缺少有效事务状态 ({status!r})，已保留全部现有文件：{journal_path}"
        )

    job_id = data.get("job_id")
    if not isinstance(job_id, str) or not _SAFE_JOB_ID_PATTERN.fullmatch(job_id):
        raise VideoProcessingError(
            f"交付恢复日志任务标识无效 ({job_id!r})，已保留全部现有文件：{journal_path}"
        )

    raw_entries = data.get("entries")
    if not isinstance(raw_entries, list):
        raise VideoProcessingError(f"交付恢复日志条目列表无效，已保留全部现有文件：{journal_path}")
    if status == "pending" and not raw_entries:
        raise VideoProcessingError(f"未完成交付日志缺少条目，已保留全部现有文件：{journal_path}")

    master_dst = output_path
    expected_dir = master_dst.parent.resolve()
    role_targets = {
        "master": master_dst,
        "three_by_four": derive_output_path(master_dst),
        "srt": master_dst.with_suffix(".srt"),
    }

    seen_roles: set[str] = set()
    resolved_entries: List[Dict[str, Any]] = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            raise VideoProcessingError(f"交付恢复日志条目格式无效，已保留全部现有文件：{journal_path}")

        role = entry.get("role")
        action = entry.get("action")
        existed = entry.get("existed")
        filename = entry.get("filename")
        bak_name = entry.get("bak_name")
        orig_fp = entry.get("original_fingerprint")
        staged_fp = entry.get("staged_fingerprint")

        if role not in _VALID_ROLES or role in seen_roles:
            raise VideoProcessingError(f"交付恢复日志角色字段无效 ({role!r})，已保留全部现有文件：{journal_path}")
        if action not in _VALID_ACTIONS:
            raise VideoProcessingError(f"交付恢复日志操作类型无效 ({action!r})，已保留全部现有文件：{journal_path}")
        if not isinstance(existed, bool):
            raise VideoProcessingError(f"交付恢复日志存在标记无效，已保留全部现有文件：{journal_path}")

        expected_dst = role_targets[role]
        if not _is_safe_basename(filename) or filename != expected_dst.name:
            raise VideoProcessingError(
                f"交付恢复日志文件名 ({filename!r}) 与当前项目目标 ({expected_dst.name!r}) 不匹配，"
                f"已保留全部现有文件：{journal_path}"
            )
        if expected_dst.parent.resolve() != expected_dir:
            raise VideoProcessingError(f"交付恢复目标越出当前项目目录，已保留全部现有文件：{journal_path}")

        expected_bak: Optional[Path] = None
        if existed:
            want_bak_name = _backup_filename(expected_dst, job_id)
            if not _is_safe_basename(bak_name) or bak_name != want_bak_name:
                raise VideoProcessingError(
                    f"交付恢复日志备份文件名 ({bak_name!r}) 校验失败，已保留全部现有文件：{journal_path}"
                )
            expected_bak = expected_dst.with_name(bak_name)
            if expected_bak.parent.resolve() != expected_dir:
                raise VideoProcessingError(f"交付备份路径越出当前项目目录，已保留全部现有文件：{journal_path}")
            if expected_bak.is_symlink():
                raise VideoProcessingError(f"拒绝通过符号链接执行备份恢复，已保留全部现有文件：{expected_bak}")
            if not _is_valid_fingerprint(orig_fp):
                raise VideoProcessingError(
                    f"交付日志缺少有效的原成品完整 SHA-256 指纹，已保留全部现有文件：{journal_path}"
                )
        else:
            if bak_name is not None:
                raise VideoProcessingError(
                    f"交付恢复日志条目状态矛盾（existed=False 但含备份名 {bak_name!r}），已保留全部现有文件：{journal_path}"
                )
            if orig_fp is not None:
                raise VideoProcessingError(f"交付恢复日志条目状态矛盾，已保留全部现有文件：{journal_path}")

        if action == "replace":
            if status == "pending" and not _is_valid_fingerprint(staged_fp):
                raise VideoProcessingError(
                    f"未完成交付日志缺少有效的待交付成品完整 SHA-256 指纹，已保留全部现有文件：{journal_path}"
                )
        elif staged_fp is not None:
            raise VideoProcessingError(f"交付恢复日志 remove 条目不应含 staged_fingerprint：{journal_path}")

        seen_roles.add(role)
        resolved_entries.append(
            {
                "role": role,
                "action": action,
                "existed": existed,
                "dst": expected_dst,
                "bak": expected_bak,
                "original_fingerprint": orig_fp,
                "staged_fingerprint": staged_fp,
            }
        )

    orphan_backups: List[Tuple[Path, Dict[str, Any]]] = []
    raw_orphans = data.get("orphan_backups", [])
    if not isinstance(raw_orphans, list):
        raise VideoProcessingError(f"交付恢复日志残留备份列表无效，已保留全部现有文件：{journal_path}")
    for item in raw_orphans:
        if not isinstance(item, dict):
            raise VideoProcessingError(f"交付恢复日志残留备份条目格式无效，已保留全部现有文件：{journal_path}")
        name = item.get("name")
        fp = item.get("fingerprint")
        if not _is_safe_basename(name) or not _MANAGED_BAK_PATTERN.fullmatch(name):
            raise VideoProcessingError(
                f"交付恢复日志残留备份名 ({name!r}) 非法，已保留全部现有文件：{journal_path}"
            )
        if not _is_valid_fingerprint(fp):
            raise VideoProcessingError(
                f"交付恢复日志残留备份 ({name!r}) 缺少有效完整 SHA-256 指纹，已保留全部现有文件：{journal_path}"
            )
        cand = master_dst.with_name(name)
        if cand.parent.resolve() != expected_dir or cand.is_symlink():
            raise VideoProcessingError(f"交付残留备份路径非法，已保留全部现有文件：{journal_path}")
        orphan_backups.append((cand, fp))

    return status, job_id, resolved_entries, orphan_backups


def _restore_pending_delivery(
    journal_path: Optional[Path],
    job_id: str,
    entries: Sequence[Mapping[str, Any]],
    orphan_backups: Sequence[Tuple[Path, Mapping[str, Any]]] = (),
) -> None:
    """Idempotent rollback/recovery shared by ``commit_deliverables`` and ``recover_interrupted_delivery``.

    1. Verifies BOTH target deliverables AND all required backup files via full SHA-256
       BEFORE mutating any file (never deletes/overwrites manually edited deliverables and
       never overwrites a deliverable with a corrupted backup).
    2. Restores targets via temporary hardlinks/copies of ``bak`` while keeping original
       ``bak`` files intact so recovery can be safely retried if interrupted again.
    3. Only after EVERY entry is restored cleanly, transitions the journal to ``committed``
       and cleans up verified backups via ``_cleanup_committed_delivery``.
    """
    plan_steps: List[Tuple[str, Mapping[str, Any]]] = []
    conflicts: List[str] = []
    missing_backups: List[str] = []
    corrupt_backups: List[str] = []

    for entry in entries:
        dst: Path = entry["dst"]
        bak: Optional[Path] = entry["bak"]
        existed: bool = entry["existed"]
        action: str = entry["action"]
        orig_fp = entry.get("original_fingerprint")
        staged_fp = entry.get("staged_fingerprint")

        if existed:
            if _matches_fingerprint(dst, orig_fp):
                plan_steps.append(("already_restored", entry))
            elif not dst.exists() or (action == "replace" and _matches_fingerprint(dst, staged_fp)):
                if bak is None or not bak.is_file():
                    missing_backups.append(f"{dst} (缺少备份 {bak})")
                elif not _matches_fingerprint(bak, orig_fp):
                    corrupt_backups.append(f"{bak}（备份内容已损坏或与原成品完整 SHA-256 不一致）")
                else:
                    plan_steps.append(("restore_from_bak", entry))
            else:
                conflicts.append(f"{dst}（文件内容与中断前原成品及本次待交付成品均不一致，疑为手动修改）")
        else:
            if not dst.exists():
                plan_steps.append(("already_restored", entry))
            elif action == "replace" and _matches_fingerprint(dst, staged_fp):
                plan_steps.append(("unlink_staged", entry))
            else:
                conflicts.append(f"{dst}（首次交付中断后文件已被手动替换或修改，拒绝自动删除）")

    if conflicts:
        detail = "; ".join(conflicts)
        raise VideoProcessingError(
            f"检测到中断交付后的成品文件冲突，已保留所有现有文件与恢复日志，请人工核查：{detail}"
        )
    if missing_backups:
        detail = "; ".join(missing_backups)
        raise VideoProcessingError(
            f"检测到上次交付异常中断但缺少原始备份，为防止损坏成品已停止自动恢复：{detail}"
        )
    if corrupt_backups:
        detail = "; ".join(corrupt_backups)
        raise VideoProcessingError(
            f"检测到待恢复备份文件已损坏，已保留现有成品、备份与日志并停止自动恢复：{detail}"
        )

    restore_failures: List[str] = []
    for step, entry in reversed(plan_steps):
        dst = entry["dst"]
        bak = entry["bak"]
        if step == "already_restored":
            continue
        if step == "restore_from_bak":
            assert bak is not None
            try:
                _restore_from_backup_non_destructively(bak, dst, job_id)
            except OSError as exc:
                restore_failures.append(f"{dst} (备份保留于 {bak}: {exc})")
        elif step == "unlink_staged":
            try:
                dst.unlink(missing_ok=True)
            except OSError as exc:
                restore_failures.append(f"清理未完成新成品失败 {dst}: {exc}")

    if restore_failures:
        detail = "; ".join(restore_failures)
        raise VideoProcessingError(
            f"恢复上次中断交付的原有成品受阻，原始备份与日志均已保留，解除占用后可重试：{detail}"
        )

    # Every deliverable is confirmed restored: mark journal committed BEFORE removing backups.
    # If writing committed status fails (e.g. full disk), fall back to unlinking the pending
    # journal directly before cleaning backups so rollback still succeeds cleanly.
    all_backups = _entry_backup_records(entries) + list(orphan_backups)
    cleanup_journal = journal_path
    if journal_path is not None:
        existing_records = [(p, fp) for p, fp in all_backups if p.exists()]
        try:
            write_json_atomic(
                journal_path,
                {
                    "schema_version": JOURNAL_SCHEMA_VERSION,
                    "job_id": job_id,
                    "status": "committed",
                    "entries": [],
                    "orphan_backups": _serialize_orphan_backups(existing_records),
                },
            )
        except OSError as commit_exc:
            try:
                journal_path.unlink(missing_ok=True)
                cleanup_journal = None
            except OSError:
                raise VideoProcessingError(
                    f"原有成品已恢复，但无法更新或清理交付日志 ({journal_path}): {commit_exc}"
                ) from commit_exc
    _cleanup_committed_delivery(cleanup_journal, job_id, all_backups)


def recover_interrupted_delivery(
    output_path: str | os.PathLike[str],
    project_root: Optional[str] = None,
) -> bool:
    """Recover or clean up a previous project-local delivery journal before starting work.

    Must be called while holding ``project_delivery_lock``. Never silently swallows
    corrupt journals, missing/corrupted backups, manual file conflicts, or restore failures.
    """
    target = Path(output_path)
    journal_path = commit_journal_path(target, project_root)
    if not journal_path.is_file():
        return False

    status, job_id, entries, orphan_backups = _validate_and_resolve_journal(journal_path, target)

    if status == "committed":
        all_backups = _entry_backup_records(entries) + list(orphan_backups)
        _cleanup_committed_delivery(journal_path, job_id, all_backups)
        return True

    _restore_pending_delivery(journal_path, job_id, entries, orphan_backups)
    print("♻️ 检测到上次异常中断的交付，已自动恢复原有成品。")
    return True


def _carry_forward_orphan_backups(
    journal_path: Optional[Path],
    output_path: Path,
) -> List[Tuple[Path, Dict[str, Any]]]:
    """Preserve any still-locked backups (with full fingerprints) from a leftover committed journal."""
    if journal_path is None or not journal_path.is_file():
        return []
    status, _old_job_id, old_entries, old_orphans = _validate_and_resolve_journal(journal_path, output_path)
    if status != "committed":
        raise VideoProcessingError(f"检测到尚未恢复的 pending 交付日志，拒绝开始新提交：{journal_path}")
    seen: set[Path] = set()
    carried: List[Tuple[Path, Dict[str, Any]]] = []
    for p, fp in _entry_backup_records(old_entries) + list(old_orphans):
        if p in seen or not p.exists():
            continue
        seen.add(p)
        carried.append((p, dict(fp)))
    return carried


def commit_deliverables(
    operations: Sequence[DeliveryOperation],
    job_id: str,
    *,
    journal_path: Optional[Path] = None,
) -> None:
    """Atomically commit one or more deliverable replacements/removals with rollback & recovery."""
    if not operations:
        return
    if not _SAFE_JOB_ID_PATTERN.fullmatch(job_id):
        raise ValueError(f"无效的交付任务标识: {job_id!r}")

    carried_orphans = _carry_forward_orphan_backups(journal_path, operations[0].destination)

    if len(operations) == 1 and operations[0].action == "replace" and not carried_orphans:
        op = operations[0]
        if op.temp_source is None:
            raise ValueError("replace 操作缺少 temp_source")
        os.replace(op.temp_source, op.destination)
        unregister_temp_file(op.temp_source)
        return

    staged: List[Dict[str, Any]] = []
    try:
        for op in operations:
            if op.role not in _VALID_ROLES:
                raise ValueError(f"无效交付角色: {op.role!r}")
            if op.action not in _VALID_ACTIONS:
                raise ValueError(f"无效交付操作: {op.action!r}")
            if op.action == "replace" and op.temp_source is None:
                raise ValueError("replace 操作缺少 temp_source")

            dst = op.destination
            staged_fp = compute_content_fingerprint(op.temp_source) if (op.action == "replace" and op.temp_source is not None) else None
            if dst.exists():
                orig_fp = compute_content_fingerprint(dst)
                bak_name = _backup_filename(dst, job_id)
                bak_path = dst.with_name(bak_name)
                _create_backup_copy(dst, bak_path)
                staged.append(
                    {
                        "role": op.role,
                        "action": op.action,
                        "src_tmp": op.temp_source,
                        "dst": dst,
                        "filename": dst.name,
                        "bak": bak_path,
                        "bak_name": bak_name,
                        "existed": True,
                        "original_fingerprint": orig_fp,
                        "staged_fingerprint": staged_fp,
                    }
                )
            else:
                staged.append(
                    {
                        "role": op.role,
                        "action": op.action,
                        "src_tmp": op.temp_source,
                        "dst": dst,
                        "filename": dst.name,
                        "bak": None,
                        "bak_name": None,
                        "existed": False,
                        "original_fingerprint": None,
                        "staged_fingerprint": staged_fp,
                    }
                )
    except Exception:
        _unlink_managed_backups(_entry_backup_records(staged))
        raise

    journal_entries = [
        {
            "role": item["role"],
            "action": item["action"],
            "filename": item["filename"],
            "bak_name": item["bak_name"],
            "existed": item["existed"],
            "original_fingerprint": item["original_fingerprint"],
            "staged_fingerprint": item["staged_fingerprint"],
        }
        for item in staged
    ]
    orphan_payload = _serialize_orphan_backups(carried_orphans)

    if journal_path is not None:
        try:
            write_json_atomic(
                journal_path,
                {
                    "schema_version": JOURNAL_SCHEMA_VERSION,
                    "job_id": job_id,
                    "status": "pending",
                    "entries": journal_entries,
                    "orphan_backups": orphan_payload,
                },
            )
        except Exception:
            _unlink_managed_backups(_entry_backup_records(staged))
            raise

    try:
        for item in staged:
            dst = item["dst"]
            if item["action"] == "replace":
                src_tmp = item["src_tmp"]
                assert src_tmp is not None
                os.replace(src_tmp, dst)
                unregister_temp_file(src_tmp)
            elif item["action"] == "remove":
                if dst.exists():
                    dst.unlink()

        # Commit point: durably mark journal committed BEFORE deleting any backups.
        if journal_path is not None:
            write_json_atomic(
                journal_path,
                {
                    "schema_version": JOURNAL_SCHEMA_VERSION,
                    "job_id": job_id,
                    "status": "committed",
                    "entries": journal_entries,
                    "orphan_backups": orphan_payload,
                },
            )
    except Exception as swap_exc:
        # Share the exact same idempotent restore path used by startup recovery.
        try:
            _restore_pending_delivery(journal_path, job_id, staged, carried_orphans)
        except VideoProcessingError as restore_exc:
            logger.error(f"成品替换失败且自动回滚受阻: {restore_exc}")
            raise VideoProcessingError(str(restore_exc)) from swap_exc
        raise

    all_backups = _entry_backup_records(staged) + list(carried_orphans)
    _cleanup_committed_delivery(journal_path, job_id, all_backups)


def atomic_replace_files(
    pairs: Sequence[Tuple[Path, Path]],
    job_id: str,
    *,
    journal_path: Optional[Path] = None,
) -> None:
    """Convenience wrapper committing 1 or 2 ``(temp_src, destination)`` replace pairs."""
    if not pairs:
        return
    roles = ("master", "three_by_four")
    if len(pairs) > len(roles):
        raise ValueError(f"最多支持同时替换 {len(roles)} 个交付文件，收到 {len(pairs)} 个")
    ops = [
        DeliveryOperation(role=roles[i], action="replace", destination=dst, temp_source=src_tmp)
        for i, (src_tmp, dst) in enumerate(pairs)
    ]
    commit_deliverables(ops, job_id, journal_path=journal_path)
