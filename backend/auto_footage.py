"""Find footage, choose shots and render one narration-length take per unlocked segment."""
from collections import Counter
from pathlib import Path
import re

import footage_sources as feeds
import media_catalog as media
import news_sources as news
import youtube_search as yt


class Stopped(Exception):
    pass


def check_run(run):
    if run["status"] != "running":
        raise Stopped()


# A small offline dictionary also matches English titles to Chinese narration.
SUBJECTS = {
    "人工智能": "artificial intelligence", "大模型": "artificial intelligence", "机器人": "robot",
    "芯片": "microchip", "数据中心": "data center", "电脑": "computer", "屏幕": "computer screen",
    "键盘": "keyboard", "鼠标": "computer mouse", "隐私": "privacy", "网络安全": "cybersecurity",
    "浏览器": "web browser", "手机": "smartphone", "直播": "livestream", "相机": "camera",
    "工厂": "factory", "火箭": "rocket", "卫星": "satellite", "太空": "space", "机场": "airport",
    "飞机": "airplane", "列车": "train", "铁路": "railway", "地铁": "metro", "高铁": "high speed train",
    "电动汽车": "electric car", "无人机": "drone", "港口": "harbor", "海洋": "ocean", "海浪": "waves",
    "城市": "city", "森林": "forest", "日落": "sunset", "河流": "river", "山脉": "mountains",
    "北京": "Beijing", "上海": "Shanghai", "香港": "Hong Kong", "深圳": "Shenzhen",
}


def terms(text):
    tokens = re.findall(r"[A-Za-z][\w.-]{1,36}", text, flags=re.ASCII)
    tokens = [s.rstrip(".") for s in tokens if s.lower() not in {"the", "and", "for", "this", "with", "from", "are"}]
    return list(dict.fromkeys(tokens + [en for cn, en in SUBJECTS.items() if cn in text]))


def queries(detail, segments):
    brief = detail["state"].get("brief", {})
    title = brief.get("title") or next(iter(detail["raw"].get("video_titles") or []), "")
    subject = brief.get("query") or brief.get("english") or " ".join(terms(title)[:3]) or title
    topics = Counter(word for s in segments for word in terms(s["content"]))
    candidates = [subject, brief.get("english", ""), *[word for word, _ in topics.most_common(5)]]
    if not any(candidates):
        candidates = [re.split(r"[，。！？,!?]", segments[0]["content"])[0][:18]]
    # Only short search terms leave the machine, never the script or the voice tracks.
    return list(dict.fromkeys(news.text(q, 64) for q in candidates if q.strip()))[:4]


def youtube_queries(detail, segments):
    brief = detail["state"].get("brief", {})
    # Keep the named subject from the editorial query when searching for related footage.
    # A long description is frequently too restrictive; a single product token can be ambiguous.
    english = brief.get("english", "").strip()
    subject = " ".join(english.split()[:2]) if english else ""
    if not subject:
        subject = brief.get("query", "").strip()
    if not subject:
        return queries(detail, segments), ()
    context = [word for s in segments for word in terms(s["content"])
               if word.casefold() not in subject.casefold() and len(word) > 2]
    candidates = [subject, english, *[subject + " " + word for word, _ in Counter(context).most_common(3)]]
    searches = list(dict.fromkeys(news.text(query, 100) for query in candidates if query))[:4]
    required = tuple(re.findall(r"[a-z0-9]{2,}", subject.casefold()))
    return searches, required


def youtube_match(row, required):
    # Use titles for this test. Tags in descriptions can contain unrelated trending products.
    words = set(re.findall(r"[a-z0-9]{2,}", row.get("title", "").casefold()))
    return all(word in words for word in required)


def score(narration, asset):
    meta = " ".join((asset["name"], asset.get("tags", ""))).casefold()
    words = news.matching_phrases(narration.casefold(), meta)
    words += [word for word in terms(narration) if word.casefold() in meta]
    return sum(min(len(w), 10) for w in set(words) if w not in {"mp4", "webm", "mov", "视频", "我们", "这个"})


def acquire(studio, detail, segments, settings, run):
    desk = studio.news
    source = settings["source"]
    check = lambda: check_run(run)
    items, seen = [], set()
    if source != "links":
        for item in desk.store.items("asset"):
            if item["kind"] == "video" and media.valid(item) and not item.get("card"):
                items.append(item)
    if source == "library":
        return items
    error = ""
    attempts = 0
    required = ()
    if source == "links":
        searches = [None]
    elif source == "youtube":
        searches, required = youtube_queries(detail, segments)
    else:
        searches = queries(detail, segments)
    for query in searches:
        check()
        try:
            if source == "links":
                rows = settings["links"]
            elif source == "youtube":
                filters = {**desk.youtube.filters, "cc": True, "query": query}
                rows = [r for r in desk.youtube.search(filters)["items"] if r.get("license") == "creativeCommon"
                        and youtube_match(r, required) and 1 <= r["duration"] <= 14400 and (not filters.get("channel") or
                                                            r.get("channelId") == filters["channel"])]
            else:
                rows = sorted((r for r in news.commons(query, "video") if feeds.open_license(r)),
                              key=lambda row: (not score(query, row), row["size"]))
        except (OSError, ValueError, TimeoutError) as exc:
            error = str(exc) if source == "youtube" else "Some media sources could not be reached."
            if error in (yt.DENIED, yt.DISABLED, yt.QUOTA, yt.MISSING):
                break
            continue
        added = 0
        for row in rows:
            check()
            if row["id"] in seen:
                continue
            seen.add(row["id"])
            attempts += 1
            try:
                item = (feeds.commons_video(desk, row, check) if source == "commons"
                        else feeds.youtube_video(desk, settings, row, check))
                # Keep query context transient. It is not part of the reusable catalogue.
                items = [a for a in items if a["id"] != item["id"]]
                items.append({**item, "query": query or "", "candidate": True})
                run["footage"]["found"] += 1
                added += 1
            except (OSError, ValueError) as exc:
                error = str(exc) if isinstance(exc, ValueError) else feeds.UNAVAILABLE
            if attempts >= 6 or (source != "links" and added >= 2):
                break
        if attempts >= 6 or sum(bool(a.get("candidate")) for a in items) >= 4:
            break
    if error:
        run["footage"]["warning"] = error
    return items


def sample(store, item, check):
    """One tiny grayscale frame per second. Prefer varied shots without black frames or hard cuts."""
    offset = item.get("offset", 0) / 1000
    raw = media.run(["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
                     "-format_whitelist", "mov,matroska,webm", "-ss", str(offset), "-threads", "2",
                     "-i", str(store.path(item)), "-an", "-t", "120", "-vf", "fps=1,scale=32:18,format=gray",
                     "-f", "rawvideo", "pipe:1"], 35, check=check)
    previous, values = None, []
    for pos in range(0, len(raw)-575, 576):
        frame = raw[pos:pos+576]
        light = sum(frame)/576
        change = sum(abs(a-b) for a, b in zip(frame, previous))/576 if previous else 0
        values.append((-5 if light < 14 or light > 245 else 0) + min(change/12, 1.5) - (3 if change > 52 else 0))
        previous = frame
    return values


def choose_start(item, length, used, samples):
    lo = item.get("offset", 0)
    last = int(item["duration"]*1000) - length
    if last < lo:
        return None
    if item.get("direct") and not used and lo:
        return lo, 0
    # Include exact boundaries so two adjacent cuts can fill a source without overlap.
    starts = {lo, last, *range(lo, min(lo+120000, last)+1, 1000)}
    starts.update(end for _, end in used if lo <= end <= last)
    def quality(start):
        reuse = sum(max(0, min(start+length, b) - max(start, a)) for a, b in used)/length
        window = samples[(start-lo)//1000:(start-lo+length+999)//1000]
        return (sum(window)/len(window) if window else -.25) - reuse*20
    best = max(starts, key=lambda s: (quality(s), -s))
    return best, quality(best)


def edit_list(store, pool, segment, used, sampled, check):
    total = round(segment["playback_seconds"]*1000)
    if total <= 0:
        raise ValueError("Generate the narration first.")
    # Try a little over four seconds per shot. Short sources can be combined to fill longer voiceovers.
    count = min(12, max(1, round(total/4200)))
    ranked = sorted(pool, key=lambda x: x[0], reverse=True)[:10]
    while count <= 12 and ranked:
        local = {k: list(v) for k, v in used.items()}
        shots = []
        for n in range(count):
            length = round(total*(n+1)/count) - round(total*n/count)
            candidates = []
            for relevance, item in ranked:
                check()
                ident = item["id"]
                if int(item["duration"]*1000) - item.get("offset", 0) < length:
                    continue
                if ident not in sampled:
                    try:
                        sampled[ident] = sample(store, item, check)
                    except (ValueError, OSError):
                        sampled[ident] = None
                if sampled[ident] is None:
                    continue
                previous = local.get(ident, [])
                start, quality = choose_start(item, length, previous, sampled[ident])
                repeat = bool(shots and shots[-1]["asset_id"] == ident)
                weight = min(relevance, 12) + quality - 8*repeat - min(5, len(previous))
                candidates.append((weight, item, start))
            if not candidates:
                break
            _, item, start = max(candidates, key=lambda row: row[0])
            local.setdefault(item["id"], []).append((start, start+length))
            shots.append(dict(asset_id=item["id"], grant=item["revision"], in_ms=start, out_ms=start+length,
                              source_hash=Path(item["blob"]).stem, **{key: item.get(key, "") for key in
                              ("name", "url", "author", "license", "license_url", "credit", "expires", "reviewed")}))
        if len(shots) == count:
            used.update(local)
            return shots
        count += 1
    return []


def render(store, shots, target, seconds, size, owner):
    """One encode per segment. Round cumulative boundaries, never each shot in isolation."""
    w, h = size
    args = ["ffmpeg", "-v", "error", "-nostdin", "-filter_complex_threads", "2"]
    graph, inputs = [], []
    elapsed = frames = 0
    verified = set()
    for i, shot in enumerate(shots):
        check_run(owner)
        path = store.original(shot["asset_id"])
        if path not in verified and media.digest(path) != shot["source_hash"]:
            raise ValueError("The original file has changed.")
        verified.add(path)
        elapsed += shot["out_ms"]-shot["in_ms"]
        end = max(1, round(elapsed*30/1000))
        if end <= frames:
            raise ValueError("Clip duration does not match the narration.")
        label = " · ".join(filter(None, ["示意画面", shot["credit"]]))
        stamp = target.with_name(f"stamp-{i}.png")
        media.make_stamp(label, size).save(stamp)
        args += ["-protocol_whitelist", "file", "-format_whitelist", "mov,matroska,webm", "-threads", "2",
                 "-ss", str(shot["in_ms"]/1000), "-i", str(path), "-i", str(stamp)]
        graph.append(f"[{2*i}:v]setpts=PTS-STARTPTS,fps=30,scale={w}:{h}:force_original_aspect_ratio=decrease,"
                     f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,tpad=stop_mode=clone:stop_duration=0.1,"
                     f"trim=end_frame={end-frames},setpts=PTS-STARTPTS[v{i}];"
                     f"[v{i}][{2*i+1}:v]overlay=0:0,format=yuv420p[c{i}]")
        inputs.append(f"[c{i}]")
        frames = end
    graph.append("".join(inputs)+f"concat=n={len(inputs)}:v=1:a=0[out]")
    media.run(args + ["-filter_complex", ";".join(graph), "-map", "[out]", "-an", "-r", "30",
                      "-c:v", "libx264", "-preset", "veryfast", "-threads", "3", "-movflags", "+faststart",
                      str(target)], 240, check=lambda: check_run(owner))
    if abs(media.inspect_media(target, "video")[2] - seconds) > .05:
        raise ValueError("Clip duration does not match the narration.")


def produce(studio, run, indices):
    pid, settings = run["project"], run["options"]["footage"]
    check = lambda: check_run(run)
    detail = studio.detail(pid)
    segments = [s for s in detail["segments"] if s["index"] in indices and not s.get("binding")]
    if not segments:
        return
    if any(not s["playback_seconds"] for s in segments):
        raise ValueError("Generate the narration first.")
    status = run["footage"] = dict(total=len(segments), completed=0, shots=0, cards=0, found=0, warning="")
    store = studio.news.store
    pool = acquire(studio, detail, segments, settings, run)
    brief = detail["state"].get("brief", {})
    topic = " ".join([brief.get("query", ""), brief.get("title", ""), *queries(detail, segments)[:1]])
    used, sampled, plans = {}, {}, {}
    for s in detail["segments"]:
        if s.get("binding") and s["binding"]["kind"] == "video":
            for shot in media.sources(s["binding"]):
                used.setdefault(shot["asset_id"], []).append((shot["in_ms"], shot["out_ms"]))
    for s in segments:
        check()
        ranked = []
        for item in pool:
            relevance = score(s["content"], item) + min(4, score(topic, item))
            if item.get("direct"):
                relevance += 4
            elif item.get("candidate"):
                query = item["query"].casefold()
                if query in s["content"].casefold() or query in {word.casefold() for word in terms(s["content"])}:
                    relevance += 5
                elif query in topic.casefold():
                    relevance += 2
            if relevance:
                ranked.append((relevance, item))
        plans[s["index"]] = edit_list(store, ranked, s, used, sampled, check)
    if not any(plans.values()):
        raise ValueError(status["warning"] or feeds.NO_VIDEO)
    for s in segments:
        check()
        shots = plans[s["index"]]
        if shots:
            asset, grant = shots[0]["asset_id"], shots[0]["grant"]
        else:
            card = store.card(dict(title=s["content"][:108], source="本片旁白摘录"))
            card = feeds.approve(store, card, "Project narration excerpt for this production.", "")
            asset, grant = card["id"], card["revision"]
        detail = media.apply(studio, pid, {"asset": asset, "grant": grant, "index": s["index"],
                             "revision": detail["revision"]}, owner=run, shots=shots)
        status["completed"] += 1
        status["shots"] += len(shots)
        status["cards"] += int(not shots)
