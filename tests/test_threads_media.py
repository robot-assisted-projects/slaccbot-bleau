from io import BytesIO
from unittest.mock import MagicMock, patch

from slack_sdk.errors import SlackApiError

from bleau.media_limits import MAX_BYTES
from bleau.replies import HINT
from bleau.services import MediaFailure
from bleau.threads_media import (
    PROXY_HOST,
    PROXY_PORT,
    SOURCE_TIMEOUT,
    open_video,
)
from bleau.threads_preview import HEADERS
from tests.test_bot import BotFixture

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
        with patch(
            "bleau.threads_media.HTTPSConnection", return_value=cdn
        ) as factory:
            self.send(POST, thread_ts="root")
        self.preview_connect.assert_called_once_with("www.threads.com", timeout=5)
        self.preview_http.request.assert_called_once_with(
            "GET", "/t/Ab_c-42/embed", headers=HEADERS
        )
        reply = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(reply["text"], f"<{EMBED}>\n{HINT}")
        blocks = reply["blocks"]
        self.assertEqual(
            blocks[0]["text"],
            {"type": "plain_text", "text": "@author\nHello world"},
        )
        self.assertEqual(
            [b["image_url"] for b in blocks if b["type"] == "image"],
            [
                "https://scontent.cdninstagram.com/v/photo1.jpg?token=secret",
                "https://scontent.xx.fbcdn.net/v/photo2.jpg",
            ],
        )
        self.assertEqual(blocks[-1]["text"]["type"], "mrkdwn")
        self.assertIn(EMBED, blocks[-1]["text"]["text"])
        factory.assert_called_once_with(
            PROXY_HOST, PROXY_PORT, timeout=SOURCE_TIMEOUT
        )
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
            initial_comment=HINT,
        )
        self.assertEqual(self.state.lookup("C", "reply"), ("C", "reply", None))
        self.assertEqual(self.state.lookup(file="F1"), ("C", None, "F1"))
        dump = " ".join(self.state.db.iterdump())
        for secret in ("token=secret", "cdninstagram", "photo1", "clip.mp4"):
            self.assertNotIn(secret, dump)

    def test_media_only_post_and_quoted_media_ignored(self):
        self.preview_http.getresponse.return_value = html_response(MEDIA_ONLY)
        self.send(POST)
        reply = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(reply["text"], f"<{EMBED}>\n{HINT}")
        blocks = reply["blocks"]
        self.assertEqual([b["type"] for b in blocks], ["image", "section"])
        self.assertEqual(
            blocks[0]["image_url"], "https://scontent.cdninstagram.com/v/photo.jpg"
        )
        self.assertEqual(blocks[1]["text"]["type"], "mrkdwn")
        self.client.files_getUploadURLExternal.assert_not_called()

    def test_blocked_media_hosts_are_not_used(self):
        self.preview_http.getresponse.return_value = html_response(BLOCKED)
        with patch("bleau.threads_media.HTTPSConnection") as cdn:
            self.send(POST)
        cdn.assert_not_called()
        reply = self.client.chat_postMessage.call_args.kwargs
        images = [b["image_url"] for b in reply["blocks"] if b["type"] == "image"]
        self.assertEqual(images, ["https://scontent.cdninstagram.com/g.jpg"])
        self.client.files_getUploadURLExternal.assert_not_called()

    def test_image_rejection_and_video_failure_keep_readable_reply(self):
        self.preview_http.getresponse.return_value = html_response(FALLBACK)
        self.client.chat_postMessage.side_effect = [
            SlackApiError("bad image", {"error": "invalid_blocks"}),
            {"ts": "fallback"},
        ]
        cdn = FakeCDNConnection(FakeResponse(status=302))
        with patch("bleau.threads_media.HTTPSConnection", return_value=cdn):
            self.send(POST)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        second = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(
            [b["text"]["type"] for b in second["blocks"]],
            ["plain_text", "mrkdwn"],
        )
        self.assertNotIn("photo.jpg", str(self.client.chat_postMessage.call_args))
        self.assertNotIn("photo.jpg", str(second))
        self.assertEqual(self.state.lookup("C", "fallback"), ("C", "fallback", None))
        self.client.files_getUploadURLExternal.assert_not_called()
        self.client.files_completeUploadExternal.assert_not_called()
        recent = self.state.history.local("C")["recent"][0]
        self.assertEqual(recent["outcome"], "success")
        self.assertNotIn("clip.mp4", str(recent))
        self.assertTrue(cdn.closed)

    def test_video_requires_proxy_allowlisted_host_and_bounded_mp4(self):
        with patch("bleau.threads_media.HTTPSConnection") as factory:
            for url in (
                "http://scontent.cdninstagram.com/v/clip.mp4",
                "https://evil.test/v/clip.mp4",
                "https://cdninstagram.com.evil.test/v/clip.mp4",
                "https://cdninstagram.com:443/v/clip.mp4",
                "https://user@cdninstagram.com/v/clip.mp4",
            ):
                with self.subTest(url=url), self.assertRaises(MediaFailure):
                    with open_video(url):
                        self.fail("blocked media URL exposed")
            factory.assert_not_called()

        for response in (
            FakeResponse(status=302),
            FakeResponse(content_type="text/html"),
            FakeResponse(length=0),
            FakeResponse(length=MAX_BYTES + 1),
            FakeResponse(extra={"Transfer-Encoding": "chunked"}),
        ):
            cdn = FakeCDNConnection(response)
            with (
                patch("bleau.threads_media.HTTPSConnection", return_value=cdn),
                self.assertRaises(MediaFailure),
            ):
                with open_video("https://scontent.cdninstagram.com/v/clip.mp4"):
                    self.fail("invalid video response exposed")
            self.assertTrue(cdn.closed)
