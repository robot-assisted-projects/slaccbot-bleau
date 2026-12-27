import json
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch

from slack_sdk.errors import SlackApiError
from slack_sdk.models.blocks import Block

from bleau import fxtwitter, twitter_messages
from bleau.diagnostics import Context
from bleau.replies import HINT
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

    def legacy_link(self):
        self.state.save("C", "reply", twitter=(Context("C", "parent", True), "102"))

    def test_automatic_once_in_original_thread(self):
        self.send(LINK, thread_ts="original")
        self.send(LINK, thread_ts="original")
        self.react(user="member", item_user="BOT")
        self.react("other", user="another")
        self.react("videos", reaction="tv")
        self.connect.assert_called_once_with("api.fxtwitter.com", timeout=6)
        self.http.request.assert_called_once_with(
            "GET", "/2/thread/102", headers=fxtwitter.HEADERS
        )
        self.http.close.assert_called_once()
        self.client.chat_postMessage.assert_called_once()
        self.client.reactions_add.assert_not_called()
        post = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual((post["channel"], post["thread_ts"]), ("C", "original"))
        self.assertFalse(post["unfurl_media"] or post["unfurl_links"])
        self.assertIn("Unrolling", post["text"])
        self.assertIn("Delete", str(post["blocks"]))
        self.assertNotIn(HINT, str(post))
        self.assertNotIn("secret", str(post))
        self.client.chat_update.assert_called_once()
        post = self.client.chat_update.call_args.kwargs
        self.assertEqual((post["channel"], post["ts"]), ("C", "reply"))
        self.assertNotIn("Unrolling", str(post))
        self.assertIn("@example", post["text"])
        self.assertNotIn(HINT, str(post))
        self.assertFalse(post["text"].endswith("\n"))
        self.assertEqual(post["blocks"][-2]["type"], "section")
        self.assertIn("Delete", str(post["blocks"][-1]))
        self.assertNotIn("xnotme", post["text"])
        self.assertEqual(
            str(post["blocks"]).count("https://xnotme.com/example/status/102"), 1
        )
        self.assertNotIn("secret", str(post))
        self.assertIn("Body 102", str(post["blocks"]))
        self.assertEqual(self.state.lookup("C", "reply"), ("C", "reply", None))
        self.react("delete", "x")
        self.client.chat_delete.assert_called_once_with(channel="C", ts="reply")
        self.assertIsNone(self.state.lookup("C", "reply"))

    def test_only_post_links_unroll_and_exclusions_apply(self):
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
            self.assertNotIn("blocks", self.client.chat_postMessage.call_args.kwargs)
        self.settings["twitter"]["users"] = ["blocked"]
        self.settings["twitter"]["channels"] = ["D"]
        self.send(LINK, "blocked", user="blocked")
        self.send(LINK, "blocked-channel", channel="D")
        self.connect.assert_not_called()
        self.send(
            "https://mobile.twitter.com/i/web/status/102/photo/1?token=secret", "valid"
        )
        self.connect.assert_called_once()
        self.client.reactions_add.assert_not_called()

    def test_progress_is_visible_before_preview_work_and_cannot_be_started_twice(self):
        self.bot.previews = Mock()
        self.send(LINK, thread_ts="root")
        self.client.chat_postMessage.assert_called_once()
        progress = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("Unrolling", progress["text"])
        self.assertEqual(progress["thread_ts"], "root")
        self.assertNotIn("Retry thread", str(progress))
        self.assertEqual(self.state.lookup("C", "reply"), ("C", "reply", None))
        self.react()
        self.click(twitter_messages.RETRY_THREAD)
        self.bot.previews.submit.assert_called_once()
        self.connect.assert_not_called()
        self.client.chat_update.assert_not_called()
        work, *args = self.bot.previews.submit.call_args.args
        work(*args)
        self.client.chat_update.assert_called_once()
        result = self.client.chat_update.call_args.kwargs
        self.assertEqual(result["ts"], "reply")
        self.assertIn("Body 102", str(result["blocks"]))
        self.client.chat_postMessage.assert_called_once()

    def test_delete_progress_while_queued_cancels_lookup(self):
        self.bot.previews = Mock()
        self.send(LINK)
        self.click(twitter_messages.DELETE)
        work, *args = self.bot.previews.submit.call_args.args
        work(*args)
        self.connect.assert_not_called()
        self.client.chat_update.assert_not_called()
        self.client.chat_postMessage.assert_called_once()
        self.assertIsNone(self.state.lookup("C", "reply"))
        self.assertFalse(self.state.expanding)

    def test_delete_progress_while_fetching_does_not_post_anything_else(self):
        def delete():
            self.react("remove", "x")
            return response(tweet(102))

        self.http.getresponse.side_effect = delete
        self.send(LINK)
        self.client.chat_postMessage.assert_called_once()
        self.client.chat_update.assert_not_called()
        self.assertIsNone(self.state.lookup("C", "reply"))

    def test_busy_preview_worker_replaces_progress_with_retry(self):
        previews = self.bot.previews
        self.bot.previews = Mock()
        self.bot.previews.submit.return_value = False
        self.send(LINK)
        self.connect.assert_not_called()
        notice = self.client.chat_update.call_args.kwargs
        self.assertEqual(notice["ts"], "reply")
        self.assertIn("queue is full", notice["text"])
        self.assertIn("Retry thread", str(notice["blocks"]))
        self.assertEqual(
            self.state.history.local("C")["recent"][0]["reason"], "queue_full"
        )
        self.bot.previews = previews
        self.click(twitter_messages.RETRY_THREAD)
        self.client.chat_postMessage.assert_called_once()
        self.assertIn("Body 102", str(self.client.chat_update.call_args))

    def test_rejected_first_page_replaces_progress_with_retry(self):
        self.client.chat_update.side_effect = [
            SlackApiError("rejected", {"error": "invalid_blocks"}),
            {"ts": "reply"},
        ]
        with self.assertRaises(SlackApiError):
            self.send(LINK)
        self.client.chat_postMessage.assert_called_once()
        notice = self.client.chat_update.call_args.kwargs
        self.assertEqual(notice["ts"], "reply")
        self.assertIn("Retry thread", str(notice["blocks"]))
        self.assertFalse(self.state.expanding)

    def test_missing_progress_message_does_not_create_a_new_reply(self):
        self.client.chat_update.side_effect = SlackApiError(
            "missing", {"error": "message_not_found"}
        )
        self.send(LINK)
        self.client.chat_update.assert_called_once()
        self.client.chat_postMessage.assert_called_once()
        self.assertIsNone(self.state.lookup("C", "reply"))

    def test_legacy_reactions_require_recorded_link_and_eligible_member(self):
        self.legacy_link()
        self.react("seed", user="BOT")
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

        msg = self.client.chat_update.call_args.kwargs
        blocks = msg["blocks"]
        self.assertEqual(
            [
                b["text"]["text"]
                for b in blocks
                if b["type"] == "section" and b["text"]["type"] == "plain_text"
            ],
            ["Body 101", text, "Body 103"],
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
            (recent["feature"], recent["reason"]), ("twitter", "partial_media")
        )
        self.assertEqual(recent["unavailable"], 2)
        warning = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("unavailable", warning)
        self.assertIn("Retrying", warning)
        self.assertNotIn("evil.test", warning)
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
        msg = self.client.chat_update.call_args.kwargs
        self.assertEqual(
            self.client.chat_postMessage.call_args.kwargs["thread_ts"], "root"
        )
        self.assertIn("4 posts", msg["text"])
        self.assertNotIn("<!channel>", msg["text"])
        blocks = msg["blocks"]
        self.assertEqual(blocks[0]["type"], "header")
        self.assertEqual(sum(b["type"] == "divider" for b in blocks), 3)
        self.assertIn("example/status/100|@example", str(blocks[1]))
        self.assertIn("user7/status/101|@user7", str(blocks))
        self.assertIn(
            "Replying to <https://x.com/user7/status/101|@user7>", str(blocks)
        )
        self.assertEqual(str(blocks).count("Shared post"), 1)
        self.assertIn(PHOTO, str(blocks))
        self.assertEqual(
            [b["text"]["text"] for b in blocks if b["type"] == "section"],
            ["Body 100", "Context <!channel>", "Body 102", "Body 103"],
        )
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
        self.assertEqual(
            [c.args[1] for c in self.http.request.call_args_list],
            ["/2/thread/102", "/2/thread/99"],
        )
        msg = self.client.chat_update.call_args.kwargs
        self.assertIn("example/status/102|View on X", msg["text"])
        self.assertIn("Post 2", str(msg["blocks"]))
        self.assertEqual(
            [
                b["text"]["text"]
                for b in msg["blocks"]
                if b["type"] == "section" and b["text"]["type"] == "plain_text"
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

    def test_quote_stays_with_parent_and_does_not_expand_the_quoted_thread(self):
        parent = tweet(101)
        quote = tweet(91, 90, "Rare <!channel> <@U123> & *stars*", author="17")
        quote["author"].update(
            name="Sky Watcher",
            avatar_url="https://pbs.twimg.com/profile_images/17/sky.jpg",
        )
        quote.update(
            created_timestamp=1798235976,
            media={"photos": [{"url": PHOTO, "altText": "Night sky"}]},
            quote=tweet(80, text="Nested quote"),
        )
        parent["quote"] = quote
        self.http.getresponse.return_value = response(
            tweet(102, 101), [parent, tweet(92, 91, author="17")]
        )
        self.send(LINK)
        self.http.request.assert_called_once()
        msg = self.client.chat_update.call_args.kwargs
        self.assertIn("2 posts", msg["text"])
        blocks = msg["blocks"]
        self.assertEqual(sum(b["type"] == "divider" for b in blocks), 1)
        byline = next(b for b in blocks if "Quoted post" in str(b))
        for value in (
            "Sky Watcher",
            "sky.jpg",
            "https://x.com/user17/status/91|@user17",
            "<!date^1798235976^",
        ):
            self.assertIn(value, str(byline))
        body = next(b for b in blocks if b["type"] == "rich_text")
        self.assertEqual(
            body["elements"],
            [
                {
                    "type": "rich_text_quote",
                    "elements": [{"type": "text", "text": quote["text"]}],
                }
            ],
        )
        self.assertLess(
            blocks.index(body),
            next(i for i, b in enumerate(blocks) if b["type"] == "divider"),
        )
        self.assertIn("Night sky", str(blocks))
        for value in ("Nested quote", "Body 92", "status/90"):
            self.assertNotIn(value, str(blocks))
        for block in Block.parse_all(blocks):
            block.to_dict()

    def test_hidden_or_invalid_quote_cannot_supply_content_or_media(self):
        quote = tweet(91, text="Hidden text", author="13")
        quote["media"] = {"videos": [{"url": "https://video.twimg.com/private.mp4"}]}
        for invalid in (
            quote | {"type": "tombstone"},
            quote | {"author": quote["author"] | {"protected": True}},
            quote | {"author": quote["author"] | {"screen_name": "bad|<!here>"}},
            quote | {"id": "102"},
            quote | {"provider": "threads"},
        ):
            (page,) = twitter_messages.messages(
                [tweet(102) | {"quote": invalid}], "102"
            )
            self.assertIn("Body 102", str(page.blocks))
            self.assertIn("Quoted post unavailable", str(page.blocks))
            self.assertNotIn("Hidden text", str(page))
            self.assertFalse(page.clips)

    def test_quote_counts_toward_slack_limits_and_owns_its_video(self):
        quote = tweet(91, text="x" * 13000)
        quote["media"] = {"videos": [{"url": "https://video.twimg.com/clip.mp4"}]}
        outer = tweet(102, text="y" * 11000) | {"quote": quote}
        pages = list(twitter_messages.messages([outer], "102"))
        self.assertEqual(len(pages), 3)
        self.assertFalse(pages[0].clips)
        self.assertEqual(sum(len(page.clips) for page in pages), 1)
        for page in pages[1:]:
            self.assertIn("Quoted post", str(page.blocks))
            self.assertLessEqual(len(page.blocks), 50)
            for block in Block.parse_all(page.blocks):
                block.to_dict()

    def test_split_quote_is_kept_in_the_window_with_the_shared_post(self):
        posts = [tweet(i, i - 1, text="a" * 10500) for i in range(101, 107)]
        posts[-1]["quote"] = tweet(70, text="b" * 3000, author="13")
        pages = list(twitter_messages.messages(posts, "106"))
        self.assertEqual(len(pages), twitter_messages.MAX_MESSAGES)
        self.assertIn("Shared post", str(pages[-2].blocks))
        self.assertIn("Quoted post", str(pages[-1].blocks))
        self.assertIn("too long", pages[-1].text)

    def test_missing_or_protected_parent_preserves_shared_post(self):
        private = tweet(101, author="7")
        private["author"]["protected"] = True
        for result in (TimeoutError(), response(private), response(tweet(100))):
            self.http.getresponse.side_effect = [response(tweet(102, 101)), result]
            posts = fxtwitter.read("102")
            self.assertEqual(posts, [tweet(102, 101)])
            page = next(twitter_messages.messages(posts, "102"))
            text, blocks = page.text, page.blocks
            self.assertIn("earlier posts were unavailable", text)
            self.assertIn("earlier posts were unavailable", str(blocks))
            self.assertNotIn(HINT, str(page))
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
        pages = list(twitter_messages.messages(posts, "104"))
        self.assertEqual(len(pages), twitter_messages.MAX_MESSAGES)
        self.assertIn("too long", pages[-1].text)
        self.assertIn("Shared post", str(pages[-1].blocks))
        self.assertEqual(pages[-1].blocks[-3]["text"]["text"], "Body 104")
        for page in pages:
            self.assertLessEqual(len(page.blocks), 50)
            self.assertEqual(page.blocks[1]["type"], "context")
            self.assertEqual(page.blocks[-1]["type"], "actions")
            body = [b for b in page.blocks if b["type"] == "section"]
            self.assertEqual(body[-1]["text"]["type"], "plain_text")
            self.assertNotIn(HINT, str(page))

    def test_preview_queue_full_and_simultaneous_clicks(self):
        self.legacy_link()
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
        self.legacy_link()
        self.react("remove", "x")
        self.react("after")
        self.connect.assert_not_called()
        self.legacy_link()

        def delete():
            self.react("during", "x")
            return response(tweet(102))

        self.http.getresponse.side_effect = delete
        self.react()
        self.client.chat_postMessage.assert_not_called()
        self.assertIsNone(self.state.claim_twitter("C", "reply"))

    def test_unavailable_then_retry_button_replaces_notice(self):
        self.http.getresponse.side_effect = [
            TimeoutError("private"),
            response(tweet(102)),
        ]
        self.send(LINK)
        failure = self.client.chat_update.call_args.kwargs
        self.assertIn("xnotme", failure["text"])
        self.assertIn("Retry thread", str(failure["blocks"]))
        self.assertEqual(
            [b["url"] for b in failure["blocks"][-1]["elements"] if "url" in b],
            ["https://xnotme.com/i/status/102"],
        )
        self.assertNotIn("Try xnotme", str(failure["blocks"]))
        self.assertEqual(failure["ts"], "reply")
        self.assertNotIn("Unrolling", str(failure))
        self.click(twitter_messages.RETRY_THREAD)
        self.click(twitter_messages.RETRY_THREAD, event_id="again")
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual(self.client.chat_update.call_count, 3)
        self.assertIn("Unrolling", str(self.client.chat_update.call_args_list[1]))
        for edit in self.client.chat_update.call_args_list:
            self.assertEqual(edit.kwargs["ts"], "reply")
            self.assertNotIn(HINT, str(edit.kwargs))
            self.assertIn("Delete", str(edit.kwargs["blocks"]))
        self.assertIn(
            "Body 102", str(self.client.chat_update.call_args.kwargs["blocks"])
        )
        self.assertEqual(self.http.request.call_count, 2)
        self.assertNotIn("private", " ".join(self.state.db.iterdump()))

    def test_text_only_error_keeps_hint_when_slack_rejects_buttons(self):
        self.http.getresponse.side_effect = TimeoutError()
        self.client.chat_update.side_effect = [
            SlackApiError("bad", {"error": "invalid_blocks"}),
            {"ts": "reply"},
        ]
        self.send(LINK)
        notice, fallback = self.client.chat_update.call_args_list
        self.assertIn("Delete", str(notice.kwargs["blocks"]))
        self.assertNotIn(HINT, str(notice.kwargs))
        self.assertEqual(fallback.kwargs["blocks"], [])
        self.assertIn(HINT, fallback.kwargs["text"])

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
        posts = [tweet(i, i - 1 if i > 102 else None) for i in range(102, 143)]
        self.http.getresponse.side_effect = [
            response(posts[0], posts),
            response(posts[-1], posts),
        ]
        ids = ["one", "two", "three", "four"]
        self.client.chat_postMessage.side_effect = [{"ts": name} for name in ids]
        self.send(LINK)
        self.assertEqual(self.client.chat_postMessage.call_count, 4)
        self.assertEqual(self.sleep.call_count, 3)
        self.client.chat_update.assert_called_once()
        self.assertEqual(self.client.chat_update.call_args.kwargs["ts"], "one")
        posted = self.client.chat_postMessage.call_args_list
        for reply in posted:
            self.assertEqual(reply.kwargs["thread_ts"], "parent")
        pages = [self.client.chat_update.call_args, *posted[1:]]
        for page, ts in zip(pages, ids, strict=True):
            self.assertLessEqual(len(page.kwargs["blocks"]), 50)
            buttons = page.kwargs["blocks"][-1]["elements"]
            self.assertEqual(
                [b["url"] for b in buttons if "url" in b],
                ["https://xnotme.com/example/status/102"],
            )
            self.assertNotIn(HINT, str(page.kwargs))
            self.assertIsNotNone(self.state.lookup("C", ts))
            for block in Block.parse_all(page.kwargs["blocks"]):
                block.validate_json()

    def test_single_long_post_has_one_byline_and_no_divider(self):
        body = "a" * 10000
        (page,) = twitter_messages.messages([tweet(102, text=body)], "102")
        self.assertNotIn("divider", [b["type"] for b in page.blocks])
        self.assertEqual(str(page.blocks).count("@example"), 1)
        sections = [b["text"]["text"] for b in page.blocks if b["type"] == "section"]
        self.assertEqual("".join(sections), body)

    def test_very_long_post_has_bounded_slack_messages(self):
        pages = list(twitter_messages.messages([tweet(102, text="a" * 90000)], "102"))
        self.assertEqual(len(pages), twitter_messages.MAX_MESSAGES)
        self.assertIn("too long", pages[-1].text)
        for page in pages:
            for block in page.blocks:
                self.assertLessEqual(len(block.get("text", {}).get("text", "")), 3000)

    def test_second_page_failure_does_not_repost_first(self):
        self.http.getresponse.return_value = response(tweet(102, text="a" * 13000))

        def fail_second_page(**kwargs):
            if "Unrolling" in kwargs["text"]:
                return {"ts": "first"}
            self.assertIn("Part 1/2", self.client.chat_update.call_args.kwargs["text"])
            self.assertIn("Part 2/2", kwargs["text"])
            self.assertIsNotNone(self.state.lookup("C", "first"))
            pending = self.state.db.execute("SELECT count(*) FROM twitter_links")
            self.assertEqual(pending.fetchone()[0], 0)
            raise TimeoutError()

        self.client.chat_postMessage.side_effect = fail_second_page
        with self.assertRaises(TimeoutError):
            self.send(LINK)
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
        msg = self.client.chat_update.call_args.kwargs
        self.assertIn("https://x.com/i/status/102|View video on X", str(msg["blocks"]))
        self.assertNotIn("other.test", str(msg))

    def test_slack_image_failure_keeps_text(self):
        anchor = tweet(102)
        anchor["media"] = {"photos": [{"url": PHOTO}]}
        self.http.getresponse.return_value = response(anchor)
        self.client.chat_update.side_effect = [
            SlackApiError("missing image", {"error": "invalid_blocks"}),
            {"ts": "text"},
        ]
        self.send(LINK)
        self.assertNotIn("image_url", str(self.client.chat_update.call_args))
        self.assertIn("Body 102", str(self.client.chat_update.call_args))
        self.client.reactions_add.assert_not_called()

    def test_profile_picture_local_time_and_safe_display_name(self):
        avatar = "https://pbs.twimg.com/profile_images/17/A-b_200x200.jpg"
        anchor = tweet(102, 101)
        anchor["created_timestamp"] = 1798235976
        anchor["author"].update(name="Name <!channel> & <@U123>", avatar_url=avatar)
        self.http.getresponse.return_value = response(anchor, [tweet(101), anchor])
        self.send(LINK)
        msg = self.client.chat_update.call_args.kwargs
        blocks = msg["blocks"]
        self.assertEqual(sum(b["type"] == "divider" for b in blocks), 1)
        byline = next(b for b in blocks if avatar in str(b))
        self.assertEqual(byline["elements"][0]["image_url"], avatar)
        self.assertEqual(
            byline["elements"][1],
            {"type": "plain_text", "text": anchor["author"]["name"]},
        )
        self.assertIn("<!date^1798235976^{date_short_pretty} at {time}^", str(byline))
        self.assertIn("Dec 25, 2026 21:59 UTC", str(byline))
        self.assertNotIn("<!channel>", msg["text"])
        self.assertIn(
            "Replying to <https://x.com/example/status/101|@example>", str(blocks)
        )
        self.assertEqual(
            [e["action_id"] for e in blocks[-1]["elements"]],
            ["twitter_open_xnotme", "twitter_delete"],
        )
        self.assertIn("https://x.com/example/status/102|@example", str(blocks))
        xnotme = blocks[-1]["elements"][0]
        self.assertEqual(xnotme["text"]["text"], "View on xnotme")
        self.assertEqual(xnotme["url"], "https://xnotme.com/example/status/102")
        for block in Block.parse_all(blocks):
            block.to_dict()

    def test_avatar_rejected_by_slack_preserves_photos(self):
        anchor = tweet(102)
        anchor["author"]["avatar_url"] = (
            "https://pbs.twimg.com/profile_images/42/user.jpg"
        )
        anchor["media"] = {"photos": [{"url": PHOTO}]}
        self.http.getresponse.return_value = response(anchor)
        self.client.chat_update.side_effect = [
            SlackApiError("bad avatar", {"error": "invalid_blocks"}),
            {"ts": "reply"},
        ]
        self.send(LINK)
        blocks = self.client.chat_update.call_args.kwargs["blocks"]
        self.assertNotIn("profile_images", str(blocks))
        self.assertIn("left out profile pictures", str(blocks))
        self.assertNotIn(HINT, str(blocks))
        self.assertIn("Retrying", str(blocks))
        self.assertIn(PHOTO, str(blocks))
        self.assertIn("Body 102", str(blocks))

    def test_invalid_profile_and_reply_metadata_are_ignored(self):
        anchor = tweet(102, 101)
        anchor["author"]["avatar_url"] = (
            "https://pbs.twimg.com.evil.test/profile_images/42/p.jpg"
        )
        anchor["created_timestamp"] = "<!channel>"
        anchor["replying_to"]["screen_name"] = "bad|<!here>"
        page = next(twitter_messages.messages([anchor], "102"))
        for value in ("evil.test", "<!channel>", "<!here>"):
            self.assertNotIn(value, str(page))

    def test_buttons_require_our_workspace_message_author_and_recorded_reply(self):
        self.send(LINK)
        delete = twitter_messages.DELETE
        self.click(delete, team={"id": "stranger"})
        self.click(delete, message={"ts": "reply", "user": "other"})
        self.click(delete, channel={"id": "elsewhere"})
        self.click(delete, message={"ts": "different", "user": "BOT"})
        self.click(delete, ts="unrecorded")
        self.click(delete, user={"id": "BOT"})
        self.click(twitter_messages.OPEN, event_id="open")
        self.click(twitter_messages.OPEN_XNOTME, event_id="open-xnotme")
        self.click("other-action", event_id="unsupported")
        self.client.chat_delete.assert_not_called()
        self.click(delete)
        self.click(delete)
        self.client.chat_delete.assert_called_once_with(channel="C", ts="reply")
        self.assertIsNone(self.state.lookup("C", "reply"))

    def test_socket_mode_interactivity_is_enabled(self):
        from pathlib import Path

        settings = json.loads(Path("slack-manifest.json").read_text())["settings"]
        self.assertTrue(settings["socket_mode_enabled"])
        self.assertTrue(settings["interactivity"]["is_enabled"])
        self.assertNotIn("request_url", settings["interactivity"])
