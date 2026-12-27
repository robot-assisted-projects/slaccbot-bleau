import json
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

from slack_sdk.errors import SlackApiError
from slack_sdk.models.blocks import Block

from bleau import bluesky
from bleau.replies import HINT
from bleau.services import MediaFailure
from tests.test_bot import BotFixture, video_stream
from tests.test_streaming import local_worker
from workers import media

DID = "did:plc:" + "a" * 24
OTHER = "did:plc:" + "b" * 24
HANDLE = "writer.bsky.social"
LINK = f"https://bsky.app/profile/{HANDLE}/post/"
CANONICAL = f"https://bsky.app/profile/{DID}/post/"
PHOTO = f"https://cdn.bsky.app/img/feed_fullsize/plain/{DID}/bafkrei"
IMAGE = {
    "$type": "app.bsky.embed.images#view",
    "images": [{"fullsize": PHOTO, "alt": "Sunset over water"}],
}
VIDEO = {"$type": "app.bsky.embed.video#view", "cid": "bafkvideo"}
ITEM = {"type": "message", "channel": "C", "ts": "reply"}


def uri(key, did=DID):
    return f"at://{did}/app.bsky.feed.post/{key}"


def quote_view(*embeds):
    return {
        "$type": "app.bsky.embed.record#view",
        "record": {
            "$type": "app.bsky.embed.record#viewRecord",
            "uri": uri("source", OTHER),
            "author": {
                "did": OTHER,
                "handle": "speaker.test",
                "displayName": "A speaker",
            },
            "value": {
                "$type": "app.bsky.feed.post",
                "text": "Quoted words <!channel>",
                "createdAt": "2024-03-10T15:30:00Z",
            },
            "embeds": list(embeds),
        },
    }


def node(
    key, parent=None, *, did=DID, parent_did=DID, text=None, embed=None, replies=None
):
    record = {"text": f"Body {key}" if text is None else text}
    if parent:
        record["reply"] = {"parent": {"uri": uri(parent, parent_did)}}
    return {
        "$type": "app.bsky.feed.defs#threadViewPost",
        "post": {
            "uri": uri(key, did),
            "author": {"did": did, "handle": HANDLE if did == DID else "speaker.test"},
            "record": record,
            "embed": embed,
        },
        "replies": replies or [],
    }


class BlueskyTest(BotFixture):
    def setUp(self):
        super().setUp()
        self.connect = self.enterContext(patch("bleau.bluesky.HTTPSConnection"))
        self.http = self.connect.return_value
        self.response = MagicMock(status=200)
        self.response.__enter__.return_value = self.response
        self.http.getresponse.return_value = self.response
        self.sleep = self.enterContext(patch("bleau.replies.time.sleep"))

    def serve(self, thread):
        self.response.read.return_value = json.dumps({"thread": thread}).encode()

    def test_shared_middle_post_in_original_thread_with_photo_and_mp4(self):
        # A thread node in place of a hydrated record is not a valid quote.
        embed = {
            "$type": "app.bsky.embed.recordWithMedia#view",
            "media": IMAGE,
            "record": node("quoted", embed=VIDEO),
        }
        last = node("last", "middle")
        text = "Hello\n<!channel> <@U123> <https://evil.test|spoof>"
        thread = node(
            "middle",
            "first",
            text=text,
            embed=embed,
            replies=[node("stranger", "middle", did=OTHER, embed=VIDEO), last, last],
        )
        thread["parent"] = node("first", embed=VIDEO)
        self.serve(thread)

        def run(args, timeout, **kwargs):
            if args[0] == "ffprobe":
                return b'{"streams":[{"codec_type":"video","width":16,"height":9}]}'
            (Path(kwargs["env"]["TMPDIR"]) / "clip.mp4").write_bytes(b"clip")

        with (
            patch("workers.media.run", side_effect=run) as worker,
            local_worker(media.download),
        ):
            for _ in range(2):  # Retried Slack event and duplicate, embellished links.
                self.send(
                    f"<{LINK}middle?tracking=secret|Read> http://www.bsky.app/profile/WRITER.bsky.social/post/middle/#ref",
                    thread_ts="root",
                )
        self.connect.assert_called_once_with("public.api.bsky.app", timeout=8)
        method, path = self.http.request.call_args.args
        self.assertEqual(
            (method, urlsplit(path).path), ("GET", "/xrpc/app.bsky.feed.getPostThread")
        )
        self.assertEqual(
            parse_qs(urlsplit(path).query),
            {
                "uri": [uri("middle", HANDLE)],
                "depth": [str(bluesky.DEPTH)],
                "parentHeight": [str(bluesky.DEPTH)],
            },
        )
        self.response.read.assert_called_once_with(bluesky.MAX_BYTES + 1)
        self.http.close.assert_called_once()
        self.client.reactions_add.assert_not_called()
        self.client.chat_postMessage.assert_called_once()
        msg = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual((msg["channel"], msg["thread_ts"]), ("C", "root"))
        self.assertFalse(msg["unfurl_media"] or msg["unfurl_links"])
        self.assertIn("Unrolling the Bluesky thread", msg["text"])
        self.client.chat_update.assert_called_once()
        msg = self.client.chat_update.call_args.kwargs
        self.assertEqual((msg["channel"], msg["ts"]), ("C", "reply"))
        self.assertIn(f"@{HANDLE}", msg["text"])
        self.assertIn(HINT, msg["text"])
        self.assertNotIn("evil.test", msg["text"])
        blocks = msg["blocks"]
        self.assertEqual(
            [
                b["text"]["text"]
                for b in blocks
                if b["type"] == "section" and b["text"]["type"] == "plain_text"
            ],
            ["Body first", text, "Body last"],
        )
        self.assertEqual(
            next(b for b in blocks if b["type"] == "image"),
            {
                "type": "image",
                "image_url": PHOTO + "@jpeg",
                "alt_text": "Sunset over water",
            },
        )
        self.assertIn(CANONICAL + "first", str(blocks[1]))
        self.assertIn("2/3  ·  📌 Shared post", str(blocks))
        self.assertIn("Replying to", str(blocks))
        self.assertEqual(sum(b["type"] == "divider" for b in blocks), 2)
        self.assertEqual(worker.call_count, 2)
        download, probe = [c.args[0] for c in worker.call_args_list]
        self.assertEqual(download[-1], CANONICAL + "first")
        self.assertEqual(download[download.index("--use-extractors") + 1], "Bluesky")
        filters = download[download.index("--match-filters") + 1]
        self.assertIn('id = "first"', filters)
        self.assertIn(f'channel_id = "{DID}"', filters)
        self.assertEqual(download[download.index("--proxy") + 1], "http://proxy:8080")
        self.assertEqual(probe[0], "ffprobe")
        self.connection.send.assert_called_once_with(b"clip")
        self.client.files_completeUploadExternal.assert_called_once()
        share = self.client.files_completeUploadExternal.call_args.kwargs
        self.assertEqual((share["channel_id"], share["thread_ts"]), ("C", "root"))
        self.assertIn("Post 1/3", share["initial_comment"])
        self.assertIn(HINT, share["initial_comment"])
        self.assertTrue(self.state.lookup("C", "reply"))
        self.assertTrue(self.state.lookup(file="F1"))
        child, parent = self.state.history.local("C", "root")["recent"]
        self.assertEqual((child["feature"], child["sent_bytes"]), ("bluesky_video", 4))
        self.assertEqual(
            (parent["site"], parent["videos_uploaded"], parent["outcome"]),
            ("bsky.app", 1, "success"),
        )
        dump = " ".join(self.state.db.iterdump())
        for value in (
            DID,
            HANDLE,
            "secret",
            "Body first",
            "https://",
            "bafkvideo",
            "<!channel>",
        ):
            self.assertNotIn(value, dump)

    def test_cross_author_context_same_record_key_and_returning_author(self):
        first = node(
            "first", replies=[node("second", "first"), node("side", "first", did=OTHER)]
        )
        middle = node("same", "first", did=OTHER, text="Response", embed=VIDEO)
        middle["parent"] = first
        shared = node(
            "same",
            "same",
            parent_did=OTHER,
            text="Return",
            replies=[node("last", "same"), node("side2", "same", did=OTHER)],
        )
        shared["parent"] = middle
        avatar = f"https://cdn.bsky.app/img/avatar/plain/{OTHER}/bafkavatar"
        middle["post"]["author"].update(displayName="Speaker <!channel>", avatar=avatar)
        middle["post"]["record"]["createdAt"] = "2026-12-25T15:59:36.125-06:00"
        first["post"]["author"]["avatar"] = avatar
        shared["post"]["author"]["avatar"] = "https://evil.test/avatar.jpg"
        shared["post"]["record"]["createdAt"] = "<!here>"
        self.serve(shared)
        with patch(
            "bleau.replies.fetch_video", return_value=video_stream(b"other")
        ) as fetch:
            self.send(LINK + "same", thread_ts="thread")
        self.connect.assert_called_once()
        msg = self.client.chat_update.call_args.kwargs
        blocks = msg["blocks"]
        self.assertIn("Bluesky conversation · 5 posts · 2 participants", msg["text"])
        self.assertEqual(
            [b["text"]["text"] for b in blocks if b["type"] == "section"],
            ["Body first", "Body second", "Response", "Return", "Body last"],
        )
        self.assertEqual(str(blocks).count("Shared post"), 1)
        self.assertIn("4/5  ·  📌 Shared post", str(blocks))
        self.assertIn("Post 1", str(blocks))
        self.assertIn(
            "Replying to <" + CANONICAL.replace(DID, OTHER) + "same|@speaker.test>",
            str(blocks),
        )
        self.assertEqual(str(blocks).count(avatar), 1)
        self.assertIn("<!date^1798235976^", str(blocks))
        self.assertNotIn("<!here>", str(blocks))
        self.assertNotIn("evil.test", str(blocks))
        self.assertNotIn("<!channel>", msg["text"])
        self.assertIn(
            {"type": "plain_text", "text": "Speaker <!channel>"},
            next(b["elements"] for b in blocks if avatar in str(b)),
        )
        for b in Block.parse_all(blocks):
            b.validate_json()
        fetch.assert_called_once_with(CANONICAL.replace(DID, OTHER) + "same")
        self.assertIn(
            "Post 3/5 by @speaker.test",
            self.client.files_completeUploadExternal.call_args.kwargs[
                "initial_comment"
            ],
        )

    def test_only_one_small_context_read_at_nearest_author_change(self):
        first = node("first")
        first["post"]["replyCount"] = 7
        middle = node("second", "first", did=OTHER)
        middle["post"]["replyCount"] = 3
        middle["parent"] = first
        shared = node("third", "second", parent_did=OTHER)
        shared["parent"] = middle
        extra = node(
            "second",
            "first",
            did=OTHER,
            replies=[
                node("continued", "second", did=OTHER, parent_did=OTHER),
                node("unrelated", "second", did=OTHER),
                node("side", "second", parent_did=OTHER),
            ],
        )
        self.response.read.side_effect = [
            json.dumps({"thread": n}).encode() for n in (shared, extra)
        ]
        self.send(LINK + "third")
        self.assertEqual(self.http.request.call_count, 2)
        self.assertEqual(
            parse_qs(urlsplit(self.http.request.call_args.args[1]).query),
            {
                "uri": [uri("second", OTHER)],
                "parentHeight": ["0"],
                "depth": [str(bluesky.CONTEXT_DEPTH)],
            },
        )
        self.assertLess(self.response.read.call_args.args[0], bluesky.MAX_BYTES)
        msg = self.client.chat_update.call_args.kwargs
        self.assertEqual(
            [b["text"]["text"] for b in msg["blocks"] if b["type"] == "section"],
            ["Body first", "Body second", "Body continued", "Body third"],
        )

    def test_optional_context_failure_or_wrong_post_keeps_original_path(self):
        parent = node("original", did=OTHER)
        parent["post"]["replyCount"] = 2
        shared = node("reply", "original", parent_did=OTHER)
        shared["parent"] = parent
        extra = node(
            "wrong",
            did=OTHER,
            replies=[node("foreign", "original", did=OTHER, parent_did=OTHER)],
        )
        for failure in [
            json.dumps({"thread": extra}).encode(),
            TimeoutError(),
            b"invalid",
        ]:
            self.response.read.side_effect = [
                json.dumps({"thread": shared}).encode(),
                failure,
            ]
            thread = bluesky.read(LINK + "reply")
            self.assertEqual([p.key for p in thread.posts], ["original", "reply"])
        self.response.read.side_effect = None
        parent["post"]["replyCount"] = 1
        self.serve(shared)
        self.http.request.reset_mock()
        self.assertEqual(len(bluesky.read(LINK + "reply").posts), 2)
        self.http.request.assert_called_once()

    def test_hidden_ancestors_and_cycles_stop_without_following_record_urls(self):
        parent = node("parent", "shared", did=OTHER)
        shared = node("shared", "parent", parent_did=OTHER)
        parent["parent"] = shared.copy()
        shared["parent"] = parent
        self.serve(shared)
        self.assertEqual(
            [p.key for p in bluesky.read(LINK + "shared").posts], ["parent", "shared"]
        )
        parent["post"]["labels"] = [{"val": "!hide"}]
        parent["post"]["replyCount"] = 32
        self.serve(shared)
        self.send(LINK + "shared")
        self.assertEqual(self.http.request.call_count, 2)
        msg = self.client.chat_update.call_args.kwargs
        self.assertNotIn("Body parent", str(msg))
        self.assertIn("earlier posts were unavailable", msg["text"])

    def test_only_post_urls_and_respect_exclusions_before_lookup(self):
        self.send(
            " ".join(
                [
                    "https://bsky.app/profile/writer.bsky.social",
                    "https://bsky.app.evil.test/profile/writer.bsky.social/post/one",
                    "https://evil.bsky.app/profile/writer.bsky.social/post/one",
                    "https://bsky.app/profile/a..b/post/one",
                    LINK + "../x",
                    LINK + "one%2Ftwo",
                    LINK + "one/other",
                    LINK + "one%0a",
                    "https://bsky.app/profile/did:web:localhost/post/one",
                ]
            )
        )
        self.settings["bluesky"]["users"] = ["user"]
        self.send(LINK + "one", "excluded")
        self.settings["bluesky"]["channels"] = ["C"]
        self.send(LINK + "one", "channel", user="someone")
        self.connect.assert_not_called()
        self.client.chat_postMessage.assert_not_called()
        self.assertEqual(
            self.state.history.local("C")["by_feature"]["bluesky"]["skipped"], 2
        )

    def test_encoded_did_private_channel_media_only_and_bad_images(self):
        image = IMAGE | {
            "images": [
                {"fullsize": PHOTO + "@jpeg", "alt": "x" * 1200},
                {"fullsize": "https://cdn.bsky.app.evil.test/img/test.jpg"},
                {"fullsize": PHOTO.replace(DID, OTHER)},
                {"thumb": PHOTO.replace("feed_fullsize", "feed_thumbnail") + "@webp"},
            ]
        }
        self.serve(node("one", text="", embed=image))
        self.send(
            CANONICAL.replace("did:plc:", "did%3Aplc%3A") + "one", channel_type="group"
        )
        progress, notice = [
            c.kwargs for c in self.client.chat_postMessage.call_args_list
        ]
        self.assertEqual(progress["thread_ts"], "parent")
        msg = self.client.chat_update.call_args.kwargs
        images = [b for b in msg["blocks"] if b["type"] == "image"]
        self.assertEqual(len(images), 2)
        self.assertEqual(len(images[0]["alt_text"]), 1000)
        self.assertIn("thumbnail", images[1]["image_url"])
        self.assertTrue(images[1]["image_url"].endswith("@jpeg"))
        self.assertIn("unavailable", notice["text"])
        self.assertFalse(self.state.history.workspace(["C"])["groups"])

    def test_only_connected_author_replies_and_stop_at_branches(self):
        thread = node(
            "one",
            "unrelated",
            replies=[
                node(
                    "two",
                    "one",
                    replies=[node("branch1", "two"), node("branch2", "two")],
                ),
                node("unrelated", "elsewhere"),
                node(
                    "unconnected",
                    "one",
                    did=OTHER,
                    replies=[node("three", "unconnected")],
                ),
                {"$type": "app.bsky.feed.defs#blockedPost"},
                None,
            ],
        )
        thread["parent"] = node("mismatched")
        self.serve(thread)
        self.send(LINK + "one")
        msg = str(self.client.chat_update.call_args)
        self.assertIn("Body one", msg)
        self.assertIn("Body two", msg)
        self.assertIn("branches", msg)
        for value in ("unrelated", "mismatched", "three", "branch1", "branch2"):
            self.assertNotIn(value, msg)

    def test_unavailable_private_malformed_wrong_author_or_oversized(self):
        self.client.chat_postMessage.side_effect = [
            {"ts": "reply"},
            *({"ts": str(i)} for i in range(10)),
        ]
        hidden = node("one")
        hidden["post"]["author"]["labels"] = [{"val": "!no-unauthenticated"}]
        for i, item in enumerate(
            [
                {"$type": "app.bsky.feed.defs#notFoundPost"},
                hidden,
                node("wrong"),
                {"post": None},
                None,
                [],
                node("one", did=OTHER),
            ]
        ):
            self.serve(item)
            self.send(CANONICAL + "one", str(i))
        self.response.read.return_value = b"!" * (bluesky.MAX_BYTES + 1)
        self.send(LINK + "one", "large")
        self.response.read.return_value = b"{bad"
        self.send(LINK + "one", "invalid")
        self.response.status = 302
        self.send(LINK + "one", "redirect")
        self.http.getresponse.side_effect = TimeoutError("secret")
        self.send(LINK + "one", "timeout")
        self.assertEqual(self.client.chat_postMessage.call_count, 11)
        self.assertEqual(self.client.chat_update.call_count, 11)
        for c in self.client.chat_update.call_args_list:
            self.assertIn("Open on Bluesky", c.kwargs["text"])
            self.assertIn("Retry thread", str(c.kwargs["blocks"]))
        self.assertEqual(
            self.state.history.local("C")["recent"][0]["reason"], "thread_unavailable"
        )
        self.assertTrue(self.state.lookup("C", "reply"))
        self.client.files_getUploadURLExternal.assert_not_called()

    def test_record_with_media_keeps_own_photo_and_downloads_quoted_video(self):
        embed = {
            "$type": "app.bsky.embed.recordWithMedia#view",
            "media": IMAGE,
            "record": quote_view(VIDEO | {"playlist": "https://evil.test/list"}),
        }
        self.serve(node("shared", embed=embed))
        with patch(
            "bleau.replies.fetch_video", return_value=video_stream(b"movie")
        ) as fetch:
            self.send(LINK + "shared", thread_ts="root")
        self.http.request.assert_called_once()
        quoted_url = f"https://bsky.app/profile/{OTHER}/post/source"
        fetch.assert_called_once_with(quoted_url)
        msg = self.client.chat_update.call_args.kwargs
        blocks = msg["blocks"]
        image = next(i for i, b in enumerate(blocks) if b["type"] == "image")
        header = next(i for i, b in enumerate(blocks) if "↳ Quoted post" in str(b))
        self.assertLess(image, header)
        for value in ("A speaker", quoted_url, "@speaker.test", "<!date^"):
            self.assertIn(value, str(blocks[header]))
        self.assertIn("Quoted words <!channel>", str(blocks[header + 1]))
        self.assertEqual(blocks[header + 1]["type"], "rich_text")
        self.assertNotIn("evil.test", str(msg))
        self.assertNotIn("participants", msg["text"])
        upload = self.client.files_completeUploadExternal.call_args.kwargs
        self.assertEqual(upload["thread_ts"], "root")
        self.assertIn(
            quoted_url + "|Quoted post by @speaker.test", upload["initial_comment"]
        )
        for block in Block.parse_all(blocks):
            block.to_dict()

    def test_quote_only_post_uses_quoted_author_for_photo_checks(self):
        photo = PHOTO.replace(DID, OTHER)
        embed = quote_view(
            {
                "$type": "app.bsky.embed.recordWithMedia#view",
                "media": IMAGE | {"images": [{"fullsize": photo}, {"fullsize": PHOTO}]},
                "record": quote_view(VIDEO),
            }
        )
        self.serve(node("one", text="", embed=embed))
        self.send(LINK + "one")
        blocks = self.client.chat_update.call_args.kwargs["blocks"]
        self.assertEqual(str(blocks).count("↳ Quoted post"), 1)
        self.assertIn(photo + "@jpeg", str(blocks))
        self.assertNotIn(PHOTO, str(blocks))
        self.client.files_getUploadURLExternal.assert_not_called()

    def test_hidden_blocked_and_detached_quote_content_is_omitted(self):
        embed = quote_view(VIDEO)
        record = embed["record"]
        for i, changes in enumerate(
            (
                {"$type": "app.bsky.embed.record#viewBlocked"},
                {"$type": "app.bsky.embed.record#viewDetached"},
                {"$type": "app.bsky.embed.record#viewNotFound"},
                {"labels": [{"val": "!hide"}]},
                {
                    "author": record["author"]
                    | {"labels": [{"val": "!no-unauthenticated"}]}
                },
                {"uri": uri("source", DID)},
            )
        ):
            self.serve(node("one", embed=embed | {"record": record | changes}))
            self.send(LINK + "one", str(i))
            result = str(self.client.chat_update.call_args)
            self.assertIn("Body one", result)
            self.assertIn("Quoted post unavailable", result)
            self.assertNotIn("Quoted words", result)
            self.assertNotIn("speaker.test", result)
        self.client.files_getUploadURLExternal.assert_not_called()

    def test_malformed_quote_and_external_card_do_not_trigger_download(self):
        self.serve(
            node(
                "one",
                embed={
                    "$type": "app.bsky.embed.record#view",
                    "record": node("quote", embed=VIDEO),
                },
                replies=[
                    node(
                        "two",
                        "one",
                        embed={
                            "$type": "app.bsky.embed.external#view",
                            "external": {"uri": "https://youtu.be/123"},
                        },
                    ),
                ],
            )
        )
        with patch("bleau.replies.fetch_video") as fetch:
            self.send(LINK + "one")
        fetch.assert_not_called()
        self.assertNotIn("quote", str(self.client.chat_update.call_args))
        self.assertNotIn("youtu.be", str(self.client.chat_update.call_args))

    def test_image_rejected_duplicate_clip_failed_video_and_later_success(self):
        final = node(
            "four",
            "three",
            text="",
            embed={
                "$type": "app.bsky.embed.recordWithMedia#view",
                "media": VIDEO | {"cid": "bafkother"},
            },
        )
        second = node(
            "two",
            "one",
            embed=VIDEO,
            replies=[node("three", "two", embed=VIDEO, replies=[final])],
        )
        self.serve(node("one", embed=IMAGE, replies=[second]))
        self.client.chat_update.side_effect = [
            SlackApiError("bad", {"error": "invalid_blocks"}),
            {"ts": "reply"},
        ]
        self.client.chat_postMessage.side_effect = [{"ts": "reply"}, {"ts": "notice"}]
        with patch(
            "bleau.replies.fetch_video",
            side_effect=[MediaFailure("too_large"), video_stream(b"last")],
        ) as fetch:
            self.send(LINK + "one")
        self.assertEqual(
            [c.args[0] for c in fetch.call_args_list],
            [CANONICAL + "two", CANONICAL + "four"],
        )
        self.connection.send.assert_called_once_with(b"last")
        _, fallback = self.client.chat_update.call_args_list
        notice = self.client.chat_postMessage.call_args
        self.assertIn("Body one", str(fallback))
        self.assertIn(PHOTO + "@jpeg|Open photo", str(fallback))
        self.assertFalse(any(b["type"] == "image" for b in fallback.kwargs["blocks"]))
        self.assertIn("photos", notice.kwargs["text"])
        self.assertIn("1 of 2 Bluesky videos", notice.kwargs["text"])
        self.assertEqual(
            self.state.history.local("C")["recent"][-1]["reason"], "partial_media"
        )

    def test_media_queue_full_or_source_deleted(self):
        self.serve(node("one", embed=VIDEO))
        self.bot.media = Mock()
        self.bot.media.submit.return_value = False
        self.send(LINK + "one")
        self.assertIn(
            "queue is full", self.client.chat_postMessage.call_args.kwargs["text"]
        )
        self.bot.media.submit.return_value = True
        self.send(LINK + "one", "queued")
        self.send(
            "",
            "delete",
            type="reaction_added",
            item=ITEM,
            reaction="x",
            item_user="BOT",
        )
        fn, *args = self.bot.media.submit.call_args.args
        with patch("bleau.replies.fetch_video") as fetch:
            fn(*args)
        fetch.assert_not_called()
        self.assertEqual(
            self.state.history.local("C")["recent"][0]["reason"], "source_deleted"
        )

    def test_later_page_failure_keeps_clips_from_delivered_posts(self):
        thread = node("five", embed=VIDEO | {"cid": "bafksecond"}, parent=4)
        for i in range(4, 0, -1):
            thread = node(
                i,
                i - 1,
                text="x" * 3000,
                replies=[thread],
                embed=VIDEO if i == 1 else None,
            )
        self.serve(thread)
        self.client.chat_postMessage.side_effect = [
            {"ts": "first"},
            TimeoutError("private"),
            {"ts": "notice"},
        ]
        with patch(
            "bleau.replies.fetch_video", return_value=video_stream(b"first")
        ) as fetch:
            self.send(LINK + "1")
        fetch.assert_called_once_with(CANONICAL + "1")
        self.assertIn(
            "rest of this Bluesky thread",
            self.client.chat_postMessage.call_args.kwargs["text"],
        )
        self.assertEqual(
            self.state.history.local("C")["recent"][-1]["reason"], "partial_thread"
        )

    def test_long_thread_keeps_linked_post_and_queues_only_visible_clips(self):
        thread = node(1, embed=VIDEO)
        for i in range(2, 51):
            current = node(
                i,
                i - 1,
                embed=IMAGE
                | {"images": [{"fullsize": f"{PHOTO}{j}"} for j in range(4)]},
            )
            current["parent"] = thread
            thread = current
        self.serve(thread)
        self.client.chat_postMessage.side_effect = [{"ts": str(i)} for i in range(4)]
        with patch("bleau.replies.fetch_video") as fetch:
            self.send(LINK + "50")
        fetch.assert_not_called()
        pages = [
            self.client.chat_update.call_args,
            *self.client.chat_postMessage.call_args_list[1:],
        ]
        self.assertEqual(len(pages), 4)
        self.assertIn("50/50  ·  📌 Shared post", str(pages[-1]))
        self.assertIn("Body 50", str(pages[-1]))
        self.assertIn("too long", pages[-1].kwargs["text"])
        self.assertEqual(self.sleep.call_count, 3)
        for i, page in enumerate(pages):
            self.assertTrue(self.state.lookup("C", str(i)))
            self.assertIn(HINT, page.kwargs["text"])
            blocks = page.kwargs["blocks"]
            self.assertLessEqual(len(blocks), 50)
            for block in blocks:
                Block.parse(block).validate_json()

    @patch("workers.media.run")
    def test_worker_rejects_noncanonical_sources_and_arbitrary_playlists(self, run):
        for raw in [
            LINK + "one",
            CANONICAL + "one?x=1",
            CANONICAL + "one/other",
            CANONICAL.replace("bsky.app", "bsky.app.evil.test") + "one",
            "https://video.bsky.app/watch/test/playlist.m3u8",
            "https://bsky.app/profile/did:web:localhost/post/one",
        ]:
            self.assertIsNone(media.download({"url": raw}, Path("/tmp")))
        run.assert_not_called()
