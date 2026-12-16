"""YouTube Data API search and short-lived project results. Video bytes stay in the player."""
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from html import unescape
import json
import re
import threading
import time
from urllib.parse import urlencode, urlsplit

from news_sources import PublicHTTPS, key

KEY = "YOUTUBE_API_KEY"
HOST = "youtube.googleapis.com"
VIDEO = re.compile(r"[\w-]{11}", re.ASCII)
LIMIT = 40  # Per local calendar day. This is an app guard, not Google's project quota.
TTL = 15 * 60
MISSING = "Save a YouTube Data API key in Settings → API keys."
DISABLED = "Enable YouTube in the media library first."
NETWORK = "YouTube is unavailable. Check the connection and try again."
QUOTA = "YouTube search limit reached. Try again later."
DENIED = "Check the API key, its restrictions and whether YouTube Data API v3 is enabled."


def watch_url(video_id):
    if not VIDEO.fullmatch(video_id):
        raise ValueError("Invalid YouTube video ID.")
    return "https://www.youtube.com/watch?v=" + video_id


def request_api(resource, parameters, api_key):
    # A fixed host, no redirects, no secrets in URLs, logs or response bodies.
    connection = PublicHTTPS(HOST, timeout=12)
    try:
        connection.request("GET", "/youtube/v3/" + resource + "?" + urlencode(parameters),
                           headers={"X-Goog-Api-Key": api_key, "Accept": "application/json"})
        response = connection.getresponse()
        status = response.status
        data = json.loads(response.read(1_000_001))
    except Exception:
        raise ValueError(NETWORK) from None
    finally:
        connection.close()
    if not isinstance(data, dict):
        raise ValueError(NETWORK)
    if status != 200 or "error" in data:
        error = data.get("error")
        reasons = error.get("errors", []) if isinstance(error, dict) else []
        if status == 429 or any(e.get("reason") in {
                "quotaExceeded", "rateLimitExceeded", "dailyLimitExceeded"} for e in reasons if isinstance(e, dict)):
            raise ValueError(QUOTA)
        raise ValueError(DENIED if status in (400, 401, 403) else NETWORK)
    if not isinstance(data.get("items"), list):
        raise ValueError(NETWORK)
    return data["items"]


def options(body):
    query = body.get("query")
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 140:
        raise ValueError("Enter a short YouTube search.")
    result = dict(query=query.strip())
    for field, allowed in (("language", ("", "zh-Hans", "en")), ("days", (0, 1, 7, 30, 365)),
                           ("order", ("relevance", "date")), ("duration", ("any", "short", "medium", "long"))):
        value = body.get(field, allowed[0])
        if value not in allowed or type(value) is not type(allowed[0]):
            raise ValueError("Invalid YouTube filters.")
        result[field] = value
    channel = body.get("channel", "")
    if not isinstance(channel, str) or (channel and not re.fullmatch(r"UC[a-zA-Z0-9_-]{22}", channel)):
        raise ValueError("Enter a channel ID beginning with UC, or leave it empty.")
    return dict(result, channel=channel, cc=body.get("cc") is True, hd=body.get("hd") is True)


def duration_seconds(value):
    match = re.fullmatch(r"P(?:(\d+)D)?T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value)
    if not match:
        return 0
    return sum(int(n or 0)*factor for n, factor in zip(match.groups(), (86400, 3600, 60, 1)))


def results(settings, secret):
    params = dict(part="snippet", type="video", maxResults=10, q=settings["query"],
                  order=settings["order"], videoEmbeddable="true", videoSyndicated="true",
                  videoDuration=settings["duration"], fields="items(id/videoId,snippet)")
    if settings["language"]:
        params["relevanceLanguage"] = settings["language"]
    if settings["channel"]:
        params["channelId"] = settings["channel"]
    if settings["cc"]:
        params["videoLicense"] = "creativeCommon"
    if settings["hd"]:
        params["videoDefinition"] = "high"
    if settings["days"]:
        start = datetime.now(timezone.utc) - timedelta(days=settings["days"])
        params["publishedAfter"] = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = request_api("search", params, secret)
    videos = [(row["id"]["videoId"], row["snippet"]) for row in rows
              if VIDEO.fullmatch(row.get("id", {}).get("videoId", "")) and row.get("snippet")]
    if not videos:
        return []
    details = request_api("videos", dict(part="contentDetails,status", id=",".join(v[0] for v in videos),
                          fields="items(id,contentDetails(duration,definition),status(license,embeddable))"), secret)
    by_id = {v["id"]: v for v in details}
    items = []
    for ident, snippet in videos:
        record = by_id.get(ident, {})
        info, status = record.get("contentDetails", {}), record.get("status", {})
        thumb = snippet.get("thumbnails", {}).get("medium", {}).get("url", "")
        if urlsplit(thumb).netloc != "i.ytimg.com" or not thumb.startswith("https://i.ytimg.com/"):
            thumb = ""
        items.append(dict(id=ident, title=unescape(snippet["title"]), channel=snippet["channelTitle"],
                          channelId=snippet["channelId"], published=snippet["publishedAt"],
                          description=unescape(snippet.get("description", "")), thumb=thumb,
                          duration=duration_seconds(info.get("duration", "")), definition=info.get("definition", ""),
                          license=status.get("license", ""), playable=status.get("embeddable") is True))
    return items


class YouTube:
    def __init__(self, studio, store):
        self.store = store
        self.studio = studio
        self.lock = threading.RLock()
        self.enabled = store.get("youtube", "consent-v1", False)
        self.filters = store.get("youtube", "filters", {})
        self.epoch = 0
        self.cache = OrderedDict()
        self.projects = OrderedDict()
        self.pending = set()

    def status(self):
        with self.lock:
            daily = self.store.get("youtube", "budget", {})
            used = daily.get("used", 0) if daily.get("day") == str(datetime.now().date()) else 0
            return dict(enabled=self.enabled, configured=bool(self.studio.credentials.get(KEY)), filters=self.filters,
                        remaining=max(0, LIMIT-used))

    def save_filters(self, body):
        with self.lock:
            if not self.enabled:
                raise ValueError(DISABLED)
            settings = options({**body, "query":"default"})
            del settings["query"]
            self.filters = self.store.save("youtube", "filters", settings)
            return self.status()

    def expire(self):
        with self.lock:
            cutoff = time.monotonic()-TTL
            for entries in (self.cache, self.projects):
                for ident in [k for k, (when, _) in entries.items() if when < cutoff]:
                    del entries[ident]

    def reset(self):
        with self.lock:
            self.epoch += 1
            self.cache.clear()
            self.projects.clear()

    def consent(self, enabled):
        if type(enabled) is not bool:
            raise ValueError(DISABLED)
        with self.lock:
            self.store.save("youtube", "consent-v1", enabled)
            self.enabled = enabled
            if not enabled:
                self.filters = self.store.save("youtube", "filters", {})
            self.reset()
            return self.status()

    def search(self, body):
        settings = options(body)
        ident = key(json.dumps(settings, sort_keys=True))
        with self.lock:
            epoch = self.epoch
            secret = self.studio.credentials.get(KEY)
            if not self.enabled:
                raise ValueError(DISABLED)
            if not secret:
                raise ValueError(MISSING)
            cached = self.cache.get(ident)
            if cached and time.monotonic() - cached[0] < TTL:
                return cached[1]
            if ident in self.pending or len(self.pending) >= 3:
                raise ValueError("YouTube search is already running. Try again shortly.")
            remaining = self.status()["remaining"]
            if not remaining:
                raise ValueError(QUOTA)
            self.store.save("youtube", "budget", dict(day=str(datetime.now().date()), used=LIMIT-remaining+1))
            self.pending.add(ident)
        try:
            items = results(settings, secret)
            with self.lock:
                if epoch != self.epoch:
                    raise ValueError(DISABLED)
                result = dict(items=items, filters=settings)
                self.cache[ident] = time.monotonic(), result
                if len(self.cache) > 40:
                    self.cache.popitem(last=False)
                return result
        finally:
            with self.lock:
                self.pending.discard(ident)

    def collect(self, project_key, query):
        with self.lock:
            epoch = self.epoch
            filters = self.filters.copy()
            self.projects[project_key] = time.monotonic(), {"running": True}
            if len(self.projects) > 40:
                self.projects.popitem(last=False)

        def task():
            try:
                value = self.search({**filters, "query": query})
            except ValueError as exc:
                value = {"error": str(exc)}
            except Exception:
                value = {"error": NETWORK}
            with self.lock:
                if self.epoch == epoch:
                    self.projects[project_key] = time.monotonic(), value
        threading.Thread(target=task, daemon=True).start()

    def project_results(self, project_key):
        with self.lock:
            saved = self.projects.get(project_key)
            if saved and time.monotonic()-saved[0] < TTL:
                return saved[1]
            return {}
