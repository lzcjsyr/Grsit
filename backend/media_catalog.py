"""Local shared catalogue. Media bytes and individual licence decisions have separate identities."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
import uuid

import news_sources as news
import takes

LIMIT = 512 * 1024 * 1024
ROLES = {"event": "现场", "archive": "历史资料", "illustration": "示意画面",
         "generated": "AI 生成示意", "card": "资料整理"}
SOURCE_FILE = "final_video.sources.json"


def digest(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


class Store:
    def __init__(self, data):
        self.root = data / "discovery"
        self.root.mkdir(exist_ok=True)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS records (
                collection TEXT, id TEXT, payload TEXT NOT NULL, updated REAL,
                PRIMARY KEY(collection,id))""")
            db.execute("CREATE INDEX IF NOT EXISTS recent ON records(collection,updated DESC)")

    @contextlib.contextmanager
    def connect(self):
        with contextlib.closing(sqlite3.connect(self.root / "catalog.sqlite3", timeout=5)) as db:
            with db:
                yield db

    def get(self, collection, ident, default=None):
        with self.connect() as db:
            row = db.execute("SELECT payload FROM records WHERE collection=? AND id=?", (collection, ident)).fetchone()
        return json.loads(row[0]) if row else default

    def save(self, collection, ident, value):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO records VALUES (?,?,?,?)",
                       (collection, ident, json.dumps(value, ensure_ascii=False), time.time()))
        return value

    def items(self, collection, limit=5000):
        with self.connect() as db:
            rows = db.execute("SELECT payload FROM records WHERE collection=? ORDER BY updated DESC LIMIT ?",
                              (collection, limit))
            return [json.loads(row[0]) for row in rows]

    def path(self, asset):
        path = (self.root / "blobs" / asset["blob"]).resolve()
        if not path.is_relative_to(self.root.resolve()) or not path.is_file():
            raise ValueError("Original media is unavailable.")
        return path

    def original(self, ident):
        asset = self.get("asset", ident)
        if not asset:
            raise ValueError("Select an existing asset.")
        return self.path(asset)

    def ingest(self, src, length, name, *, remote=None, youtube_id="", start_ms=0):
        ext = Path(name).suffix.lower()
        if ext not in takes.STILLS + takes.VIDEOS or not 0 < length <= LIMIT:
            raise ValueError("Choose a supported image or video up to 512 MB.")
        info = remote or {}
        if youtube_id:
            from youtube_search import watch_url
            if remote or ext not in takes.VIDEOS or not 0 <= start_ms <= 14_400_000:
                raise ValueError("Select the matching local video and check its start time.")
            info = {"url": watch_url(youtube_id)}
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            path = Path(tmp) / ("input" + ext)
            with path.open("wb") as target:
                if remote:
                    news.fetch(remote["download"], LIMIT, output=target, host="upload.wikimedia.org")
                else:
                    remaining = length
                    while remaining:
                        chunk = src.read(min(remaining, 1024 * 128))
                        if not chunk:
                            raise ValueError("Incomplete media upload.")
                        target.write(chunk)
                        remaining -= len(chunk)
            item = self.register(path, name, info)
            # Pass the user's mark back to the inspector, keeping the original review intact.
            return {**item, "start_ms": start_ms} if youtube_id else item

    def poster(self, ident, online=False):
        asset = self.get("online" if online else "asset", ident)
        if not asset:
            raise ValueError("Media not found.")
        dest = self.root / "previews" / ((news.key(asset["thumb"]) if online else asset["blob"].split(".")[0]) + ".jpg")
        if dest.is_file():
            return dest
        dest.parent.mkdir(exist_ok=True)
        from PIL import Image, ImageOps
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            raw = Path(tmp) / "poster"
            if online:
                if not asset["thumb"]:
                    raise ValueError("No preview available.")
                with raw.open("wb") as out:
                    news.fetch(asset["thumb"], 4_000_000, output=out, host="upload.wikimedia.org")
            elif asset["kind"] == "video":
                raw = raw.with_suffix(".jpg")
                run(["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file",
                     "-ss", str(min(1, asset["duration"]/2)), "-i", str(self.path(asset)), "-frames:v", "1",
                     "-vf", "scale=320:-2", str(raw)], 20)
            else:
                raw = self.path(asset)
            with Image.open(raw, formats=["JPEG", "PNG", "WEBP"]) as im:
                im.thumbnail((400, 240))
                converted = Path(tmp) / "ready.jpg"
                ImageOps.exif_transpose(im).convert("RGB").save(converted, quality=85)
            converted.replace(dest)
        return dest

    def register(self, path, name, info):
        kind = "image" if path.suffix in takes.STILLS else "video"
        width, height, seconds = inspect_media(path, kind)
        blob = digest(path) + path.suffix
        dest = self.root / "blobs" / blob
        dest.parent.mkdir(exist_ok=True)
        if not dest.exists() or digest(dest) != dest.stem:
            path.replace(dest)
        ident = news.key(blob + "\n" + info.get("url", "") + "\n" + name)
        item = dict(id=ident, blob=blob, kind=kind, name=news.text(name, 180), width=width, height=height,
                    duration=seconds, size=dest.stat().st_size, status="unknown", revision=1,
                    **{k: info.get(k, "") for k in ("author", "license", "license_url", "url", "captured", "card")})
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO records VALUES ('asset',?,?,?)", (ident, json.dumps(item), time.time()))
        return self.get("asset", ident)

    def review(self, body):
        asset = self.get("asset", body["id"])
        if not asset or asset["revision"] != body["revision"]:
            raise ValueError("Asset changed. Refresh the library.")
        status = body["status"]
        basis = news.text(body.get("basis"), 350)
        credit = news.text(body.get("credit"), 90)
        if status not in {"approved", "blocked", "unknown", "research_only"} or (status == "approved" and not basis):
            raise ValueError("Record the permission and intended use before approval.")
        url = (asset["url"] or body.get("url", "")).strip()
        if url:
            news.web_url(url)
        expiry = body.get("expires", "")
        if expiry:
            import datetime
            expiry = datetime.date.fromisoformat(expiry).isoformat()
        asset.update(status=status, basis=basis, credit=credit, url=url, expires=expiry,
                     tags=news.text(body.get("tags"), 180),
                     captured=news.text(body.get("captured", asset.get("captured")), 100),
                     revision=asset["revision"] + 1, reviewed=time.time())
        # Archive the decision locally, even if a later review changes the status.
        # The public export identifies its revision without exposing private notes.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT payload FROM records WHERE collection='asset' AND id=?",
                                  (asset["id"],)).fetchone()
            if not previous or json.loads(previous[0])["revision"] != body["revision"]:
                raise ValueError("Asset changed. Refresh the library.")
            payload = json.dumps(asset, ensure_ascii=False)
            db.execute("INSERT INTO records VALUES ('reviews',?,?,?)",
                       (f"{asset['id']}-{asset['revision']}", payload, asset["reviewed"]))
            db.execute("UPDATE records SET payload=?,updated=? WHERE collection='asset' AND id=?",
                       (payload, asset["reviewed"], asset["id"]))
        return asset

    def card(self, body):
        title, source = news.text(body["title"], 110), news.text(body["source"], 80)
        url = body.get("url", "").strip()
        if url:
            news.web_url(url)
        if not title or not source:
            raise ValueError("Add a summary and a dated source.")
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            path = Path(tmp) / "card.png"
            draw_card(path, title, source)
            return self.register(path, title, {"card": source, "url": url})


def run(args, timeout=90, *, check=None):
    try:
        if check is not None:
            check()
            deadline = time.monotonic() + timeout
            with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
                try:
                    while True:
                        check()
                        try:
                            output, _ = proc.communicate(timeout=.4)
                            if proc.returncode:
                                raise subprocess.CalledProcessError(proc.returncode, args)
                            return output
                        except subprocess.TimeoutExpired:
                            if time.monotonic() >= deadline:
                                raise
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate()
        return subprocess.run(args, capture_output=True, timeout=timeout, check=True,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Media processing failed. Check the file and clip range.") from None


def inspect_media(path, kind):
    if kind == "image":
        from PIL import Image
        with Image.open(path) as img:
            if img.format not in {"JPEG", "PNG", "WEBP"} or img.width * img.height > 50_000_000:
                raise ValueError("Unsupported image.")
            img.verify()
            return img.width, img.height, 0
    data = json.loads(run(["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-format_whitelist",
                           "mov,matroska,webm", "-select_streams", "v:0", "-show_entries",
                           "stream=width,height:format=duration", "-of", "json", str(path)], 15))
    stream = (data.get("streams") or [{}])[0]
    w, h = stream.get("width", 0), stream.get("height", 0)
    seconds = float(data.get("format", {}).get("duration", 0))
    if not 0 < w*h <= 36_000_000 or not 0 < seconds <= 14400:
        raise ValueError("Unsupported video.")
    return w, h, seconds


def font(size):
    from PIL import ImageFont
    for name in ("msyh.ttc", "/System/Library/Fonts/PingFang.ttc", "simhei.ttf", "Arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size=size)


def wrap(draw, content, face, width):
    lines = [""]
    for c in content:
        if draw.textlength(lines[-1]+c, font=face) > width:
            lines.append("")
        lines[-1] += c
    return "\n".join(lines)


def draw_card(path, title, source):
    from PIL import Image, ImageDraw
    image = Image.new("RGB", (1920, 1080), "#13212c")
    draw = ImageDraw.Draw(image)
    draw.rectangle((140, 135, 220, 147), fill="#eba27e")
    draw.text((140, 185), "资料整理", font=font(42), fill="#eba27e")
    face = font(66)
    draw.multiline_text((140, 296), wrap(draw, title, face, 1630), font=face, spacing=15, fill="#f5f6f1")
    face = font(34)
    draw.multiline_text((140, 793), wrap(draw, source, face, 1620), font=face, fill="#ccd6de")
    image.save(path)


def valid(asset):
    import datetime
    return bool(asset and asset["status"] == "approved" and
                (not asset.get("expires") or asset["expires"] >= datetime.date.today().isoformat()))


def make_stamp(label, size):
    from PIL import Image, ImageDraw
    w, h = size
    stamp = Image.new("RGBA", size)
    if label:
        draw = ImageDraw.Draw(stamp)
        face = font(max(14, w//52))
        caption = wrap(draw, label, face, int(w*.85))
        pos = (w//24, h//22)
        draw.rectangle(draw.multiline_textbbox(pos, caption, font=face), fill=(10, 14, 18, 190))
        draw.multiline_text(pos, caption, font=face, fill="white")
    return stamp


def prepare(source, target, label, start_ms, seconds, size):
    from PIL import Image, ImageOps
    w, h = size
    stamp = make_stamp(label, size)
    if target.suffix == ".png":
        with Image.open(source) as img:
            fitted = ImageOps.pad(ImageOps.exif_transpose(img).convert("RGB"), size, color="#111317")
            fitted.paste(stamp, mask=stamp)
            fitted.save(target)
        return
    overlay = target.with_name("credit.png")
    stamp.save(overlay)
    graph = (f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,"
             "setsar=1[v];[v][1:v]overlay=0:0,format=yuv420p")
    run(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file", "-format_whitelist",
         "mov,matroska,webm", "-ss", str(start_ms/1000), "-i", str(source), "-i", str(overlay),
         "-filter_complex", graph, "-t", f"{seconds:.6f}", "-an", "-c:v", "libx264", "-preset", "veryfast",
         "-threads", "3", "-movflags", "+faststart", str(target)], 180)
    if abs(inspect_media(target, "video")[2] - seconds) > .05:
        raise ValueError("Clip duration does not match the narration.")


def active(state, project=None):
    bindings = state.get("media_bindings", {})
    if not bindings:
        return {}
    selected = {int(i): bindings[take] for i, take in state.get("takes", {}).items() if take in bindings}
    if project is None:
        return selected
    # Keep the history of trimmed segments, but only current segments participate in export.
    from server import read_json
    script = read_json(project / "text/script.json", {})
    return {s["index"]: selected[s["index"]] for s in script.get("segments", []) if s["index"] in selected}


def recover_selection(project, state):
    """A crash between placing the segment file and saving state must not bypass its binding."""
    journal = project / ".studio/media-selection.json"
    if not journal.exists():
        return
    op = json.loads(journal.read_text(encoding="utf-8"))
    index = op["index"]
    if type(index) is not int or index <= 0:
        raise ValueError("Invalid interrupted media operation.")
    current = state.get("takes", {}).get(str(index))
    if current and not takes.find(project, index, current):
        raise ValueError("Cannot recover the selected media version.")
    if op.get("binding"):
        # Also protect the unselected candidate if the crash preceded the state write.
        binding = op["binding"]
        state.setdefault("media_bindings", {}).setdefault(binding["take"], binding)
    takes.place(project, index, current)
    from server import atomic_json
    atomic_json(project / ".studio/state.json", state)
    journal.unlink(missing_ok=True)


def select_and_commit(studio, project, state, index, take, binding=None):
    from server import atomic_json, read_json
    journal = project / ".studio/media-selection.json"
    atomic_json(journal, {"index": index, "binding": binding})
    try:
        studio.select(project, state, index, take)
        studio.invalidate(state, "4", [index])
        studio.persist(project, state)
    except BaseException:
        recover_selection(project, read_json(project / ".studio/state.json"))
        raise
    journal.unlink(missing_ok=True)


def expected_duration(segment, settings):
    rate = float(settings.get("step5", {}).get("narration_speed_factor", 1) or 1)
    return (segment.get("duration") or 0) / max(rate, .01)


def dimensions(settings):
    size = str(settings.get("step5", {}).get("video_size", "1280x720")).replace("×", "x")
    w, h = map(int, size.lower().split("x"))
    if not 128 <= w <= 7680 or not 128 <= h <= 7680 or w*h > 18_000_000:
        raise ValueError("Invalid output size.")
    return w, h


def sources(binding):
    return binding.get("shots") or [binding]


def allowed(store, binding):
    for part in sources(binding):
        asset = store.get("asset", part["asset_id"])
        if not valid(asset) or asset["revision"] != part["grant"]:
            return False
    return True


def apply(studio, pid, body, *, owner=None, shots=None):
    """Only the internal automatic runner can supply an owner and an edit list."""
    from server import Conflict
    p = studio.project(pid)
    index = body["index"]
    store = studio.news.store

    def check():
        if owner is not None and (studio.autoruns.get(owner["id"]) is not owner or
                                  owner["project"] != pid or owner["status"] != "running"):
            raise Conflict("Automatic production stopped.")
        if studio.busy(pid, own=owner is not None):
            raise Conflict("Finish the active project job or agent first.")
        d = studio.detail(pid)
        seg = next((s for s in d["segments"] if s["index"] == index), None)
        if not seg or d["revision"] != body["revision"]:
            raise Conflict("Project changed. Refresh before applying media.")
        if owner is not None and seg.get("binding"):
            raise Conflict("This segment is already locked.")
        item = store.get("asset", body["asset"])
        if not valid(item) or item["revision"] != body["grant"] or (shots and not allowed(store, {"shots": shots})):
            raise Conflict("Check the current permission before using this asset.")
        return seg, item, studio.effective(d["state"])

    with studio.lock:
        segment, asset, settings = check()
    role = "card" if asset.get("card") else body.get("role", "illustration")
    if role not in ROLES or (role == "card" and not asset.get("card")):
        raise ValueError("Choose how this material will be presented.")
    if role in {"archive", "event"} and not asset.get("captured"):
        raise ValueError("Record the filming date and place before using documentary material.")
    if role == "event" and not body.get("verified"):
        raise ValueError("Verify that the footage depicts this event.")
    caption = "  ·  ".join(filter(None, [ROLES[role] if role not in {"event", "card"} else "",
                                          asset.get("captured") if role == "archive" else "", asset.get("credit")]))
    video = asset["kind"] == "video"
    seconds = expected_duration(segment, settings) if video else 0
    start = int(body.get("in_ms", 0)) if video else 0
    end = start + round(seconds*1000)
    if video and (not seconds or start < 0 or (not shots and end > asset["duration"]*1000+1)):
        raise ValueError("Record narration first and choose a long enough clip.")
    size = dimensions(settings)
    original = store.path(asset)
    if digest(original) != original.stem:
        raise ValueError("The original file has changed.")
    with tempfile.TemporaryDirectory(dir=store.root) as tmp:
        target = Path(tmp) / ("clip.mp4" if video else "image.png")
        if shots:
            from auto_footage import render
            render(store, shots, target, seconds, size, owner)
        else:
            prepare(original, target, caption, start, seconds, size)
        binding = dict(asset_id=asset["id"], grant=asset["revision"], name=asset["name"], url=asset["url"],
                       author=asset["author"], license=asset["license"], license_url=asset["license_url"],
                       credit=asset.get("credit", ""), captured=asset.get("captured"), role=role, kind=asset["kind"],
                       card_source=asset.get("card", ""), reviewed=asset.get("reviewed"), expires=asset.get("expires"),
                       in_ms=start, out_ms=end, sha256=digest(target), source_hash=original.stem, size=list(size),
                       text_hash=news.key(segment["content"]), index=index, applied=time.time())
        if shots:
            binding.update(shots=shots, in_ms=0, out_ms=round(seconds*1000))
        if owner is not None:
            binding["automatic"] = True
        with studio.lock:
            check()
            state = studio.state(p)
            original_take = segment["take"]
            studio.snapshot(p, takes.placed(p, index, takes.STILLS + takes.VIDEOS), "Before applying library media")
            take = takes.add_motion(p, index, video=target) if video else takes.add_still(p, index, target)
            binding.update(take=take, previous=original_take)
            state.setdefault("media_bindings", {})[take] = binding
            stale = state["stale"].get("4")
            if stale:
                all_ids = {s["index"] for s in json.loads((p / "text/script.json").read_text("utf-8"))["segments"]}
                if studio.opening_on(state):
                    all_ids.add(0)
                remaining = set(stale["segments"] or all_ids)
                remaining.discard(index)
                if remaining:
                    stale["segments"] = sorted(remaining)
                else:
                    state["stale"].pop("4")
            select_and_commit(studio, p, state, index, take, binding)
    return studio.detail(pid)


def release(studio, pid, body):
    from server import Conflict
    p = studio.project(pid)
    with studio.lock:
        if studio.busy(pid) or body["revision"] != studio.detail(pid)["revision"]:
            raise Conflict("Refresh after the current job finishes.")
        state = studio.state(p)
        index = body["index"]
        binding = active(state).get(index)
        if not binding:
            raise ValueError("This segment is not bound.")
        previous = binding["previous"]
        while previous in state["media_bindings"]:
            previous = state["media_bindings"][previous]["previous"]
        if not previous or not takes.find(p, index, previous):
            previous = None
        if not previous:
            studio.mark_stale(state, "4", "Visual type changed", [index])
        select_and_commit(studio, p, state, index, previous)
    return studio.detail(pid)


def problems(store, state, segments, settings):
    by_index = {s["index"]: s for s in segments}
    result = []
    for i, b in active(state).items():
        segment = by_index.get(i)
        if not segment:
            continue
        if not allowed(store, b):
            reason = "Check media permissions"
        elif b["index"] != i or news.key(segment["content"]) != b["text_hash"]:
            reason = "Narration changed"
        elif list(dimensions(settings)) != b["size"]:
            reason = "Output size changed"
        elif b["kind"] == "video" and abs(expected_duration(segment, settings) - (b["out_ms"] - b["in_ms"])/1000) > .04:
            reason = "Narration duration changed"
        else:
            continue
        result.append({"index": i, "reason": reason})
    return result


def check_files(project, store, state, segments, settings, *, originals=False):
    issues = problems(store, state, segments, settings)
    if issues:
        raise ValueError("Review media in segments " + ", ".join(str(s["index"]) for s in issues))
    plan = {}
    verified = set()
    for i, b in active(state).items():
        if not any(s["index"] == i for s in segments):
            continue
        for part in sources(b):
            if originals and part["source_hash"] not in verified:
                if digest(store.original(part["asset_id"])) != part["source_hash"]:
                    raise ValueError(f"Original media for segment {i} changed. Import it again.")
                verified.add(part["source_hash"])
        paths = takes.placed(project, i, takes.STILLS + takes.VIDEOS)
        if len(paths) != 1 or digest(paths[0]) != b["sha256"]:
            raise ValueError(f"Segment {i} media changed. Apply it again.")
        plan[str(i)] = b
    return plan


def deliver(project, data, settings, render, portrait_only=False):
    """Publish a master and source ledger together, or keep the old export on failure."""
    import exports
    from server import duration, read_json
    store = Store(data)
    def validate(*, originals=False):
        state = read_json(project / ".studio/state.json")
        script = read_json(project / "text/script.json")
        segments = [{**s, "duration": duration(project / "voice" / f"voice_{s['index']}.wav")}
                    for s in script["segments"]]
        return check_files(project, store, state, segments, settings, originals=originals)
    plan = validate(originals=True)
    if not plan:
        raise ValueError("The media plan changed.")
    with tempfile.TemporaryDirectory(dir=project / ".studio") as td:
        work = Path(td)
        master = work / "final_video.mp4"
        copy = work / "final_video_3x4.mp4"
        if portrait_only:
            previous = read_json(project / SOURCE_FILE, {})
            if previous.get("segments") != plan or digest(project / master.name) != previous.get("master_hash"):
                raise ValueError("Rebuild the master before creating a portrait copy.")
            shutil.copyfile(project / master.name, master)
        result = render(master, plan)
        if not result.get("success"):
            return result
        if validate(originals=True) != plan:
            raise ValueError("Media changed during export.")
        if not duration(master) or ((portrait_only or copy.exists()) and not duration(copy)):
            raise ValueError("The exported video could not be verified.")
        ledger = work / SOURCE_FILE
        ledger.write_text(json.dumps(dict(segments=plan, created=time.time(), master_hash=digest(master),
                                          portrait_hash=digest(copy) if copy.exists() else None),
                                     ensure_ascii=False, indent=2), encoding="utf-8")
        outputs = {project / SOURCE_FILE: ledger}
        if not portrait_only:
            outputs[project / master.name] = master
        if copy.exists():
            outputs[project / copy.name] = copy
        def confirm():
            if validate() != plan:
                raise ValueError("Media changed during export.")
        exports.publish(project, outputs, remove=[] if copy.exists() else [project / copy.name], validate=confirm)
        return {**result, "final_video": str(project / master.name)}
