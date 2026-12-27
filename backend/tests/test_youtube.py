"""YouTube API contracts using fixtures only, isolated from user data and API quota."""
from datetime import datetime
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import youtube_search as yt
import clip_suggestions as shots
import media_catalog
import news_sources
from server import Studio

ID = "demoVideo01"
CHANNEL = "UC" + "a"*22
SECRET = "dummy-no-real-api-key"


def fixtures(resource, params, secret):
    if resource == "search":
        snippet = dict(channelId=CHANNEL, channelTitle="City News", publishedAt="2026-10-01T11:00:00Z",
                       title="Metro & train", thumbnails={"medium": {"url": "https://i.ytimg.com/vi/demoVideo01/mqdefault.jpg"}})
        return [{"id":{"videoId": ID}, "snippet":snippet},
                {"id":{"videoId":"wrong/path"}, "snippet":snippet}]
    return [{"id": ID, "contentDetails":{"duration":"PT1H2M3S","definition":"hd"},
             "status":{"license":"creativeCommon","embeddable":True}}]


class YouTubeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.studio = Studio(Path(__file__).resolve().parents[2] / "build/engine", base / "data", base / "work")
        self.news = self.studio.news
        self.yt = self.news.youtube

    def enable(self):
        self.studio.set_credentials({yt.KEY: SECRET})
        self.yt.consent(True)

    def test_disabled_or_missing_key_never_calls_google(self):
        with patch.object(yt, "request_api") as call:
            with self.assertRaisesRegex(ValueError, "Enable"):
                self.yt.search({"query":"train"})
            self.yt.consent(True)
            with self.assertRaisesRegex(ValueError, "Save"):
                self.yt.search({"query":"train"})
            self.enable()
            for invalid in ({"channel":"invalid"}, {"language":"abc"}, {"days":-1}, {"duration":"huge"}):
                with self.assertRaises(ValueError):
                    self.yt.search(dict(query="test", **invalid))
            call.assert_not_called()

    def test_filters_details_cache_and_no_download(self):
        self.enable()
        args = dict(query="地铁 metro", language="en", days=7, order="date", hd=True, cc=True,
                    channel=CHANNEL, duration="medium")
        with patch.object(yt, "request_api", side_effect=fixtures) as req:
            result = self.news.action("youtube", args)
            self.assertEqual(self.yt.search(args), result)
            self.assertEqual(req.call_count, 2)
            method,params,secret = req.call_args_list[0].args
            self.assertEqual((method, secret), ("search", SECRET))
            self.assertEqual(params["videoLicense"], "creativeCommon")
            self.assertEqual(params["channelId"], CHANNEL)
            self.assertEqual(params["videoDefinition"], "high")
            self.assertEqual(params["relevanceLanguage"], "en")
            self.assertIn("publishedAfter",params)
            self.assertEqual(req.call_args_list[1].args[1]["id"], ID)
        item, = result["items"]
        self.assertEqual((item["duration"],item["playable"]), (3723,True))
        self.assertEqual(self.yt.status()["remaining"],yt.LIMIT-1)
        self.assertNotIn(SECRET,json.dumps([result,self.yt.status()]))
        self.assertFalse(self.news.store.get("online",ID))
        with self.assertRaises(ValueError):
            self.news.action("fetch",{"id":ID})
        self.studio.set_credentials({})
        self.assertFalse(self.yt.cache)

    def test_budget_and_consent_change_while_running(self):
        self.enable()
        def stop(resource, params, secret):
            self.yt.consent(False)
            return []
        with patch.object(yt, "request_api", side_effect=stop):
            with self.assertRaisesRegex(ValueError, "Enable"):
                self.yt.search({"query":"train"})
        self.assertFalse(self.yt.cache)
        self.yt.consent(True)
        self.news.store.save("youtube","budget",dict(day=str(datetime.now().date()),used=yt.LIMIT))
        with self.assertRaisesRegex(ValueError, "limit reached"):
            self.yt.search({"query":"station"})

    def test_project_search_and_isolation(self):
        self.enable()
        self.news.action("youtube-filters",dict(query="not saved", channel=CHANNEL,days=1,hd=True))
        self.assertNotIn("query",self.yt.status()["filters"])
        source = dict(id="example", title="新线通车", host="example.org", url="https://example.org/train",
                      revision="v1", summary="", published=time.time())
        self.news.store.save("feeds",news_sources.FEEDS[0],{"items":[source]})
        completed = threading.Event()
        def search(resource, params, secret):
            if resource=="videos":
                completed.set()
            return fixtures(resource,params,secret)
        with patch.object(yt,"request_api",side_effect=search):
            item=self.news.create(dict(topic="example", request_id="test-key-1", source_revision="v1",
                                      query="metro", angle="通车", auto_youtube=True))
            self.assertTrue(completed.wait(5))
            key=news_sources.key(str(self.studio.project(item["id"])))
            for _ in range(50):
                if not self.yt.project_results(key).get("running"):
                    break
                time.sleep(.02)
        self.assertEqual(self.yt.project_results(key)["items"][0]["id"],ID)
        self.assertEqual(self.news.search_progress(item["id"])["youtube"], len(self.yt.project_results(key)["items"]))
        self.assertEqual(self.yt.project_results(key)["filters"]["channel"],CHANNEL)
        self.assertEqual(self.yt.project_results(key)["filters"]["query"],"metro")
        self.assertTrue(self.yt.project_results(key)["filters"]["hd"])
        self.assertEqual(self.yt.project_results("unrelated"),{})
        self.assertNotIn(SECRET,json.dumps(self.studio.detail(item["id"])))
        self.assertNotIn(ID,json.dumps(self.studio.detail(item["id"])))
        with patch.object(yt.time,"monotonic",return_value=time.monotonic()+yt.TTL+1):
            self.yt.expire()
            self.assertFalse(self.yt.projects)
            self.assertFalse(self.yt.cache)
        self.yt.consent(False)
        self.assertFalse(self.yt.status()["filters"])
        self.assertEqual(self.yt.project_results(key),{})

    def test_api_credentials_and_errors_are_private(self):
        with patch.object(yt, "PublicHTTPS") as transport:
            conn = transport.return_value
            response = conn.getresponse.return_value
            response.status = 403
            response.read.return_value = json.dumps({"error":{"message":SECRET,"errors":[{"reason":"quotaExceeded"}]}}).encode()
            with self.assertRaisesRegex(ValueError,"limit reached") as problem:
                yt.request_api("search",{"q":"a & b"},SECRET)
            self.assertNotIn(SECRET,str(problem.exception))
            self.assertNotIn(SECRET,conn.request.call_args.args[1])
            self.assertEqual(conn.request.call_args.kwargs["headers"]["X-Goog-Api-Key"],SECRET)
            conn.close.assert_called()
            conn.request.side_effect=OSError(SECRET)
            with self.assertRaisesRegex(ValueError,"unavailable"):
                yt.request_api("search",{},SECRET)

    def test_local_original_is_always_reviewed(self):
        with patch.object(media_catalog,"inspect_media", return_value=(480,270,38)):
            item = self.news.store.ingest(io.BytesIO(b"video"),5,"user.mp4",youtube_id=ID,start_ms=3000)
        self.assertEqual(item["start_ms"],3000)
        self.assertEqual(item["url"],"https://www.youtube.com/watch?v="+ID)
        self.assertFalse(media_catalog.valid(item))
        with self.assertRaises(ValueError):
            self.news.store.ingest(io.BytesIO(b"x"),1,"user.mp4",youtube_id="bad/host")
        with self.assertRaises(ValueError):
            self.news.store.ingest(io.BytesIO(b"x"),1,"user.png",youtube_id=ID)

    def test_frame_timestamps_and_model_contract(self):
        times = shots.sample_times(0,7200000,8000)
        self.assertEqual((len(times),times[0],times[-1]),(12,0,7192000))
        self.assertEqual(shots.sample_times(2600,3600,1000),[2600])
        with self.assertRaises(ValueError):
            shots.sample_times(0,900,1000)
        # Exercise the bundled SDK without making any network call.
        with patch("google.genai.models.Models.generate_content") as send:
            send.return_value.text = '[{"frame":1,"reason":"列车"}]'
            rows = shots.infer(SECRET,"gemini-3.5-flash","列车进站",[b"JPEG"])
            self.assertEqual(rows[0]["frame"],1)
            self.assertEqual(send.call_args.kwargs["contents"][1].inline_data.data,b"JPEG")
            self.assertNotIn(SECRET,str(send.call_args))

    def test_shot_search_checks_permission_and_only_returns_sampled_times(self):
        self.studio.set_credentials({"GOOGLE_CLOUD_API_KEY":SECRET})
        with patch.object(media_catalog, "inspect_media",return_value=(320,180,30)):
            item = self.news.store.ingest(io.BytesIO(b"video"),5,"user.mp4")
        data = dict(model="gemini-3.5-flash",asset=item["id"],grant=1,index=1,revision="abc",
                    from_ms=3000,to_ms=9000)
        detail=dict(revision="abc",segments=[dict(index=1,content="列车进站",playback_seconds=2)])
        with patch.object(self.studio,"detail",return_value=detail), patch.object(shots,"frame",return_value=b"JPG"), \
                patch.object(shots,"infer") as infer:
            with self.assertRaises(ValueError):
                shots.recommend(self.studio,"demo",data)
            data["allow_frames"]=True
            with self.assertRaises(ValueError):
                shots.recommend(self.studio,"demo",data)
            infer.assert_not_called()
            approved=self.news.store.review({**item,"status":"approved","basis":"Test"})
            data["grant"]=approved["revision"]
            infer.return_value=[{"frame":0},{"frame":99},{"frame":True},{"frame":3,"reason":"Train"},{"frame":3}]
            self.assertEqual(shots.recommend(self.studio,"demo",data),
                             [{"start_ms":5000,"end_ms":7000,"reason":"Train"}])
            self.assertEqual(len(infer.call_args.args[-1]),5)
            self.news.store.review({**approved,"status":"blocked"})
            with self.assertRaises(ValueError):
                shots.recommend(self.studio,"demo",data)
            infer.assert_called_once()
