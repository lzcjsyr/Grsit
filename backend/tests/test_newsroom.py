"""Offline tests for the news desk and library -> standard assembly path."""
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import Studio, Conflict, atomic_json
import autorun
import media_catalog as catalog
import newsroom
import news_sources as sources


ROOT = Path(__file__).resolve().parents[2]
RSS = b"""<rss><channel><item><title>New city rail service starts today</title>
<link>https://example.org/story?utm_source=copy</link>
<description>Railways &amp; transit</description></item></channel></rss>"""
ATOM = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
<title>New city rail service starts today</title><link href="https://other.org/announcement"/>
<summary>Updated timetable</summary></entry></feed>"""


class DeskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.studio = Studio(ROOT / "build/engine", base / "data", base / "work")
        self.desk = self.studio.news
        self.lib = self.desk.store

    def project(self):
        self.pid = self.studio.create({"name": "港口", "settings": {
            "global": {"opening_quote": False},
            "step5": {"video_size": "640x360", "enable_subtitles": False, "assembly_method":"standard"},
            "three_by_four": {"enabled": False}}})["id"]
        self.p = self.studio.project(self.pid)
        self.script = {"actual_segments": 1, "segments": [
            {"index": 1, "content": "首班列车。", "length": 5, "estimated_duration": 1, "visualizer": "image"}]}
        atomic_json(self.p / "text/script.json", self.script)
        with wave.open(str(self.p / "voice/voice_1.wav"), "wb") as f:
            f.setparams((1, 2, 16000, 0, "NONE", ""))
            f.writeframes(b"\0\0"*16000)

    def review(self, item):
        return self.lib.review({**item, "status": "approved", "basis": "Test fixture, owned",
                                "captured": "2026-12-14 · studio"})

    def bind(self, item, **kwargs):
        return catalog.apply(self.studio, self.pid, dict(asset=item["id"], grant=item["revision"], index=1,
                    revision=self.studio.detail(self.pid)["revision"], **kwargs))

    def test_feed_dedup_and_preserve_cache(self):
        profile = self.desk.configure({**newsroom.DEFAULT, "feeds": sources.FEEDS[:2], "keywords": "rail"})
        with patch.object(sources, "fetch", lambda url: RSS if url == sources.FEEDS[0] else ATOM):
            self.desk.update(profile)
        snapshot = self.desk.snapshot()
        self.assertEqual(len(snapshot["topics"]), 1)
        topic = snapshot["topics"][0]
        self.assertEqual(topic["sites"], 2)
        self.assertFalse(any("utm_source" in s["url"] for s in topic["sources"]))
        self.desk.action("mark", dict(id=topic["id"], action="saved"))
        with patch.object(sources, "fetch", side_effect=TimeoutError("offline")):
            self.desk.update(profile)
        self.assertEqual(self.desk.snapshot()["topics"][0]["mark"], "saved")
        self.assertEqual(self.desk.last_error, "offline")
        body = dict(topic=topic["id"], angle="谁能省时间？", request_id="test-create",
                    source_revision=topic["sources"][0]["revision"])
        result = self.desk.create(body)
        self.assertEqual(self.desk.create(body), result)
        self.assertEqual(len(self.studio.projects()), 1)
        detail = self.studio.detail(result["id"])
        self.assertEqual(detail["state"]["brief"]["angle"], body["angle"])
        self.assertEqual(detail["state"]["settings"]["step5"]["assembly_method"], "standard")
        self.assertFalse(detail["state"]["project_overrides"]["global"]["opening_quote"])
        self.assertTrue((Path(result["path"])/".studio/discovery/brief.json").exists())
        from context import prepare
        for headless in (False, True):
            launch = prepare(self.studio, Path(result["path"]), {"step": "1", "headless": headless})
            self.assertIn("brief.json", Path(launch["context"]).read_text("utf-8"))
        with self.assertRaises(Conflict):
            self.desk.create({**body, "angle": "different"})
        self.assertFalse(self.desk.brief(result["id"], {"compare":True})["changes"])
        with patch.object(sources, "fetch", return_value=RSS.replace(b"Railways", b"Correction")):
            self.desk.fetch_feed(sources.FEEDS[0])
        changes = self.desk.brief(result["id"], {"compare":True})["changes"]
        self.assertEqual(len(changes), 1)
        before = detail["state"]["brief"]
        self.assertNotEqual(before["sources"][0]["revision"],changes[0]["revision"])
        update = {"created":before["created"], "adopt":[changes[0]["revision"]], "angle":"New angle"}
        after = self.desk.brief(result["id"], update)
        self.assertEqual(after["state"]["brief"]["angle"],"New angle")
        with self.assertRaises(Conflict):
            self.desk.brief(result["id"], update)

    def test_feed_time_and_limits(self):
        self.assertEqual(sources.timestamp("2026-01-01T00:00:00Z"), sources.timestamp("Thu, 1 Jan 2026 08:00:00 +0800"))
        self.assertIsNone(sources.timestamp("unknown"))
        item = sources.parse_feed(RSS,sources.FEEDS[0])[0]
        self.assertFalse(newsroom.rank([item], {**newsroom.DEFAULT, "exclude":"rail"}, time.time()))
        self.assertFalse(newsroom.rank([{**item, "published": 100}], newsroom.DEFAULT, time.time()))
        with self.assertRaises(ValueError):
            sources.parse_feed(b"<!DOCTYPE rss><rss/>", sources.FEEDS[0])
        with self.assertRaises(ValueError):
            sources.fetch("https://127.0.0.1/")
        self.assertFalse(self.desk.refresh()["started"])

    def test_short_titles_and_matching_phrases(self):
        stories = [{"title": "铁路通车", "published": t} for t in (100, 120, 100000)]
        self.assertEqual(sorted(map(len, sources.clusters(stories))), [1, 2])
        self.assertEqual(sources.matching_phrases("地铁首班车已出发", "地铁首班车  地铁"), ["地铁首班车"])

    def test_opt_in_collection_and_online_import(self):
        with patch.object(sources, "fetch", return_value=RSS):
            self.desk.fetch_feed(sources.FEEDS[0])
        topic = self.desk.snapshot()["topics"][0]
        with patch.object(self.desk, "collect") as collect:
            result = self.desk.create(dict(topic=topic["id"], request_id="collect-test", angle="Rail",
                query="railway", source_revision=topic["sources"][0]["revision"], auto_media=True))
            collect.assert_called_once_with(result["id"], "railway")
        card = self.lib.card({"title": "Railway", "source": "Test"})
        raw = self.lib.path(card).read_bytes()
        info = {"url": "https://upload.wikimedia.org/example.png", "mime": "image/png", "size": len(raw),
                "descriptionurl": "https://commons.wikimedia.org/wiki/File:Railway.png",
                "extmetadata": {"Artist": {"value": "<a>Test creator</a>"}}}
        response = {"query": {"pages": [{"title": "File:Railway.png", "imageinfo": [info]}]}}
        with patch.object(sources, "fetch", return_value=json.dumps(response).encode()):
            found = self.desk.search("railway", "image")
        def download(url, limit, *, output, host):
            self.assertEqual(host, "upload.wikimedia.org")
            output.write(raw)
        with patch.object(sources, "fetch", side_effect=download):
            item = self.desk.action("fetch", {"id": found[0]["id"]})
        self.assertEqual(item["author"], "Test creator")
        self.assertEqual(item["status"], "unknown")
        self.assertEqual(item["blob"], card["blob"])
        self.assertNotEqual(item["id"], card["id"])
        self.assertIn("railway", self.desk.materials(result["id"], 0)["assets"][0]["topic_match"])

    def test_card_permissions_reuse_and_revocation(self):
        self.project()
        a = self.lib.card({"title":"沿海铁路开通", "source":"测试数据 · 12月14日"})
        with self.assertRaises(Conflict):
            self.bind(a)
        approved = self.review(a)
        self.assertTrue(self.lib.poster(a["id"]).is_file())
        result = self.bind(approved)
        self.assertEqual(result["segments"][0]["binding"]["role"], "card")
        self.assertEqual(self.desk.materials(self.pid, 1)["assets"][0]["linked"], True)
        self.assertNotIn("3", result["state"]["stale"])
        self.assertNotIn("6", result["state"]["stale"])
        self.assertIn("5", result["state"]["stale"])
        self.lib.review({**approved, "status":"blocked"})
        self.assertEqual(self.lib.get("reviews", f"{a['id']}-{approved['revision']}"), approved)
        with self.assertRaises(ValueError):
            self.lib.review(approved)
        self.assertTrue(self.studio.detail(self.pid)["state"]["media_issues"])
        with self.assertRaises(Conflict):
            self.studio.run_job(self.pid, {"step":"5"})
        released = catalog.release(self.studio,self.pid,{"index":1, "revision":result["revision"]})
        self.assertFalse(released["segments"][0]["binding"])

    def test_interrupted_binding_restores_previous_visual(self):
        self.project()
        first = self.review(self.lib.card({"title": "First", "source": "Test"}))
        second = self.review(self.lib.card({"title": "Second", "source": "Test"}))
        original = self.bind(first)["segments"][0]["binding"]
        select = self.studio.select

        def interrupted(*args):
            select(*args)
            raise OSError("interrupted after placing visual")

        with patch.object(self.studio, "select", side_effect=interrupted), self.assertRaises(OSError):
            self.bind(second)
        self.assertFalse((self.p / ".studio/media-selection.json").exists())
        self.assertEqual(self.studio.detail(self.pid)["segments"][0]["binding"], original)
        self.assertEqual(catalog.digest(self.p / "images/segment_1.png"), original["sha256"])

    def test_real_time_cut_preserves_frames_and_removes_location_audio(self):
        # Each frame encodes its index modulo 256 in luma. Check the exact interval [32s, 40s).
        original, clip = self.lib.root / "source.mp4", self.lib.root / "clip.mp4"
        catalog.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                     "color=s=128x72:r=30:d=41,geq=lum='mod(N,256)':cb=128:cr=128",
                     "-f", "lavfi", "-i", "sine=duration=41", "-c:v", "libx264", "-crf", "0",
                     "-threads", "2", "-c:a", "aac", str(original)])
        catalog.prepare(original, clip, "", 32000, 8, (256, 144))
        frames = catalog.run(["ffmpeg", "-v", "error", "-i", str(clip), "-vf", "crop=2:2,extractplanes=y",
                              "-f", "rawvideo", "pipe:1"])[::4]
        self.assertEqual(len(frames), 240)
        for i in (0, 120, 239):
            self.assertAlmostEqual(frames[i], (960 + i) % 256, delta=1)
        self.assertFalse(catalog.run(["ffprobe", "-v", "error", "-select_streams", "a",
                                     "-show_entries", "stream=index", str(clip)]))

    def test_import_and_actual_standard_assembly(self):
        self.project()
        video = catalog.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=size=320x180:rate=30:duration=3",
                             "-an","-c:v","libx264","-threads","2","-movflags","frag_keyframe+empty_moov","-f","mp4","pipe:1"])
        a = self.review(self.lib.ingest(io.BytesIO(video),len(video),"test.mp4"))
        self.assertTrue(self.lib.poster(a["id"]).is_file())
        with self.assertRaises(ValueError):
            self.bind(a,in_ms=2500)
        d = self.bind(a,in_ms=1000)
        b = d["segments"][0]["binding"]
        self.assertEqual((b["in_ms"],b["out_ms"]),(1000,2000))
        self.assertEqual(d["segments"][0]["visualizer"],"image")
        for mode in ("segments","static","render"):
            with self.assertRaises((ValueError,Conflict)):
                self.studio.run_job(self.pid,{"step":"4","mode":mode,"batch":"all"})
        plan=autorun.next_job(self.studio,self.pid,"4",autorun.options_from({"scope":"all"}),set(),d)
        self.assertIsNone(plan)
        self.assertEqual(b["sha256"], catalog.digest(self.p / "images/segment_1.mp4"))
        job=self.studio.run_job(self.pid,{"step":"5"})
        deadline=time.monotonic()+90
        while time.monotonic()<deadline and self.studio.running(self.pid):
            time.sleep(.2)
        actual=self.studio.jobs[job["id"]]
        self.assertEqual(actual["status"],"succeeded",str(actual["log"])[-1600:])
        ledger=json.loads((self.p/catalog.SOURCE_FILE).read_text("utf-8"))
        self.assertEqual(ledger["segments"]["1"]["in_ms"],1000)
        self.assertEqual(ledger["master_hash"],catalog.digest(self.p/"final_video.mp4"))
        self.assertFalse(self.studio.detail(self.pid)["state"]["media_issues"])
        portrait=self.studio.run_job(self.pid,{"step":"5","mode":"three_by_four"})
        deadline=time.monotonic()+90
        while time.monotonic()<deadline and self.studio.running(self.pid):
            time.sleep(.2)
        actual=self.studio.jobs[portrait["id"]]
        self.assertEqual(actual["status"],"succeeded",str(actual["log"])[-1700:])
        ledger=json.loads((self.p/catalog.SOURCE_FILE).read_text("utf-8"))
        self.assertEqual(ledger["portrait_hash"],catalog.digest(self.p/"final_video_3x4.mp4"))
        self.script["segments"][0]["content"]="Different words"
        atomic_json(self.p / "text/script.json", self.script)
        self.assertTrue(self.studio.detail(self.pid)["state"]["media_issues"])
        with self.assertRaises(Conflict):
            self.studio.run_job(self.pid, {"step":"5","mode":"three_by_four"})
        catalog.release(self.studio, self.pid, {"index": 1, "revision": self.studio.detail(self.pid)["revision"]})
        with self.assertRaisesRegex(Conflict, "Rebuild the master"):
            self.studio.run_job(self.pid, {"step":"5","mode":"three_by_four"})

    def test_bad_upload_leaves_no_entries(self):
        with self.assertRaises(ValueError):
            self.lib.ingest(io.BytesIO(b"x"), 300, "file.mp4")
        self.assertEqual(self.lib.items("asset"), [])

    def test_changed_original_and_removed_segment(self):
        self.project()
        card = {"title": "Test", "source": "Release, 2026"}
        item = self.review(self.lib.card(card))
        self.bind(item)
        state = self.studio.state(self.p)
        settings = self.studio.effective(state)
        self.lib.path(item).write_bytes(b"replaced original")
        with self.assertRaisesRegex(ValueError, "Original media"):
            catalog.deliver(self.p, self.studio.data, settings, lambda *_: self.fail("must not render"))
        restored = self.lib.card(card)
        self.assertEqual(restored["id"], item["id"])
        self.assertEqual(catalog.digest(self.lib.path(restored)), Path(item["blob"]).stem)
        atomic_json(self.p / "text/script.json", {"segments": []})
        self.assertEqual(catalog.active(state, self.p), {})
        self.assertIn(1, catalog.active(state))

    def test_guard_changed_approval_during_export(self):
        self.project()
        item = self.review(self.lib.card({"title":"Test", "source":"Release, 2026"}))
        self.bind(item)
        original = self.p / "final_video.mp4"
        original.write_bytes(b"old-master")
        def revoke(path, plan):
            self.assertIn("1",plan)
            path.write_bytes(b"new-master")
            self.lib.review({**item, "status":"blocked"})
            return {"success":True}
        settings=self.studio.effective(self.studio.state(self.p))
        with patch("server.duration", return_value=1.0), self.assertRaises(ValueError):
            catalog.deliver(self.p,self.studio.data,settings,revoke)
        self.assertEqual(original.read_bytes(),b"old-master")
        self.assertFalse((self.p/catalog.SOURCE_FILE).exists())


if __name__ == "__main__":
    unittest.main()
