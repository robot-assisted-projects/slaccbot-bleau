from unittest.mock import MagicMock, call, patch

from slack_sdk.errors import SlackApiError
from slack_sdk.models.blocks import Block

from bleau.replies import HINT
from bleau.threads_preview import HEADERS, MAX_HTML
from tests.test_bot import BotFixture, video_stream

POST = "https://www.threads.com/@example.user/post/Ab_c-42"
EMBED = "https://www.threads.com/t/Ab_c-42/embed"
HTML = b"""
<div class="AuthorIdentity"><a><span>example.user</span></a></div>
<span class="BodyTextContainer"><span>One &amp; two</span><br>&lt;!channel&gt; &lt;@U123&gt; <a href="https://other.test">link</a></span>
<span class="BodyTextContainer">Another post</span>
<div>Log in</div>"""


def response(status=200, data=HTML, location=None):
    result = MagicMock(status=status)
    result.read.return_value = data
    result.getheader.return_value = location
    result.__enter__.return_value = result
    return result


class ThreadsPreviewTest(BotFixture):
    def setUp(self):
        super().setUp()
        self.connect = self.enterContext(patch("bleau.threads_preview.HTTPSConnection"))
        self.http = self.connect.return_value
        self.http.getresponse.return_value = response()

    def test_same_post_is_read_once_and_rendered_as_plain_text(self):
        for _ in range(2):
            self.send(
                f"<{POST}/?xmt=secret&amp;slof=1#fragment|Threads> "
                "http://THREADS.net/t/Ab_c-42/ https://m.threads.com/%40user/post/Ab_c-42",
                thread_ts="root",
            )
        self.connect.assert_called_once_with("www.threads.com", timeout=5)
        self.http.request.assert_called_once_with(
            "GET", "/t/Ab_c-42/embed", headers=HEADERS
        )
        self.http.close.assert_called_once()
        self.client.chat_postMessage.assert_called_once()
        reply = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual((reply["channel"], reply["thread_ts"]), ("C", "root"))
        self.assertFalse(reply["unfurl_links"] or reply["unfurl_media"])
        self.assertIn("Unrolling the Threads conversation", reply["text"])
        self.client.chat_update.assert_called_once()
        reply = self.client.chat_update.call_args.kwargs
        self.assertEqual(reply["ts"], "reply")
        self.assertIn(EMBED, reply["text"])
        self.assertIn(HINT, reply["text"])
        self.assertEqual(reply["blocks"][0]["type"], "header")
        self.assertIn("Ab_c-42|@example.user", str(reply["blocks"][1]))
        self.assertNotIn("Another post", str(reply))
        self.assertNotIn("<!channel>", reply["text"])
        self.assertEqual(reply["blocks"][-1]["elements"][0]["url"], EMBED)
        for block in Block.parse_all(reply["blocks"]):
            block.validate_json()
        self.assertEqual(
            reply["blocks"][2]["text"],
            {
                "type": "plain_text",
                "text": "One & two\n<!channel> <@U123> link",
            },
        )
        self.assertEqual(self.state.lookup("C", "reply"), ("C", "reply", None))
        entry = self.state.history.local("C")["recent"][0]
        self.assertEqual((entry["feature"], entry["site"]), ("threads", "threads.com"))
        self.assertIn("preview_ready", entry["steps_ms"])
        for secret in ("example.user", "Ab_c-42", "secret", "One & two"):
            self.assertNotIn(secret, " ".join(self.state.db.iterdump()))

    def test_avatar_embed_time_alt_text_and_quote_boundary(self):
        html = """
        <div class="AvatarContainer"><a><img class="img" src="https://cdninstagram.com/avatar.jpg"></a></div>
        <div class="AuthorIdentity"><a><span>example.user</span></a></div>
        <span class="BodyTextContainer">Original</span>
        <div class="SoloMediaContainer"><img src="https://cdninstagram.com/photo.jpg" alt="Sunset"></div>
        <div class="PostDateContainer"><span class="Timestamp">11:07 PM · Jul 5, 2023</span></div>
        <div class="QuotedPost">
          <div class="SoloMediaContainer"><img src="https://cdninstagram.com/quoted.jpg"></div>
          <span class="BodyTextContainer">Quoted</span>
        </div>"""
        self.http.getresponse.return_value = response(data=html.encode())
        self.client.chat_update.side_effect = [
            SlackApiError("avatar", {"error": "invalid_blocks"}),
            {"ts": "reply"},
        ]
        self.send(POST)
        before, after = [
            c.kwargs["blocks"] for c in self.client.chat_update.call_args_list
        ]
        self.assertIn("avatar.jpg", str(before[1]))
        self.assertNotIn("avatar.jpg", str(after))
        self.assertIn(
            {"type": "plain_text", "text": "11:07 PM · Jul 5, 2023"},
            after[1]["elements"],
        )
        self.assertNotIn("<!date", str(after))
        self.assertIn("photo.jpg", str(after))
        self.assertEqual(
            next(b for b in after if b["type"] == "image")["alt_text"], "Sunset"
        )
        self.assertIn("quoted.jpg", str(after))
        self.assertIn("↳ Quoted post", str(after))
        self.assertIn("rich_text_quote", str(after))
        self.assertEqual(sum(b["type"] == "section" for b in after), 1)
        self.http.request.assert_called_once()
        self.client.chat_postMessage.assert_called_once()

    def test_marked_html_quote_has_its_own_author_timestamp_and_video(self):
        html = b"""
        <div class="AuthorIdentity">first</div>
        <a class="QuotedPost" href="/@second/post/QuoteId?tracking=secret">
          <div class="AuthorIdentity">second</div>
          <time datetime="2024-05-01T09:00:00Z">Yesterday</time>
          <span class="BodyTextContainer">A &amp; B</span>
          <div class="SoloMediaContainer">
            <video src="https://cdninstagram.com/v/quote.mp4"></video>
          </div>
        </a>
        <div class="AuthorIdentity">unrelated</div>
        """
        self.http.getresponse.return_value = response(data=html)
        with patch(
            "bleau.replies.fetch_video", return_value=video_stream(b"clip")
        ) as fetch:
            self.send(POST, thread_ts="root")
        fetch.assert_called_once_with(
            "https://cdninstagram.com/v/quote.mp4", threads=True
        )
        blocks = self.client.chat_update.call_args.kwargs["blocks"]
        self.assertIn("@first", str(blocks[1]))
        header = next(b for b in blocks if "Quoted post" in str(b))
        self.assertIn("https://www.threads.com/t/QuoteId|@second", str(header))
        self.assertIn("<!date^", str(header))
        self.assertIn("A & B", str(blocks))
        self.assertNotIn("unrelated", str(blocks))
        self.assertNotIn("tracking", str(blocks))
        self.http.request.assert_called_once()
        self.assertIn(
            "Quoted post by @second",
            self.client.files_completeUploadExternal.call_args.kwargs[
                "initial_comment"
            ],
        )

    def test_invalid_identity_is_not_used_for_links_or_captions(self):
        self.http.getresponse.return_value = response(
            data=b"""
        <img class="AvatarImage" src="https://cdninstagram.com.evil.test/profile.png">
        <div class="AuthorIdentity">bad|&lt;!here&gt;</div>
        <span class="BodyTextContainer">Original</span>
        <time datetime="not a date">&lt;!channel&gt;</time>"""
        )
        self.send(POST)
        msg = self.client.chat_update.call_args.kwargs
        self.assertNotIn("evil.test", str(msg))
        self.assertNotIn("<!here>", str(msg))
        self.assertNotIn("<!channel>", str(msg))
        self.assertIn("Original", str(msg))
        self.assertIn("View on Threads", str(msg))

    def test_machine_readable_time_is_localized(self):
        self.http.getresponse.return_value = response(
            data=b"""
        <div class="AuthorIdentity">example.user</div>
        <span class="BodyTextContainer">Original</span>
        <time datetime="2026-12-25T21:59:36Z">Dec 25</time>"""
        )
        self.send(POST)
        self.assertIn("<!date^1798235976^", str(self.client.chat_update.call_args))

    def test_share_uses_only_the_post_code_from_the_redirect(self):
        self.http.getresponse.side_effect = [
            response(302, location="/@someone/post/Ab_c-42?xmt=private"),
            response(),
        ]
        self.send(
            "https://m.threads.net/share/abc_1-Z?tracker=secret", channel_type="group"
        )
        self.assertEqual(
            self.http.request.call_args_list,
            [
                call("HEAD", "/share/abc_1-Z/", headers=HEADERS),
                call("GET", "/t/Ab_c-42/embed", headers=HEADERS),
            ],
        )
        self.assertIn(EMBED, self.client.chat_update.call_args.kwargs["text"])

    def test_bad_share_explains_next_step_without_following_or_exposing_destination(
        self,
    ):
        for i, redirect in enumerate(
            [
                response(302, location="https://threads.com.evil.test/@user/post/abc"),
                response(302, location="//other.test/t/abc"),
                response(302, location="/share/again"),
                response(302, location="/login"),
                response(200, location=POST),
                TimeoutError(),
            ]
        ):
            self.http.getresponse.side_effect = [redirect]
            self.send("https://threads.com/share/xyz/", str(i))
            self.assertEqual(self.http.request.call_count, i + 1)
            self.assertEqual(
                self.state.history.local("C")["recent"][0]["reason"],
                "threads_share_unresolved",
            )
            notice = self.client.chat_postMessage.call_args.kwargs
            self.assertEqual(notice["thread_ts"], "parent")
            self.assertIn("direct", notice["text"])
            self.assertIn("Retrying", notice["text"])
            for value in (
                "xyz",
                "other.test",
                "evil.test",
                "https://",
                "/login",
                "/share",
            ):
                self.assertNotIn(value, str(notice))
        self.assertEqual(self.client.chat_postMessage.call_count, 6)
        self.assertIn("timed out", notice["text"])
        self.assertNotIn("xyz", " ".join(self.state.db.iterdump()))
        self.fxthreads.assert_not_called()

    def test_fallback_link_when_text_is_missing(self):
        for i, result in enumerate(
            [
                response(200, b"<html>Log in</html>"),
                response(200, b'<div class="AuthorIdentity">first</div>' + HTML),
                response(200, b'<span class="BodyTextContainer">incomplete'),
                response(200, HTML + b"x" * MAX_HTML),
                response(302, location="https://other.test"),
                TimeoutError(),
            ]
        ):
            self.http.getresponse.side_effect = [result]
            self.send(POST, str(i))
            self.client.chat_postMessage.assert_called_once()
            result = self.client.chat_update.call_args.kwargs
            self.assertIn(EMBED, result["text"])
            self.assertIn(HINT, result["text"])
            self.assertIn("Retry preview", str(result["blocks"]))
            self.assertNotIn("other.test", str(result))
            self.assertIn(
                "link_only", self.state.history.local("C")["recent"][0]["steps_ms"]
            )
            self.client.chat_postMessage.reset_mock()

    def test_long_text_fits_a_slack_section(self):
        self.http.getresponse.return_value = response(
            data=b'<span class="BodyTextContainer">' + b"x" * 3001 + b"</span>"
        )
        self.send(POST)
        blocks = self.client.chat_update.call_args.kwargs["blocks"]
        self.assertEqual(blocks[2]["text"]["text"], "x" * 2999 + "…")
        self.assertIn(EMBED, str(blocks[-1]))

    def test_only_post_and_share_links_trigger_lookups(self):
        self.send(
            f"{EMBED} {POST}/embed https://threads.com/@someone "
            "https://threads.net/ https://www.threads.com/search?q=hello "
            "https://threads.com.evil.test/t/a https://evil@threads.net/t/b "
            "https://unrelated.threads.com/share/code https://threads.net/t/../abc "
            "https://threads.net/share/abc%2Fdef https://threads.net/@example/post/"
        )
        self.connect.assert_not_called()
        self.client.chat_postMessage.assert_not_called()

    def test_exclusions_apply_before_fetch_and_leave_twitter_alone(self):
        self.settings["threads"]["channels"] = ["C"]
        self.settings["threads"]["users"] = ["excluded"]
        self.send(f"{POST} https://x.com/example/status/1")
        self.send(
            "https://threads.net/share/token", "second", channel="D", user="excluded"
        )
        self.connect.assert_not_called()
        self.client.chat_postMessage.assert_called_once()
        self.assertIn("xnotme.com", self.client.chat_update.call_args.kwargs["text"])
