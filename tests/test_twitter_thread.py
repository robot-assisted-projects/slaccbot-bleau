import json
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, call, patch

from slack_sdk.errors import SlackApiError
from slack_sdk.models.blocks import Block

from bleau import fxtwitter, twitter_messages
from bleau.diagnostics import Context
from bleau.replies import HINT, THREAD_HINT, TV_HINT
from bleau.state import State
from tests.test_bot import BotFixture

LINK = "https://x.com/example/status/102?s=secret#fragment"
ITEM = {"type": "message", "channel": "C", "ts": "reply"}
PHOTO = "https://pbs.twimg.com/media/A-7_B.jpg"


def tweet(n, parent=None, text=None, author="42"):
    return {
        "type": "status",
        "id": str(n),
        "text": text or f"Body {n}",
        "author": {
            "id": author,
            "screen_name": "example" if author == "42" else f"user{author}",
        },
        "replying_to": {"status": str(parent)} if parent else None,
    }


def response(anchor, posts=None, code=200):
    r = MagicMock(status=code)
    r.__enter__.return_value = r
    r.read.return_value = json.dumps(
        {"code": code, "status": anchor, "thread": posts}
    ).encode()
    return r


class TwitterThreadTest(BotFixture):
    def setUp(self):
        super().setUp()
        self.connect = self.enterContext(patch("bleau.fxtwitter.HTTPSConnection"))
        self.http = self.connect.return_value
        self.http.getresponse.return_value = response(tweet(102))
        self.sleep = self.enterContext(patch("bleau.replies.time.sleep"))

    def react(self, key="clicked", reaction="thread", item=ITEM, **extra):
        self.send("", key, type="reaction_added", item=item, reaction=reaction, **extra)

    def test_seed_and_click_only_once_in_original_thread(self):
        self.send(LINK, thread_ts="original")
        link = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn(HINT, link)
        self.assertIn(":thread: to post the Twitter thread to this Slack thread", link)
        self.assertIn(TV_HINT, link)
        self.assertEqual(
            self.client.reactions_add.call_args_list,
            [
                call(channel="C", timestamp="reply", name="thread"),
                call(channel="C", timestamp="reply", name="tv"),
            ],
        )
        self.react("seed", user="BOT", item_user="BOT")
        self.connect.assert_not_called()
        self.client.chat_postMessage.return_value = {"ts": "expanded"}
        self.react(user="member", item_user="BOT")
        self.react(user="member", item_user="BOT")  # Retry of the same event.
        self.react("other", user="another")
        self.react("nested", item=ITEM | {"ts": "expanded"})
        self.connect.assert_called_once_with("api.fxtwitter.com", timeout=6)
        self.http.request.assert_called_once_with(
            "GET", "/2/thread/102", headers=fxtwitter.HEADERS
        )
        self.http.close.assert_called_once()
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertEqual(self.client.reactions_add.call_count, 2)
        post = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual((post["channel"], post["thread_ts"]), ("C", "original"))
        self.assertFalse(post["unfurl_media"] or post["unfurl_links"])
        self.assertIn("@example", post["text"])
        self.assertIn(HINT, post["text"])
        self.assertNotIn(THREAD_HINT, post["text"])
        self.assertIn("Body 102", str(post["blocks"]))
        self.assertEqual(self.state.lookup("C", "expanded"), ("C", "expanded", None))
        self.react("delete", "x", ITEM | {"ts": "expanded"})
        self.client.chat_delete.assert_called_once_with(channel="C", ts="expanded")
        self.assertIsNotNone(self.state.lookup("C", "reply"))
        self.assertIsNone(self.state.claim_twitter("C", "reply"))

    def test_only_recorded_post_links_get_reactions(self):
        for i, url in enumerate(
            [
                "https://x.com/profile",
                "https://twitter.com/name/status/no",
                "https://x.com/name/status/42/../../oops",
                "https://x.com/name/status/12345%2f",
                "https://nytimes.com/story",
            ]
        ):
            self.send(url, str(i))
            self.assertNotIn(
                THREAD_HINT, self.client.chat_postMessage.call_args.kwargs["text"]
            )
        self.client.reactions_add.assert_not_called()
        self.react("profile")
        self.send(
            "https://mobile.twitter.com/i/web/status/102/photo/1?token=secret", "valid"
        )
        self.assertEqual(self.client.reactions_add.call_count, 2)
        self.react("file", item={"type": "file", "file": "F"})
        self.react("other-channel", item=ITEM | {"channel": "D"})
        self.react("unrecorded", item=ITEM | {"ts": "other"})
        self.react("not-owned", item_user="member")
        self.react("missing", user="")
        self.react("another-bot", bot_id="B")
        self.settings["twitter"]["users"] = ["user"]
        self.react("excluded")
        self.settings["twitter"]["channels"] = ["C"]
        self.react("excluded-channel", user="other")
        self.connect.assert_not_called()
        self.client.reactions_get.assert_not_called()

    def test_only_connected_author_posts_with_safe_formatting_and_photos(self):
        text = "First line\n<!channel> <@U123> <https://evil.test|spoof>"
        anchor = tweet(102, 101, text)
        anchor["media"] = {
            "photos": [
                {"url": PHOTO + "?name=orig", "altText": "Sunset"},
                {"url": "https://pbs.twimg.com.evil.test/media/test.png"},
                {"url": "https://pbs.twimg.com/media/test.png?key=secret"},
            ]
        }
        self.http.getresponse.return_value = response(
            anchor,
            [
                tweet(103, 102),
                tweet(101),
                anchor,
                tweet(103, 102),
                tweet(104, 102, author="99"),
                tweet(105, 104),
                tweet(106),
                None,
            ],
        )
        self.send(LINK, channel_type="group")
        self.client.chat_postMessage.return_value = {"ts": "result"}
        self.react()
        msg = self.client.chat_postMessage.call_args.kwargs
        blocks = msg["blocks"]
        self.assertEqual(
            [
                b["text"]["text"]
                for b in blocks
                if b.get("text", {}).get("type") == "plain_text"
            ],
            ["1/3  Body 101", f"2/3  {text}", "3/3  Body 103"],
        )
        self.assertEqual(
            [b for b in blocks if b["type"] == "image"],
            [{"type": "image", "image_url": PHOTO, "alt_text": "Sunset"}],
        )
        self.assertNotIn("evil.test", msg["text"])
        self.assertNotIn("<!channel>", msg["text"])
        self.assertFalse(self.state.history.workspace(["C"])["groups"])
        recent = self.state.history.local("C", "parent")["recent"][0]
        self.assertEqual(
            (recent["feature"], recent["outcome"]), ("twitter_thread", "success")
        )
        for value in ("secret", "Body 101", "example", "https://", "<!channel>"):
            self.assertNotIn(value, " ".join(self.state.db.iterdump()))

    def test_returning_author_keeps_the_intervening_reply(self):
        original = tweet(100)
        reply = tweet(101, 100, "Context <!channel>", author="7")
        reply["media"] = {"photos": [{"url": PHOTO}]}
        shared = tweet(102, 101)
        posts = [shared, tweet(104, 102, author="8"), reply, original, tweet(103, 102)]
        self.http.getresponse.side_effect = [
            response(shared, posts),
            response(reply, [original, reply]),
            response(original),
        ]
        self.send(LINK, thread_ts="root")
        self.react()
        msg = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(msg["thread_ts"], "root")
        self.assertIn("4 posts", msg["text"])
        self.assertNotIn("<!channel>", msg["text"])
        blocks = msg["blocks"]
        self.assertIn("example/status/100|@example", blocks[1]["text"]["text"])
        self.assertEqual(blocks[2]["text"]["text"], "Body 100")
        self.assertIn("user7/status/101|@user7", blocks[3]["text"]["text"])
        self.assertEqual(
            blocks[4]["text"], {"type": "plain_text", "text": "Context <!channel>"}
        )
        self.assertEqual(blocks[5]["image_url"], PHOTO)
        self.assertIn("Shared post", blocks[6]["text"]["text"])
        self.assertEqual(blocks[7]["text"]["text"], "Body 102")
        self.assertEqual(blocks[9]["text"]["text"], "Body 103")
        self.assertNotIn("Body 104", str(blocks))
        for block in Block.parse_all(blocks):
            block.validate_json()

    def test_fetch_missing_parent_and_unroll_its_own_thread_before_reply(self):
        parent = tweet(99, 98, author="7")
        self.http.getresponse.side_effect = [
            response(tweet(102, 99), [tweet(103, 102)]),
            response(
                parent,
                [
                    tweet(98, author="7"),
                    parent,
                    tweet(100, 99, author="7"),
                    tweet(101, 99, author="8"),
                ],
            ),
        ]
        self.send(LINK)
        self.react()
        self.assertEqual(
            [c.args[1] for c in self.http.request.call_args_list],
            ["/2/thread/102", "/2/thread/99"],
        )
        msg = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("example/status/102|View on X", msg["text"])
        self.assertIn("Reply to post 2", str(msg["blocks"]))
        self.assertEqual(
            [
                b["text"]["text"]
                for b in msg["blocks"]
                if b.get("text", {}).get("type") == "plain_text"
            ],
            ["Body 98", "Body 99", "Body 100", "Body 102", "Body 103"],
        )

    def test_context_expansion_stops_at_ambiguous_self_replies(self):
        parent = tweet(99, author="7")
        self.http.getresponse.side_effect = [
            response(tweet(102, 99), [parent]),
            response(parent, [tweet(100, 99, author="7"), tweet(101, 99, author="7")]),
        ]
        self.assertEqual([post["id"] for post in fxtwitter.read("102")], ["99", "102"])

    def test_missing_or_protected_parent_preserves_shared_post(self):
        private = tweet(101, author="7")
        private["author"]["protected"] = True
        for result in (TimeoutError(), response(private), response(tweet(100))):
            self.http.getresponse.side_effect = [response(tweet(102, 101)), result]
            posts = fxtwitter.read("102")
            self.assertEqual(posts, [tweet(102, 101)])
            text, blocks = next(twitter_messages.messages(posts, "102", HINT))
            self.assertIn("earlier posts were unavailable", text)
            self.assertIn("Body 102", str(blocks))

    def test_context_requests_are_bounded_and_video_lookup_stays_author_only(self):
        self.http.getresponse.side_effect = [
            response(tweet(i, i - 1, author=str(i))) for i in range(102, 98, -1)
        ]
        self.assertEqual(
            [p["id"] for p in fxtwitter.read("102")], ["99", "100", "101", "102"]
        )
        self.assertEqual(self.http.request.call_count, 4)
        self.http.getresponse.side_effect = [
            response(tweet(102, 101), [tweet(101, author="7"), tweet(103, 102)])
        ]
        self.assertEqual(
            fxtwitter.read("102", include_context=False),
            [tweet(102, 101), tweet(103, 102)],
        )

    def test_long_reply_chain_keeps_shared_post_and_byline_together(self):
        posts = [tweet(i, i - 1, author=str(i)) for i in range(1, 105)]
        pages = list(twitter_messages.messages(posts, "104", HINT))
        self.assertEqual(len(pages), twitter_messages.MAX_MESSAGES)
        self.assertIn("too long", pages[-1][0])
        self.assertIn("Shared post", pages[-1][1][-3]["text"]["text"])
        self.assertEqual(pages[-1][1][-2]["text"]["text"], "Body 104")
        for _, blocks in pages:
            self.assertLessEqual(len(blocks), 50)
            self.assertEqual(blocks[1]["text"]["type"], "mrkdwn")
            self.assertEqual(blocks[-2]["text"]["type"], "plain_text")

    def test_preview_queue_full_and_simultaneous_clicks(self):
        self.send(LINK)
        self.bot.previews = Mock()
        self.bot.previews.submit.return_value = False
        self.react("rejected")
        self.assertEqual(
            self.state.history.local("C")["recent"][0]["reason"], "queue_full"
        )
        self.bot.previews.submit.return_value = True
        self.react("accepted")
        self.react("racing", user="different")
        self.assertEqual(self.bot.previews.submit.call_count, 2)
        fn, *args = self.bot.previews.submit.call_args.args
        self.connect.assert_not_called()
        fn(*args)
        self.react("later")
        self.assertEqual(self.bot.previews.submit.call_count, 2)
        self.connect.assert_called_once()

    def test_delete_before_and_during_fetch(self):
        self.send(LINK)
        self.react("remove", "x")
        self.react("after")
        self.connect.assert_not_called()
        self.send(LINK, "again")

        def delete():
            self.react("during", "x")
            return response(tweet(102))

        self.http.getresponse.side_effect = delete
        self.react()
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertIsNone(self.state.claim_twitter("C", "reply"))

    def test_manual_reaction_after_seed_failure_and_retry_after_timeout(self):
        self.client.reactions_add.side_effect = RuntimeError("token")
        self.send(LINK)
        self.assertIn(
            "reaction_failed", self.state.history.local("C")["recent"][0]["steps_ms"]
        )
        self.http.getresponse.side_effect = [
            TimeoutError("private"),
            response(tweet(102)),
        ]
        self.client.chat_postMessage.side_effect = [
            {"ts": "failure"},
            {"ts": "success"},
        ]
        self.react()
        failure = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("xnotme", failure["text"])
        self.assertIn(HINT, failure["text"])
        self.assertEqual(failure["thread_ts"], "parent")
        self.assertIsNotNone(self.state.lookup("C", "failure"))
        self.react("retry")
        self.assertIsNotNone(self.state.lookup("C", "success"))
        self.assertEqual(self.http.request.call_count, 2)
        self.assertNotIn("private", " ".join(self.state.db.iterdump()))

    def test_restart_preserves_unexpanded_target_and_consumes_success(self):
        with TemporaryDirectory() as d:
            path = d + "/state.sqlite"
            before = State(path)
            before.save("C", "reply", twitter=(Context("C", "root", True), "102"))
            before.db.close()
            after = State(path)
            self.bot.state = self.bot.replies.state = after
            self.client.chat_postMessage.return_value = {"ts": "result"}
            self.react()
            self.assertEqual(
                self.client.chat_postMessage.call_args.kwargs["thread_ts"], "root"
            )
            after.db.close()
            restarted = State(path)
            self.addCleanup(restarted.db.close)
            self.assertIsNone(restarted.claim_twitter("C", "reply"))
            self.assertIsNotNone(restarted.lookup("C", "result"))

    def test_merge_overlapping_windows_from_first_and_last(self):
        posts = [tweet(i, i - 1 if i > 1 else None) for i in range(1, 42)]
        self.http.getresponse.side_effect = [
            response(posts[0], posts[:31]),
            response(posts[30], posts[5:]),
            response(posts[-1], posts[5:]),
            response(posts[-1], posts[5:]),
            response(posts[5], posts[:31]),
            response(posts[0], posts[:31]),
        ]
        self.assertEqual(fxtwitter.read("1"), posts)
        self.assertEqual(fxtwitter.read("41"), posts)
        self.assertLessEqual(self.http.request.call_count, 6)

    def test_redirects_mismatches_and_malformed_responses_fail_closed(self):
        private = tweet(102)
        private["author"]["protected"] = True
        invalid = tweet(102)
        invalid["author"]["screen_name"] = "<!here>"
        for item in [
            response(tweet(102), code=302),
            response(tweet(102), code=404),
            response(None),
            response(tweet(103)),
            response(private),
            response(invalid),
            b"not json",
            b"[" * 2000,
            b"x" * (fxtwitter.MAX_BYTES + 1),
        ]:
            if isinstance(item, bytes):
                value = response(None)
                value.read.return_value = item
                item = value
            self.http.getresponse.return_value = item
            self.assertEqual(fxtwitter.read("102"), [])
        self.assertEqual(fxtwitter.read("../etc"), [])
        self.assertEqual(self.connect.call_count, 9)

    def test_long_thread_paged_and_every_page_deletable(self):
        self.send(LINK)
        posts = [tweet(i, i - 1 if i > 102 else None) for i in range(102, 163)]
        self.http.getresponse.side_effect = [
            response(posts[0], posts),
            response(posts[-1], posts),
        ]
        self.client.chat_postMessage.side_effect = [{"ts": "one"}, {"ts": "two"}]
        self.react()
        self.assertEqual(self.client.chat_postMessage.call_count, 3)
        self.sleep.assert_called_once_with(1)
        for page, ts in zip(
            self.client.chat_postMessage.call_args_list[1:], ["one", "two"], strict=True
        ):
            self.assertLessEqual(len(page.kwargs["blocks"]), 50)
            self.assertEqual(page.kwargs["thread_ts"], "parent")
            self.assertIn(HINT, page.kwargs["text"])
            self.assertIsNotNone(self.state.lookup("C", ts))
            for block in Block.parse_all(page.kwargs["blocks"]):
                block.validate_json()

    def test_very_long_post_has_bounded_slack_messages(self):
        pages = list(
            twitter_messages.messages([tweet(102, text="a" * 90000)], "102", HINT)
        )
        self.assertEqual(len(pages), twitter_messages.MAX_MESSAGES)
        self.assertIn("too long", pages[-1][0])
        for _, blocks in pages:
            for block in blocks:
                self.assertLessEqual(len(block.get("text", {}).get("text", "")), 3000)

    def test_second_page_failure_does_not_repost_first(self):
        self.send(LINK)
        self.http.getresponse.return_value = response(tweet(102, text="a" * 13000))

        def fail_second_page(**kwargs):
            if "Part 1/2" in kwargs["text"]:
                return {"ts": "first"}
            self.assertIsNotNone(self.state.lookup("C", "first"))
            pending = self.state.db.execute("SELECT count(*) FROM twitter_links")
            self.assertEqual(pending.fetchone()[0], 0)
            raise TimeoutError()

        self.client.chat_postMessage.side_effect = fail_second_page
        with self.assertRaises(TimeoutError):
            self.react()
        self.react("later")
        self.connect.assert_called_once()
        self.assertEqual(
            self.state.history.local("C")["recent"][0]["reason"], "partial_thread"
        )

    def test_video_uses_only_canonical_link(self):
        anchor = tweet(102)
        anchor["media"] = {"videos": [{"url": "https://other.test/file.mp4"}]}
        self.http.getresponse.return_value = response(anchor)
        self.send("https://x.com/i/status/102/video/1")
        self.react()
        msg = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("https://x.com/i/status/102|View video on X", str(msg["blocks"]))
        self.assertNotIn("other.test", str(msg))

    def test_slack_image_failure_keeps_text(self):
        anchor = tweet(102)
        anchor["media"] = {"photos": [{"url": PHOTO}]}
        self.http.getresponse.return_value = response(anchor)
        self.send(LINK)
        self.client.chat_postMessage.side_effect = [
            SlackApiError("missing image", {"error": "invalid_blocks"}),
            {"ts": "text"},
        ]
        self.react()
        self.assertNotIn(PHOTO, str(self.client.chat_postMessage.call_args))
        self.assertIn("Body 102", str(self.client.chat_postMessage.call_args))
        self.assertEqual(
            self.client.reactions_add.call_args_list,
            [
                call(channel="C", timestamp="reply", name="thread"),
                call(channel="C", timestamp="reply", name="tv"),
            ],
        )
