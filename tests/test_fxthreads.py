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
        self.http.getresponse.return_value = page(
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
        with patch(
            "bleau.replies.fetch_video", return_value=video_stream(b"clip")
        ) as fetch:
            self.send(
                POST + "?tracking=private https://threads.net/t/" + CODE,
                thread_ts="root",
            )
        self.fxthreads.assert_called_once_with("api.fxembed.com", timeout=10)
        self.http.request.assert_called_once_with(
            "GET", f"/2/threads/conversation/{CODE}?count=5", headers=fxthreads.HEADERS
        )
        self.http.getresponse.return_value.read.assert_called_once_with(
            fxthreads.MAX_BYTES + 1
        )
        self.http.close.assert_called_once()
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

    def test_at_most_two_requests_even_with_more_self_replies(self):
        self.http.getresponse.side_effect = [
            page(replies=[child("next", replies=2)]),
            page(
                status("next", quote=status("expanded", "31")),
                [status()],
                [child("last", "next", replies=5), child("cycle", "wrong")],
            ),
        ]
        self.send(POST)
        self.assertEqual(
            [c.args[1] for c in self.http.request.call_args_list],
            [
                f"/2/threads/conversation/{CODE}?count=5",
                "/2/threads/conversation/next?count=5",
            ],
        )
        self.meta.request.assert_not_called()
        result = self.client.chat_update.call_args.kwargs
        self.assertEqual(bodies(result), [f"Body {CODE}", "Body next", "Body last"])
        self.assertIn("Body expanded", str(result["blocks"]))
        self.assertIn("More replies", result["text"])

    def test_second_lookup_fills_in_only_connected_self_replies(self):
        earlier = status("first", "31")
        self.http.getresponse.side_effect = [
            page(parents=[earlier], replies=[child("next", replies=3)]),
            page(
                status("next", replying_to={"status": "middle"}),
                [earlier, status(), status("middle", replying_to={"status": CODE})],
                [child("last", "next"), child("middle", "next")],
            ),
        ]
        self.send(POST)
        result = self.client.chat_update.call_args.kwargs
        self.assertEqual(
            bodies(result),
            [f"Body {code}" for code in ("first", CODE, "middle", "next", "last")],
        )
        self.assertIn("2/5  ·  📌 Shared post", str(result["blocks"]))
        self.assertEqual(self.http.request.call_count, 2)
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
                ]
                thread = fxthreads.Reader().read(EMBED, lambda: True)
                expected = [CODE, "a", "b", "end"] if accepted else [CODE, "end"]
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
        self.assertEqual(self.http.request.call_count, 12)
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
                response(500),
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
