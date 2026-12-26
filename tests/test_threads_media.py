from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch

from slack_sdk.errors import SlackApiError

from bleau.media_limits import MAX_BYTES
from bleau.replies import HINT
from bleau.services import MediaFailure
from bleau.threads_preview import HEADERS
from tests.test_bot import BotFixture, video_stream
from tests.test_streaming import local_worker
from workers import media

POST = "https://www.threads.com/@author/post/Ab_c-42"
EMBED = "https://www.threads.com/t/Ab_c-42/embed"


class FakeResponse:
    def __init__(
        self,
        status=200,
        data=b"video",
        content_type="video/mp4",
        length=None,
        extra=None,
    ):
        self.status = status
        self.data = BytesIO(data)
        self.headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(data) if length is None else length),
        }
        if extra:
            self.headers.update(extra)

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def read(self, amount=-1):
        return self.data.read(amount)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeCDNConnection:
    def __init__(self, response):
        self.response = response
        self.tunnel = None
        self.request_args = None
        self.closed = False

    def set_tunnel(self, host, port):
        self.tunnel = (host, port)

    def request(self, method, path, headers=None):
        self.request_args = (method, path, headers)

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


def html_response(data, status=200):
    result = MagicMock(status=status)
    result.read.return_value = data
    result.__enter__.return_value = result
    return result


MIXED = b"""
<div class="AuthorIdentity"><span>author</span></div>
<span class="BodyTextContainer">Hello <b>world</b></span>
<div class="SoloMediaContainer">
  <img class="MediaImage" src="https://scontent.cdninstagram.com/v/photo1.jpg?token=secret">
  <img src="https://scontent.xx.fbcdn.net/v/photo2.jpg">
  <div class="SingleInnerMediaContainerVideo">
    <video poster="https://scontent.cdninstagram.com/v/poster.jpg">
      <source src="https://scontent.cdninstagram.com/v/clip.mp4?token=secret">
    </video>
  </div>
</div>
"""

MEDIA_ONLY = b"""
<img src="https://scontent.cdninstagram.com/v/avatar.jpg" class="AvatarImage">
<div class="AuthorIdentity"><span>author</span></div>
<div class="SoloMediaContainer">
  <div class="SingleInnerMediaContainerPhoto">
    <img src="https://scontent.cdninstagram.com/v/photo.jpg">
  </div>
</div>
<div class="AuthorIdentity"><span>quoted</span></div>
<div class="SoloMediaContainer"><img src="https://scontent.cdninstagram.com/v/quoted.jpg"></div>
"""

BLOCKED = b"""
<div class="AuthorIdentity"><span>author</span></div>
<span class="BodyTextContainer">Text</span>
<div class="SoloMediaContainer">
  <img src="https://evil.test/a.jpg">
  <img src="https://cdninstagram.com.evil.test/b.jpg">
  <img src="http://scontent.cdninstagram.com/c.jpg">
  <img src="https://user@cdninstagram.com/d.jpg">
  <img src="https://cdninstagram.com:443/e.jpg">
  <img src="https://scontent.cdninstagram.com:443/f.jpg">
  <img src="https://scontent.cdninstagram.com/g.jpg">
  <video><source src="https://evil.test/v.mp4"></video>
  <video><source src="http://scontent.cdninstagram.com/v.mp4"></video>
</div>
"""

FALLBACK = b"""
<div class="AuthorIdentity"><span>author</span></div>
<span class="BodyTextContainer">Keep me</span>
<div class="SoloMediaContainer">
  <img src="https://scontent.cdninstagram.com/v/photo.jpg">
  <div class="SingleInnerMediaContainerVideo">
    <video><source src="https://scontent.cdninstagram.com/v/clip.mp4"></video>
  </div>
</div>
"""


class ThreadsMediaTest(BotFixture):
    def setUp(self):
        super().setUp()
        self.preview_connect = self.enterContext(
            patch("bleau.threads_preview.HTTPSConnection")
        )
        self.preview_http = self.preview_connect.return_value

    def test_mixed_post_uploads_movie_and_inlines_photos(self):
        self.preview_http.getresponse.return_value = html_response(MIXED)
        video = b"mp4-data"
        cdn = FakeCDNConnection(FakeResponse(data=video))
        with (
            patch("workers.threads_video.HTTPSConnection", return_value=cdn) as factory,
            patch(
                "workers.media.run",
                return_value=b'{"streams":[{"codec_type":"video","width":12,"height":12}]}',
            ) as probe,
            local_worker(media.download),
        ):
            self.send(POST, thread_ts="root")
        probe.assert_called_once()
        args = probe.call_args.args[0]
        self.assertEqual(args[0], "ffprobe")
        self.assertEqual(args[args.index("-f") + 1], "mov")
        self.assertFalse(Path(args[-1]).exists())
        child, parent = self.state.history.local("C")["recent"]
        self.assertEqual(
            (child["feature"], child["sent_bytes"]), ("threads_video", len(video))
        )
        self.assertEqual((parent["outcome"], parent["videos_uploaded"]), ("success", 1))
        self.preview_connect.assert_called_once_with("www.threads.com", timeout=5)
        self.preview_http.request.assert_called_once_with(
            "GET", "/t/Ab_c-42/embed", headers=HEADERS
        )
        reply = self.client.chat_update.call_args.kwargs
        self.assertIn(EMBED, reply["text"])
        blocks = reply["blocks"]
        self.assertEqual(
            blocks[2]["text"],
            {"type": "plain_text", "text": "Hello world"},
        )
        self.assertEqual(
            [b["image_url"] for b in blocks if b["type"] == "image"],
            [
                "https://scontent.cdninstagram.com/v/photo1.jpg?token=secret",
                "https://scontent.xx.fbcdn.net/v/photo2.jpg",
            ],
        )
        self.assertIn("@author", str(blocks[1]))
        self.assertIn(EMBED, str(blocks[-1]))
        self.assertIn("Video uploads separately", str(blocks))
        factory.assert_called_once_with("proxy", 8080, timeout=30)
        self.assertEqual(cdn.tunnel, ("scontent.cdninstagram.com", 443))
        self.assertEqual(cdn.request_args[0], "GET")
        self.assertEqual(cdn.request_args[1], "/v/clip.mp4?token=secret")
        self.assertTrue(cdn.closed)
        self.client.files_getUploadURLExternal.assert_called_once_with(
            filename="video.mp4", length=len(video)
        )
        self.connection.send.assert_called_once_with(video)
        self.client.files_completeUploadExternal.assert_called_once_with(
            files=[{"id": "F1", "title": "Video"}],
            channel_id="C",
            thread_ts="root",
            initial_comment=f"Threads video · <{EMBED.removesuffix('/embed')}|Post by @author>\n{HINT}",
        )
        self.assertEqual(self.state.lookup("C", "reply"), ("C", "reply", None))
        self.assertEqual(self.state.lookup(file="F1"), ("C", None, "F1"))
        dump = " ".join(self.state.db.iterdump())
        for secret in ("token=secret", "cdninstagram", "photo1", "clip.mp4"):
            self.assertNotIn(secret, dump)

    def test_media_only_post_and_quoted_media_ignored(self):
        self.preview_http.getresponse.return_value = html_response(MEDIA_ONLY)
        self.send(POST)
        reply = self.client.chat_update.call_args.kwargs
        self.assertIn(EMBED, reply["text"])
        blocks = reply["blocks"]
        self.assertEqual(
            [b["type"] for b in blocks],
            ["header", "context", "image", "context", "actions"],
        )
        self.assertEqual(
            blocks[2]["image_url"], "https://scontent.cdninstagram.com/v/photo.jpg"
        )
        self.assertIn("@author", str(blocks[1]))
        self.assertNotIn("quoted", str(blocks))
        self.client.files_getUploadURLExternal.assert_not_called()

    def test_blocked_media_hosts_are_not_used(self):
        self.preview_http.getresponse.return_value = html_response(BLOCKED)
        with patch("bleau.replies.fetch_video") as cdn:
            self.send(POST)
        cdn.assert_not_called()
        self.assertIn(
            "unavailable", self.client.chat_postMessage.call_args.kwargs["text"]
        )
        reply = self.client.chat_update.call_args.kwargs
        images = [b["image_url"] for b in reply["blocks"] if b["type"] == "image"]
        self.assertEqual(images, ["https://scontent.cdninstagram.com/g.jpg"])
        self.client.files_getUploadURLExternal.assert_not_called()

    def test_image_rejection_and_video_failure_keep_readable_reply(self):
        self.preview_http.getresponse.return_value = html_response(FALLBACK)
        self.client.chat_postMessage.side_effect = [
            {"ts": "fallback"},
            {"ts": "notice"},
        ]
        self.client.chat_update.side_effect = [
            SlackApiError("bad image", {"error": "invalid_blocks"}),
            {"ts": "fallback"},
        ]
        cdn = FakeCDNConnection(FakeResponse(status=302))
        with (
            patch("workers.threads_video.HTTPSConnection", return_value=cdn),
            local_worker(media.download),
        ):
            self.send(POST)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertEqual(self.client.chat_update.call_count, 2)
        second = self.client.chat_update.call_args.kwargs
        notice = self.client.chat_postMessage.call_args.kwargs
        self.assertIn(EMBED, str(second))
        self.assertIn("Keep me", str(second))
        self.assertNotIn("photo.jpg", str(second))
        self.assertIn("photos", notice["text"])
        self.assertIn("video", notice["text"])
        self.assertIn(HINT, notice["text"])
        self.assertEqual(self.state.lookup("C", "fallback"), ("C", "fallback", None))
        self.assertEqual(self.state.lookup("C", "notice"), ("C", "notice", None))
        self.client.files_getUploadURLExternal.assert_not_called()
        self.client.files_completeUploadExternal.assert_not_called()
        child, parent = self.state.history.local("C")["recent"]
        self.assertEqual(
            (child["outcome"], child["reason"]), ("failed", "download_failed")
        )
        self.assertEqual(
            (parent["outcome"], parent["reason"]), ("failed", "partial_media")
        )
        self.assertEqual(parent["images_failed"], 1)
        self.assertNotIn("clip.mp4", str(child))
        self.assertTrue(cdn.closed)

    def carousel(self, count):
        clips = [f"https://video.xx.fbcdn.net/{i}.mp4" for i in range(count)]
        markup = "".join(
            f'<video><source type="video/webm" src="{url}.webm">'
            f'<source type="video/mp4" src="{url}"><source src="{url}?low">'
            f'<img src="{url}.poster"></video>'
            for url in clips
        )
        html = f'<div class="SoloMediaContainer">{markup}<video src="{clips[0]}"></video></div>'
        self.preview_http.getresponse.return_value = html_response(html.encode())
        return clips

    def test_whole_carousel_waits_in_one_media_slot_and_previews_continue(self):
        videos = self.carousel(11)
        self.bot.media = Mock()
        self.bot.media.submit.return_value = True
        with patch(
            "bleau.replies.fetch_video",
            side_effect=lambda *a, **kw: video_stream(b"clip"),
        ) as fetch:
            self.send(POST, thread_ts="root")
            self.bot.media.submit.assert_called_once()
            self.assertEqual(
                self.state.history.local("C")["recent"][0]["outcome"], "pending"
            )
            self.assertIn("11 videos upload", str(self.client.chat_update.call_args))
            self.preview_http.getresponse.return_value = html_response(MEDIA_ONLY)
            self.send("https://threads.com/t/second", event_id="second")
            self.assertEqual(self.client.chat_postMessage.call_count, 2)
            fetch.assert_not_called()
            fn, *args = self.bot.media.submit.call_args.args
            fn(*args)
        self.assertEqual([c.args[0] for c in fetch.call_args_list], videos)
        self.assertTrue(
            all(c.kwargs == {"threads": True} for c in fetch.call_args_list)
        )
        self.assertEqual(self.client.files_completeUploadExternal.call_count, 11)
        report = self.state.history.local("C", "root")
        self.assertEqual(report["by_feature"]["threads_video"]["success"], 11)
        self.assertEqual(report["recent"][-1]["videos_uploaded"], 11)
        self.assertEqual(report["recent"][-1]["outcome"], "success")

    def test_all_photos_fit_across_deletable_pages(self):
        photos = [f"https://cdninstagram.com/{i}.jpg" for i in range(53)]
        markup = "".join(f'<img src="{url}">' for url in [*photos, photos[0]])
        html = f'<div class="BodyTextContainer">Body</div><div class="SoloMediaContainer">{markup}</div>'
        self.preview_http.getresponse.return_value = html_response(html.encode())
        self.client.chat_postMessage.side_effect = [{"ts": "first"}, {"ts": "last"}]
        with patch("bleau.replies.time.sleep"):
            self.send(POST)
        pages = [
            self.client.chat_update.call_args.kwargs["blocks"],
            self.client.chat_postMessage.call_args.kwargs["blocks"],
        ]
        self.assertEqual([len(page) for page in pages], [50, 12])
        self.assertEqual(
            [b["image_url"] for page in pages for b in page if b["type"] == "image"],
            photos,
        )
        for ts in ("first", "last"):
            self.assertTrue(self.state.lookup("C", ts))

    def test_failed_videos_have_separate_traces_and_do_not_stop_later_uploads(self):
        self.carousel(3)
        self.client.files_getUploadURLExternal.side_effect = [
            SlackApiError("secret", {"error": "file_uploads_disabled"}),
            self.client.files_getUploadURLExternal.return_value,
        ]
        with patch(
            "bleau.replies.fetch_video",
            side_effect=[
                MediaFailure("too_large"),
                video_stream(b"two"),
                video_stream(b"three"),
            ],
        ):
            self.send(POST, thread_ts="root")
        self.client.files_completeUploadExternal.assert_called_once()
        self.connection.send.assert_called_once_with(b"three")
        success, rejected, large, parent = self.state.history.local("C", "root")[
            "recent"
        ]
        self.assertEqual(
            [x["video_index"] for x in (large, rejected, success)], [1, 2, 3]
        )
        self.assertEqual(large["reason"], "too_large")
        self.assertEqual(rejected["reason"], "slack_file_uploads_disabled")
        self.assertEqual(rejected["failed_stage"], "uploading")
        self.assertEqual(success["outcome"], "success")
        self.assertEqual(parent["videos_uploaded"], 1)
        self.assertEqual(parent["reason"], "partial_media")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        notice = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(notice["thread_ts"], "root")
        self.assertIn("2 of 3", notice["text"])
        self.assertIn("1 GB limit", notice["text"])
        self.assertIn("smaller video", notice["text"])
        self.assertIn("restricts video uploads", notice["text"])
        self.assertIn("admin", notice["text"])
        self.assertNotIn("secret", " ".join(self.state.db.iterdump()))

    def test_full_media_queue_keeps_preview_and_warns(self):
        self.preview_http.getresponse.return_value = html_response(MIXED)
        self.bot.media = Mock()
        self.bot.media.submit.return_value = False
        self.send(POST)
        preview = self.client.chat_update.call_args
        notice = self.client.chat_postMessage.call_args
        self.assertIn("Hello world", str(preview))
        self.assertIn("queue is full", notice.kwargs["text"])
        self.assertEqual(
            self.state.history.local("C")["recent"][0]["reason"], "queue_full"
        )
        self.client.files_getUploadURLExternal.assert_not_called()

    def test_deleting_preview_before_media_job_cancels_queued_videos(self):
        self.carousel(3)
        self.bot.media = Mock()
        self.send(POST)
        self.bot.replies.delete(
            {
                "reaction": "x",
                "item_user": "BOT",
                "item": {"type": "message", "channel": "C", "ts": "reply"},
            }
        )
        fn, *args = self.bot.media.submit.call_args.args
        with patch("bleau.replies.fetch_video") as fetch:
            fn(*args)
        fetch.assert_not_called()
        self.assertEqual(
            self.state.history.local("C")["recent"][0]["reason"], "source_deleted"
        )

    def test_worker_connection_and_notice_failures_keep_diagnostics(self):
        self.preview_http.getresponse.return_value = html_response(MIXED)
        self.client.chat_postMessage.side_effect = [
            {"ts": "preview"},
            TimeoutError("private"),
        ]
        with (
            patch("bleau.replies.fetch_video", side_effect=ConnectionError("private")),
            self.assertLogs("bleau.bot", "ERROR") as log,
        ):
            self.send(POST)
        child, parent = self.state.history.local("C")["recent"]
        self.assertEqual(child["reason"], "media_worker_failed")
        self.assertEqual(parent["reason"], "partial_media")
        self.assertIn("notice_failed", parent["steps_ms"])
        self.assertNotIn("private", str(log.output))
        self.assertNotIn("private", str(child))

    def test_cdn_deadline_stops_before_validation(self):
        cdn = FakeCDNConnection(FakeResponse())
        with (
            TemporaryDirectory() as tmp,
            patch("workers.threads_video.HTTPSConnection", return_value=cdn),
            patch("workers.threads_video.time.monotonic", side_effect=[0, 601]),
            patch("workers.media.has_video") as probe,
            self.assertRaisesRegex(media.Rejected, "timeout"),
        ):
            media.download(
                {"source": "threads", "url": "https://cdninstagram.com/v.mp4"},
                Path(tmp),
            )
        probe.assert_not_called()
        self.assertTrue(cdn.closed)

    def test_nonvideo_and_corrupt_mp4_never_reach_slack(self):
        for index, (probe, reason) in enumerate(
            [
                (b'{"streams":[]}', "no_video"),
                (RuntimeError("invalid"), "validation_failed"),
            ]
        ):
            self.preview_http.getresponse.return_value = html_response(MIXED)
            cdn = FakeCDNConnection(FakeResponse())
            with (
                patch("workers.threads_video.HTTPSConnection", return_value=cdn),
                patch("workers.media.run", side_effect=[probe]),
                local_worker(media.download),
            ):
                self.send(POST, event_id=str(index))
            child, parent = self.state.history.local("C")["recent"][:2]
            self.assertEqual(child["reason"], reason)
            self.assertEqual(parent["reason"], "partial_media")
            self.client.files_getUploadURLExternal.assert_not_called()

    def test_video_requires_proxy_allowlisted_host_and_bounded_mp4(self):
        with (
            TemporaryDirectory() as tmp,
            patch("workers.threads_video.HTTPSConnection") as factory,
        ):
            for url in (
                "http://scontent.cdninstagram.com/v/clip.mp4",
                "https://evil.test/v/clip.mp4",
                "https://cdninstagram.com.evil.test/v/clip.mp4",
                "https://cdninstagram.com:443/v/clip.mp4",
                "https://user@cdninstagram.com/v/clip.mp4",
            ):
                with self.subTest(url=url), self.assertRaises(media.Rejected):
                    media.download({"source": "threads", "url": url}, Path(tmp))
            factory.assert_not_called()

        for response, reason in (
            (FakeResponse(status=302), "download_failed"),
            (FakeResponse(status=403), "access_denied"),
            (FakeResponse(status=429), "rate_limited"),
            (FakeResponse(content_type="text/html"), "format_unavailable"),
            (FakeResponse(length=0), "download_failed"),
            (FakeResponse(length=MAX_BYTES + 1), "too_large"),
            (FakeResponse(length=50), "download_failed"),
            (FakeResponse(extra={"Transfer-Encoding": "chunked"}), "download_failed"),
        ):
            cdn = FakeCDNConnection(response)
            with (
                self.subTest(reason=reason),
                TemporaryDirectory() as tmp,
                patch("workers.threads_video.HTTPSConnection", return_value=cdn),
                patch("workers.media.has_video") as probe,
                self.assertRaisesRegex(media.Rejected, reason),
            ):
                media.download(
                    {
                        "source": "threads",
                        "url": "https://scontent.cdninstagram.com/v/clip.mp4",
                    },
                    Path(tmp),
                )
            probe.assert_not_called()
            self.assertTrue(cdn.closed)
