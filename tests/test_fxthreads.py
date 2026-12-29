import json
from unittest.mock import call, patch

from slack_sdk.models.blocks import Block

from bleau import fxthreads, preview_messages
from tests.test_bot import BotFixture, video_stream
from tests.test_threads_preview import EMBED, POST, response

CODE = "Ab_c-42"
PHOTO = "https://scontent.cdninstagram.com/v/photo.jpg?token=secret"
VIDEO = "https://video.xx.fbcdn.net/v/clip.mp4?token=secret"


def status(code=CODE, uid="23", **changes):
    return {
        "type": "status",
        "provider": "threads",
        "id": code,
        "text": f"Body {code}",
        "created_timestamp": 1798235976,
        "author": {"id": uid, "screen_name": f"writer{uid}", "protected": False},
        "media": {},
        "replies": 0,
        "replying_to": None,
        **changes,
    }


def child(code, parent=CODE, uid="23", **changes):
    return status(
        code,
        uid,
        type="substatus",
        parent_id=parent,
        replying_to={"status": parent, "screen_name": "writer23"},
        **changes,
    )


def page(post=None, parents=None, replies=()):
    post = post or status()
    doc = {
        "code": 200,
        "status": post,
        "thread": [post] if parents is None else parents,
        "replies": replies,
        "cursor": {"bottom": "never-follow"},
    }
    return response(data=json.dumps(doc).encode())


def bodies(message):
    return [b["text"]["text"] for b in message["blocks"] if b["type"] == "section"]


def sequence(*codes):
    # FxEmbed sometimes reports the author's ID instead of a parent shortcode.
    return [
        status(
            code,
            created_timestamp=i,
            replying_to={"status": "23", "screen_name": "writer23"} if i > 1 else None,
        )
        for i, code in enumerate(codes, 1)
    ]


class FxThreadsTest(BotFixture):
    def setUp(self):
        super().setUp()
        self.fxthreads.side_effect = None
        self.http = self.fxthreads.return_value
        self.meta = self.enterContext(
            patch("bleau.threads_preview.HTTPSConnection")
        ).return_value
        self.meta.getresponse.return_value = response()
        self.enterContext(patch("bleau.replies.time.sleep"))

    def test_containing_thread_and_only_confirmed_self_reply(self):
        older = status("earlier", "17", media={"videos": [{"url": VIDEO}]})
        focal = status(
            replying_to={"status": "17", "screen_name": "writer17"},
            media={"photos": [{"url": PHOTO, "altText": "Sunset"}]},
            text="Hello <!channel> <@U> <https://host.test|link>",
            url="https://untrusted.test",
            quote=status("quote"),
        )
        focal["author"].update(
            avatar_url="https://cdninstagram.com/avatar.jpg", name="Writer <!here>"
        )
        final = child(
            "last", media={"videos": [{"url": VIDEO.replace("secret", "new")}]}
        )
        initial = page(
            focal,
            [older],
            [
                child("side", uid="61", replies=20),
                final,
                final,
                child("bad", "other"),
                None,
            ],
        )
        followup = page(status("last"), [focal])
        self.http.getresponse.side_effect = [initial, followup]
        with patch(
            "bleau.replies.fetch_video", return_value=video_stream(b"clip")
        ) as fetch:
            self.send(
                POST + "?tracking=private https://threads.net/t/" + CODE,
                thread_ts="root",
            )
        self.assertEqual(
            self.fxthreads.call_args_list, [call("api.fxembed.com", timeout=10)] * 2
        )
        self.assertEqual(
            self.http.request.call_args_list[0],
            call(
                "GET",
                f"/2/threads/conversation/{CODE}?count=5",
                headers=fxthreads.HEADERS,
            ),
        )
        for result in (initial, followup):
            result.read.assert_called_once_with(fxthreads.MAX_BYTES + 1)
        self.assertEqual(self.http.close.call_count, 2)
        self.meta.request.assert_not_called()
        self.client.chat_postMessage.assert_called_once()
        self.client.chat_update.assert_called_once()
        result = self.client.chat_update.call_args.kwargs
        self.assertEqual(result["ts"], "reply")
        self.assertIn("3 posts · 2 participants", result["text"])
        self.assertIn(EMBED, result["text"])
        self.assertEqual(bodies(result), ["Body earlier", focal["text"], "Body last"])
        blocks = result["blocks"]
        self.assertIn("Body quote", str(blocks))
        self.assertIn("https://www.threads.com/t/quote|@writer23", str(blocks))
        self.assertEqual(sum(b["type"] == "divider" for b in blocks), 2)
        self.assertIn("2/3  ·  📌 Shared post", str(blocks))
        self.assertIn(
            "Replying to <https://www.threads.com/t/earlier|@writer17>", str(blocks)
        )
        self.assertIn("avatar.jpg", str(blocks))
        self.assertIn("<!date^1798235976^", str(blocks))
        self.assertIn("Sunset", str(blocks))
        self.assertNotIn("untrusted.test", str(blocks))
        self.assertNotIn("<!channel>", result["text"])
        self.assertNotIn("<!here>", result["text"])
        self.assertEqual(blocks[-1]["elements"][0]["url"], EMBED)
        for block in Block.parse_all(blocks):
            block.validate_json()
        fetch.assert_called_once_with(VIDEO, threads=True)
        upload = self.client.files_completeUploadExternal.call_args.kwargs
        self.assertEqual(upload["thread_ts"], "root")
        self.assertIn("Post 1/3 by @writer17", upload["initial_comment"])
        self.assertIn(
            "conversation_ready",
            self.state.history.local("C", "root")["recent"][-1]["steps_ms"],
        )
        dump = " ".join(self.state.db.iterdump())
        for value in (
            CODE,
            "Body earlier",
            "writer17",
            "secret",
            "private",
            "cdninstagram",
            "never-follow",
        ):
            self.assertNotIn(value, dump)

    def test_quote_only_status_includes_photo_and_distinct_quoted_video(self):
        quoted = status(
            "source",
            "31",
            quote=status("nested"),
            media={
                "photos": [{"url": PHOTO, "altText": "Seashore"}],
                "videos": [{"url": VIDEO}],
            },
        )
        self.http.getresponse.return_value = page(status(text="", quote=quoted))
        with patch(
            "bleau.replies.fetch_video", return_value=video_stream(b"clip")
        ) as fetch:
            self.send(POST, thread_ts="root")
        self.http.request.assert_called_once()
        self.meta.request.assert_not_called()
        fetch.assert_called_once_with(VIDEO, threads=True)
        result = self.client.chat_update.call_args.kwargs
        blocks = result["blocks"]
        self.assertIn("Post on Threads", result["text"])
        self.assertIn("↳ Quoted post", str(blocks))
        self.assertIn("https://www.threads.com/t/source|@writer31", str(blocks))
        self.assertIn("Seashore", str(blocks))
        self.assertIn("rich_text_quote", str(blocks))
        self.assertNotIn("nested", str(blocks))
        self.assertNotIn("divider", str(blocks))
        upload = self.client.files_completeUploadExternal.call_args.kwargs
        self.assertIn(
            "https://www.threads.com/t/source|Quoted post by @writer31",
            upload["initial_comment"],
        )
        self.assertEqual(upload["thread_ts"], "root")
        self.assertNotIn("secret", " ".join(self.state.db.iterdump()))

    def test_private_or_wrong_provider_quotes_do_not_supply_media(self):
        quote = status("hidden", "30", media={"videos": [{"url": VIDEO}]})
        for i, change in enumerate(
            (
                {"provider": "twitter"},
                {"type": "tombstone"},
                {"author": quote["author"] | {"is_private": True}},
                {"author": quote["author"] | {"protected": True}},
            )
        ):
            self.bot.fxthreads.cache.clear()
            self.http.getresponse.return_value = page(status(quote=quote | change))
            self.send(POST, str(i))
            blocks = self.client.chat_update.call_args.kwargs["blocks"]
            self.assertIn("Quoted post unavailable", str(blocks))
            self.assertNotIn("writer30", str(blocks))
            self.assertNotIn("hidden", str(blocks))
        self.client.files_getUploadURLExternal.assert_not_called()

    def test_compressed_reply_recovers_all_seven_posts_in_order(self):
        codes = [CODE, "two", "three", "four", "five", "six", "seven"]
        one, two, three, four, five, six, seven = sequence(*codes)
        three["quote"] = status("source", "31")
        four["media"] = {"photos": [{"url": PHOTO}]}
        self.http.getresponse.side_effect = [
            page(one, replies=[child("seven", created_timestamp=7, replies=1)]),
            page(seven, [five, six], [child("side", "seven", uid="31")]),
            page(five, [three, four], [child("branch", "five")]),
            page(three, [one, two]),
        ]
        self.send(POST)
        self.assertEqual(
            [c.args[1] for c in self.http.request.call_args_list],
            [f"/2/threads/conversation/{CODE}?count=5"]
            + [
                f"/2/threads/conversation/{code}?count=10"
                for code in ("seven", "five", "three")
            ],
        )
        self.client.chat_update.assert_called_once()
        self.meta.request.assert_not_called()
        result = self.client.chat_update.call_args.kwargs
        self.assertEqual(bodies(result), [f"Body {code}" for code in codes])
        blocks = str(result["blocks"])
        self.assertIn("1/7  ·  📌 Shared post", blocks)
        self.assertIn("Body source", blocks)
        self.assertIn(PHOTO, blocks)
        self.assertEqual(blocks.count("Replying to"), 6)
        self.assertNotIn("missing", blocks)
        self.assertNotIn("More replies", blocks)
        for block in Block.parse_all(result["blocks"]):
            block.validate_json()

    def test_leaf_can_hide_posts_and_explicit_parent_closes_the_gap(self):
        for link in (
            {"parent_id": CODE},
            {"replying_to": {"status": CODE}},
            {"replying_to": {"status": "98765"}},
        ):
            with self.subTest(link=link):
                one, two, three, four = sequence(CODE, "two", "three", "four")
                one["media_pk"] = "98765"
                self.http.getresponse.side_effect = [
                    page(one, replies=[child("four", created_timestamp=4, replies=0)]),
                    page(four, [two | link, three]),
                ]
                thread = fxthreads.Reader().read(EMBED, lambda: True)
                self.assertEqual(len(thread.posts), 4)
                self.assertIsNone(thread.gap)
                self.assertFalse(thread.issue)

    def test_shared_post_in_middle_recovers_prefix_and_keeps_its_position(self):
        one, two, three, four, five, six = sequence(
            "one", "two", "three", "four", CODE, "six"
        )
        self.http.getresponse.side_effect = [
            page(five, [three, four], [child("six", created_timestamp=6)]),
            page(three, [one, two], [child("side", "three")]),
            page(six, [five]),
        ]
        self.send(POST)
        result = self.client.chat_update.call_args.kwargs
        self.assertEqual(
            bodies(result), [p["text"] for p in (one, two, three, four, five, six)]
        )
        self.assertIn("5/6  ·  📌 Shared post", str(result["blocks"]))
        self.assertNotIn("earlier posts", result["text"])

    def test_failed_backfill_labels_gap_and_keeps_available_suffix(self):
        one, five, six, seven = sequence(CODE, "five", "six", "seven")
        self.http.getresponse.side_effect = [
            page(one, replies=[child("seven", created_timestamp=4)]),
            page(seven, [five, six]),
            response(429, location="45"),
        ]
        self.send(POST)
        result = self.client.chat_update.call_args.kwargs
        self.assertEqual(bodies(result), [p["text"] for p in (one, five, six, seven)])
        blocks = str(result["blocks"])
        self.assertIn("Some posts may be missing here", blocks)
        self.assertNotIn(f"Replying to <https://www.threads.com/t/{CODE}|", blocks)
        self.assertEqual(blocks.count("Replying to"), 2)
        self.assertIn("rate limit", result["text"])
        self.meta.request.assert_not_called()
        self.assertEqual(self.http.request.call_count, 3)

    def test_failed_prefix_lookup_keeps_the_shared_post_and_visible_reply(self):
        _, two, three, four = sequence("one", "two", CODE, "four")
        self.http.getresponse.side_effect = [
            page(three, [two], [child("four", created_timestamp=4)]),
            response(429, location="60"),
        ]
        thread = fxthreads.Reader().read(EMBED, lambda: True)
        self.assertEqual(
            [p.text for p in thread.posts], [p["text"] for p in (two, three, four)]
        )
        self.assertTrue(thread.earlier)
        self.assertEqual(thread.anchor, 1)
        self.assertEqual(thread.gap, 2)
        self.assertEqual(thread.issue, "rate_limited")
        self.assertEqual(self.http.request.call_count, 2)

    def test_transient_retry_and_backfill_share_one_budget(self):
        one, two, three, four, five = sequence(CODE, "two", "three", "four", "five")
        self.http.getresponse.side_effect = [
            page(one, replies=[child("five", created_timestamp=5)]),
            response(500),
            page(five, [four]),
            page(four, [two, three]),
        ]
        thread = fxthreads.Reader().read(EMBED, lambda: True)
        self.assertEqual(
            [c.args[1].split("/")[-1] for c in self.http.request.call_args_list],
            [f"{CODE}?count=5", "five?count=10", "five?count=10", "four?count=10"],
        )
        self.assertEqual(thread.issue, "lookup_limit")
        self.assertEqual(thread.gap, 1)
        self.assertEqual(
            [p.text for p in thread.posts],
            [p["text"] for p in (one, two, three, four, five)],
        )

    def test_first_lookup_retries_one_service_error_then_falls_back(self):
        self.http.getresponse.side_effect = [response(500), response(500)]
        self.send(POST)
        self.assertEqual(self.http.request.call_count, 2)
        self.meta.request.assert_called_once()
        result = self.client.chat_update.call_args.kwargs
        self.assertIn("FxEmbed reported a service error", result["text"])
        self.assertIn("One & two", str(result["blocks"]))

    def test_delete_during_backfill_prevents_further_reads_and_delivery(self):
        one, three, four = sequence(CODE, "three", "four")
        responses = [
            page(one, replies=[child("four", created_timestamp=3)]),
            page(four, [three]),
        ]

        def delete_after_second_read():
            if len(responses) == 1:
                self.click(preview_messages.DELETE, event_id="delete-during-backfill")
            return responses.pop(0)

        self.http.getresponse.side_effect = delete_after_second_read
        self.send(POST)
        self.assertEqual(self.http.request.call_count, 2)
        self.client.chat_update.assert_not_called()
        self.meta.request.assert_not_called()
        self.assertFalse(self.bot.fxthreads.cache)

    def test_four_request_limit_even_with_more_self_replies(self):
        self.http.getresponse.side_effect = [
            page(replies=[child("next", replies=2)]),
            page(
                status("next", quote=status("expanded", "31")),
                [status()],
                [child("third", "next", replies=5), child("cycle", "wrong")],
            ),
            page(status("third"), [status("next")], [child("fourth", "third")]),
            page(status("fourth"), [status("third")], [child("last", "fourth")]),
        ]
        self.send(POST)
        self.assertEqual(
            [c.args[1] for c in self.http.request.call_args_list],
            [
                f"/2/threads/conversation/{CODE}?count=5",
                "/2/threads/conversation/next?count=10",
                "/2/threads/conversation/third?count=10",
                "/2/threads/conversation/fourth?count=10",
            ],
        )
        self.meta.request.assert_not_called()
        result = self.client.chat_update.call_args.kwargs
        self.assertEqual(
            bodies(result),
            [f"Body {code}" for code in (CODE, "next", "third", "fourth", "last")],
        )
        self.assertIn("Body expanded", str(result["blocks"]))
        self.assertIn("More replies", result["text"])
        self.assertIn("four-request limit", result["text"])
        self.assertIn("Some posts may be missing here", str(result["blocks"]))

    def test_second_lookup_fills_in_only_connected_self_replies(self):
        earlier = status("first", "31")
        self.http.getresponse.side_effect = [
            page(parents=[earlier], replies=[child("next", replies=3)]),
            page(
                status("next", replying_to={"status": "middle"}),
                [earlier, status(), status("middle", replying_to={"status": CODE})],
                [child("last", "next"), child("middle", "next")],
            ),
            page(status("last"), [status("next")]),
        ]
        self.send(POST)
        result = self.client.chat_update.call_args.kwargs
        self.assertEqual(
            bodies(result),
            [f"Body {code}" for code in ("first", CODE, "middle", "next", "last")],
        )
        self.assertIn("2/5  ·  📌 Shared post", str(result["blocks"]))
        self.assertEqual(self.http.request.call_count, 3)
        self.meta.request.assert_not_called()

    def test_reply_row_without_original_must_fit_between_confirmed_posts(self):
        for timestamps, accepted in (
            ((20, 30), True),
            ((30, 20), False),
            ((5, 20), False),
            ((20, None), False),
            ((20, 50), False),
        ):
            with self.subTest(timestamps=timestamps):
                self.http.getresponse.side_effect = [
                    page(
                        status(created_timestamp=10),
                        replies=[child("end", replies=1, created_timestamp=40)],
                    ),
                    page(
                        status("end", created_timestamp=40),
                        [
                            status("a", created_timestamp=timestamps[0]),
                            status("b", created_timestamp=timestamps[1]),
                        ],
                    ),
                    page(
                        status("a", created_timestamp=20),
                        [status(created_timestamp=10)],
                    ),
                ]
                thread = fxthreads.Reader().read(EMBED, lambda: True)
                expected = [CODE, "a", "b", "end"] if accepted else [CODE, "end"]
                self.assertEqual(thread.gap is None, accepted)
                self.assertEqual(
                    [p.text for p in thread.posts],
                    [f"Body {code}" for code in expected],
                )

    def test_multiple_branches_and_other_authors_never_trigger_more_reads(self):
        impostor = child("impostor", uid="33", replies=5)
        impostor["author"]["screen_name"] = "writer23"
        hidden = child("hidden", replies=2)
        hidden["author"]["protected"] = True
        for i, replies in enumerate(
            (
                [child("a", replies=3), child("b", replies=1)],
                [
                    impostor,
                    hidden,
                    child("side", uid="19", replies=2),
                    child(CODE, replies=9),
                ],
                [
                    child("bad/path", replies=4),
                    child("unlinked", "elsewhere", replies=4),
                    child("missing", parent=None, replies=4),
                ],
            )
        ):
            self.http.getresponse.return_value = page(replies=replies)
            thread = fxthreads.Reader().read(EMBED, lambda: True)
            self.assertEqual(len(thread.posts), 1)
            self.assertEqual("branches" in thread.note, i == 0)
            self.assertEqual(self.http.request.call_count, i + 1)

    def test_partial_second_page_keeps_first_with_no_embed_request(self):
        for error in (
            TimeoutError(),
            response(429, location="180"),
            response(503, location="30"),
            page(status("wrong")),
            page(status("next", uid="1"), replies=[child("side", "next")]),
            page(status("next"), [status("unrelated")], [child("side", "next")]),
            page(
                status("next"),
                [status(), status("middle", uid="42")],
                [child("side", "next")],
            ),
        ):
            self.http.getresponse.side_effect = [
                page(replies=[child("next", replies=3)]),
                error,
            ]
            thread = fxthreads.Reader().read(EMBED, lambda: True)
            self.assertEqual(
                [p.text for p in thread.posts], [f"Body {CODE}", "Body next"]
            )
            self.assertIn("More replies", thread.note)
        self.assertEqual(self.http.request.call_count, 14)
        self.meta.request.assert_not_called()

    def test_hidden_or_mismatched_ancestor_stops_at_the_gap(self):
        for row in (status("wrong"), status("parent", type="tombstone"), None):
            self.http.getresponse.return_value = page(
                status(replying_to={"status": "parent"}), [status("far"), row]
            )
            thread = fxthreads.Reader().read(EMBED, lambda: True)
            self.assertTrue(thread.earlier)
            self.assertEqual(len(thread.posts), 1)
        self.assertEqual(self.http.request.call_count, 3)

    def test_invalid_or_unavailable_response_uses_the_public_embed_once(self):
        hidden = status()
        hidden["author"]["protected"] = True
        for i, fx in enumerate(
            [
                response(302, location="https://untrusted.test/"),
                TimeoutError(),
                response(data=b"invalid"),
                response(data=b"x" * (fxthreads.MAX_BYTES + 1)),
                page(status("wrong")),
                page(hidden),
                page(status(type="tombstone")),
                page(status(provider="twitter")),
                page(
                    status(
                        text="",
                        media={"videos": [{"url": "https://untrusted.test/file.mp4"}]},
                    )
                ),
                page(status(author={"id": "23", "screen_name": "user|<!here>"})),
            ]
        ):
            self.http.getresponse.side_effect = [fx]
            self.send(POST, str(i))
            self.assertEqual(self.http.request.call_count, i + 1)
            self.assertEqual(self.meta.request.call_count, i + 1)
            msg = self.client.chat_update.call_args.kwargs
            self.assertIn("One & two", str(msg))
            self.assertNotIn("untrusted.test", str(msg))
            self.assertIn(
                "reading_embed", self.state.history.local("C")["recent"][0]["steps_ms"]
            )
        self.client.files_getUploadURLExternal.assert_not_called()

    def test_separate_cooldown_and_brief_cache_for_canonical_post(self):
        self.http.getresponse.side_effect = [
            response(429, location="45"),
            page(),
            page(status(text="Updated")),
        ]
        with patch("bleau.preview_http.time.monotonic", return_value=1) as now:
            self.send(POST)
            now.return_value = 45
            self.send(POST, "limited")
            self.assertEqual(self.meta.request.call_count, 2)
            self.http.request.assert_called_once()
            now.return_value = 46
            self.send(POST, "ready")
            now.return_value = 75
            self.send("https://threads.net/t/" + CODE + "?foo=private", "cached")
            self.assertEqual(self.http.request.call_count, 2)
            self.assertIn(f"Body {CODE}", str(self.client.chat_update.call_args))
            now.return_value = 76
            self.send(POST, "expired")
            self.assertEqual(self.http.request.call_count, 3)
            self.assertIn("Updated", str(self.client.chat_update.call_args))
            self.assertEqual(self.meta.request.call_count, 2)

    def test_share_resolved_before_fxembed_and_exclusions_block_both(self):
        self.settings["threads"]["users"] = ["blocked"]
        self.send(POST, "excluded", user="blocked")
        self.http.request.assert_not_called()
        self.meta.request.assert_not_called()
        self.meta.getresponse.return_value = response(
            302, location=POST + "?token=secret"
        )
        self.http.getresponse.return_value = page()
        self.send("https://threads.net/share/short/")
        self.meta.request.assert_called_once()
        self.assertEqual(self.meta.request.call_args.args, ("HEAD", "/share/short/"))
        self.assertEqual(
            self.http.request.call_args_list,
            [
                call(
                    "GET",
                    f"/2/threads/conversation/{CODE}?count=5",
                    headers=fxthreads.HEADERS,
                )
            ],
        )
        self.assertNotIn("/share/short/", str(self.client.chat_update.call_args))

    def test_deleting_progress_prevents_followup_and_fallback(self):
        for i, result in enumerate(
            [page(replies=[child("next", replies=4)]), response(500)]
        ):

            def delete():
                self.click(preview_messages.DELETE, event_id=f"delete{i}")
                return result

            self.http.getresponse.side_effect = delete
            self.send(POST, str(i))
            self.assertEqual(self.http.request.call_count, i + 1)
            self.meta.request.assert_not_called()
            self.client.chat_update.assert_not_called()
            self.assertFalse(self.state.expanding)

    def test_only_visible_posts_and_only_valid_meta_media_are_sent(self):
        parents = [status(f"p{n}", text="z" * 3000) for n in range(25)]
        parents[0]["media"] = {"videos": [{"url": VIDEO}]}
        media = {
            "videos": [{"url": "https://cdninstagram.com.evil.test/movie.mp4"}],
            "photos": [{"url": "https://evil.test/img.jpg"}, {"url": PHOTO}],
        }
        self.http.getresponse.return_value = page(status(media=media), parents)
        self.client.chat_postMessage.side_effect = [{"ts": str(i)} for i in range(5)]
        with patch("bleau.replies.fetch_video") as fetch:
            self.send(POST)
        fetch.assert_not_called()
        last = self.client.chat_postMessage.call_args_list[-2].kwargs
        self.assertIn("Shared post", str(last))
        self.assertIn("too long", last["text"])
        self.assertIn(PHOTO, str(last))
        self.assertNotIn("evil.test", str(last))
        self.assertIn(
            "unavailable", self.client.chat_postMessage.call_args.kwargs["text"]
        )
        self.assertEqual(self.client.chat_postMessage.call_count, 5)
        self.http.request.assert_called_once()
