"""Bounded, opt-in video acquisition for an automatic run. Search/preview never download."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

import media_catalog as media
import news_sources as news
import youtube_search as yt

PERMISSION = "Confirm YouTube download approval and reuse rights for this run."
BAD_LINK = "Supply one to six valid YouTube video links."
UNAVAILABLE = "Could not retrieve the authorized YouTube video. Check availability and network access."
NO_VIDEO = "No usable video matched. No visuals were replaced."


def options(raw):
    if raw is None:
        return None
    if not isinstance(raw, dict) or raw.get("source") not in ("library", "commons", "youtube", "links"):
        raise ValueError("Invalid automatic footage options.")
    source = raw["source"]
    result = dict(source=source, replace=raw.get("replace") is True, approved=raw.get("approved") is True)
    if source == "links":
        links = raw.get("links", [])
        if not isinstance(links, list) or len(links) > 6:
            raise ValueError(BAD_LINK)
        result["links"] = []
        for row in links:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not yt.VIDEO.fullmatch(row["id"]):
                raise ValueError(BAD_LINK)
            start = row.get("start", 0)
            if type(start) is not int or not 0 <= start < 14400:
                raise ValueError(BAD_LINK)
            result["links"].append({"id": row["id"], "start": start})
    return result


def problem(studio, settings):
    if settings["source"] not in ("youtube", "links"):
        return None
    if settings["source"] == "links" and not settings["links"]:
        return BAD_LINK
    if not settings["approved"]:
        return PERMISSION
    status = studio.news.youtube.status()
    if not status["enabled"]:
        return yt.DISABLED
    if settings["source"] == "youtube" and not status["configured"]:
        return yt.MISSING
    return None


def download(video_id, directory, check):
    """Accept only a canonical video ID. Never pass through a URL, credentials or user config."""
    url = yt.watch_url(video_id)
    cmd = [sys.executable, "-I", "-m", "yt_dlp", "--ignore-config", "--no-plugin-dirs",
           "--no-remote-components", "--no-js-runtimes", "--js-runtimes", "node", "--no-cache-dir",
           "--no-playlist", "--no-progress", "--no-simulate", "--no-warnings", "--socket-timeout", "12",
           "--retries", "1", "--extractor-retries", "1", "--max-filesize", str(media.LIMIT),
           "--match-filters", "!is_live & duration <= 14400", "--no-part", "--fixup", "never",
           "-f", "bv*[height<=1080][ext=mp4][protocol=https]/bv*[height<=1080][ext=webm][protocol=https]",
           "-o", "original.%(ext)s", "--print", "after_move:%(.{id,title,channel,channel_id,license,ext})j",
           "--", url]
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL",
        "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR"}}
    with tempfile.TemporaryFile() as output:
        check()
        proc = subprocess.Popen(cmd, cwd=directory, stdin=subprocess.DEVNULL, stdout=output,
                                stderr=subprocess.DEVNULL, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            deadline = time.monotonic() + 150
            while proc.poll() is None:
                check()
                if time.monotonic() > deadline or any(p.stat().st_size > media.LIMIT for p in directory.glob("original.*")):
                    raise ValueError(UNAVAILABLE)
                time.sleep(.25)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        check()
        output.seek(0)
        try:
            data = json.loads(output.read(32768))
        except (ValueError, UnicodeError):
            raise ValueError(UNAVAILABLE) from None
        if proc.returncode or not isinstance(data, dict) or data.get("id") != video_id or data.get("ext") not in ("mp4", "webm"):
            raise ValueError(UNAVAILABLE)
        path = directory / ("original." + data["ext"])
        if not path.is_file() or not 0 < path.stat().st_size <= media.LIMIT:
            raise ValueError(UNAVAILABLE)
        return path, data


def existing(store, url):
    # A repeated import must never promote a blocked, expired or pending decision.
    previous = [a for a in store.items("asset") if a["url"] == url and a["kind"] == "video"]
    if any(not media.valid(a) for a in previous):
        raise ValueError("Check media permissions")
    return previous[0] if previous else None


def approve(store, item, basis, credit):
    if item["revision"] != 1 or item["status"] != "unknown":
        if not media.valid(item):
            raise ValueError("Check media permissions")
        return item
    return store.review({**item, "status": "approved", "basis": basis, "credit": credit})


def youtube_video(desk, settings, row, check):
    if settings["source"] not in ("links", "youtube") or not settings["approved"]:
        raise ValueError(PERMISSION)
    direct = settings["source"] == "links"
    if direct:
        if row not in settings["links"]:
            raise ValueError(BAD_LINK)
    elif row.get("license") != "creativeCommon":
        raise ValueError(PERMISSION)
    url = yt.watch_url(row["id"])
    store = desk.store
    epoch = desk.youtube.epoch

    def consent():
        check()
        if not desk.youtube.enabled or desk.youtube.epoch != epoch:
            raise ValueError(yt.DISABLED)

    consent()
    item = existing(store, url)
    if not item:
        with tempfile.TemporaryDirectory(dir=store.root) as tmp:
            path, data = download(row["id"], Path(tmp), consent)
            consent()
            author = news.text(data.get("channel") or row.get("channel"), 90)
            title = news.text(data.get("title") or row.get("title") or row["id"], 140)
            if not direct and (not author or data.get("channel_id") != row.get("channelId")):
                raise ValueError(UNAVAILABLE)
            # Data API reports the license family, not a version for the individual upload.
            info = dict(url=url, author=author, license="User-authorized" if direct else "CC BY",
                        license_url="" if direct else "https://support.google.com/youtube/answer/2797468")
            item = store.register(path, title + path.suffix, info)
            consent()
            credit = " · ".join(s for s in (author[:58], "YouTube", "" if direct else "CC BY", "剪辑") if s)
            item = approve(store, item, "User confirmed YouTube download approval and reuse for this edit.", credit)
    return {**item, "offset": row.get("start", 0) * 1000, "direct": direct}


def open_license(row):
    license_name = row.get("license", "").strip().lower()
    by = re.fullmatch(r"cc by ([1-4]\.0|2\.5)", license_name)
    credited = by and row.get("author") and row.get("license_url", "").rstrip("/") == (
        "https://creativecommons.org/licenses/by/" + by[1])
    return (bool(credited or license_name in {"public domain", "cc0", "cc0 1.0"}) and row.get("kind") == "video"
            and 0 < row.get("size", 0) <= media.LIMIT and urlsplit(row["download"]).path.lower().endswith((".webm", ".mp4")))


def commons_video(desk, row, check):
    if not open_license(row):
        raise ValueError("Check media permissions")
    store = desk.store
    item = existing(store, row["url"])
    if item:
        return item
    check()
    ext = Path(urlsplit(row["download"]).path).suffix.lower()
    name = row["name"]
    item = store.ingest(None, row["size"], name if name.lower().endswith(ext) else name + ext, remote=row)
    check()
    return approve(store, item, "Wikimedia Commons · " + row["license"] + " · illustrative edits",
                   " · ".join(filter(None, [row["author"][:48], "Wikimedia Commons", row["license"], "剪辑"])))
