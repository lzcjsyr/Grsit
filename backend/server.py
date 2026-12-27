"""Authenticated local project service shared by the desktop and CLI."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from contextlib import nullcontext
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from library import PROMPTS, Library, LibraryConflict, install_bundled
import takes
import covers as cover_designs
import editing
import opening
import exports
import media_catalog
import newsroom
import youtube_search
import clip_suggestions
import autorun
import local_voice
import service
import production_cli as cli
from local_agents import NAMES, check as check_agent

STAGES = ["1", "2", "3", "4", "5", "6"]
# The CLI engine numbers Segments 1.5 and keeps the content summary (part of step 4 here) as its
# step 2. Studio uses its own step numbers and translates settings at the engine boundary.
ENGINE_SECTIONS = {"step2": "step1_5", "step4_summary": "step2"}
DESKTOP_SECTIONS = {engine: desktop for desktop, engine in ENGINE_SECTIONS.items()}
SETTINGS_SECTIONS = {"agents", "global", "step1", "step2", "step3", "step4", "step4_summary", "step5", "three_by_four", "step6", "subtitles", "motion_opening"}
# Which service or model makes the next output. Changing one leaves finished work current.
AGENT_SETTINGS = {"agent_cli", "agent_model", "agent_effort"}
PROVIDER_SETTINGS = AGENT_SETTINGS | {"llm_server", "llm_model", "image_server", "image_model", "cover_image_server", "cover_image_model", "tts_model", "cover_method", "assembly_method", "agent_skill", "agent_music_mix"}
LINKS_FILE = "projects.json"
HIDDEN_FILE = "hidden-projects.json"
# Default project folders of the app's earlier names, beside today's.
LEGACY_WORKSPACES = ("Stuff 2 Video", "Book2Video Studio")
GOOGLE_CHECK_FILE = "google-adc-check.json"
GOOGLE_CHECK_PROGRESS = "google-adc-step.txt"
# The step a Google check was on when it ran out of time, said the way the panel shows it. No step at
# all means the process never reached its first line, so Python itself was still starting.
GOOGLE_STALLED = {
    "process": "The check did not start within 90 seconds. Try again, and check whether antivirus is scanning the bundled runtime.",
    "start": "The check did not get past loading its libraries within 90 seconds. Try again, and check whether antivirus is scanning the bundled runtime.",
    "refresh": "Google did not answer within 90 seconds while refreshing the login. Check the network and try again.",
    "models": "Google did not answer within 90 seconds while reaching the models. Check the network and try again.",
}
LIBRARY_ENV = "AIGC_VIDEO_LIBRARY_DIR"
VOICES_FILE = "voices.json"
DEFAULT_VOICE = {"id": "S_MKj17k802", "name": "默认音色"}
MEDIA = {".png", ".jpg", ".jpeg", ".webp", ".wav", ".mp3", ".mp4", ".mov", ".webm", ".srt", ".pdf", ".txt"}
# Background music formats; the engine reads them through FFmpeg.
MUSIC = {".mp3", ".wav", ".m4a", ".aac", ".flac"}
MOTION_PACKAGES = ("puppeteer-core", "three", "gsap")
# The still the Assembly page shows for the 3:4 copy's panels.
PANEL_PREVIEW = ".studio/preview_3x4.png"
RENDER_REASON = "Render the revised motion compositions to review the new visuals"
RENDER_COVERS = "Render the saved HTML designs to review the new covers."
# Outdated-visual reasons that only concern a segment's previous visual type.
TYPE_REASONS = {"Visual type changed", RENDER_REASON}
TEXT_FILES = {"raw": "raw.json", "script": "script.json", "summary": "mini_summary.json"}
METADATA_FIELDS = ("video_titles", "cover_titles", "cover_subtitles", "golden_quotes")
# Settings the desktop keeps for itself; the engine's configuration rejects unknown keys.
DESKTOP_SETTINGS = {"step1": {"writing_mode", "llm_server", "llm_model"}, "step2": {"num_segments", "llm_server", "llm_model"}, "step3": {"tts_provider"}, "step6": {"cover_method"}, "step5": {"assembly_method", "agent_skill", "agent_music_mix", "hide_opening_quote_text"}}
# Covers are drawn by an image service from the text alone and write only cover files, so a cover job
# runs beside the jobs that leave the text as it is: recordings, visuals and assembly.
BESIDE_COVERS = {"3", "4", "5"}
PROVIDER_KEYS = {"DEEPSEEK_API_KEY", "MIMO_API_KEY", "SILICONFLOW_KEY", "VOLCENGINE_API_KEY", "GOOGLE_CLOUD_API_KEY", "BYTEDANCE_TTS_API_KEY"}
# Seconds a stopped job has to end (its Agent sessions included) before it is killed.
STOP_GRACE = 10


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        if default is not None:
            return default
        raise


def atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def child_json(text):
    """The JSON objects a child process printed, in order; anything else on its output is ignored."""
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            yield value


def segment_of(relative: str) -> int | None:
    """The segment a media file belongs to (0 for the opening), or None (subtitles, logs)."""
    if match := re.search(r"(?:^|/)(?:voice|segment)_(\d+)(?=[./]|$)", relative):
        return int(match.group(1))
    return 0 if re.search(r"(?:^|/)(?:voice/opening|images/(?:segment_)?opening)", relative) else None


def first_text(value) -> str:
    """The candidate the engine uses: the first nonblank text of a metadata list."""
    items = value if isinstance(value, list) else [value]
    return next((v.strip() for v in items if isinstance(v, str) and v.strip()), "")


def cover_copy(data: dict) -> tuple:
    """The text a cover shows (engine step 6): the cover title and subtitle; the video title only stands in for a missing one."""
    title = first_text(data.get("video_titles")) or "未命名视频"
    return first_text(data.get("cover_titles")) or title, first_text(data.get("cover_subtitles")) or title


def panel_copy(data: dict, panel: dict) -> tuple:
    """The text the 3:4 copy's panels show (engine select_panel_copy), after the panel's own choices."""
    title = panel.get("title_text") or first_text(data.get("cover_titles")) or first_text(data.get("video_titles")) or first_text(data.get("source_name"))
    subtitle = panel.get("subtitle_text") or first_text(data.get("cover_subtitles"))
    top = panel.get("top_content", "title_subtitle")
    if top == "none":
        title = subtitle = ""
    elif top == "title":
        subtitle = ""
    bottom = first_text(data.get("golden_quotes")) if panel.get("bottom_content") == "quote" else ""
    return title, subtitle, bottom


def editable(value: dict) -> dict:
    """What an edit can change in raw.json or script.json; the counts the app recomputes are left out."""
    kept = {k: v for k, v in value.items() if k not in {"total_length", "actual_segments"}}
    if isinstance(value.get("segments"), list):
        kept["segments"] = [{k: v for k, v in s.items() if k != "length"} for s in value["segments"]]
    return kept


def fingerprint(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def raw_problem(raw) -> str | None:
    """Why a Writing agent's raw.json cannot be used by the later steps, or None when it can."""
    if not isinstance(raw, dict):
        return "raw.json is not a JSON object."
    for key in ("source_name", "content"):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            return f"{key} must be non-empty text."
    for key in METADATA_FIELDS:
        if not isinstance(raw.get(key), list) or any(not isinstance(x, str) for x in raw[key]):
            return f"{key} must be a list of separate text candidates."
    return None


def stray_raw(project: Path) -> Path | None:
    """A usable manuscript a writing skill saved under output/<name>/text instead of text/."""
    found = [f for f in project.glob("output/**/raw.json") if f.is_file()]
    for f in sorted(found, key=lambda f: f.stat().st_mtime, reverse=True):
        if raw_problem(read_json(f, {})) is None:
            return f
    return None


def duration(path: Path | None) -> float | None:
    if not path:
        return None
    try:
        if path.suffix.lower() == ".wav":
            with wave.open(str(path), "rb") as f:
                return round(f.getnframes() / f.getframerate(), 3)
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        if key not in DURATION_CACHE:
            ffprobe = shutil.which("ffprobe")
            if not ffprobe:
                return None
            result = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True, timeout=10)
            DURATION_CACHE[key] = float(result.stdout.strip()) if result.returncode == 0 else None
        return DURATION_CACHE[key]
    except (OSError, ValueError, wave.Error, subprocess.SubprocessError):
        return None


DURATION_CACHE = {}


def engine_settings(settings):
    """Project settings as the engine's configuration accepts them (its section names, no desktop-only keys)."""
    return {ENGINE_SECTIONS.get(section, section): {k: v for k, v in values.items() if k not in AGENT_SETTINGS and k not in DESKTOP_SETTINGS.get(section, ())}
            for section, values in settings.items() if section != "agents"}


def clear_retired_settings(settings):
    """Discard options that older projects may still have saved."""
    step5 = settings.get("step5")
    if isinstance(step5, dict):
        step5.pop("video_codec", None)
    for section in ("step4_summary", "step4"):
        fields = settings.get(section)
        if isinstance(fields, dict) and str(fields.get("llm_server", "")).strip().lower() in {"kimi", "openrouter"}:
            fields.pop("llm_server")
            fields.pop("llm_model", None)


def signal_job(process, force=False):
    """Ask a job and everything it started to stop, or (force) kill them."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
        return
    try:
        os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
    except ProcessLookupError:
        pass


def windows_process_alive(pid):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no such process
    try:
        code = wintypes.DWORD()
        return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259  # STILL_ACTIVE
    finally:
        kernel.CloseHandle(handle)


def segmentation_output(values):
    mode = values.get("split_mode", "punctuation")
    return {"split_mode": mode if mode in {"manual", "punctuation"} else "punctuation"}


class Conflict(Exception):
    pass


class Studio:
    @property
    def news(self):
        with self.lock:
            if not hasattr(self, "_news"):
                self._news = newsroom.Desk(self)
            return self._news

    @property
    def library(self):
        return Library(self.library_root)

    def __init__(self, engine: Path, data: Path, workspace: Path):
        # The engine (code, bundled prompts and skills, music, defaults) is read-only.
        self.engine = engine.resolve()
        if not (self.engine / "core/pipeline/steps.py").exists():
            raise ValueError("The production engine is missing. Reinstall Grist.")
        # User data: the editable library and the registry of projects kept
        # outside the workspace, the default folder for new projects.
        self.data = data.resolve()
        self.data.mkdir(parents=True, exist_ok=True)
        self.workspace = workspace.resolve()
        adopt_legacy = not self.workspace.exists()
        self.workspace.mkdir(parents=True, exist_ok=True)
        # The native host also gives this path to the service and agents as AIGC_VIDEO_LIBRARY_DIR.
        self.library_root = self.data / "library"
        install_bundled(self.engine, self.library_root)
        # A template that changed shape replaces an edited copy the app can no longer use; the edit stays in history.
        for name in PROMPTS:
            if (self.engine / "prompts" / name).is_file():
                self.library.retire_invalid(name, self.engine / "prompts" / name)
        # Music the user adds; the bundled tracks stay in the read-only engine.
        self.music_root = self.data / "music"
        self.local_voice = local_voice.Installer(self.data)
        self.lock = threading.RLock()
        self.preview_lock = threading.Lock()
        self.jobs = {}
        self.stopping = False
        # Automatic production runs (autorun.py), at most one listed per project.
        self.autoruns = {}
        # Received from the native host; never included in project data or API responses.
        self.credentials = {}
        if adopt_legacy:
            self.adopt_legacy_workspaces()
        # Recover exports and abandoned terminal leases from a prior session.
        for path in (root / ".studio/state.json" for root in self.roots()):
            recovery_error = False
            try:
                exports.recover(path.parents[1])
            except (OSError, ValueError, KeyError, TypeError):
                recovery_error = True
            try:
                state = read_json(path, {})
            except OSError:
                continue  # Unreadable (for example, folder access was not granted); listed as such.
            if recovery_error:
                state.setdefault("stale", {})["5"] = {"reason": "Export recovery needs review. Previous backups are retained.", "segments": []}
                atomic_json(path, state)
            self.recover_agent(path.parents[1], state)

    def recover_agent(self, project, state):
        """Release an interrupted terminal lease while the shared service stays alive."""
        active = state.get("agent_active")
        if not active:
            return
        owner = active.get("owner")
        if type(owner) is int and owner > 0:
            try:
                if os.name == "nt":
                    # os.kill(pid, 0) is destructive on Windows.
                    if windows_process_alive(owner):
                        return
                else:
                    os.kill(owner, 0)
                    return
            except ProcessLookupError:
                pass
            except PermissionError:
                return
        state.pop("agent_active", None)
        for index in active.get("created", []):
            work = takes.folder(project, index) / active["takes"][str(index)]
            if not (work / "index.html").is_file():
                shutil.rmtree(work, ignore_errors=True)
                previous_take = active.get("previous", {}).get(str(index))
                if previous_take:
                    state.setdefault("takes", {})[str(index)] = previous_take
                else:
                    state.setdefault("takes", {}).pop(str(index), None)
        stale = state.setdefault("stale", {})
        if active["step"] == "5" and "assembly_edit" in active:
            self.finish_assembly_session(project, state, active)
        elif active["step"] == "5" and (edit := editing.detail(project, state.get("assembly_edit"))) and edit["delivered"]:
            stale.pop("5", None)
            state.setdefault("reviewed", {}).pop("5", None)
            if (project / "final_video_3x4.mp4").is_file():
                state["three_by_four_stale"] = True
        else:
            previous, indices = stale.get(active["step"]), active.get("indices") or []
            if not (previous and not previous["segments"]):
                stale[active["step"]] = {"reason": "Previous agent session was interrupted. Review its outputs.",
                                         "segments": sorted(set(previous["segments"]) | set(indices)) if previous and indices else indices}
        self.persist(project, state)

    @property
    def links_path(self) -> Path:
        return self.data / LINKS_FILE

    def links(self) -> dict:
        """Projects stored outside the workspace: id -> absolute project folder."""
        data = read_json(self.links_path, {})
        if not isinstance(data, dict):
            return {}
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}

    def link(self, path: Path) -> str:
        """Remember a project folder outside the workspace so it appears in the list."""
        path = path.resolve()
        with self.lock:
            links = self.links()
            for known, location in links.items():
                if Path(location) == path:
                    return known
            safe = re.sub(r'[\\/:*?"<>|]', "_", path.name)
            project_id = f"ext-{hashlib.sha1(str(path).encode('utf-8')).hexdigest()[:8]}-{safe}"
            links[project_id] = str(path)
            atomic_json(self.links_path, links)
            return project_id

    def adopt_legacy_workspaces(self):
        """The first time the workspace is made, keep listing the projects in the earlier default folders, where they are."""
        for name in LEGACY_WORKSPACES:
            try:
                folders = sorted(p for p in (self.workspace.parent / name).iterdir() if (p / "text").is_dir())
            except OSError:
                continue
            for folder in folders:
                self.link(folder)

    @property
    def hidden_path(self) -> Path:
        return self.data / HIDDEN_FILE

    def hidden(self) -> set:
        """Project folders taken off the list but kept on disk (absolute paths)."""
        data = read_json(self.hidden_path, [])
        return {x for x in data if isinstance(x, str)} if isinstance(data, list) else set()

    def show(self, path: Path):
        """A folder that is added or created again must not stay hidden."""
        with self.lock:
            hidden = self.hidden()
            if str(path.resolve()) in hidden:
                atomic_json(self.hidden_path, sorted(hidden - {str(path.resolve())}))

    def roots(self) -> list:
        """Every existing project folder on the list: those in the workspace, then linked ones."""
        roots = []
        try:
            roots = [p for p in self.workspace.iterdir() if (p / "text").is_dir()]
        except OSError:
            pass
        known = {p.resolve() for p in roots}
        for location in self.links().values():
            p = Path(location)
            if (p / "text").is_dir() and p.resolve() not in known:
                roots.append(p)
        hidden = self.hidden()
        return [p for p in roots if str(p.resolve()) not in hidden]

    def project_id(self, p: Path) -> str:
        workspace = getattr(self, "workspace", None)
        if workspace is None or p.resolve().parent == workspace:
            return p.name
        for known, location in self.links().items():
            if Path(location) == p.resolve():
                return known
        return p.name

    def project(self, project_id: str) -> Path:
        linked = self.links().get(project_id)
        if linked:
            result = Path(linked).resolve()
            if not (result / "text").is_dir():
                raise ValueError("The project folder was moved or deleted.")
            return result
        result = (self.workspace / project_id).resolve()
        if result.parent != self.workspace or not (result / "text").is_dir():
            raise ValueError("Project is outside the workspace or does not exist.")
        return result

    def resolve_location(self, location) -> Path:
        """Validate the folder a new project is created in; blank means the workspace."""
        if location is None or not str(location).strip():
            return self.workspace
        raw = Path(str(location).strip()).expanduser()
        if not raw.is_absolute():
            raise ValueError("Choose a full folder path for the project location.")
        if not raw.is_dir():
            raise ValueError("The project location does not exist. Choose an existing folder.")
        if not os.access(raw, os.W_OK | os.X_OK):
            raise ValueError("The project location is not writable. Choose another folder.")
        return raw.resolve()

    def set_credentials(self, keys):
        if not isinstance(keys, dict) or any(k not in PROVIDER_KEYS | {youtube_search.KEY} or not isinstance(v, str) or not v.strip() or len(v) > 2400 or any(ord(c) < 32 or ord(c) == 127 for c in v) for k, v in keys.items()):
            raise ValueError("Invalid provider credentials.")
        with self.lock:
            changed = self.credentials.get(youtube_search.KEY) != keys.get(youtube_search.KEY)
            self.credentials = dict(keys)
            if changed and hasattr(self, "_news"):
                self.news.youtube.reset()

    def state(self, p: Path):
        state = read_json(p / ".studio/state.json", {"stale": {}, "reviewed": {}, "settings": {}, "source": "", "events": []})
        if (p / ".studio/media-selection.json").exists():
            with self.lock:
                state = read_json(p / ".studio/state.json", state)
                media_catalog.recover_selection(p, state)
        if (state.get("agent_active") or {}).get("owner"):
            self.recover_agent(p, state)
        settings = state.get("settings", {})
        if "step2" in settings:
            settings["step2"] = segmentation_output(settings["step2"])
        for key in ("llm_server", "llm_model"):
            settings.get("step1", {}).pop(key, None)
        clear_retired_settings(settings)
        preferences = cli.merge(self.shared_settings(), state.get("project_overrides", {}))
        if preferences and not state.get("agent_active") and not self.running(self.project_id(p)):
            self.apply_settings(state, preferences)
        return state

    def shared_settings(self):
        settings = read_json(self.data / "production-settings.json", {})
        clear_retired_settings(settings)
        return settings

    def remember_settings(self, patch, *, legacy=None):
        if not isinstance(patch, dict) or any(section not in SETTINGS_SECTIONS or not isinstance(fields, dict)
                                              for section, fields in patch.items()):
            raise ValueError("Invalid production settings.")
        if patch.get("step3", {}).get("tts_provider", "bytedance") not in {"bytedance", local_voice.PROVIDER}:
            raise ValueError("Choose a supported voice source.")
        # References, manuscript input mode and per-video panel copy belong to the project.
        local_fields = {"step1": {"writing_mode"}, "three_by_four": {"title_text", "subtitle_text", "bottom_text"}}
        shared = self.shared_settings()
        # An explicit save in an older project can adopt its choices once. Later saves
        # only replace fields the user edited, even with several project tabs open.
        for section, fields in (legacy or {}).items():
            if section in SETTINGS_SECTIONS:
                for key, value in fields.items():
                    if key not in local_fields.get(section, ()):
                        shared.setdefault(section, {}).setdefault(key, value)
        for section, fields in patch.items():
            values = {k: v for k, v in fields.items() if k not in local_fields.get(section, ())}
            if values:
                shared.setdefault(section, {}).update(values)
        clear_retired_settings(shared)
        atomic_json(self.data / "production-settings.json", shared)

    @staticmethod
    def update_pinned_settings(state, patch):
        """A desktop edit can change an existing project override."""
        pinned = state.get("project_overrides", {})
        for section, fields in patch.items():
            if section in pinned:
                pinned[section].update({key: value for key, value in fields.items() if key in pinned[section]})

    def apply_settings(self, state, patch):
        if "video_codec" in patch.get("step5", {}):
            patch = {**patch, "step5": {k: v for k, v in patch["step5"].items() if k != "video_codec"}}
        old = state.setdefault("settings", {})
        if all(all(k in old.get(section, {}) and old[section][k] == v for k, v in fields.items())
               for section, fields in patch.items()):
            return
        effective = self.effective(state, include_run=False)
        stages = {"global": "3", "step2": "2", "step3": "3", "step4": "4",
                  "step5": "5", "subtitles": "5", "step6": "6", "motion_opening": "5"}
        for section, fields in patch.items():
            before = effective.get(section, {})
            after = {**before, **fields}
            old.setdefault(section, {}).update(fields)
            if section == "step2":
                before, after = segmentation_output(before), segmentation_output(after)
            changed = {k for k in after if after[k] != before.get(k)} - PROVIDER_SETTINGS
            if section == "global" and "opening_quote" in changed:
                self.update_opening(state, after["opening_quote"])
                changed.remove("opening_quote")
            if not changed:
                continue
            if section in stages:
                self.mark_stale(state, stages[section], "Production settings changed")
            elif section == "three_by_four":
                state["three_by_four_stale"] = True
            elif section == "step4_summary":
                state["summary_stale"] = True

    def effective(self, state, *, include_run=True):
        """Engine defaults, the project's current settings, then any one-run patch."""
        return cli.merge(self.defaults(), state.get("settings", {}), cli.overrides() if include_run else {})

    def persist(self, p: Path, state):
        clear_retired_settings(state.get("settings", {}))
        atomic_json(p / ".studio/state.json", state)

    def invalidate(self, state, stage, indices=None, project=None):
        if stage == "1":
            # The content summary is written from the manuscript. Recordings and visuals follow it only
            # through new segments, which then outdate just the segments whose text changed.
            state["summary_stale"] = True
            self.mark_stale(state, "2", "Step 1 changed")
            state["reviewed"].pop(stage, None)
            return
        for s in STAGES[STAGES.index(stage) + 1:]:
            # Covers consume text metadata, not voice or visuals. Recordings and visuals are independent:
            # both are made from the segment text, and assembly fits each visual to its recording.
            if (s == "6" and stage in {"3", "4", "5"}) or (stage == "3" and s == "4"):
                continue
            scoped = indices
            previous = state["stale"].get(s)
            scope = sorted(set(scoped) | set(previous["segments"])) if scoped and previous and previous["segments"] else scoped or []
            if previous and not previous["segments"]:
                scope = []
            state["stale"][s] = {"reason": f"Step {stage} changed", "segments": scope}
            state["reviewed"].pop(s, None)
        state["reviewed"].pop(stage, None)

    @staticmethod
    def mark_stale(state, stage, reason, indices=None):
        """Flag one step outdated: for these segments, or the whole step when none are named."""
        previous = state["stale"].get(stage)
        whole = not indices or (previous is not None and not previous["segments"])
        scope = [] if whole else sorted(set(indices) | set(previous["segments"] if previous else []))
        state["stale"][stage] = {"reason": reason, "segments": scope}
        state["reviewed"].pop(stage, None)

    def resegmented(self, state, before, after):
        """Later steps are outdated only where what they show or say changed: a segment whose text is
        unchanged keeps its recording and visual, and covers and the 3:4 panels follow only the text they print."""
        before, after = before or {}, after or {}
        old = {s.get("index"): s for s in before.get("segments", [])}
        new = after.get("segments", [])
        spoken = {s["index"] for s in new if (old.get(s["index"]) or {}).get("content") != s.get("content")}
        shown = spoken | {s["index"] for s in new if s["index"] in old and old[s["index"]].get("visualizer", "image") != s.get("visualizer", "image")}
        opening = self.opening_on(state)
        quote = opening and first_text(before.get("golden_quotes")) != first_text(after.get("golden_quotes"))
        if quote:
            # The opening (0) speaks the chosen golden quote; assembly draws it over the opening's background.
            self.mark_stale(state, "3", "Opening quote changed", [0])
        # The opening clip also shows the source name under the quote; it is not spoken.
        named = opening and str(before.get("source_name") or "").strip() != str(after.get("source_name") or "").strip()
        if spoken:
            self.mark_stale(state, "3", "Segment text changed", sorted(spoken))
        if shown:
            self.mark_stale(state, "4", "Segment text changed", sorted(shown))
        if spoken or shown or quote or named or len(new) != len(old):
            self.mark_stale(state, "5", "Segments changed")
        if cover_copy(before) != cover_copy(after):
            self.mark_stale(state, "6", "Cover text changed")
        panel = {**self.defaults().get("three_by_four", {}), **state.get("settings", {}).get("three_by_four", {})}
        if panel_copy(before, panel) != panel_copy(after, panel):
            state["three_by_four_stale"] = True
        state["reviewed"].pop("2", None)

    def direction_changed(self, state):
        """Every visual follows the shared direction, so a new one supersedes them."""
        self.invalidate(state, "4")
        state["stale"]["4"] = {"reason": "Content summary changed", "segments": []}

    @staticmethod
    def needs_summary(p: Path, state) -> bool:
        """Visuals create their shared direction first when it is missing. An outdated one stays
        until it is regenerated on purpose, since a new direction outdates every visual."""
        return not str(read_json(p / "text/mini_summary.json", {}).get("summary", "")).strip()

    def snapshot(self, p: Path, paths, label: str):
        revision = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        copied = []
        for path in paths:
            if not path.is_file() or not path.resolve().is_relative_to(p.resolve()) or ".studio" in path.relative_to(p).parts:
                continue
            relative = path.relative_to(p)
            dest = p / ".studio/history" / revision / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
            copied.append(relative.as_posix())
        state = self.state(p)
        state["events"].insert(0, {"id": revision, "label": label, "time": datetime.now().isoformat(), "files": copied})
        self.persist(p, state)
        return revision

    @staticmethod
    def scoped_media(paths, project, indices, opening=False):
        if indices is None:
            return paths
        selected = set(indices)
        result = []
        for path in paths:
            relative = str(path.relative_to(project)).replace("\\", "/")
            match = re.search(r"(?:voice_|segment_)(\d+)(?:\.|/|$)", relative)
            if match and int(match.group(1)) in selected or opening and Path(relative).name.startswith("opening"):
                result.append(path)
        return result

    def defaults(self):
        import yaml
        data = yaml.safe_load((self.engine / "config.example.yaml").read_text())
        sections = {DESKTOP_SECTIONS.get(k, k): v for k, v in data.items() if isinstance(v, dict)}
        if "step3" in sections:
            sections["step3"].setdefault("tts_provider", "bytedance")
        if "step4" in sections:
            # Match the desktop's existing motion worker limit unless a project sets one.
            sections["step4"]["motion_concurrency"] = 3
        if "step5" in sections:
            sections["step5"].setdefault("assembly_method", "agent")
            sections["step5"].setdefault("agent_skill", "content-led")
            # Agent editing may mix several library tracks instead of only the suggested one.
            sections["step5"].setdefault("agent_music_mix", True)
            # Music is licensed and not always bundled; the engine silently skips a missing track,
            # so start new projects without one rather than with a track that cannot play.
            track = str(sections["step5"].get("bgm_filename") or "")
            if not track or Path(track).name != track or not (self.engine / "music" / track).is_file():
                sections["step5"]["bgm_filename"] = None
        if "step6" in sections:
            sections["step6"].setdefault("cover_method", "agent")
        sections["agents"] = {"default": "agy"}
        return {k: v for k, v in sections.items() if k in SETTINGS_SECTIONS}

    def google_adc_status(self):
        """The last Google Cloud login check, kept across restarts."""
        return read_json(self.data / GOOGLE_CHECK_FILE, {})

    def check_google_adc(self, body):
        models = sorted({str(m).strip() for m in body.get("models") or [] if str(m).strip()}) or ["gemini-nano-banana-3"]
        step_file = self.data / GOOGLE_CHECK_PROGRESS
        step_file.unlink(missing_ok=True)
        request = json.dumps({"engine": str(self.engine), "models": models, "progress": str(step_file)}, ensure_ascii=False)
        try:
            # Its own process: Google's libraries stay out of the service, and a stalled network call is bounded.
            # On Windows, inheriting the native host's shutdown pipe can block Python at startup.
            completed = subprocess.run([sys.executable, str(Path(__file__).with_name("google_check.py")), request],
                                       stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                                       errors="replace", timeout=90,
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            results = [value for value in child_json(completed.stdout) if "ok" in value]
            result = results[-1] if results else {"ok": False, "message": "The check stopped unexpectedly: " + completed.stderr.strip()[-300:]}
        except subprocess.TimeoutExpired:
            # The check records each step in a file before starting it, so a stall says which one it was on.
            try:
                step = step_file.read_text(encoding="utf-8").strip()
            except OSError:
                step = ""
            result = {"ok": False, "message": GOOGLE_STALLED.get(step, GOOGLE_STALLED["process"])}
        step_file.unlink(missing_ok=True)
        result["checked"] = datetime.now().astimezone().isoformat(timespec="seconds")
        atomic_json(self.data / GOOGLE_CHECK_FILE, result)
        return result

    def components(self):
        """The programs production relies on, and whether each ships with the app."""
        bundle = self.engine.parent
        found = {
            "Python": sys.executable,
            "Node.js": shutil.which("node"),
            "Browser libraries": os.environ.get("AIGC_MOTION_MODULES"),
            "Chrome Headless Shell": os.environ.get("AIGC_BROWSER_PATH"),
            "FFmpeg": shutil.which("ffmpeg"),
            "FFprobe": shutil.which("ffprobe"),
        }
        # The browser libraries are a node_modules folder; everything else is a program.
        present = lambda name, path: all((Path(path) / package / "package.json").is_file() for package in MOTION_PACKAGES) \
            if name == "Browser libraries" else Path(path).is_file()
        result = []
        for name, path in found.items():
            available = bool(path) and present(name, path)
            result.append({"name": name, "path": path if available else None,
                           "bundled": available and Path(path).resolve().is_relative_to(bundle)})
        return result

    def bootstrap(self):
        skills = [p.parent.name for p in sorted((self.library_root / "skills/step1").glob("*/SKILL.md"))]
        return {"default_location": str(self.workspace), "library_folder": str(self.library_root), "defaults": self.defaults(), "skills": skills, "voices": self.voices(),
                "library": self.library.catalog(), **self.music(), "components": self.components()}

    def voices(self):
        saved = read_json(self.data / VOICES_FILE, {"voices": [DEFAULT_VOICE.copy()]})
        if not isinstance(saved, dict) or not isinstance(saved.get("voices"), list) or any(
            not isinstance(voice, dict) or not isinstance(voice.get("id"), str) or not isinstance(voice.get("name"), str)
            for voice in saved.get("voices", [])
        ):
            raise ValueError("The saved voice library is invalid.")
        return saved["voices"]

    def uses_local_voice(self, state):
        return self.effective(state).get("step3", {}).get("tts_provider") == local_voice.PROVIDER

    def voice_problem(self, detail):
        if not self.uses_local_voice(detail["state"]):
            return None
        status = self.local_voice.status()
        if status["state"] == "unsupported":
            return status["error"]
        if status["state"] != "ready":
            return "Install VoxCPM2 in Step 3 before generating recordings."
        if not detail["voice_reference"]:
            return "Choose a reference recording in Step 3 before generating recordings."
        return None

    def import_voice_reference(self, project_id, name, source, length):
        p = self.project(project_id)
        name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
        suffix = Path(name).suffix.lower()
        if not name or len(name) > 255 or suffix not in local_voice.REFERENCE_FORMATS:
            raise ValueError("Choose a supported audio file for the reference recording.")
        if not 0 < length <= local_voice.REFERENCE_LIMIT:
            raise ValueError("Choose a reference audio file up to 64 MB.")
        folder = p / ".studio" / "voice-references"
        with self.lock:
            if self.busy(project_id):
                raise Conflict("Stop production before changing its settings.")
            folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder) as work:
            upload, converted = Path(work) / f"audio{suffix}", Path(work) / "reference.wav"
            with upload.open("wb") as out:
                while length:
                    chunk = source.read(min(length, 1024 * 1024))
                    if not chunk:
                        raise ValueError("The reference recording upload was interrupted.")
                    out.write(chunk)
                    length -= len(chunk)
            local_voice.prepare_reference(upload, converted)
            with self.lock:
                if self.busy(project_id):
                    raise Conflict("Stop production before changing its settings.")
                state = self.state(p)
                previous = local_voice.reference(p, state)
                ident = uuid.uuid4().hex
                state["voice_reference"] = {"id": ident, "name": name}
                if self.uses_local_voice(state):
                    self.mark_stale(state, "3", "Reference recording changed")
                target = folder / f"{ident}.wav"
                converted.replace(target)
                try:
                    self.persist(p, state)
                except OSError:
                    target.unlink(missing_ok=True)
                    raise
                if previous:
                    previous.unlink(missing_ok=True)
                return self.detail(project_id)

    def save_voice(self, body):
        if not isinstance(body, dict):
            raise ValueError("Enter a voice ID and a name.")
        voice_id, name = body.get("id"), body.get("name")
        if not isinstance(voice_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", voice_id.strip()):
            raise ValueError("Enter a valid voice ID (letters, numbers, underscores or hyphens).")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80 or any(ord(c) < 32 for c in name):
            raise ValueError("Enter a voice name between 1 and 80 characters.")
        voice = {"id": voice_id.strip(), "name": name.strip()}
        with self.lock:
            voices = self.voices()
            index = next((i for i, item in enumerate(voices) if item["id"] == voice["id"]), None)
            if index is None:
                if len(voices) >= 500:
                    raise ValueError("The voice library can contain up to 500 voices.")
                voices.append(voice)
            else:
                voices[index] = voice
            atomic_json(self.data / VOICES_FILE, {"voices": voices})
        return {"voices": voices}

    def delete_voice(self, body):
        voice_id = body.get("id")
        with self.lock:
            voices = [voice for voice in self.voices() if voice["id"] != voice_id]
            fallback = voices[0]["id"] if voices else DEFAULT_VOICE["id"]
            current = self.shared_settings().get("step3", {}).get("voice", DEFAULT_VOICE["id"])
            if current == voice_id:
                self.remember_settings({"step3": {"voice": fallback}})
            else:
                fallback = current
            atomic_json(self.data / VOICES_FILE, {"voices": voices})
            return {"voices": voices, "fallback": fallback}

    def music(self):
        """Background music: the bundled tracks, then the ones the user added."""
        listing = lambda folder: sorted(f.name for f in folder.glob("*") if f.is_file() and f.suffix.lower() in MUSIC) if folder.is_dir() else []
        bundled, added = listing(self.engine / "music"), listing(self.music_root)
        return {"music": bundled + [name for name in added if name not in bundled], "user_music": added}

    def music_file(self, name):
        name = str(name or "")
        if not name or Path(name).name != name:
            raise ValueError("Choose a music track from the list.")
        for folder in (self.engine / "music", self.music_root):
            if (folder / name).is_file() and (folder / name).suffix.lower() in MUSIC:
                return folder / name
        raise ValueError("This music track is no longer available.")

    def import_music(self, body):
        """Copy a music file into the app's music folder, where every project can use it."""
        source = Path(str(body.get("path") or "")).expanduser()
        if not source.is_absolute() or not source.is_file():
            raise ValueError("Choose a music file.")
        if source.suffix.lower() not in MUSIC:
            raise ValueError("Choose an MP3, WAV, M4A, AAC or FLAC file.")
        self.music_root.mkdir(parents=True, exist_ok=True)
        taken = set(self.music()["music"])
        name, number = source.name, 2
        while name in taken:
            name = f"{source.stem} ({number}){source.suffix}"
            number += 1
        shutil.copy2(source, self.music_root / name)
        return {"name": name, **self.music()}

    def panel_preview(self, project_id):
        """Draw the 3:4 copy's panels around a frame of the video (or of a segment), with the saved settings."""
        p = self.project(project_id)
        request = {"engine": str(self.engine), "project": str(p), "step": "5", "mode": "preview",
                   "settings": self.state(p).get("settings", {}), "output": PANEL_PREVIEW}
        environment = {**os.environ, LIBRARY_ENV: str(self.library_root)}
        with self.preview_lock:
            result = subprocess.run([sys.executable, "-u", str(Path(__file__).with_name("runner.py")), json.dumps(request, ensure_ascii=False)],
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", timeout=120, env=environment)
        outcome = next((json.loads(line[len("STUDIO_RESULT:"):]) for line in reversed(result.stdout.splitlines()) if line.startswith("STUDIO_RESULT:")), None)
        if not outcome or not outcome.get("success"):
            raise ValueError((outcome or {}).get("message") or "The 3:4 preview could not be drawn.")
        return {"path": PANEL_PREVIEW, "source": outcome.get("source")}

    def open_existing(self, body):
        """Add a project folder from elsewhere (another computer, a backup, the CLI) to the list."""
        location = Path(str(body.get("path") or "")).expanduser()
        if not location.is_absolute() or not (location / "text").is_dir():
            raise ValueError("Choose a production folder. It contains a text folder.")
        location = location.resolve()
        self.show(location)  # Opening a project that was removed from the list brings it back.
        return {"id": location.name if location.parent == self.workspace else self.link(location), "path": str(location)}

    def remove_projects(self, body):
        """Take projects off the list; optionally delete their folders from disk.

        Removing keeps every file. Deleting is permanent and only applies to folders
        the list showed (a workspace folder or a project the user created or opened).
        """
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise ValueError("Choose the projects to remove.")
        delete_files = body.get("delete_files") is True
        with self.lock:
            targets = []
            for project_id in dict.fromkeys(ids):
                p = self.project(project_id)
                if self.busy(project_id):
                    raise Conflict("Stop the running job or agent before removing a project.")
                if delete_files and (p == self.workspace or any(keep.is_relative_to(p) for keep in (self.workspace, self.engine, self.data)) or p.parent == p):
                    raise ValueError("This folder is not safe to delete.")
                targets.append((project_id, p))
            links, hidden, removed, failed = self.links(), self.hidden(), [], []
            for project_id, p in targets:
                if delete_files:
                    try:
                        shutil.rmtree(p)
                    except OSError:
                        failed.append(p.name)
                        continue
                    hidden.discard(str(p))
                elif project_id not in links:
                    hidden.add(str(p))  # Listed because it sits in the workspace: hide, keep the files.
                links.pop(project_id, None)
                removed.append(project_id)
            atomic_json(self.links_path, links)
            atomic_json(self.hidden_path, sorted(hidden))
        if failed:
            raise ValueError("Some project folders could not be deleted. Close anything using them and try again.")
        return {"removed": removed, "projects": self.projects()}

    def projects(self):
        result = []
        for p in self.roots():
            project_id = self.project_id(p)
            outside = p.resolve().parent != self.workspace
            try:
                raw = read_json(p / "text/raw.json", {})
                script = read_json(p / "text/script.json", {})
                name = read_json(p / ".studio/state.json", {}).get("name") or p.name
                result.append({"id": project_id, "name": (raw.get("video_titles") or [name])[0], "source_name": raw.get("source_name") or name, "segments": len(script.get("segments", [])), "modified": p.stat().st_mtime, "path": str(p), "linked": outside})
            except OSError:
                result.append({"id": project_id, "name": p.name, "source_name": p.name, "problem": "Cannot open this folder", "segments": 0, "modified": 0, "path": str(p), "linked": outside})
            except (ValueError, TypeError):
                result.append({"id": project_id, "name": p.name, "source_name": p.name, "problem": "Needs repair", "segments": 0, "modified": p.stat().st_mtime, "path": str(p), "linked": outside})
        return sorted(result, key=lambda p: p["id"])

    def asset(self, p, folder, stem, extensions):
        for ext in extensions:
            candidate = p / folder / (stem + ext)
            if candidate.is_file():
                return candidate
        return None

    def sync_takes(self, p, state, script=None):
        """Bring every part's takes up to date and keep each segment's visualizer in line with its take.

        Returns the parts' selections (0 is the opening) and whether script.json changed."""
        script = script if script is not None else read_json(p / "text/script.json", {})
        selections = state.setdefault("takes", {})
        changed = False
        parts = [0, *(int(s["index"]) for s in script.get("segments", []))]
        takes.keep_background(p)
        for index in parts:
            current = selections.get(str(index))
            if current in state.get("media_bindings", {}):
                # An unexpected replacement must never become an approved, untracked take.
                continue
            selection = takes.sync(p, index, current)
            if selection:
                selections[str(index)] = selection
            else:
                selections.pop(str(index), None)
            kind = takes.kind_of(selection)
            segment = next((s for s in script.get("segments", []) if s.get("index") == index), None) if index else None
            if segment is not None and kind and segment.get("visualizer", "image") != kind:
                segment["visualizer"] = kind
                changed = True
        if changed:
            atomic_json(p / "text/script.json", script)
            state.setdefault("hashes", {})["script"] = fingerprint(p / "text/script.json")
        return selections, changed

    def select(self, p, state, index, selection):
        """Use one take for a part; None leaves the part without a visual until one is made."""
        selections = state.setdefault("takes", {})
        if selection:
            selections[str(index)] = selection
        else:
            selections.pop(str(index), None)
        takes.place(p, index, selection)

    def use_visual_files(self, p, state, idx, visualizer) -> bool:
        """A segment that changes type uses its newest take of that type; True when it has a visual."""
        take = takes.newest(p, idx, "motion" if visualizer == "hf" else "still",
                            exclude=state.get("media_bindings", {}))
        self.select(p, state, idx, take)
        return takes.ready(p, idx, take)

    def motion_folder(self, p, state, index, take=None):
        """The motion clip a render or a Agent session works on: the given take, else the selected one."""
        take = take or state.get("takes", {}).get(str(index))
        if take in state.get("media_bindings", {}):
            return None
        found = takes.find(p, index, take) if take else None
        return found["dir"] if found and found["kind"] == "motion" else None

    def detail(self, project_id):
        p = self.project(project_id)
        with self.lock:
            state = self.state(p)
            raw = read_json(p / "text/raw.json", {})
            script = read_json(p / "text/script.json", {})
            summary = read_json(p / "text/mini_summary.json", {})
            hashes = {k: fingerprint(p / "text" / v) for k, v in TEXT_FILES.items()}
            old = state.get("hashes", {})
            for key, stage in [("raw", "1"), ("script", "2")]:
                if old.get(key) is not None and old[key] != hashes[key]:
                    self.invalidate(state, stage)
            if old.get("summary") is not None and old["summary"] != hashes["summary"]:
                self.direction_changed(state)
            state["hashes"] = hashes
            self.persist(p, state)
            selections, _ = self.sync_takes(p, state, script)
            hashes["script"] = state["hashes"]["script"] = fingerprint(p / "text/script.json")
            segments = []
            relative = lambda f: f.relative_to(p).as_posix() if f else None
            parts = {}
            bound = media_catalog.active(state)
            for index in [0] + [int(s["index"]) for s in script.get("segments", [])]:
                listed = [takes.describe(p, t) for t in takes.listing(p, index)]
                for item in listed:
                    if item["id"] in state.get("media_bindings", {}):
                        item["library"] = True
                chosen = next((t for t in listed if t["id"] == selections.get(str(index))), None)
                placed = takes.placed(p, index, takes.STILLS + takes.VIDEOS)
                parts[index] = {"binding": bound.get(index), "takes": listed, "take": chosen["id"] if chosen else None, "visual": relative(placed[0]) if placed else None,
                                # The sequence shows the selected take: a still, or a motion clip's keyframe.
                                "poster": chosen["poster"] if chosen else None, "motion": chosen.get("motion") if chosen else None}
            for s in script.get("segments", []):
                idx = int(s["index"])
                audio = self.asset(p, "voice", f"voice_{idx}", [".wav"])
                part = parts[idx]
                segments.append({**s, **part, "audio": relative(audio), "duration": duration(audio),
                                 "composition": part["motion"]["composition"] if part["motion"] else None})
            # Later steps use what is in the engine's place; takes that are not selected do not outdate them.
            artifact_paths = [f for folder in ["images", "voice"] for f in (p / folder).rglob("*") if f.is_file() and f.suffix.lower() in MEDIA
                              and not f.relative_to(p).as_posix().startswith(takes.ROOT + "/")]
            artifact_paths += [f for f in p.iterdir() if f.is_file() and f.suffix.lower() in MEDIA]
            assets = {f.relative_to(p).as_posix(): f"{f.stat().st_mtime_ns}:{f.stat().st_size}" for f in artifact_paths}
            previous = state.get("assets")
            if previous is not None:
                changes = {k for k in previous.keys() | assets.keys() if previous.get(k) != assets.get(k)}
                for prefix, stage in [("voice/", "3"), ("images/", "4")]:
                    # Only a segment's own media (or the opening's, index 0) makes later steps outdated;
                    # files such as voice/字幕.srt belong to no segment.
                    indices = sorted({i for k in changes if k.startswith(prefix) and (i := segment_of(k)) is not None})
                    if indices:
                        self.invalidate(state, stage, indices, project=p)
            state["assets"] = assets
            opening_audio = self.asset(p, "voice", "opening", [".wav"])
            covers = [f.relative_to(p).as_posix() for f in sorted(p.glob("cover_*")) if f.suffix.lower() in MEDIA and f.is_file()]
            ready = {"1": bool(str(raw.get("content") or "").strip()), "2": bool(segments),
                     "3": bool(segments) and all(s["audio"] for s in segments),
                     "4": bool(segments) and all(s["visual"] for s in segments),
                     "5": (p / "final_video.mp4").is_file(), "6": bool(covers)}
            if self.opening_on(state):
                ready["3"] = ready["3"] and bool(opening_audio)
                ready["4"] = ready["4"] and bool(parts[0]["visual"])
            self.persist(p, state)
            # New takes, keyframes and compositions refresh the app without outdating later steps.
            settings = self.effective(state)
            # Assembly renders the opening clip; it is reused while its quote, source name and background stay the same.
            for segment in segments:
                segment["playback_seconds"] = media_catalog.expected_duration(segment, settings)
            if bound:
                state["media_issues"] = media_catalog.problems(self.news.store, state, segments, settings)
                if state["stale"].get("4", {}).get("reason") == "Content summary changed":
                    pending = [s["index"] for s in segments if s["index"] not in bound]
                    if self.opening_on(state):
                        pending.insert(0, 0)
                    old_indices = state["stale"]["4"]["segments"]
                    if old_indices:
                        pending = [i for i in pending if i in old_indices]
                    if pending:
                        state["stale"]["4"]["segments"] = pending
                    else:
                        state["stale"].pop("4")
                    self.persist(p, {k:v for k,v in state.items() if k != "media_issues"})
            else:
                state.pop("media_issues", None)
            opening_clip = opening.current(p, settings.get("motion_opening", {}))
            cover_design = cover_designs.detail(p, state.get("cover_design"), settings, cover_copy(raw if raw.get("content") else script))
            assembly_edit = None
            if state.get("assembly_edit"):
                try:
                    edit_source = editing.materials(self, p, settings)
                except (ValueError, OSError, KeyError):
                    edit_source = {}
                assembly_edit = editing.detail(p, state["assembly_edit"], edit_source)
            voice_reference = state["voice_reference"]["name"] if local_voice.reference(p, state) else None
            revision = hashlib.sha256(json.dumps([hashes, assets, parts, state["stale"], state["reviewed"], state.get("settings"), state.get("source"), state.get("summary_stale"), state.get("three_by_four_stale"), cover_design, assembly_edit, voice_reference, state.get("brief"), state.get("brief_review")], sort_keys=True).encode()).hexdigest()
            return {"id": project_id, "revision": revision, "path": str(p), "raw": raw, "script": script, "summary": summary, "hashes": hashes, "segments": segments, "state": state, "ready": ready, "covers": covers, "cover_design": cover_design, "assembly_edit": assembly_edit, "voice_reference": voice_reference, "opening": {"visual": parts[0]["visual"], "takes": parts[0]["takes"], "take": parts[0]["take"], "poster": parts[0]["poster"], "audio": opening_audio.relative_to(p).as_posix() if opening_audio else None, "duration": duration(opening_audio),
                                                  "clip": opening_clip.relative_to(p).as_posix() if opening_clip else None}, "exports": [f for f in ["final_video.mp4", "final_video_3x4.mp4"] if (p / f).is_file()]}

    @staticmethod
    def beside(a, b):
        """Work on these two steps does not wait for each other: covers, and recordings, visuals or assembly."""
        return (a == "6" and b in BESIDE_COVERS) or (b == "6" and a in BESIDE_COVERS)

    def running(self, project_id, step=None, own=False):
        """A job is running that work on this step (or, without one, on anything in the project) waits for.
        An automatic run holds its project between its jobs too; `own` is the run starting its next job."""
        return any(j["project"] == project_id and j["status"] in {"running", "cancelling"} and not (step and self.beside(step, j["step"]))
                   for j in self.jobs.values()) or (not own and autorun.active(self, project_id))

    def busy(self, project_id, step=None, own=False):
        return self.running(project_id, step, own) or bool(self.state(self.project(project_id)).get("agent_active"))

    def save(self, project_id, body, *, own=False):
        p = self.project(project_id)
        with self.lock:
            if self.busy(project_id, own=own):
                raise Conflict("Stop the running job or agent before editing its outputs.")
            kind = body["kind"]
            path = p / "text" / TEXT_FILES[kind]
            if body.get("expected_hash") != fingerprint(path):
                raise Conflict("This file changed outside the editor. Refresh before saving; your draft is kept.")
            value = dict(body["value"])
            previous = read_json(path, {})
            script_path = p / "text/script.json"
            script = read_json(script_path) if kind == "raw" else None
            visual_only = False
            if kind == "raw":
                content = value.get("content", "")
                if not isinstance(content, str):
                    raise ValueError("The manuscript cannot be empty.")
                empty_draft = not content.strip()
                # Before the first manuscript, metadata can be saved without blocking
                # the writing agent. Never erase existing narration with an empty draft.
                if empty_draft and (str(previous.get("content") or "").strip() or
                                    isinstance(script, dict) and script.get("segments")):
                    raise ValueError("The manuscript cannot be empty.")
                value["content"] = "" if empty_draft else content
                if not isinstance(value.get("source_name"), str) or (not empty_draft and not value["source_name"].strip()):
                    raise ValueError("The source name cannot be empty.")
                value["source_name"] = value["source_name"].strip()
                selections = body.get("selections", {})
                if not isinstance(selections, dict) or any(k not in METADATA_FIELDS for k in selections):
                    raise ValueError("Invalid generation choices. Refresh and select your candidates again.")
                for k in METADATA_FIELDS:
                    if not isinstance(value.get(k), list) or any(not isinstance(x, str) for x in value[k]):
                        raise ValueError(f"{k} must contain text candidates.")
                    choice = selections.get(k, 0 if value[k] else None)
                    if not value[k] and choice is None:
                        continue
                    if type(choice) is not int or not 0 <= choice < len(value[k]):
                        raise ValueError("Invalid generation choices. Refresh and select your candidates again.")
                    if not value[k][choice].strip():
                        raise ValueError("A selected candidate cannot be empty. Enter text or remove its box.")
                    # Every existing stage and the DOCX bridge use the first candidate.
                    # Keep alternatives, but persist the GUI choice as the primary input.
                    value[k] = [value[k][choice], *value[k][:choice], *value[k][choice + 1:]]
                value["total_length"] = len(value["content"])
            elif kind == "script":
                if not value.get("segments"):
                    raise ValueError("The script needs at least one segment.")
                for i, s in enumerate(value["segments"], 1):
                    if s.get("index") != i or not str(s.get("content", "")).strip() or s.get("visualizer", "image") not in {"image", "hf"}:
                        raise ValueError("Segments must have consecutive indices, text, and image/hf visualizer.")
                    s["length"] = len(s["content"])
                value["actual_segments"] = len(value["segments"])
                value["total_length"] = sum(s["length"] for s in value["segments"])
                before = previous.get("segments", [])
                locked = media_catalog.active(self.state(p))
                if any(a["index"] in locked and a.get("visualizer", "image") != b.get("visualizer", "image")
                       for a, b in zip(before, value["segments"])):
                    raise Conflict("Release the library visual before switching generation mode.")
                visual_only = len(before) == len(value["segments"]) and all(a.get("index") == b.get("index") and a.get("content") == b.get("content") for a, b in zip(before, value["segments"])) and any(a.get("visualizer", "image") != b.get("visualizer", "image") for a, b in zip(before, value["segments"]))
            elif not str(value.get("summary", "")).strip():
                raise ValueError("The content summary cannot be empty.")
            if editable(value) == editable(previous):
                # Nothing changed (for example a switch flipped and flipped back): later steps stay current.
                return self.detail(project_id)
            # Titles, cover text, quotes and the source name reach the segments right away; only new manuscript text needs segmenting again.
            synced = {**script, **{k: value[k] for k in (*METADATA_FIELDS, "source_name")}} if isinstance(script, dict) else None
            if synced == script:
                synced = None
            self.snapshot(p, [path, script_path] if synced else [path], f"Before editing {kind}")
            atomic_json(path, value)
            if synced:
                atomic_json(script_path, synced)
            state = self.state(p)
            if kind == "summary":
                state.pop("summary_stale", None)
                self.direction_changed(state)
            else:
                stage = {"raw": "1", "script": "2"}[kind]
                switched = {}
                if kind == "script":
                    kinds = {s.get("index"): s.get("visualizer", "image") for s in before}
                    switched = {s["index"]: self.use_visual_files(p, state, s["index"], s.get("visualizer", "image"))
                                for s in value["segments"] if s["index"] in kinds and kinds[s["index"]] != s.get("visualizer", "image")}
                if visual_only:
                    self.invalidate(state, "4", body.get("segments"))
                    # A segment that already has the other kind of visual (a set-aside still, a current render) is ready.
                    self.mark_visual_switch(state, switched)
                elif kind == "script":
                    self.resegmented(state, previous, value)
                    state["stale"].pop(stage, None)
                else:
                    if synced:
                        self.resegmented(state, script, synced)
                        state.setdefault("hashes", {})["script"] = fingerprint(script_path)
                    if value.get("content", "") != previous.get("content", ""):
                        self.invalidate(state, stage)
                    state["stale"].pop(stage, None)
            state.setdefault("hashes", {})[kind] = fingerprint(path)
            self.persist(p, state)
        return self.detail(project_id)

    @staticmethod
    def mark_visual_switch(state, switched):
        """Visuals still to make are outdated; ready ones drop reasons that only concerned their old type."""
        stale = state["stale"].get("4")
        pending = sorted(i for i, ready in switched.items() if not ready)
        if pending:
            if not stale:
                state["stale"]["4"] = {"reason": "Visual type changed", "segments": pending}
            elif stale["segments"]:
                stale["segments"] = sorted(set(stale["segments"]) | set(pending))
        elif stale and stale["segments"] and stale["reason"] in TYPE_REASONS:
            stale["segments"] = [i for i in stale["segments"] if i not in switched]
            if not stale["segments"]:
                state["stale"].pop("4")

    def select_take(self, project_id, body):
        """Use one of a part's stills or motion clips; the others are kept."""
        p = self.project(project_id)
        index, take = body.get("index"), body.get("take")
        if type(index) is not int or not isinstance(take, str):
            raise ValueError("Choose a segment and one of its images or motion clips.")
        with self.lock:
            if self.running(project_id):
                raise Conflict("Wait for the running job to finish before changing a segment's visual.")
            state = self.state(p)
            active = state.get("agent_active")
            if active and (active["step"] != "4" or index in (active.get("indices") or [])):
                raise Conflict("Finish the Agent session before changing this segment's visual.")
            script = read_json(p / "text/script.json", {})
            segment = next((s for s in script.get("segments", []) if s.get("index") == index), None)
            if index != 0 and segment is None:
                raise ValueError(f"Segment {index} does not exist.")
            self.sync_takes(p, state, script)
            if not takes.find(p, index, take):
                raise ValueError("This image or motion clip is no longer in the project. Refresh and choose again.")
            if state["takes"].get(str(index)) == take:
                return self.detail(project_id)
            if index in media_catalog.active(state):
                raise Conflict("Release the library visual before switching versions.")
            binding = state.get("media_bindings", {}).get(take)
            if binding:
                if not media_catalog.allowed(self.news.store, binding):
                    raise Conflict("Check media permissions in the library.")
                binding["previous"] = state["takes"].get(str(index))
                media_catalog.select_and_commit(self, p, state, index, take, binding)
                return self.detail(project_id)
            before = takes.kind_of(state["takes"].get(str(index)))
            self.select(p, state, index, take)
            self.sync_takes(p, state, script)
            ready = takes.ready(p, index, take)
            self.invalidate(state, "4", [index])
            # The opening's versions are all backgrounds, so only a segment can switch type.
            if index and before != takes.kind_of(take):
                self.mark_visual_switch(state, {index: ready})
            elif index and not ready:
                self.mark_visual_switch(state, {index: False})
            self.persist(p, state)
        return self.detail(project_id)

    def delete_take(self, project_id, body):
        """Remove one still, background, or motion clip a part no longer needs; Revision history keeps a copy."""
        p = self.project(project_id)
        index, take = body.get("index"), body.get("take")
        if type(index) is not int or not isinstance(take, str):
            raise ValueError("Choose a segment and one of its images or motion clips.")
        with self.lock:
            if self.running(project_id):
                raise Conflict("Wait for the running job to finish before deleting a version.")
            state = self.state(p)
            active = state.get("agent_active")
            if active and (active["step"] != "4" or index in (active.get("indices") or [])):
                raise Conflict("Finish the Agent session before deleting this segment's versions.")
            self.sync_takes(p, state)
            self.persist(p, state)
            found = takes.find(p, index, take)
            if not found:
                raise ValueError("This image or motion clip is no longer in the project. Refresh and choose again.")
            if state["takes"].get(str(index)) == take:
                raise Conflict("This version is in use. Choose another one before deleting it.")
            files = [f for f in found["dir"].rglob("*") if f.is_file()] if found["dir"] else [found["file"]]
            self.snapshot(p, files, "Before deleting a version of the opening" if index == 0 else f"Before deleting a version of segment {index}")
            if found["dir"]:
                shutil.rmtree(found["dir"])
            else:
                found["file"].unlink()
        return self.detail(project_id)

    def delete_cover(self, project_id, body):
        """Remove any cover, choosing a remaining candidate; Revision history keeps a copy."""
        p = self.project(project_id)
        with self.lock:
            if self.running(project_id, "6"):
                raise Conflict("Wait for the running job to finish before deleting a cover.")
            covers = self.detail(project_id)["covers"]
            path = body.get("path")
            if path not in covers:
                raise ValueError("This cover is no longer in the project. Refresh and choose again.")
            state = self.state(p)
            if state.get("agent_active"):
                raise Conflict("Finish the Agent session first.")
            # Without a saved choice, the first candidate is the cover in use.
            chosen = state.get("selected_cover") if state.get("selected_cover") in covers else covers[0]
            self.snapshot(p, [p / path], "Before deleting a cover")
            (p / path).unlink()
            remaining = [cover for cover in covers if cover != path]
            state = self.state(p)
            if state.get("selected_cover") not in remaining:
                if remaining:
                    state["selected_cover"] = remaining[0]
                else:
                    state.pop("selected_cover", None)
            if path == chosen:
                state["reviewed"].pop("6", None)
            self.persist(p, state)
        return self.detail(project_id)

    def writing_options(self, state):
        settings = self.effective(state).get("step1", {})
        source = state.get("source", "")
        return {"mode": settings.get("writing_mode", "source" if source else "direct"), "source": source,
                "agent_skill": str(settings.get("agent_skill", "book-seller"))}

    def set_opening(self, project_id, body):
        p = self.project(project_id)
        enabled = body.get("enabled")
        if type(enabled) is not bool:
            raise ValueError("Invalid opening quote setting.")
        with self.lock:
            if self.busy(project_id):
                raise Conflict("Stop production before changing its settings.")
            state = self.state(p)
            previous = self.opening_on(state)
            if "expected" in body and body["expected"] != previous:
                raise Conflict("Opening quote setting changed elsewhere. Refresh before changing it.")
            if previous != enabled:
                state.setdefault("settings", {}).setdefault("global", {})["opening_quote"] = enabled
                self.update_opening(state, enabled)
                patch = {"global": {"opening_quote": enabled}}
                self.update_pinned_settings(state, patch)
                self.remember_settings(patch)
                self.persist(p, state)
        return self.detail(project_id)

    @staticmethod
    def update_opening(state, enabled):
        # Switching inclusion changes the assembly, not the narration,
        # context, covers, or existing segment recordings/visuals.
        state["stale"]["5"] = {"reason": "Opening quote usage changed", "segments": []}
        state["reviewed"].pop("5", None)
        for stage in ["3", "4"]:
            stale = state["stale"].get(stage)
            if not enabled and stale and stale["segments"] and 0 in stale["segments"]:
                state.setdefault("disabled_opening_stale", {})[stage] = {"reason": stale["reason"], "segments": [0]}
                stale["segments"] = [i for i in stale["segments"] if i != 0]
                if not stale["segments"]:
                    state["stale"].pop(stage)
            elif enabled:
                suspended = state.get("disabled_opening_stale", {}).pop(stage, None)
                if suspended:
                    state["reviewed"].pop(stage, None)
                    if stale is None:
                        state["stale"][stage] = suspended
                    elif stale["segments"]:
                        stale["segments"] = sorted(set(stale["segments"]) | {0})

    def save_writing(self, project_id, body):
        p = self.project(project_id)
        with self.lock:
            if self.busy(project_id):
                raise Conflict("Stop production before changing its settings.")
            state = self.state(p)
            previous = self.writing_options(state)
            if "expected" in body and body["expected"] != previous:
                raise Conflict("Writing setup changed elsewhere. Reload the project before saving.")
            options = body.get("options", {})
            if set(options) != set(previous) or options.get("mode") not in {"source", "direct"} or any(not isinstance(v, str) for v in options.values()):
                raise ValueError("Invalid writing setup.")
            if options != previous:
                patch = {"writing_mode": options["mode"], "agent_skill": options["agent_skill"]}
                state.setdefault("settings", {}).setdefault("step1", {}).update(patch)
                self.update_pinned_settings(state, {"step1": patch})
                if options["agent_skill"] != previous["agent_skill"]:
                    self.remember_settings({"step1": {"agent_skill": options["agent_skill"]}})
                state["source"] = options["source"]
                # Setup applies to the next writing session. Preserve the current
                # manuscript and its review state until it is actually rewritten.
                self.persist(p, state)
        return self.detail(project_id)

    def create(self, body, *, cli_project=False):
        settings = body.get("settings", {})
        source_value = body.get("source") or ""
        if cli_project:
            settings = cli.validate_settings(self, settings, cli.merge(self.defaults(), self.shared_settings()))
        mode = settings.get("step1", {}).get("writing_mode", "source" if source_value else "direct")
        if mode not in {"source", "direct"}:
            raise ValueError("Invalid writing setup.")
        if mode == "source" and (not source_value or not Path(source_value).exists()):
            raise ValueError("Source document or folder does not exist.")
        source = str(Path(source_value).resolve()) if source_value else ""
        title = re.sub(r'[\\/:*?"<>|]', "_", str(body.get("name") or (Path(source).stem if source else "Untitled"))).strip().strip(".").strip()[:80] or "Untitled"
        parent = self.resolve_location(body.get("location"))
        # The folder is named after the project; a repeat name gets a numeric suffix.
        for attempt in range(1, 1000):
            p = parent / (title if attempt == 1 else f"{title}_{attempt}")
            try:
                p.mkdir()
                break
            except FileExistsError:
                continue
        else:
            raise ValueError("Could not create a project folder here. Choose another location.")
        for folder in ["text", "images", "voice"]:
            (p / folder).mkdir()
        self.show(p)
        state = {"stale": {}, "reviewed": {}, "events": []}
        if cli_project:
            state["project_overrides"] = settings
        settings = cli.merge(self.shared_settings(), settings)
        settings = {**settings, "step1": {**settings.get("step1", {}), "writing_mode": mode}}
        state.update(name=title, source=source, settings=settings)
        self.persist(p, state)
        # A project outside the workspace is remembered so it stays in the project list.
        project_id = p.name if parent == self.workspace else self.link(p)
        return {"id": project_id, "path": str(p)}

    def restart(self, project_id, body):
        p = self.project(project_id)
        with self.lock:
            if self.busy(project_id):
                raise Conflict("Stop production before restarting.")
            state = self.state(p)
            # The new production is stored beside the one it restarts.
            return self.create({"source": body.get("source", state.get("source", "")),
                                "name": body.get("name") or state.get("name") or p.name.split("_")[0], "settings": state.get("settings", {}),
                                "location": str(p.parent)})

    def restore(self, project_id, body):
        p = self.project(project_id)
        with self.lock:
            if self.busy(project_id):
                raise Conflict("Stop production before restoring a revision.")
            event = next(e for e in self.state(p)["events"] if e["id"] == body["revision"])
            files = event["files"]
            self.snapshot(p, [p / f for f in files], "Before restoring revision")
            script_before = read_json(p / "text/script.json", {})
            for f in files:
                source = p / ".studio/history" / event["id"] / f
                if not source.resolve().is_relative_to((p / ".studio/history").resolve()):
                    raise ValueError("Invalid revision source.")
                target = (p / f).resolve()
                if not target.is_relative_to(p):
                    raise ValueError("Invalid revision path.")
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            state = self.state(p)
            changed = "1" if "text/raw.json" in files else "2" if "text/script.json" in files else "3" if any(f.startswith("voice/") for f in files) else "4" if any(f.startswith("images/") for f in files) else "5"
            if changed == "5" and "text/mini_summary.json" in files:
                # Only the content summary came back; visuals made from another one are outdated.
                self.direction_changed(state)
            elif changed == "2":
                self.resegmented(state, script_before, read_json(p / "text/script.json", {}))
                state["stale"].pop(changed, None)
            else:
                self.invalidate(state, changed, project=p)
                state["stale"].pop(changed, None)
                if changed == "1" and "text/script.json" in files:
                    # The segments came back with the manuscript.
                    self.resegmented(state, script_before, read_json(p / "text/script.json", {}))
            self.persist(p, state)
        return self.detail(project_id)

    def prepare_agent(self, project_id, body):
        p = self.project(project_id)
        with self.lock:
            if self.stopping:
                raise Conflict("The Grist service is stopping. Retry once it exits.")
            if self.busy(project_id):
                raise Conflict("This project already has an active job or agent.")
            locked = media_catalog.active(self.state(p), p)
            if body["step"] == "5" and self.state(p).get("brief_review"):
                raise Conflict("Check your manuscript against the updated brief before assembly.")
            if locked and body["step"] == "5":
                raise Conflict("Choose standard assembly for library media.")
            if body["step"] == "4" and (set(body.get("indices") or locked) & locked.keys()
                    or body.get("take") in self.state(p).get("media_bindings", {})):
                raise Conflict("Release the library visual before editing motion.")
            if body["step"] == "4" and self.needs_summary(p, self.state(p)):
                raise Conflict("Generate the content summary before revising motion.")
            owner = body.get("host_pid", os.getpid())
            if type(owner) is not int or owner <= 0:
                raise ValueError("Invalid terminal host process.")
            from context import prepare
            state = self.state(p)
            # Visuals: each segment's session works on one motion clip — the one asked for, the
            # selected clip, or a new clip; the segment's other stills and clips stay as they are.
            folders, created, previous = {}, [], {}
            if body["step"] == "4":
                script = read_json(p / "text/script.json", {})
                self.sync_takes(p, state, script)
                chosen = body.get("indices") or [s["index"] for s in script["segments"]]
                requested = body.get("take")
                if requested and len(chosen) != 1:
                    raise ValueError("Choose one segment to revise one of its motion clips.")
                for index in chosen:
                    work = self.motion_folder(p, state, index, requested) if requested != "new" else None
                    if requested and requested != "new" and work is None:
                        raise ValueError("This motion clip is no longer in the project. Refresh and choose again.")
                    if work is None:
                        work = takes.folder(p, index) / takes.add_motion(p, index)
                        created.append(index)
                    folders[index] = work
                self.persist(p, state)
            try:
                launch = prepare(self, p, {**body, "folders": folders, "headless": False})
            except Exception:
                for index in created:
                    shutil.rmtree(folders[index], ignore_errors=True)
                raise
            revised = [f for index, work in folders.items() if index not in created for f in work.rglob("*")]
            # The Assembly agent replaces the published video, so the current one is kept in history.
            exports_before = [f for f in p.glob("final_video*") if f.is_file()] if body["step"] == "5" else []
            self.snapshot(p, list((p / "text").glob("*")) if body["step"] == "1" else revised + exports_before + [p / "text/script.json"], f"Before {NAMES[launch['agent']]} · step {body['step']}")
            state = self.state(p)
            if body["step"] == "6":
                state["cover_design"] = launch["cover_design"]
            for index, work in folders.items():
                previous[str(index)] = state.get("takes", {}).get(str(index))
                self.select(p, state, index, work.name)
            if folders:
                self.sync_takes(p, state)
            state["agent_active"] = {"step": body["step"], "indices": body.get("indices", []), "launch": launch["id"], "owner": owner, "raw_before": fingerprint(p / "text/raw.json"),
                                     "takes": {str(i): w.name for i, w in folders.items()}, "created": created, "previous": previous}
            if body["step"] == "5":
                edit = launch["assembly_edit"]
                state["agent_active"]["assembly_edit"] = edit
                state["agent_active"]["assembly_workspace_before"] = editing.workspace_stamp(Path(launch["cwd"]))
            self.persist(p, state)
            return launch

    def finish_agent(self, project_id, body):
        p = self.project(project_id)
        with self.lock:
            state = self.state(p)
            active = state.get("agent_active")
            warning = None
            before = state["stale"].get("4")
            if active:
                if active["step"] == "1":
                    target = p / "text/raw.json"
                    raw = read_json(target, {})
                    problem = raw_problem(raw)
                    if problem and (stray := stray_raw(p)):
                        # Skills written for the CLI mention output/<project>/text; keep the manuscript where the app reads it.
                        raw = read_json(stray, {})
                        atomic_json(target, raw)
                        problem = None
                    if problem:
                        warning = "Writing agent ended without a valid raw.json. Reopen Writing to complete the manuscript."
                    elif raw.get("total_length") != len(raw["content"]) and active.get("raw_before") != fingerprint(target):
                        # Models miscount characters; the app defines the length of what the agent wrote.
                        raw["total_length"] = len(raw["content"])
                        atomic_json(target, raw)
                state.pop("agent_active", None)
                if active["step"] == "5":
                    warning = self.finish_assembly_session(p, state, active)
                elif active["step"] == "6":
                    warning = self.design_ended(p, state)
                else:
                    if active["step"] != "1" or active.get("raw_before") != fingerprint(p / "text/raw.json"):
                        self.invalidate(state, active["step"], active["indices"])
                    if warning:
                        state["stale"][active["step"]] = {"reason": warning, "segments": []}
                    else:
                        state["stale"].pop(active["step"], None)
                if active["step"] == "4":
                    indices = active["indices"] or list(map(int, active.get("takes", {})))
                    work = {i: (takes.folder(p, i) / active["takes"][str(i)]) if str(i) in active.get("takes", {}) else self.motion_folder(p, state, i) for i in indices}
                    missing = [i for i in indices if not (work[i] and (work[i] / "index.html").is_file())]
                    for i in missing:
                        if i in active.get("created", []):
                            # A new clip Agent never composed is not kept; the segment goes back to its previous visual.
                            shutil.rmtree(work[i], ignore_errors=True)
                            self.select(p, state, i, active.get("previous", {}).get(str(i)))
                    self.sync_takes(p, state)
                    # The session's segments wait for a render (unless their video already matches the
                    # composition); other segments keep whatever was outdated before the session.
                    pending = [i for i in indices if i not in missing and not takes.motion(p, work[i])["video_current"]]
                    if before and not before["segments"]:
                        state["stale"]["4"] = before
                    elif before and set(before["segments"]) - set(indices):
                        state["stale"]["4"] = {**before, "segments": sorted(set(before["segments"]) | set(pending))}
                    elif pending:
                        state["stale"]["4"] = {"reason": RENDER_REASON, "segments": pending}
                    if missing:
                        warning = f"Agent ended without a composition for segment {', '.join(map(str, missing))}. Activate Agent for it again."
            self.persist(p, state)
        result = self.detail(project_id)
        result["warning"] = warning
        # The agent already renders; ending a session only refreshes project state.
        result["finished"] = {"step": active["step"], "indices": active["indices"] or []} if active else None
        return result

    @staticmethod
    def finish_assembly_session(p, state, active):
        """Keep a published edit intact when the interactive session did not change it."""
        if edit := active.get("assembly_edit"):
            before = active.get("assembly_workspace_before")
            if (before and editing.stamp(p / editing.DELIVERY) == edit["delivered_before"]
                    and editing.workspace_stamp(editing.folder(p, edit)) == before):
                return None
            state["assembly_edit"] = edit
        return Studio.edit_ended(p, state)

    @staticmethod
    def edit_ended(p, state):
        """Agent renders and delivers final_video.mp4 itself; the 3:4 copy is then drawn around it again.
        Returns why Assembly still needs work, or None when the video was delivered."""
        info = editing.detail(p, state.get("assembly_edit"))
        if info and info["delivered"]:
            if not media_catalog.active(state, p):
                (p / media_catalog.SOURCE_FILE).unlink(missing_ok=True)
            state["stale"].pop("5", None)
            state["reviewed"].pop("5", None)
            if (p / "final_video_3x4.mp4").is_file():
                state["three_by_four_stale"] = True
            return None
        warning = "Agent ended without delivering the final video. Start a new edit, or revise this one."
        state["stale"]["5"] = {"reason": warning, "segments": []}
        return warning

    @staticmethod
    def design_ended(p, state):
        """Agent saved its HTML covers; they become candidates when rendered. Returns what is missing, or None."""
        info = cover_designs.detail(p, state.get("cover_design"))
        warning = None if info and info["complete"] else "Save every cover HTML design with Agent before rendering."
        state["stale"]["6"] = {"reason": warning or RENDER_COVERS, "segments": []}
        state["reviewed"].pop("6", None)
        return warning

    def run_job(self, project_id, body, own=False, *, headless=False):
        p = self.project(project_id)
        with self.lock:
            step = str(body["step"])
            body = dict(body)
            body.pop("catalog_data", None)
            locked = media_catalog.active(self.state(p), p) if step in {"4", "5"} else {}
            # Default visual generation follows each segment's saved type and runs in the job process.
            if step == "4" and body.get("mode") is None:
                body = {**body, "mode": "segments", "batch": body.get("batch") or ("selected" if body.get("indices") is not None else "all")}
            if self.stopping:
                raise Conflict("The Grist service is stopping. Retry once it exits.")
            if self.busy(project_id, step, own):
                raise Conflict("Finish the active project job or agent first.")
            if step not in STAGES or step == "1" and not ((own or headless) and body.get("mode") == "agent"):
                raise ValueError("Choose a valid step and execution mode.")
            if step == "3" and not self.detail(project_id)["ready"]["2"]:
                raise Conflict("Generate segments before recording voice.")
            if step == "3" and (indices := body.get("indices")) is not None:
                available = {segment["index"] for segment in self.detail(project_id)["segments"]}
                if not isinstance(indices, list) or any(type(i) is not int or i not in available for i in indices):
                    raise ValueError("Choose segment numbers that exist in this project.")
                if not indices and not body.get("opening"):
                    raise ValueError("Choose at least one segment or enable the opening.")
                body = {**body, "indices": sorted(set(indices))}

            voice_request = None
            if step == "3" and self.uses_local_voice(self.state(p)):
                detail = self.detail(project_id)
                if problem := self.voice_problem(detail):
                    raise ValueError(problem)
                voice_request = {"root": str(self.local_voice.root),
                                 "reference": str(local_voice.reference(p, detail["state"]))}
            if step == "4" and body.get("mode") not in {"segments", "static", "render", "opening", "summary"}:
                raise ValueError("Unknown visual generation action.")
            # "agent": Agent edits the video, or designs the covers, without a terminal (automatic production).
            if step == "5" and body.get("mode") not in {None, "three_by_four", "agent"}:
                raise ValueError("Unknown assembly action.")
            if step == "5" and body.get("mode") != "three_by_four" and (self.effective(self.state(p)).get("step5", {}).get("assembly_method") == "agent") != (body.get("mode") == "agent"):
                raise ValueError("Edit the video through the interactive Agent terminal." if body.get("mode") is None else "Choose Agent editing in Assembly first.")
            if step == "5" and body.get("mode") == "agent" and not own:
                raise ValueError("Start Auto production to run Agent editing in the background.")
            if step == "6":
                if body.get("mode") not in {None, "cover_render", "agent"}:
                    raise ValueError("Unknown cover action.")
                cover_agent = self.effective(self.state(p)).get("step6", {}).get("cover_method") == "agent"
                if body.get("mode") == "agent" and not cover_agent:
                    raise ValueError("Choose Agent + HTML / Three.js in Cover setup first.")
                if body.get("mode") == "cover_render":
                    info = self.detail(project_id).get("cover_design")
                    if not info or not info["complete"]:
                        raise ValueError("Save every cover HTML design with Agent before rendering.")
                    if not info["current"]:
                        raise ValueError("Cover copy or setup changed. Revise the HTML design before rendering.")
                elif body.get("mode") is None and cover_agent:
                    raise ValueError("Design covers through the interactive Agent terminal.")
            # Earlier steps need their outputs; an outdated output still lets later steps run.
            if step == "2" and not self.detail(project_id)["ready"]["1"]:
                raise Conflict("Write and save the manuscript before generating segments.")
            if step == "5" and body.get("mode") == "three_by_four":
                # The 3:4 copy is drawn around the landscape master.
                if not locked and (p / media_catalog.SOURCE_FILE).is_file():
                    raise Conflict("Rebuild the master before creating a portrait copy.")
                detail = self.detail(project_id)
                if not detail["ready"]["5"]:
                    raise Conflict("Assemble the video first. The 3:4 copy is made from the current landscape video.")
            elif step == "5":
                detail = self.detail(project_id)
                if any(not detail["ready"][s] for s in ["2", "3", "4"]):
                    raise Conflict("Generate the segments, recordings and visuals before assembling this production.")
            if step == "5" and detail["state"].get("brief_review"):
                raise Conflict("Check your manuscript against the updated brief before assembly.")
            if step == "5" and locked:
                if body.get("mode") == "agent":
                    raise Conflict("Choose standard assembly for library media.")
                if detail["state"].get("media_issues"):
                    raise Conflict("Review library media before assembly.")
                body["catalog_data"] = str(self.data)
            if step == "4" and locked and body["mode"] in {"static", "render"}:
                if body.get("indices") and locked.keys() & set(body["indices"]):
                    raise Conflict("Release the library visual before generating.")
                if body["mode"] == "static" and not body.get("batch") and not body.get("indices"):
                    body["batch"] = "all"
                if body["mode"] == "render" and not body.get("indices"):
                    body["indices"] = [s["index"] for s in self.detail(project_id)["segments"]
                                       if s.get("visualizer") == "hf" and not s.get("binding")]
                    if not body["indices"]:
                        raise Conflict("No editable motion segments.")
            if step == "4" and body.get("mode") == "segments":
                detail = self.detail(project_id)
                if not detail["ready"]["2"]:
                    raise Conflict("Generate segments before generating visuals.")
                batch = body.get("batch")
                if batch not in {"all", "missing", "selected"}:
                    raise ValueError("Choose missing, all or selected segments.")
                candidates = detail["segments"]
                if body.get("visualizer") is not None:
                    if body["visualizer"] != "hf" or batch != "selected":
                        raise ValueError("Choose selected segments to generate a new motion clip.")
                    candidates = [{**s, "visualizer": "hf"} for s in candidates]
                enabled = self.opening_on(detail["state"])
                if batch == "selected":
                    indices = body.get("indices")
                    available = {s["index"] for s in candidates}
                    if not isinstance(indices, list) or any(type(i) is not int or i not in available for i in indices):
                        raise ValueError("Choose segment numbers that exist in this project.")
                    indices = sorted(set(indices))
                    opening = bool(enabled and body.get("opening"))
                else:
                    indices = [s["index"] for s in candidates if batch == "all" or not s["visual"]]
                    opening = bool(enabled and (batch == "all" or not detail["opening"]["visual"]))
                indices = [i for i in indices if i not in locked]
                if not indices and not opening:
                    raise ValueError("No segments need generation. Choose all or enter segment numbers.")
                if body.get("instructions") and not any(s["index"] in indices and s.get("visualizer") == "hf" for s in candidates):
                    raise ValueError("Select at least one motion segment to send Agent instructions.")
                missing_audio = [s["index"] for s in candidates if s["index"] in indices and s.get("visualizer") == "hf" and not s["audio"]]
                if missing_audio:
                    raise ValueError("Generate recordings for motion segments first: " + ", ".join(map(str, missing_audio)))
                body = {**body, "indices": indices, "opening": opening}
            elif step == "4" and body.get("batch"):
                if body["batch"] not in {"all", "missing"}:
                    raise ValueError("Choose all images or missing images.")
                detail = self.detail(project_id)
                if not detail["ready"]["2"]:
                    raise Conflict("Generate segments before generating all images.")
                candidates = [s for s in detail["segments"] if s.get("visualizer", "image") == "image" and not s.get("binding")]
                indices = [s["index"] for s in candidates if body["batch"] == "all" or not self.asset(p, "images", f"segment_{s['index']}", [".png", ".jpg", ".jpeg", ".webp"])]
                opening = bool(self.opening_on(detail["state"]) and (body["batch"] == "all" or not detail["opening"]["visual"]))
                if not indices and not opening:
                    raise ValueError("All static images are already available.")
                body = {**body, "indices": indices, "opening": opening, "mode": "static"}
            if step in {"4", "6"}:
                settings = self.effective(self.state(p))
                image_work = body.get("mode") not in {"render", "summary"}
                if body.get("mode") == "segments":
                    image_work = body["opening"] or any(s["index"] in body["indices"] and s.get("visualizer") != "hf" for s in candidates)
                required = ([] if body.get("mode") in {"cover_render", "agent"} else [("cover_styles", "step6", "cover_image_style")]) if step == "6" else [
                    ("image_styles", "step4", "image_style_preset"),
                    ("image_templates", "step4", "image_prompt_template"),
                ] if image_work else []
                for group, section, key in required:
                    # A minimal test engine may not install image-generation resources.
                    if self.library.group(group)[2].exists():
                        self.library.item(group, settings.get(section, {}).get(key, ""))
            job_id = uuid.uuid4().hex
            direction_only = body.get("mode") == "summary"
            summary = step == "4" and body.get("mode") != "render" and (direction_only or self.needs_summary(p, self.state(p)))
            dirs = {"1": ["text"], "2": ["text"], "3": ["voice"], "4": [] if direction_only else ["images"], "5": [], "6": []}[step]
            # Takes are only ever added (a revised clip is snapshotted by its session), so jobs leave them out.
            paths = [f for d in dirs for f in (p / d).rglob("*") if not f.relative_to(p).as_posix().startswith(takes.ROOT + "/")]
            if step in {"3", "4"}:
                paths = self.scoped_media(paths, p, body.get("indices"), body.get("opening", False) or body.get("mode") == "opening")
            if summary:
                paths += [p / "text/mini_summary.json"]
            if step == "5":
                # Agent may also deliver subtitles beside the video.
                paths = [p / "final_video_3x4.mp4"] if body.get("mode") == "three_by_four" else list(p.glob("final_video*" if body.get("mode") == "agent" else "final_video*.mp4"))
                if (p / media_catalog.SOURCE_FILE) not in paths:
                    paths.append(p / media_catalog.SOURCE_FILE)
                paths = [f for f in paths if f.is_file()]
            if step == "6":
                # A design session adds HTML of its own; the covers are kept when it is rendered.
                paths = [] if body.get("mode") == "agent" else list(p.glob("cover_*"))
            # A Agent session without a terminal is prepared first: missing materials stop it before anything is kept.
            launch = None
            if body.get("mode") == "agent":
                from context import prepare
                instructions = body.get("instructions", "")
                if step == "1" and self.writing_options(self.state(p))["mode"] == "direct" and not instructions.strip() and not self.state(p).get("brief"):
                    raise ValueError("Supply a topic and writing instructions for direct Agent writing.")
                launch = prepare(self, p, {"step": step, "headless": True, "revise": bool(body.get("revise")),
                                            "instructions": instructions})
            self.snapshot(p, paths, "Before generating the content summary" if direction_only else "Before rebuilding the 3:4 copy" if body.get("mode") == "three_by_four" else f"Before generating step {step}")
            request = {**body, "summary": summary, "project": str(p), "engine": str(self.engine), "settings": cli.merge(self.state(p).get("settings", {}), cli.overrides()),
                       "music_dir": str(self.music_root), "local_voice": voice_request}
            if step == "2":
                request["claude"] = read_json(self.data / "claude-code.json", {"mode": "api_key"})
            motion_takes = {}
            if step == "4" and body.get("mode") == "segments":
                for segment in candidates:
                    if segment["index"] in body["indices"] and segment.get("visualizer") == "hf":
                        motion_takes[str(segment["index"])] = takes.add_motion(p, segment["index"])
                request.update(motion_folders={i: str(takes.folder(p, int(i)) / take) for i, take in motion_takes.items()},
                               studio_data=str(self.data), workspace=str(self.workspace))
            if step == "6" and body.get("mode") == "cover_render":
                request["cover_design"] = self.state(p)["cover_design"]
            if launch:
                state = self.state(p)
                # The session is the project's latest edit or design, as one made in the terminal would be.
                if step == "5":
                    state["assembly_edit"] = launch["assembly_edit"]
                elif step == "6":
                    state["cover_design"] = launch["cover_design"]
                if step != "1":
                    self.persist(p, state)
                request["launch"] = launch
            if step == "4" and body.get("mode") == "render":
                # Each segment renders its selected motion clip, or the one clip asked for.
                state = self.state(p)
                self.sync_takes(p, state)
                self.persist(p, state)
                script = read_json(p / "text/script.json", {})
                chosen = body.get("indices") or [s["index"] for s in script.get("segments", []) if s.get("visualizer") == "hf"]
                one = body.get("take") if len(chosen) == 1 else None
                request["folders"] = {str(i): str(w) for i in chosen if (w := self.motion_folder(p, state, i, one))}
            job = {"id": job_id, "project": project_id, "step": step, "status": "running", "log": [], "started": time.time(), "result": None, "scope": body.get("indices"), "mode": body.get("mode"), "opening": body.get("opening", False),
                   "summary": summary, "summary_before": fingerprint(p / "text/mini_summary.json")}
            job["_overrides"] = cli.overrides()
            if step == "1":
                job["_manuscript"] = launch["manuscript"]
                job["_raw_before"] = fingerprint(p / "text/raw.json")
            if headless or cli.overrides() or step == "1":
                job["configuration"] = cli.public_config(self, self.state(p))
            if step == "2":
                # New segments outdate recordings and visuals only where their text changed.
                job["_script_before"] = read_json(p / "text/script.json", {})
            if motion_takes:
                job["_motion_takes"] = motion_takes
            self.jobs[job_id] = job
            environment = {**os.environ, LIBRARY_ENV: str(self.library_root)}
            job["_secrets"] = [value for k in PROVIDER_KEYS if (value := self.credentials.get(k) or environment.get(k))]
            try:
                process = subprocess.Popen([sys.executable, "-u", str(Path(__file__).with_name("runner.py")), json.dumps(request, ensure_ascii=False)], env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", start_new_session=os.name != "nt", creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW) if os.name == "nt" else 0)
            except OSError:
                self.jobs.pop(job_id, None)
                for index, take in motion_takes.items():
                    shutil.rmtree(takes.folder(p, int(index)) / take, ignore_errors=True)
                raise
            try:
                process.stdin.write(json.dumps({k: v for k, v in self.credentials.items() if k in PROVIDER_KEYS}) + "\n")
                process.stdin.close()
            except BrokenPipeError:
                pass  # The monitor will report the worker's startup error.
            job["process"] = process
            threading.Thread(target=self.observe_job, args=(job, process), daemon=True).start()
            return self.public_job(job)

    @staticmethod
    def public_job(job):
        return {k: v for k, v in job.items() if k != "process" and not k.startswith("_")}

    def observe_job(self, job, process):
        try:
            for line in process.stdout:
                with self.lock:
                    for secret in job.get("_secrets", []):
                        line = line.replace(secret, "[hidden API key]")
                    if line.startswith("STUDIO_RESULT:"):
                        try:
                            job["result"] = json.loads(line[len("STUDIO_RESULT:"):])
                        except ValueError:
                            pass  # Cut short by a stop: the job has no result.
                    else:
                        job["log"].append(line.rstrip())
                        job["log"] = job["log"][-300:]
        finally:
            # Whatever happened to its output, the job ends with its process.
            code = process.wait()
            process.stdout.close()
            with self.lock:
                try:
                    with cli.using(job.get("_overrides", {})):
                        self.job_ended(job, code)
                finally:
                    # Images queued behind this job start as soon as it ends.
                    self.start_queued(job["project"])

    def job_ended(self, job, code):
        with self.lock:
            # Finish against the job's settings. The next idle read applies preferences
            # changed elsewhere and marks any outputs made with older settings stale.
            p = self.project(job["project"])
            state = self.state(p)
            job.pop("_secrets", None)
            job["status"] = "cancelled" if job["status"] == "cancelling" else "succeeded" if code == 0 and (job.get("result") or {}).get("success") else "failed"
            job["ended"] = time.time()
            if job["step"] == "1":
                if job["status"] == "succeeded":
                    try:
                        source = Path(job["_manuscript"])
                        raw = read_json(source, {})
                        if raw_problem(raw) and (fallback := stray_raw(source.parent.parent)):
                            raw = read_json(fallback, {})
                        if problem := raw_problem(raw):
                            raise ValueError(f"Agent did not deliver a valid manuscript: {problem}")
                        self.save(job["project"], {"kind": "raw", "value": raw,
                                                   "expected_hash": job["_raw_before"]}, own=True)
                        job["result"]["artifact"] = "text/raw.json"
                    except (Conflict, OSError, ValueError, KeyError) as exc:
                        job["status"] = "failed"
                        job["result"] = {"success": False, "message": str(exc)}
                return
            # Pipeline-owned rewrites (including the DOCX bridge) have already
            # been accounted for by this job, rather than being external edits.
            state["hashes"] = {k: fingerprint(p / "text" / filename) for k, filename in TEXT_FILES.items()}
            direction = job.get("summary") and state["hashes"]["summary"] != job["summary_before"]
            if direction:
                state.pop("summary_stale", None)
                if job.get("mode") == "segments":
                    self.direction_changed(state)
            if job.get("mode") == "summary":
                if direction:
                    self.direction_changed(state)
                self.persist(p, state)
                return
            if job.get("mode") == "agent":
                if job["step"] == "5":
                    self.edit_ended(p, state)
                else:
                    self.design_ended(p, state)
                self.persist(p, state)
                return
            generated = None
            if job.get("mode") == "segments":
                result = job.get("result") or {}
                generated = set(result.get("processed_segments", [])) & set(job.get("scope") or [])
                for index, take in job.get("_motion_takes", {}).items():
                    if int(index) in generated:
                        self.select(p, state, int(index), take)
                    elif not (takes.folder(p, int(index)) / take / "index.html").is_file():
                        shutil.rmtree(takes.folder(p, int(index)) / take, ignore_errors=True)
                if result.get("opening_generated"):
                    generated.add(0)
            if job["status"] != "succeeded" and not generated:
                # A failed or cancelled job leaves the step as it was; files it did rewrite are
                # picked up by the asset comparison in detail(), segment by segment.
                self.persist(p, state)
                return
            if job["step"] == "5":
                # Either kind of assembly leaves the 3:4 copy matching its panel settings.
                if not media_catalog.active(state, p) and job.get("mode") != "three_by_four":
                    (p / media_catalog.SOURCE_FILE).unlink(missing_ok=True)
                state.pop("three_by_four_stale", None)
                if job.get("mode") == "three_by_four":
                    # Only the 3:4 copy changed: the landscape master and later steps stay as they were.
                    self.persist(p, state)
                    return
            # Later steps are outdated for what this job made: its segments, plus the opening (0).
            scope = job.get("scope")
            if generated is not None:
                scope = sorted(generated)
            elif scope is not None:
                scope = sorted(set(scope) | ({0} if job.get("opening") else set()))
            before = job.pop("_script_before", None)
            if job["step"] == "2" and before is not None:
                self.resegmented(state, before, read_json(p / "text/script.json", {}))
            elif scope is None or scope:
                self.invalidate(state, job["step"], scope, project=p)
            if job["step"] == "4":
                # New images become their segments' visuals before the step's progress is counted.
                self.sync_takes(p, state)
            stale = state["stale"].get(job["step"])
            if stale and job["step"] in {"3", "4"}:
                script = read_json(p / "text/script.json", {})
                segments = script.get("segments", [])
                all_indices = {s["index"] for s in segments}
                if self.opening_on(state):
                    all_indices.add(0)
                completed = generated if generated is not None else set(job["scope"] if job["scope"] is not None else all_indices - {0})
                if job["step"] == "4" and job["mode"] in {"static", "render"}:
                    desired = "hf" if job["mode"] == "render" else "image"
                    completed &= {s["index"] for s in segments if s.get("visualizer", "image") == desired}
                if job["opening"] and generated is None:
                    completed.add(0)
                remaining = set(stale["segments"] or all_indices) - completed
                if remaining:
                    stale["segments"] = sorted(remaining)
                else:
                    state["stale"].pop(job["step"], None)
            else:
                state["stale"].pop(job["step"], None)
            self.persist(p, state)

    def queued(self, project_id):
        """The project's images waiting for its running job, as one queued job, or None."""
        return next((j for j in self.jobs.values() if j["project"] == project_id and j["status"] == "queued"), None)

    def queue_image(self, project_id, body):
        """Add a part's new image (0: a new opening) to the queue, or remove it. Queued images start
        together, as one image job, when the running job ends; with nothing running they start now."""
        p = self.project(project_id)
        with self.lock:
            if self.state(p).get("agent_active"):
                raise Conflict("Finish the Agent session first.")
            index = body.get("index")
            available = {s.get("index") for s in read_json(p / "text/script.json", {}).get("segments", [])}
            if self.opening_on(self.state(p)):
                available.add(0)
            if type(index) is not int or index not in available:
                raise ValueError("Choose segment numbers that exist in this project.")
            queued = self.queued(project_id)
            if not body.get("remove") and index in media_catalog.active(self.state(p)):
                raise Conflict("Release the library visual before generating.")
            if body.get("remove"):
                if queued:
                    if index == 0:
                        queued["opening"] = False
                    queued["scope"] = [i for i in queued["scope"] if i != index]
                    if not queued["scope"] and not queued["opening"]:
                        self.jobs.pop(queued["id"])
                        return None
                return self.public_job(queued) if queued else None
            if not queued and not self.running(project_id, "4"):
                # Nothing to wait for: the image starts now, as it does without a queue.
                return self.run_job(project_id, {"step": "4", "mode": "opening", "opening": True, "indices": []} if index == 0
                                    else {"step": "4", "mode": "static", "indices": [index]})
            if not queued:
                queued = {"id": uuid.uuid4().hex, "project": project_id, "step": "4", "status": "queued", "log": [], "started": time.time(),
                          "result": None, "scope": [], "mode": "static", "opening": False}
                self.jobs[queued["id"]] = queued
            if index == 0:
                queued["opening"] = True
            else:
                queued["scope"] = sorted({*queued["scope"], index})
            # A queue left behind with nothing running (never expected) starts rather than waits forever.
            return self.start_queued(project_id) or self.public_job(queued)

    def opening_on(self, state) -> bool:
        """Whether the production opens with its quote: the project's choice, else the default."""
        return self.effective(state).get("global", {}).get("opening_quote", True)

    def start_queued(self, project_id):
        """Start the project's queued images once nothing they wait for runs; the started job, or None."""
        with self.lock:
            queued = self.queued(project_id)
            if not queued or self.busy(project_id, "4"):
                return None
            self.jobs.pop(queued["id"])
            try:
                # The job before may have changed the segments: parts that are gone are left out.
                p = self.project(project_id)
                available = {s.get("index") for s in read_json(p / "text/script.json", {}).get("segments", [])}
                indices = [i for i in queued["scope"] if i in available]
                opening = queued["opening"] and self.opening_on(self.state(p))
                if not indices and not opening:
                    return None
                return self.run_job(project_id, {"step": "4", "mode": "static", "indices": indices, "opening": opening})
            except Exception as exc:
                failed = {**queued, "status": "failed", "ended": time.time(),
                          "result": {"success": False, "message": f"The queued images could not start: {exc}"}}
                self.jobs[failed["id"]] = failed
                return self.public_job(failed)

    def cancel_job(self, job_id):
        with self.lock:
            job = self.jobs[job_id]
            if job["status"] == "queued":
                self.jobs.pop(job_id)
                return {**self.public_job(job), "status": "cancelled"}
            if job["status"] != "running":
                return self.public_job(job)
            job["status"] = "cancelling"
            # Stopping the work the queue waits for also drops the images queued behind it.
            queued = self.queued(job["project"])
            if queued and not self.beside("4", job["step"]):
                self.jobs.pop(queued["id"])
            signal_job(job["process"])
            # A job that does not end in time (a provider call that ignores the request) is killed.
            timer = threading.Timer(STOP_GRACE, self.kill_if_stopping, args=(job,))
            timer.daemon = True
            timer.start()
            return self.public_job(job)

    def kill_if_stopping(self, job):
        with self.lock:
            if job["status"] == "cancelling":
                signal_job(job["process"], force=True)

    def stop_all(self, grace=5):
        """On shutdown: queued images are dropped, automatic runs and jobs stop, and whatever still runs after
        `grace` seconds is killed, so no job outlives the service."""
        self.local_voice.stop()
        with self.lock:
            for queued in [j for j in self.jobs.values() if j["status"] == "queued"]:
                del self.jobs[queued["id"]]
            for run in list(self.autoruns.values()):
                autorun.stop(self, run["id"])
            jobs = [j for j in self.jobs.values() if j["status"] in {"running", "cancelling"}]
            for job in jobs:
                self.cancel_job(job["id"])
        deadline = time.monotonic() + grace
        for job in jobs:
            try:
                job["process"].wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
            signal_job(job["process"], force=True)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def json(self, value, status=200):
        data = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", self.allowed_origin())
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def allowed_origin(self):
        origin = self.headers.get("Origin", "")
        return origin if origin in {"http://tauri.localhost", "https://tauri.localhost", "tauri://localhost", "http://localhost:1420", "http://127.0.0.1:1420"} else "http://127.0.0.1:1420"

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", self.allowed_origin())
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def do_GET(self):
        self.handle_api("GET")

    def do_POST(self):
        self.handle_api("POST")

    def handle_api(self, method):
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        supplied = self.headers.get("Authorization", "").removeprefix("Bearer ")
        # Media elements cannot send headers, so their requests carry the token in the address.
        if parsed.path.startswith("/api/media") or parsed.path == "/api/music":
            supplied = query.get("token", [supplied])[0]
        if not secrets.compare_digest(supplied, self.server.token):
            return self.json({"error": "Unauthorized"}, 401)
        parts = [unquote(p) for p in parsed.path.strip("/").split("/")]
        studio = self.server.studio
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if method == "POST" and parts == ["api", "discovery", "import"]:
                return self.json(studio.news.store.ingest(self.rfile, length, query.get("name", [""])[0],
                                 youtube_id=query.get("youtube", [""])[0], start_ms=int(query.get("start_ms", [0])[0])))
            if method == "GET" and len(parts) == 4 and parts[:3] == ["api", "media", "catalog"]:
                return self.media(studio.news.store.original(parts[3]))
            if method == "GET" and len(parts) == 4 and parts[:3] == ["api", "media", "poster"]:
                with studio.news.preview_slots:
                    return self.media(studio.news.store.poster(parts[3], query.get("online")==["1"]))
            if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "voice-reference" and method == "POST":
                return self.json(studio.import_voice_reference(parts[2], query.get("name", [""])[0], self.rfile, length))
            if not 0 <= length <= 8_000_000:
                raise ValueError("Request too large.")
            body = json.loads(self.rfile.read(length)) if length else {}
            if len(parts) == 3 and parts[:2] == ["api", "discovery"]:
                if method == "GET" and parts[2] == "youtube":
                    return self.json(studio.news.youtube.status())
                if method == "GET" and parts[2] == "topics":
                    return self.json(studio.news.snapshot())
                if method == "GET" and parts[2] == "assets":
                    return self.json(studio.news.store.items("asset"))
                if method == "POST":
                    return self.json(studio.news.action(parts[2], body))
            if len(parts) == 4 and parts[:2] == ["api", "projects"]:
                pid, op = parts[2:]
                if method == "GET" and op == "youtube":
                    return self.json(studio.news.youtube.project_results(newsroom.source.key(str(studio.project(pid)))))
                if method == "GET" and op == "materials":
                    return self.json(studio.news.materials(pid, int(query.get("index", [0])[0])))
                if method == "GET" and op == "search-progress":
                    return self.json(studio.news.search_progress(pid))
                if method == "POST" and op == "brief":
                    return self.json(studio.news.brief(pid, body))
                if method == "GET" and op == "sources":
                    return self.json(read_json(studio.project(pid) / media_catalog.SOURCE_FILE, {}))
                if method == "POST" and op == "collect":
                    return self.json(studio.news.collect(pid, body["query"]))
                if method == "POST" and op == "apply-media":
                    return self.json(media_catalog.apply(studio, pid, body))
                if method == "POST" and op == "suggest-clip":
                    return self.json(clip_suggestions.recommend(studio, pid, body))
                if method == "POST" and op == "release-media":
                    return self.json(media_catalog.release(studio, pid, body))
            if parts == ["api", "service"] and method == "GET":
                return self.json({"pid": os.getpid(), "protocol": service.PROTOCOL})
            if parts == ["api", "service", "stop"] and method == "POST" and getattr(self.server, "shared", False):
                with studio.lock:
                    if (any(j["status"] in {"running", "cancelling", "queued"} for j in studio.jobs.values())
                            or any(r["status"] in autorun.ACTIVE for r in studio.autoruns.values())
                            or any(studio.state(p).get("agent_active") for p in studio.roots())):
                        raise Conflict("Finish or cancel active work before stopping the service.")
                    studio.stopping = True
                self.json({"stopping": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if parts == ["api", "credentials"] and method == "POST":
                if not getattr(self.server, "shared", False) and os.environ.get("STUDIO_NATIVE_HOST") != "1":
                    raise ValueError("API keys are managed by the desktop app.")
                studio.set_credentials(body)
                return self.json({"applied": True})
            if parts == ["api", "google-adc"]:
                return self.json(studio.check_google_adc(body) if method == "POST" else studio.google_adc_status())
            if len(parts) == 3 and parts[:2] == ["api", "local-agents"] and method == "GET":
                if parts[2] not in NAMES:
                    raise ValueError("Unknown local Agent.")
                return self.json(check_agent(parts[2]))
            if parts == ["api", "settings"]:
                with studio.lock:
                    if method == "POST":
                        studio.remember_settings(body["settings"])
                    return self.json(studio.shared_settings())
            if parts == ["api", "schema"] and method == "GET":
                step = query.get("step", [None])[0]
                if step is not None and step not in cli.STEPS:
                    raise ValueError("Unknown production step.")
                return self.json(cli.schema(studio, step))
            if parts == ["api", "bootstrap"]:
                return self.json(studio.bootstrap())
            if parts == ["api", "voices", "delete"] and method == "POST":
                return self.json(studio.delete_voice(body))
            if parts == ["api", "voices"]:
                return self.json(studio.save_voice(body) if method == "POST" else {"voices": studio.voices()})
            if parts == ["api", "local-voice"]:
                return self.json(studio.local_voice.start() if method == "POST" else studio.local_voice.status())
            if parts == ["api", "library"] and method == "GET":
                return self.json(studio.library.catalog())
            if parts == ["api", "library", "item"] and method == "GET":
                return self.json(studio.library.item(query["group"][0], query["id"][0], query.get("file", [None])[0],
                                                     preview=query.get("preview") == ["1"]))
            if parts == ["api", "library", "history"] and method == "GET":
                return self.json(studio.library.history())
            if len(parts) == 3 and parts[:2] == ["api", "library"] and method == "POST":
                with studio.lock:
                    operation = parts[2]
                    if operation in {"save", "create"}:
                        return self.json(studio.library.save(body, create=operation == "create"))
                    if operation == "remove":
                        return self.json(studio.library.remove(body))
                    if operation == "import":
                        return self.json(studio.library.import_skill(body))
                    if operation == "restore":
                        return self.json(studio.library.restore(body))
            if parts == ["api", "music"] and method == "GET":
                return self.media(studio.music_file(query.get("name", [""])[0]))
            if parts == ["api", "music", "import"] and method == "POST":
                return self.json(studio.import_music(body))
            if parts == ["api", "projects"]:
                with studio.lock:
                    if method == "GET":
                        return self.json(studio.projects())
                    if body.get("topic"):
                        return self.json(studio.news.create(body))
                    return self.json(studio.create(body, cli_project=query.get("cli") == ["1"]))
            if parts == ["api", "projects", "open"] and method == "POST":
                return self.json(studio.open_existing(body))
            if parts == ["api", "projects", "remove"] and method == "POST":
                return self.json(studio.remove_projects(body))
            if parts == ["api", "project-path"] and method == "GET":
                # The native host asks where a project lives before it trusts a path.
                return self.json({"path": str(studio.project(query["project"][0]))})
            if parts == ["api", "jobs"]:
                return self.json([studio.public_job(j) for j in studio.jobs.values()])
            if len(parts) == 3 and parts[:2] == ["api", "jobs"] and method == "GET":
                with studio.lock:
                    return self.json(studio.public_job(studio.jobs[parts[2]]))
            if len(parts) == 4 and parts[1] == "jobs" and parts[3] == "cancel" and method == "POST":
                return self.json(studio.cancel_job(parts[2]))
            if parts == ["api", "autoruns"]:
                return self.json([autorun.public(r) for r in studio.autoruns.values()])
            if len(parts) == 3 and parts[:2] == ["api", "autoruns"] and method == "GET":
                with studio.lock:
                    return self.json(autorun.public(studio.autoruns[parts[2]]))
            if len(parts) == 4 and parts[1] == "autoruns" and parts[3] == "stop" and method == "POST":
                return self.json(autorun.stop(studio, parts[2]))
            if len(parts) >= 3 and parts[1] == "projects":
                project_id = parts[2]
                if len(parts) == 3 and method == "GET":
                    detail = studio.detail(project_id)
                    if query.get("cli") == ["1"]:
                        detail["configuration"] = cli.public_config(studio, detail["state"])
                    elif query.get("cli") == ["assets"]:
                        p = Path(detail["path"])
                        detail["text_paths"] = {
                            kind: str(Path("text") / filename) if detail["hashes"][kind] else None
                            for kind, filename in TEXT_FILES.items()
                        }
                        reference = local_voice.reference(p, detail["state"])
                        detail["voice_reference_path"] = str(reference.relative_to(p)) if reference else None
                    return self.json(detail)
                if len(parts) == 4 and parts[3] == "config" and method == "GET":
                    with studio.lock:
                        return self.json(cli.public_config(studio, studio.state(studio.project(project_id))))
                if len(parts) == 4 and method == "POST":
                    action = parts[3]
                    if action == "save":
                        return self.json(studio.save(project_id, body))
                    if action == "config":
                        return self.json(cli.save_config(studio, project_id, body))
                    if action == "step":
                        return self.json(cli.start_action(studio, project_id, body))
                    if action == "job":
                        return self.json(studio.run_job(project_id, body))
                    if action == "autorun":
                        return self.json(autorun.start(studio, project_id, body))
                    if action == "autorun-plan":
                        return self.json(autorun.plan(studio, project_id, body))
                    if action == "queue-image":
                        return self.json(studio.queue_image(project_id, body))
                    if action == "panel-preview":
                        return self.json(studio.panel_preview(project_id))
                    if action == "agent":
                        return self.json(studio.prepare_agent(project_id, body))
                    if action == "take":
                        return self.json(studio.select_take(project_id, body))
                    if action == "delete-take":
                        return self.json(studio.delete_take(project_id, body))
                    if action == "delete-cover":
                        return self.json(studio.delete_cover(project_id, body))
                    if action == "finish-agent":
                        return self.json(studio.finish_agent(project_id, body))
                    if action == "restore":
                        return self.json(studio.restore(project_id, body))
                    p = studio.project(project_id)
                    if action == "writing":
                        return self.json(studio.save_writing(project_id, body))
                    if action == "writing-source":
                        with studio.lock:
                            if studio.busy(project_id):
                                raise Conflict("Finish active work before changing the source.")
                            mode, source = body["mode"], body["source"]
                            if mode not in {"direct", "source"} or not isinstance(source, str):
                                raise ValueError("Choose a valid writing mode.")
                            if mode == "source" and (not source or not Path(source).exists()):
                                raise ValueError("Source document or folder does not exist.")
                            state = studio.state(p)
                            state["source"] = source
                            state["settings"].setdefault("step1", {})["writing_mode"] = mode
                            studio.update_pinned_settings(state, {"step1": {"writing_mode": mode}})
                            studio.persist(p, state)
                            return self.json(studio.writing_options(state))
                    if action == "opening":
                        return self.json(studio.set_opening(project_id, body))
                    if action == "settings":
                        with studio.lock:
                            # Cover settings change beside a running recording, visual or assembly job.
                            if studio.busy(project_id, "6" if set(body["settings"]) == {"step6"} and "source" not in body else None):
                                raise Conflict("Stop production before changing its settings.")
                            state = studio.state(p)
                            patch = body["settings"]
                            pinned = state.get("project_overrides", {})
                            legacy = {section: {k: v for k, v in fields.items() if k not in pinned.get(section, {})}
                                      for section, fields in state.get("settings", {}).items()}
                            studio.remember_settings(patch, legacy=legacy)
                            studio.update_pinned_settings(state, patch)
                            studio.apply_settings(state, patch)
                            if "source" in body:
                                state["source"] = body["source"]
                            studio.persist(p, state)
                        return self.json(studio.detail(project_id))
                    if action == "keep-current":
                        # The user keeps a step's outputs as they are: it no longer needs a rebuild.
                        with studio.lock:
                            step = str(body.get("step"))
                            if studio.busy(project_id, step):
                                raise Conflict("Wait for the running job to finish first.")
                            if step not in STAGES:
                                raise ValueError("Unknown step.")
                            detail = studio.detail(project_id)
                            state = studio.state(p)
                            if step in ("3", "4"):
                                field = "audio" if step == "3" else "visual"
                                available = {s["index"] for s in detail["segments"] if s[field]}
                                if studio.opening_on(state) and detail["opening"][field]:
                                    available.add(0)
                                stale = state["stale"].get(step, {})
                                pending = set(stale.get("segments", []))
                                if not available or (pending and not pending.intersection(available)):
                                    raise Conflict("There are no existing outputs to keep.")
                                # Retain missing segments so a partial rebuild can still find them.
                                if pending - available:
                                    stale["segments"] = sorted(pending - available)
                                else:
                                    state["stale"].pop(step, None)
                            elif detail["ready"][step]:
                                state["stale"].pop(step, None)
                            else:
                                raise Conflict("There are no existing outputs to keep.")
                            if step == "4" and body.get("summary"):
                                state.pop("summary_stale", None)
                            if step == "5" and body.get("three_by_four"):
                                state.pop("three_by_four_stale", None)
                            studio.persist(p, state)
                        return self.json(studio.detail(project_id))
                    if action == "review":
                        with studio.lock:
                            state = studio.state(p)
                            if studio.busy(project_id, str(body["step"])) or not studio.detail(project_id)["ready"].get(body["step"]) or body["step"] in state["stale"]:
                                raise Conflict("Generate current outputs and finish production before marking them reviewed.")
                            state["reviewed"][body["step"]] = datetime.now().isoformat()
                            studio.persist(p, state)
                        return self.json(studio.detail(project_id))
                    if action == "select-cover":
                        with studio.lock:
                            candidate = Path(body["path"])
                            path = str(candidate.relative_to(p)) if candidate.is_absolute() and candidate.is_relative_to(p) else body["path"]
                            if path not in studio.detail(project_id)["covers"]:
                                raise ValueError("Choose an existing cover candidate.")
                            state = studio.state(p)
                            state["selected_cover"] = path
                            studio.persist(p, state)
                        return self.json(studio.detail(project_id))
                    if action == "restart":
                        return self.json(studio.restart(project_id, body))
            if parts == ["api", "media"] and method == "GET":
                p = studio.project(query["project"][0])
                path = (p / query["path"][0]).resolve()
                if not path.is_relative_to(p) or path.suffix.lower() not in MEDIA or not path.is_file():
                    raise ValueError("Media is not a project artifact.")
                return self.media(path)
            return self.json({"error": "Unknown operation"}, 404)
        except (Conflict, LibraryConflict) as e:
            self.json({"error": str(e)}, 409)
        except (ValueError, KeyError, StopIteration, OSError, TypeError) as e:
            self.json({"error": str(e)}, 400)
        except Exception as e:
            self.json({"error": f"{type(e).__name__}: {e}"}, 500)

    def media(self, path):
        size = path.stat().st_size
        start, end = 0, size - 1
        range_header = self.headers.get("Range")
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header)
            if not match:
                self.send_error(416)
                return
            a, b = match.groups()
            if not a:
                start = max(0, size - int(b or "0"))
            else:
                start = int(a)
                end = min(int(b), end) if b else end
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
        self.send_response(206 if range_header else 200)
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Access-Control-Allow-Origin", self.allowed_origin())
        self.send_header("Cache-Control", "no-cache")
        if range_header:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with path.open("rb") as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining:
                    data = f.read(min(65536, remaining))
                    if not data:
                        break
                    self.wfile.write(data)
                    remaining -= len(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", required=True, help="Bundled engine: code, prompts, skills, music, defaults")
    parser.add_argument("--data", required=True, help="User data: editable library and project registry")
    parser.add_argument("--workspace", required=True, help="Default folder for new projects")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--shared", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    # The native host clears inherited Python paths. Shared rendering modules
    # must resolve from this installation, regardless of the process cwd.
    engine = Path(args.engine).resolve()
    sys.path.insert(0, str(engine))
    data = Path(args.data).resolve()
    with service.service_lock(data) if args.shared else nullcontext(True) as acquired:
        if acquired:
            serve(engine, data, args)


def serve(engine, data, args):
    dev_key = os.environ.pop(youtube_search.KEY, "")
    studio = Studio(engine, data, Path(args.workspace))
    if args.shared:
        studio.set_credentials(json.loads(sys.stdin.readline()))
    elif dev_key:
        studio.set_credentials({youtube_search.KEY: dev_key})
    token = os.environ.get("STUDIO_TOKEN") or secrets.token_hex(32)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.studio, server.token, server.shared = studio, token, args.shared
    print(json.dumps({"port": server.server_port}), flush=True)
    def stop(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    # The native host closes stdin when it exits, allowing child jobs to stop cleanly.
    if not args.shared and not sys.stdin.isatty():
        def watch_host():
            line = sys.stdin.readline()
            if line.strip() == "shutdown" or not line and os.environ.get("STUDIO_NATIVE_HOST"):
                stop()
        threading.Thread(target=watch_host, daemon=True).start()
    try:
        with service.publish_endpoint(data, server.server_port, token) if args.shared else nullcontext():
            server.serve_forever()
    finally:
        # Within the native host's wait (7 seconds) for the service to end.
        studio.stop_all()
        server.server_close()


if __name__ == "__main__":
    # Lazy imports in job and catalogue handlers must share this process's Conflict class.
    sys.modules["server"] = sys.modules[__name__]
    main()
