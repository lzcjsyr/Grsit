"""Exercise the real scheduler, catalogue, FFmpeg and standard assembly with offline originals."""
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import wave
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import autorun
import auto_footage as cuts
import footage_sources as feeds
import media_catalog as media
import service
import youtube_search as yt
from server import Studio, atomic_json


class FootageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.studio = Studio(Path(__file__).resolve().parents[2]/"build/engine", base/"data", base/"work")
        self.store = self.studio.news.store
        self.pid = self.studio.create({"name": "列车", "settings": {
            "global": {"opening_quote": False}, "step5": {"assembly_method": "agent",
            "video_size": "640x360", "enable_subtitles": False}, "three_by_four": {"enabled": False}}})["id"]
        self.p = self.studio.project(self.pid)
        atomic_json(self.p/"text/raw.json", {"content": "列车驶向车站。", "video_titles": ["列车"]})
        atomic_json(self.p/"text/script.json", {"actual_segments": 1, "segments": [{"index": 1, "content": "列车驶向车站。",
                    "length": 7, "estimated_duration": 8, "visualizer": "image"}]})
        with wave.open(str(self.p/"voice/voice_1.wav"), "wb") as f:
            f.setparams((1, 2, 16000, 0, "NONE", ""))
            f.writeframes(b"\0\0"*int(8.17*16000))
        self.studio.detail(self.pid)

    def video(self, color="red", duration=6):
        return media.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                          f"color=c={color}:s=320x180:r=24:d={duration}", "-f", "lavfi", "-i",
                          f"sine=duration={duration}", "-c:v", "libx264", "-threads", "2",
                          "-c:a", "aac", "-movflags", "frag_keyframe+empty_moov", "-f", "mp4", "pipe:1"])

    def local(self, color):
        raw = self.video(color)
        item = self.store.ingest(io.BytesIO(raw), len(raw), f"train-{color}.mp4")
        return self.store.review({**item, "status": "approved", "basis": "test footage"})

    def run_auto(self, settings, steps=("4", "5"), expected="succeeded"):
        body = {"footage": settings, "steps": list(steps)}
        plan = autorun.plan(self.studio, self.pid, body)
        self.assertFalse(plan["blocked"], plan)
        self.assertTrue(plan["steps"][0]["footage"])
        result = autorun.start(self.studio, self.pid, body)
        run = self.studio.autoruns[result["id"]]
        deadline = time.monotonic()+80
        while run["status"] in autorun.ACTIVE and time.monotonic() < deadline:
            time.sleep(.1)
        self.assertEqual(run["status"], expected, (run["message"], run["steps"]))
        return run

    def test_real_assembly_and_second_source_revocation(self):
        self.local("red")
        self.local("blue")
        run = self.run_auto({"source": "library"})
        self.assertEqual(run["footage"]["shots"], 2)
        ledger = json.loads((self.p/media.SOURCE_FILE).read_text("utf-8"))
        shots = ledger["segments"]["1"]["shots"]
        self.assertEqual(len({s["asset_id"] for s in shots}), 2)
        self.assertEqual(sum(s["out_ms"]-s["in_ms"] for s in shots), 8170)
        self.assertEqual(ledger["master_hash"], media.digest(self.p/"final_video.mp4"))
        clip = self.p/"images/segment_1.mp4"
        self.assertAlmostEqual(media.inspect_media(clip, "video")[2], 8.17, delta=.05)
        self.assertFalse(media.run(["ffprobe", "-v", "error", "-select_streams", "a",
                                    "-show_entries", "stream=index", str(clip)]))
        def pixel(at):
            return media.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(clip), "-frames:v", "1",
                              "-vf", "crop=2:2,format=rgb24", "-f", "rawvideo", "pipe:1"])
        self.assertNotEqual(pixel(1), pixel(6))
        self.assertEqual(self.studio.effective(self.studio.state(self.p))["step5"]["assembly_method"], "agent")
        self.assertIsNone(autorun.next_job(self.studio, self.pid, "4", autorun.options_from(
            {"footage": {"source": "library", "replace": True}}), set()))
        second = self.store.get("asset", shots[1]["asset_id"])
        self.store.review({**second, "status": "blocked"})
        self.assertEqual(self.studio.detail(self.pid)["state"]["media_issues"][0]["reason"], "Check media permissions")

    def test_download_validation_consent_and_direct_cut(self):
        youtube = self.studio.news.youtube
        direct = {"source": "links", "links": [{"id": "aB8xyG42r_9", "start": 2}]}
        invalid = {"source": "links", "links": [{"id": "https://example.org/abc"}]}
        with self.assertRaises(ValueError):
            feeds.options(invalid)
        with patch.object(feeds, "download") as get:
            self.assertEqual(feeds.problem(self.studio, feeds.options(direct)), feeds.PERMISSION)
            direct["approved"] = True
            self.assertEqual(feeds.problem(self.studio, feeds.options(direct)), yt.DISABLED)
            get.assert_not_called()
        youtube.consent(True)
        raw = self.video("yellow", 14)
        def mock_download(ident, directory, check):
            check()
            f = directory/"original.mp4"
            f.write_bytes(raw)
            return f, {"title": "Demonstration", "channel": "Test channel"}
        with patch.object(feeds, "download", side_effect=mock_download) as get:
            self.run_auto(direct, ("4",))
            get.assert_called_once()
        parts = self.studio.detail(self.pid)["segments"][0]["binding"]["shots"]
        self.assertEqual(parts[0]["in_ms"], 2000)
        self.assertTrue(all(s["url"] == yt.watch_url("aB8xyG42r_9") for s in parts))
        item = self.store.get("asset", parts[0]["asset_id"])
        self.store.review({**item, "status": "blocked"})
        with self.assertRaisesRegex(ValueError, "permissions"):
            feeds.youtube_video(self.studio.news, direct, direct["links"][0], lambda: None)

    def test_empty_library_does_not_claim_video_success(self):
        result = self.run_auto({"source": "library"}, ("4",), "failed")
        self.assertEqual(result["message"], feeds.NO_VIDEO)
        self.assertFalse(self.studio.detail(self.pid)["segments"][0]["visual"])

    def test_search_only_uses_cc_and_skips_unlicensed_candidates(self):
        desk = self.studio.news
        desk.youtube.consent(True)
        rows = [{"license": "youtube", "id": "aB8xyG42r_9"},
                {"license": "creativeCommon", "id": "aB8xyG42r_1", "duration": 22, "channelId":"UCtest"}]
        raw = self.video("red", 12)
        def download(ident, directory, check):
            self.assertEqual(ident, rows[1]["id"])
            f = directory/"original.mp4"
            f.write_bytes(raw)
            return f, dict(title="Train", channel="Test", channel_id="UCtest")
        with patch.object(desk.youtube, "status", return_value=dict(configured=True, enabled=True)), \
                patch.object(desk.youtube, "search", return_value={"items": rows}) as search, \
                patch.object(feeds, "download", side_effect=download) as get:
            self.run_auto({"source": "youtube", "approved": True}, ("4",))
            self.assertTrue(all(call.args[0]["cc"] for call in search.call_args_list))
            get.assert_called_once()

    def test_youtube_product_search_excludes_unrelated_skydiving(self):
        detail = {"state": {"brief": {"query": "chatgpt", "english": "ChatGPT Skydive Mac demo"}},
                  "raw": {}}
        searches, required = cuts.youtube_queries(detail, [{"content": "Skydive 控制电脑。"}])
        self.assertEqual(searches[0], "ChatGPT Skydive")
        self.assertTrue(cuts.youtube_match({"title": "ChatGPT Skydive Can See Your Mac Screen"}, required))
        self.assertFalse(cuts.youtube_match({"title": "Baby sky diving #chatgpt"}, required))

    def test_cancel_prevents_applying_a_cut(self):
        with self.assertRaises(cuts.Stopped):
            cuts.check_run({"status": "stopping"})
        self.assertFalse(feeds.open_license({"license": "CC BY-NC"}))
        self.assertFalse(feeds.open_license({"license": "CC BY-SA 4.0"}))

    def test_commons_import_credit_and_one_short_source(self):
        video = self.video("blue", 3)
        row = dict(kind="video", id="example", author="Illustrator", name="Train.webm",
                   size=len(video), url="https://commons.wikimedia.org/wiki/File:Train.mp4",
                   download="https://upload.wikimedia.org/example.mp4", license="CC BY 4.0",
                   license_url="https://creativecommons.org/licenses/by/4.0/")
        self.assertFalse(feeds.open_license({**row, "author": ""}))
        self.assertFalse(feeds.open_license({**row, "license_url": "https://example.org/"}))
        def fetch(url, limit, *, output, host):
            self.assertEqual(host, "upload.wikimedia.org")
            output.write(video)
        with patch("news_sources.commons", return_value=[row]), patch("news_sources.fetch", side_effect=fetch):
            result = self.run_auto({"source": "commons"}, ("4",))
        self.assertEqual(result["footage"]["shots"], 3)
        binding = self.studio.detail(self.pid)["segments"][0]["binding"]
        self.assertTrue(all(shot["out_ms"] <= 3100 and "Illustrator" in shot["credit"]
                            and shot["license_url"] == row["license_url"] for shot in binding["shots"]))

    def test_authorization_revoked_during_download_keeps_library_empty(self):
        desk = self.studio.news
        desk.youtube.consent(True)
        source = feeds.options({"source":"links", "approved":True, "links":[{"id":"exampleId01"}]})
        def revoke(ident, directory, check):
            desk.youtube.consent(False)
            check()
        with patch.object(feeds, "download", side_effect=revoke), self.assertRaisesRegex(ValueError, "Enable"):
            feeds.youtube_video(desk, source, source["links"][0], lambda:None)
        self.assertEqual(self.store.items("asset"), [])

    def test_stopped_run_does_not_commit_prepared_segment(self):
        self.local("blue")
        def cancel(store, shots, target, seconds, size, owner):
            target.write_bytes(b"cancelled")
            autorun.stop(self.studio, owner["id"])
        with patch.object(cuts, "render", side_effect=cancel):
            self.run_auto({"source":"library"}, ("4",), "stopped")
        self.assertFalse(self.studio.detail(self.pid)["segments"][0]["binding"])

    def test_upgrade_keeps_busy_service_and_reuses_compatible_service(self):
        old = {"pid": 1}
        compatible = {"pid": 2, "features": ["automatic-footage"]}
        with patch.object(service, "discover", return_value=old), \
                patch.object(service, "request", side_effect=HTTPError("http://localhost/",409,"Busy",{},None)):
            self.assertEqual(service.ensure(self.p, self.p, self.p, self.p, {}), old)
        with patch.object(service, "discover", return_value=compatible), patch.object(service, "request") as req:
            self.assertEqual(service.ensure(self.p, self.p, self.p, self.p, {}), compatible)
            req.assert_not_called()
