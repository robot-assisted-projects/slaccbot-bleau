"""Shared Slack lifecycle and upstream limits for Bluesky and Threads."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock, patch

from slack_sdk.errors import SlackApiError

from bleau import preview_messages, threads_preview
from bleau.preview_http import PublicReads, RateLimited
from bleau.services import MediaFailure
from tests.test_bluesky import LINK, OTHER, VIDEO, node
from tests.test_bot import BotFixture
from tests.test_threads_preview import EMBED, POST, response


class PreviewDeliveryTest(BotFixture):
    def setUp(self):
        super().setUp()
        self.bsky = self.enterContext(
            patch("bleau.bluesky.HTTPSConnection")
        ).return_value
        self.bsky.getresponse.return_value = response(
            data=json.dumps({"thread": node("one")}).encode()
        )
        self.threads = self.enterContext(
            patch("bleau.threads_preview.HTTPSConnection")
        ).return_value
        self.threads.getresponse.return_value = response()

    def retry(self, event, target, **kwargs):
        self.click(
            preview_messages.RETRY,
            event_id=event,
            actions=[
                {"type": "button", "action_id": preview_messages.RETRY, "value": target}
            ],
            **kwargs,
        )

    def test_loading_can_be_cancelled_before_read(self):
        self.bot.previews = Mock()
        self.send(POST, thread_ts="original")
        progress = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("Unrolling", progress["text"])
        self.assertIn("Delete", str(progress["blocks"]))
        self.assertEqual(progress["thread_ts"], "original")
        self.retry("early", EMBED)
        self.bot.previews.submit.assert_called_once()
        self.click(preview_messages.DELETE)
        work, *args = self.bot.previews.submit.call_args.args
        work(*args)
        self.client.chat_delete.assert_called_once_with(channel="C", ts="reply")
        self.threads.request.assert_not_called()
        self.client.chat_update.assert_not_called()
        self.assertFalse(self.state.expanding)
        self.assertIsNone(self.state.claim_preview("C", "reply", EMBED))

    def test_deleted_during_read_or_first_page_never_queues_media(self):
        self.bot.media = Mock()

        def deleted():
            self.click(preview_messages.DELETE)
            item = node("one", "earlier", parent_did=OTHER, embed=VIDEO)
            item["parent"] = node("earlier", did=OTHER)
            item["parent"]["post"]["replyCount"] = 2
            return response(data=json.dumps({"thread": item}).encode())

        self.bsky.getresponse.side_effect = deleted
        self.send(LINK + "one")
        self.client.chat_update.assert_not_called()
        self.assertFalse(self.state.expanding)
        self.bsky.request.assert_called_once()
        self.bsky.getresponse.side_effect = None
        self.bsky.getresponse.return_value = response(
            data=json.dumps({"thread": node("one", embed=VIDEO)}).encode()
        )

        def delete_during_update(**kwargs):
            self.click(preview_messages.DELETE, event_id="again")

        self.client.chat_update.side_effect = delete_during_update
        self.send(LINK + "one", "another")
        self.bot.media.submit.assert_not_called()
        self.assertIsNone(self.state.lookup("C", "reply"))
        self.assertFalse(self.state.expanding)
        self.assertEqual(
            self.state.history.local("C")["recent"][0]["reason"], "source_deleted"
        )

    def test_preview_queue_full_retries_only_exact_recorded_target(self):
        self.bot.previews = Mock()
        self.bot.previews.submit.return_value = False
        self.send(LINK + "one?query=secret", thread_ts="root")
        self.bsky.request.assert_not_called()
        failed = self.client.chat_update.call_args.kwargs
        self.assertIn("queue is full", failed["text"])
        self.assertEqual(failed["ts"], "reply")
        button = failed["blocks"][-1]["elements"][0]
        self.assertEqual(button["action_id"], preview_messages.RETRY)
        self.assertEqual(button["value"], LINK + "one")
        self.assertNotIn("secret", str(failed))
        self.assertNotIn("bsky.social", " ".join(self.state.db.iterdump()))
        self.bot.previews.submit.return_value = True
        self.retry("spoof", LINK + "two")
        self.retry("other", EMBED)
        self.retry("team", LINK + "one", team={"id": "other"})
        self.settings["bluesky"]["users"] = ["member"]
        self.retry("excluded", LINK + "one")
        self.settings["bluesky"]["users"] = []
        self.bot.previews.submit.assert_called_once()
        self.retry("ok", LINK + "one")
        self.retry("racing", LINK + "one")
        self.assertEqual(self.bot.previews.submit.call_count, 2)
        work, *args = self.bot.previews.submit.call_args.args
        work(*args)
        self.retry("late", LINK + "one")
        self.assertEqual(self.bot.previews.submit.call_count, 2)
        self.bsky.request.assert_called_once()
        self.client.chat_postMessage.assert_called_once()
        self.assertIn("Body one", str(self.client.chat_update.call_args))
        self.assertEqual(
            self.state.history.local("C", "root")["recent"][0]["outcome"], "success"
        )
        self.assertFalse(self.state.expanding)

    def test_share_retries_only_the_resolved_embed_and_never_records_token(self):
        self.threads.getresponse.side_effect = [
            response(301, location=POST + "?tracking=secret"),
            TimeoutError(),
            response(),
        ]
        self.send("https://threads.net/share/token/")
        failed = self.client.chat_update.call_args.kwargs
        self.assertNotIn("token", str(failed))
        self.assertIn("Retry preview", str(failed))
        self.assertNotIn("Ab_c-42", " ".join(self.state.db.iterdump()))
        self.retry("attempt", EMBED)
        self.retry("stale", EMBED)
        self.assertEqual(
            [c.args[0] for c in self.threads.request.call_args_list],
            ["HEAD", "GET", "GET"],
        )
        self.assertIn("One & two", str(self.client.chat_update.call_args))
        self.assertEqual(
            [c.kwargs["ts"] for c in self.client.chat_update.call_args_list],
            ["reply"] * 3,
        )
        self.assertFalse(self.state.expanding)

    def test_slack_rejection_replaces_progress_and_missing_reply_stays_deleted(self):
        self.client.chat_update.side_effect = [
            SlackApiError("bad", {"error": "invalid_blocks"}),
            {"ts": "reply"},
            SlackApiError("gone", {"error": "message_not_found"}),
        ]
        self.send(POST)
        self.assertIn("Retry preview", str(self.client.chat_update.call_args))
        self.retry("retry", EMBED)
        self.client.chat_postMessage.assert_called_once()
        self.assertIsNone(self.state.lookup("C", "reply"))
        self.assertFalse(self.state.expanding)

    def test_backoff_applies_to_share_and_embed_but_not_bluesky(self):
        self.threads.getresponse.side_effect = [
            response(429, location="45"),
            response(),
        ]
        self.client.chat_postMessage.side_effect = [
            {"ts": "reply"},
            {"ts": "share"},
            {"ts": "other"},
        ]
        with patch("bleau.preview_http.time.monotonic", return_value=10) as clock:
            self.send(POST)
            self.assertEqual(
                self.state.history.local("C")["recent"][0]["reason"], "rate_limited"
            )
            self.send("https://threads.net/share/token/", "share")
            warning = self.client.chat_postMessage.call_args.kwargs["text"]
            self.assertIn("rate limit", warning)
            self.assertIn("direct post link", warning)
            self.assertNotIn("token", warning)
            self.send(LINK + "one", "bsky")
            self.bsky.request.assert_called_once()
            clock.return_value = 54
            self.retry("too_early", EMBED)
            self.threads.request.assert_called_once()
            clock.return_value = 56
            self.retry("now", EMBED)
        self.assertEqual(self.threads.request.call_count, 2)
        self.assertIn("One & two", str(self.client.chat_update.call_args))

    def test_secondary_bluesky_429_preserves_page_but_stops_extractor_requests(self):
        shared = node("one", "original", parent_did=OTHER, embed=VIDEO)
        shared["parent"] = node("original", did=OTHER)
        shared["parent"]["post"]["replyCount"] = 3
        self.bsky.getresponse.side_effect = [
            response(data=json.dumps({"thread": shared}).encode()),
            response(429, location="120"),
        ]
        with patch("bleau.replies.fetch_video") as fetch:
            self.send(LINK + "one")
        self.assertIn("Body one", str(self.client.chat_update.call_args))
        self.assertIn("Body original", str(self.client.chat_update.call_args))
        fetch.assert_not_called()
        self.assertIn(
            "rate limiting", self.client.chat_postMessage.call_args.kwargs["text"]
        )
        self.assertEqual(self.bsky.request.call_count, 2)

    def test_cdn_limit_stops_remaining_downloads_without_suppressing_previews(self):
        self.threads.getresponse.return_value = response(
            data=b"""
        <div class="SoloMediaContainer">
        <video src="https://cdninstagram.com/a.mp4"></video>
        <video src="https://cdninstagram.com/b.mp4"></video>
        </div>"""
        )
        with patch(
            "bleau.replies.fetch_video", side_effect=MediaFailure("rate_limited")
        ) as fetch:
            self.send(POST)
            self.send("https://threads.com/t/second", "second")
        fetch.assert_called_once()
        self.assertEqual(self.client.chat_update.call_count, 2)
        self.assertIn(
            "rate limiting", self.client.chat_postMessage.call_args.kwargs["text"]
        )

    def test_http_date_and_default_cooldown(self):
        for value, delay in [("Thu, 01 Jan 1970 00:03:00 GMT", 80), ("invalid", 60)]:
            reads = PublicReads()
            self.threads.getresponse.return_value = response(429, location=value)
            with (
                patch("bleau.preview_http.time.time", return_value=100),
                patch("bleau.preview_http.time.monotonic", return_value=5),
            ):
                with self.assertRaises(RateLimited):
                    threads_preview.read_post(EMBED, requests=reads)
                self.assertEqual(reads.until, 5 + delay)

    def test_simultaneous_requests_share_one_read_without_retaining_the_result(self):
        reads = PublicReads()
        started = Event()
        finish = Event()

        def read():
            started.set()
            finish.wait(timeout=3)
            return response()

        self.threads.getresponse.side_effect = read
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(threads_preview.read_post, EMBED, requests=reads)
            self.assertTrue(started.wait(timeout=3))
            pending = next(iter(reads.pending.values()))
            wait = pending.result

            def joined():
                finish.set()
                return wait()

            with patch.object(pending, "result", side_effect=joined):
                second = threads_preview.read_post(EMBED, requests=reads)
            self.assertEqual(first.result(timeout=3), second)
        self.threads.request.assert_called_once()
        self.assertEqual(reads.pending, {})
