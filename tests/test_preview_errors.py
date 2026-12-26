"""Failure messages for the three conversation listeners in their original threads."""

import json
from unittest.mock import Mock, patch

from slack_sdk.errors import SlackApiError
from slack_sdk.models.blocks import Block

from bleau import preview_messages, twitter_messages
from bleau.services import MediaFailure
from tests.test_bluesky import LINK, OTHER, VIDEO, node
from tests.test_bot import BotFixture, video_stream
from tests.test_fxthreads import child, page
from tests.test_threads_preview import EMBED, POST, response
from tests.test_twitter_thread import LINK as TWITTER
from tests.test_twitter_thread import response as twitter_page
from tests.test_twitter_thread import tweet

BLUESKY = LINK + "shared"
SECRET = "https://secret.example/token?credential=hidden <!channel>"


def bluesky_page(item):
    return response(data=json.dumps({"thread": item}).encode())


class PreviewErrorsTest(BotFixture):
    def setUp(self):
        super().setUp()
        self.twitter = self.enterContext(
            patch("bleau.fxtwitter.HTTPSConnection")
        ).return_value
        self.bsky = self.enterContext(
            patch("bleau.bluesky.HTTPSConnection")
        ).return_value
        self.fxthreads.side_effect = None
        self.fx = self.fxthreads.return_value
        self.meta = self.enterContext(
            patch("bleau.threads_preview.HTTPSConnection")
        ).return_value
        self.enterContext(patch("bleau.replies.time.sleep"))

    def check_update(self, *phrases):
        update = self.client.chat_update.call_args.kwargs
        self.assertEqual((update["channel"], update["ts"]), ("C", "reply"))
        for phrase in phrases:
            self.assertIn(phrase, update["text"])
            self.assertIn(phrase, str(update["blocks"]))
        for block in Block.parse_all(update["blocks"]):
            block.validate_json()
        self.assertNotIn("secret.example", str(self.client.mock_calls))
        self.assertNotIn("secret.example", " ".join(self.state.db.iterdump()))
        return update

    def test_lookup_failures_identify_the_service_and_helpful_next_step(self):
        for i, (failure, explanation, guidance) in enumerate(
            (
                (TimeoutError(SECRET), "timed out", "Retrying later"),
                (ConnectionError(SECRET), "couldn’t be reached", "Retrying later"),
                (response(403), "denied public access", "unless access changes"),
                (response(404), "couldn’t find", "Check the link"),
                (response(503), "service error", "Retrying later"),
                (response(302, location=SECRET), "redirect", "direct public post link"),
                (response(data=SECRET.encode()), "couldn’t read", "again later"),
            )
        ):
            with self.subTest(explanation=explanation):
                self.bsky.getresponse.side_effect = [failure]
                self.send(BLUESKY, f"bsky-{i}")
                self.check_update("Bluesky", explanation, guidance)
                self.twitter.getresponse.side_effect = [failure]
                self.send(TWITTER, f"twitter-{i}")
                self.check_update("FxTwitter", explanation, guidance)
        self.assertEqual(self.bsky.request.call_count, 7)
        self.assertEqual(self.twitter.request.call_count, 7)

    def test_twitter_cooldown_prevents_new_reads_until_retry_after(self):
        self.twitter.getresponse.side_effect = [
            response(429, location="45"),
            twitter_page(tweet(102)),
        ]
        with patch("bleau.preview_http.time.monotonic", return_value=5) as clock:
            self.send(TWITTER)
            self.check_update("FxTwitter", "rate limit", "before retrying")
            clock.return_value = 49
            self.click(twitter_messages.RETRY_THREAD)
            self.twitter.request.assert_called_once()
            self.check_update("rate limit")
            clock.return_value = 50
            self.click(twitter_messages.RETRY_THREAD, event_id="later")
            self.assertEqual(self.twitter.request.call_count, 2)
            self.assertIn("Body 102", str(self.client.chat_update.call_args))
            self.assertNotIn("rate limit", str(self.client.chat_update.call_args))

    def test_twitter_partial_context_reports_lookup_failure_inline(self):
        self.twitter.getresponse.side_effect = [
            twitter_page(tweet(102, 101)),
            TimeoutError(SECRET),
        ]
        self.send(TWITTER)
        update = self.check_update("context", "FxTwitter timed out", "Retrying later")
        self.assertIn("Body 102", str(update["blocks"]))
        self.assertNotIn("Retry thread", str(update))
        self.client.chat_postMessage.assert_called_once()

    def test_bluesky_optional_failure_keeps_the_conversation(self):
        item = node("shared", "first", parent_did=OTHER)
        item["parent"] = node("first", did=OTHER)
        item["parent"]["post"]["replyCount"] = 3
        self.bsky.getresponse.side_effect = [bluesky_page(item), response(502)]
        self.send(BLUESKY)
        update = self.check_update(
            "more replies", "Bluesky reported a service error", "Retrying later"
        )
        self.assertIn("Body first", str(update))
        self.assertIn("Body shared", str(update))
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual(self.bsky.request.call_count, 2)

    def test_threads_explains_fallback_and_double_failure(self):
        self.fx.getresponse.side_effect = [
            TimeoutError(SECRET),
            response(429, location="60"),
        ]
        self.meta.getresponse.side_effect = [response(), response(403)]
        self.send(POST)
        update = self.check_update(
            "only the shared Threads post", "FxEmbed timed out", "Retrying later"
        )
        self.assertIn("One & two", str(update))
        self.assertNotIn("Retry preview", str(update))
        self.send(POST, "both")
        failed = self.check_update(
            "FxEmbed",
            "rate limit",
            "Threads embed denied public access",
            "unless access changes",
        )
        self.assertIn("Retry preview", str(failed))
        self.assertIn(EMBED, str(failed))
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        self.assertEqual(self.fx.request.call_count, 2)
        self.assertEqual(self.meta.request.call_count, 2)

    def test_threads_optional_failure_keeps_first_lookup_without_embed(self):
        self.fx.getresponse.side_effect = [
            page(replies=[child("next", replies=2)]),
            response(429, location="60"),
        ]
        self.send(POST)
        update = self.check_update(
            "More replies", "FxEmbed", "rate limit", "before retrying"
        )
        self.assertIn("Body next", str(update))
        self.meta.request.assert_not_called()
        self.assertEqual(self.fx.request.call_count, 2)

    def test_initial_queue_rejections_are_deletable_and_skip_lookups(self):
        self.bot.quick = self.bot.previews = Mock()
        self.bot.quick.submit.return_value = False
        for i, (target, service) in enumerate(
            (
                (TWITTER, "Twitter"),
                (BLUESKY, "Bluesky"),
                ("https://threads.com/share/sensitive", "Threads"),
            )
        ):
            self.send(target, str(i), thread_ts="root")
            notice = self.client.chat_postMessage.call_args.kwargs
            self.assertEqual(notice["thread_ts"], "root")
            self.assertIn(service, notice["text"])
            self.assertIn("try again later", notice["text"])
            self.assertNotIn("sensitive", str(notice))
        self.assertEqual(self.client.chat_postMessage.call_count, 3)
        self.assertIsNotNone(self.state.lookup("C", "reply"))
        for host in (self.twitter, self.bsky, self.fx, self.meta):
            host.request.assert_not_called()

    def test_busy_retry_keeps_same_reply_and_releases_claim(self):
        self.bsky.getresponse.side_effect = TimeoutError(SECRET)
        self.send(BLUESKY)
        action = self.client.chat_update.call_args.kwargs["blocks"][-1]["elements"][0]
        self.bot.quick = Mock()
        self.bot.quick.submit.return_value = False
        self.click(preview_messages.RETRY, actions=[action])
        self.check_update("queue is full", "try again later")
        self.assertFalse(self.state.expanding)
        self.client.chat_postMessage.assert_called_once()
        self.bsky.request.assert_called_once()

    def test_twitter_later_page_failure_posts_one_explanation_without_reposting(self):
        self.twitter.getresponse.return_value = twitter_page(
            tweet(102, text="a" * 13000)
        )
        self.client.chat_postMessage.side_effect = [
            {"ts": "first"},
            TimeoutError(SECRET),
            {"ts": "warning"},
        ]
        with self.assertRaises(TimeoutError):
            self.send(TWITTER, thread_ts="root")
        self.client.chat_update.assert_called_once()
        self.assertEqual(self.client.chat_postMessage.call_count, 3)
        notice = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(notice["thread_ts"], "root")
        self.assertIn("rest of this Twitter thread", notice["text"])
        self.assertIn("timeout", notice["text"])
        self.assertIn("before retrying", notice["text"])
        self.assertNotIn("secret.example", str(notice))
        self.assertIsNotNone(self.state.lookup("C", "warning"))

    def test_bluesky_mixed_video_failures_are_grouped_by_cause(self):
        last = node("last", "second", embed=VIDEO | {"cid": "third"})
        second = node(
            "second", "shared", embed=VIDEO | {"cid": "second"}, replies=[last]
        )
        self.bsky.getresponse.return_value = bluesky_page(
            node("shared", embed=VIDEO, replies=[second])
        )
        self.client.files_getUploadURLExternal.side_effect = SlackApiError(
            SECRET, {"error": "missing_scope"}
        )
        with patch(
            "bleau.replies.fetch_video",
            side_effect=[
                MediaFailure("timeout"),
                MediaFailure("timeout"),
                video_stream(b"3"),
            ],
        ):
            self.send(BLUESKY, thread_ts="root")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        notice = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(notice["thread_ts"], "root")
        text = notice["text"]
        self.assertIn("3 of 3 Bluesky videos", text)
        self.assertIn("2 videos", text)
        self.assertEqual(text.count("timed out"), 1)
        self.assertIn("Retrying later", text)
        self.assertIn("Video 3", text)
        self.assertIn("file permission", text)
        self.assertIn("before retrying", text)
        self.assertNotIn("secret.example", str(notice))
        self.assertNotIn("secret.example", " ".join(self.state.db.iterdump()))

    def test_threads_uncertain_share_warns_before_retrying(self):
        self.fx.getresponse.return_value = response(500)
        self.meta.getresponse.return_value = response(
            data=b'<div class="SoloMediaContainer"><video src="https://cdninstagram.com/v.mp4?signed=private"></video></div>'
        )
        self.client.files_completeUploadExternal.side_effect = TimeoutError(SECRET)
        with patch(
            "bleau.replies.fetch_video", return_value=video_stream(b"clip")
        ) as fetch:
            self.send(POST)
        notice = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("timed out while asking Slack to share", notice["text"])
        self.assertIn("Check this thread", notice["text"])
        self.assertIn("duplicate", notice["text"])
        self.assertNotIn("signed", str(notice))
        self.assertNotIn("private", str(notice))
        self.assertNotIn("secret.example", str(notice))
        self.assertNotIn("Retry videos", str(notice))
        fetch.assert_called_once()
        self.client.files_completeUploadExternal.assert_called_once()

    def test_rejected_error_buttons_fall_back_to_text_on_the_same_reply(self):
        self.bsky.getresponse.side_effect = TimeoutError(SECRET)
        self.client.chat_update.side_effect = [
            SlackApiError(SECRET, {"error": "invalid_blocks"}),
            {"ts": "reply"},
        ]
        self.send(BLUESKY, thread_ts="root")
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual(self.client.chat_update.call_count, 2)
        fallback = self.client.chat_update.call_args.kwargs
        self.assertEqual(fallback["blocks"], [])
        self.assertEqual(fallback["ts"], "reply")
        self.assertIn("Bluesky timed out", fallback["text"])
        self.assertIn("Retrying later", fallback["text"])
        self.assertNotIn("secret.example", str(fallback))
        self.assertFalse(self.state.expanding)

    def test_deleted_preview_does_not_send_late_video_failure(self):
        def delete(*args):
            self.click(preview_messages.DELETE)
            raise MediaFailure("timeout")

        self.bsky.getresponse.return_value = bluesky_page(node("shared", embed=VIDEO))
        with patch("bleau.replies.fetch_video", side_effect=delete):
            self.send(BLUESKY)
        self.client.chat_postMessage.assert_called_once()
        self.client.chat_delete.assert_called_once_with(channel="C", ts="reply")
        self.assertEqual(
            self.state.history.local("C")["recent"][-1]["reason"], "source_deleted"
        )

    def test_explicit_slack_rejection_explains_permissions(self):
        self.bsky.getresponse.return_value = bluesky_page(node("shared"))
        self.client.chat_update.side_effect = [
            SlackApiError(SECRET, {"error": "missing_scope"}),
            {"ts": "reply"},
        ]
        self.send(BLUESKY)
        self.check_update("Slack denied permission", "Retry only after an admin")
        self.assertFalse(self.state.expanding)

    def test_rejected_initial_progress_uses_one_plain_notice(self):
        self.client.chat_postMessage.side_effect = [
            SlackApiError(SECRET, {"error": "invalid_blocks"}),
            {"ts": "notice"},
        ]
        with self.assertRaises(SlackApiError):
            self.send(POST, thread_ts="root")
        self.assertEqual(self.client.chat_postMessage.call_count, 2)
        notice = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(notice["thread_ts"], "root")
        self.assertIn("Slack rejected", notice["text"])
        self.assertIn("Retrying", notice["text"])
        self.assertNotIn("secret.example", str(notice))
        self.fx.request.assert_not_called()
        self.meta.request.assert_not_called()

    def test_full_notice_queue_records_failure_and_unlocks_retry(self):
        self.twitter.getresponse.side_effect = TimeoutError(SECRET)
        self.send(TWITTER)
        self.bot.notices = self.bot.quick = Mock()
        self.bot.notices.submit.return_value = False
        self.click(twitter_messages.RETRY_THREAD)
        self.assertFalse(self.state.expanding)
        recent = self.state.history.local("C")["recent"][0]
        self.assertIn("notice_failed", recent["steps_ms"])
        self.assertEqual(recent["reason"], "queue_full")
        self.twitter.request.assert_called_once()

    def test_busy_service_does_not_report_a_rate_limit_or_call_video_extractor(self):
        item = node("shared", "first", parent_did=OTHER, embed=VIDEO)
        item["parent"] = node("first", did=OTHER)
        item["parent"]["post"]["replyCount"] = 3
        self.bsky.getresponse.side_effect = [
            bluesky_page(item),
            response(503, location="30"),
        ]
        with patch("bleau.replies.fetch_video") as fetch:
            self.send(BLUESKY)
        fetch.assert_not_called()
        self.check_update("Bluesky reported a service error", "Retrying later")
        notice = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("paused video downloads", notice)
        self.assertNotIn("rate limit", notice)
