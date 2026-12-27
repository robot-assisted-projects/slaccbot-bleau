import http.client
import json
import socket
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import ANY, MagicMock, Mock, call, patch

from slack_sdk.errors import SlackApiError

from bleau import twitter_videos
from bleau.diagnostics import Context
from bleau.links import parse, video_site
from bleau.listeners import video as video_listener
from bleau.media_limits import CHUNK, MAX_BYTES, STREAM_WRITE_TIMEOUT
from bleau.replies import HINT
from bleau.services import MediaFailure
from bleau.state import State
from tests.test_bot import BotFixture, video_stream
from tests.test_threads_media import FakeCDNConnection, FakeResponse
from workers import media
from workers.http_worker import make_handler

LINK = "https://x.com/example/status/102"
ITEM = {"type": "message", "channel": "C", "ts": "reply"}
VIDEO1 = "https://video.twimg.com/ext_tw_video/1/pu/vid/720x1280/one.mp4?tag=12"
VIDEO2 = "https://video.twimg.com/ext_tw_video/2/pu/vid/720x1280/two.mp4"


def tweet(n, videos=None, parent=None):
    post = {
        "type": "status",
        "id": str(n),
        "text": f"Body {n}",
        "author": {"id": "42", "screen_name": "example"},
        "replying_to": {"status": str(parent)} if parent else None,
    }
    if videos is not None:
        post["media"] = {"videos": [{"url": url} for url in videos]}
    return post


def response(anchor, posts=None):
    r = MagicMock(status=200)
    r.__enter__.return_value = r
    r.read.return_value = json.dumps(
        {"code": 200, "status": anchor, "thread": posts}
    ).encode()
    return r


@contextmanager
def local_workers(handler, count):
    request = make_handler(
        handler, "video/mp4", chunk_size=CHUNK, write_timeout=STREAM_WRITE_TIMEOUT
    )
    connections = []
    threads = []
    for _ in range(count):
        client_socket, server_socket = socket.socketpair()
        client_socket.settimeout(5)

        def handle_request(server=server_socket):
            with server:
                request(server, ("localhost", 8080), None)

        thread = threading.Thread(target=handle_request, daemon=True)
        thread.start()
        connection = http.client.HTTPConnection("media", 8080)
        connection.sock = client_socket
        connections.append(connection)
        threads.append(thread)

    def factory(host, port, timeout=None):
        if not connections:
            raise AssertionError("unexpected media worker request")
        return connections.pop(0)

    try:
        with patch(
            "bleau.services.http.client.HTTPConnection", side_effect=factory
        ) as mock_factory:
            yield mock_factory
    finally:
        for connection in connections:
            connection.close()
        for thread in threads:
            thread.join(5)
            if thread.is_alive():
                raise AssertionError("worker did not release stream")


class TwitterVideoTest(BotFixture):
    def setUp(self):
        super().setUp()
        self.connect = self.enterContext(patch("bleau.fxtwitter.HTTPSConnection"))
        self.http = self.connect.return_value
        self.http.getresponse.return_value = response(tweet(102))

    def upload_ids(self, *ids):
        self.client.files_getUploadURLExternal.side_effect = [
            {
                "file_id": file_id,
                "upload_url": f"https://files.slack.com/upload/{file_id}",
            }
            for file_id in ids
        ]
        self.client.files_completeUploadExternal.side_effect = [
            {"files": [{"id": file_id}]} for file_id in ids
        ]

    def legacy_link(self):
        # The database can contain links posted by the reaction-based version.
        ctx = Context("C", "root", True)
        self.state.save("C", "reply", twitter=(ctx, "102"), twitter_tv=(ctx, "102", {}))

    def tv(self, key="click", user="member"):
        self.send(
            "",
            key,
            type="reaction_added",
            reaction="tv",
            item=ITEM,
            item_user="BOT",
            user=user,
        )

    def assert_partial_progress(self):
        self.assertEqual(
            self.state.twitter_tv_progress("C", "reply"),
            [
                (twitter_videos.clip_id(VIDEO1), None, 0),
                (twitter_videos.clip_id(VIDEO2), None, 1),
            ],
        )

    def test_auto_downloads_each_thread_video(self):
        self.http.getresponse.return_value = response(
            tweet(102, [VIDEO1]),
            [tweet(103, [VIDEO2], parent=102), tweet(104)],
        )
        self.client.files_getUploadURLExternal.side_effect = [
            {"file_id": "F1", "upload_url": "https://files.slack.com/upload/one"},
            {"file_id": "F2", "upload_url": "https://files.slack.com/upload/two"},
        ]
        self.client.files_completeUploadExternal.side_effect = [
            {"files": [{"id": "F1"}]},
            {"files": [{"id": "F2"}]},
        ]
        with patch(
            "bleau.replies.fetch_video",
            side_effect=[video_stream(b"one"), video_stream(b"two")],
        ) as fetch:
            self.send(LINK, thread_ts="root")
        self.assertEqual(fetch.call_args_list, [call(VIDEO1), call(VIDEO2)])
        self.connection.send.assert_has_calls([call(b"one"), call(b"two")])
        self.assertEqual(self.client.files_completeUploadExternal.call_count, 2)
        report = self.state.history.local("C", "root")
        self.assertEqual(report["by_feature"]["twitter_tv"]["success"], 1)
        self.assertEqual(report["by_feature"]["twitter_video"]["success"], 2)
        self.assertIsNone(self.state.claim_twitter_tv("C", "reply"))
        self.assertIsNone(self.state.claim_twitter("C", "reply"))
        self.client.reactions_add.assert_not_called()
        self.client.chat_postMessage.assert_called_once()
        blocks = self.client.chat_update.call_args.kwargs["blocks"]
        self.assertEqual(str(blocks).count("Video uploads separately"), 2)
        self.assertNotIn("View video on X", str(blocks))
        self.assertEqual(self.http.request.call_count, 1)
        for index, call_args in enumerate(
            self.client.files_completeUploadExternal.call_args_list, 1
        ):
            self.assertEqual(call_args.kwargs["thread_ts"], "root")
            self.assertIn(HINT, call_args.kwargs["initial_comment"])
            self.assertIn(
                f"Post {index} by @example", call_args.kwargs["initial_comment"]
            )

    def test_thread_replaces_progress_before_video_download(self):
        self.http.getresponse.return_value = response(tweet(102, [VIDEO1]))
        self.bot.media = Mock()
        self.send(LINK, thread_ts="root")
        self.bot.media.submit.assert_called_once()
        self.client.files_getUploadURLExternal.assert_not_called()
        self.client.chat_postMessage.assert_called_once()
        self.assertIn("Unrolling", str(self.client.chat_postMessage.call_args))
        self.client.chat_update.assert_called_once()
        self.assertIn("Body 102", str(self.client.chat_update.call_args))
        work, *args = self.bot.media.submit.call_args.args
        with patch("bleau.replies.fetch_video", return_value=video_stream(b"video")):
            work(*args)
        self.client.chat_update.assert_called_once()
        self.assertEqual(
            self.client.files_completeUploadExternal.call_args.kwargs["thread_ts"],
            "root",
        )

    def test_quote_video_retry_uses_the_quote_source_and_skips_duplicates(self):
        anchor = tweet(102, [VIDEO1])
        quote = tweet(91, [VIDEO1, VIDEO2])
        quote["author"] = {"id": "17", "screen_name": "sky"}
        anchor["quote"] = quote
        self.http.getresponse.side_effect = [response(anchor), response(anchor)]
        self.client.chat_postMessage.side_effect = [{"ts": "reply"}, {"ts": "notice"}]
        self.upload_ids("F1", "F2")
        with patch(
            "bleau.replies.fetch_video",
            side_effect=[
                video_stream(b"first"),
                MediaFailure("timeout"),
                video_stream(b"second"),
            ],
        ) as fetch:
            self.send(LINK, thread_ts="root")
            self.assertEqual(self.http.request.call_count, 1)
            self.click("twitter_retry_video", ts="notice")
        self.assertEqual(
            fetch.call_args_list, [call(VIDEO1), call(VIDEO2), call(VIDEO2)]
        )
        first, second = self.client.files_completeUploadExternal.call_args_list
        self.assertIn("Post 1 by @example", first.kwargs["initial_comment"])
        self.assertEqual(second.kwargs["thread_ts"], "root")
        self.assertIn(
            "https://x.com/sky/status/91|Quoted post by @sky",
            second.kwargs["initial_comment"],
        )
        self.assertNotIn(VIDEO2, " ".join(self.state.db.iterdump()))

    def test_delete_during_update_does_not_restore_reply_or_upload_videos(self):
        self.http.getresponse.return_value = response(tweet(102, [VIDEO1]))
        self.bot.media = Mock()

        def delete(**kwargs):
            self.click("twitter_delete")
            return {"ts": kwargs["ts"]}

        self.client.chat_update.side_effect = delete
        self.send(LINK)
        self.assertIsNone(self.state.lookup("C", "reply"))
        self.assertIsNone(self.state.claim_twitter_tv("C", "reply"))
        self.bot.media.submit.assert_not_called()
        self.client.chat_postMessage.assert_called_once()

    def test_auto_includes_parent_videos_and_deduplicates_across_authors(self):
        original = tweet(101, [VIDEO1])
        original["author"] = {"id": "14", "screen_name": "original"}
        anchor = tweet(102, [VIDEO1.replace("tag=12", "tag=99"), VIDEO2], 101)
        self.http.getresponse.side_effect = [
            response(anchor, [original]),
            response(original),
        ]
        self.upload_ids("F1", "F2")
        with patch(
            "bleau.replies.fetch_video",
            side_effect=[video_stream(b"p"), video_stream(b"c")],
        ) as fetch:
            self.send(LINK, thread_ts="root")
            self.tv()
        self.assertEqual(fetch.call_args_list, [call(VIDEO1), call(VIDEO2)])
        self.assertEqual(self.http.request.call_count, 2)
        comments = [
            c.kwargs["initial_comment"]
            for c in self.client.files_completeUploadExternal.call_args_list
        ]
        self.assertIn("Post 1 by @original", comments[0])
        self.assertIn("Post 2 by @example", comments[1])
        self.assertNotIn("video.twimg.com", str(comments))
        self.assertNotIn("video.twimg.com/", " ".join(self.state.db.iterdump()))

    def test_delete_button_cancels_queued_video(self):
        self.http.getresponse.return_value = response(tweet(102, [VIDEO1]))
        self.bot.media = Mock()
        self.bot.media.submit.return_value = True
        self.send(LINK)
        self.click("twitter_delete")
        fn, *args = self.bot.media.submit.call_args.args
        with patch("bleau.replies.fetch_video") as fetch:
            fn(*args)
            fetch.assert_not_called()
        self.assertEqual(self.state.twitter_tv_progress("C", "reply"), [])

    def test_automatic_video_queue_full_leaves_scoped_retry_button(self):
        self.http.getresponse.return_value = response(tweet(102, [VIDEO1]))
        self.client.chat_postMessage.side_effect = [{"ts": "reply"}, {"ts": "notice"}]
        queue = self.bot.media
        self.bot.media = Mock()
        self.bot.media.submit.return_value = False
        self.send(LINK, thread_ts="root")
        self.assertIn("Retry videos", str(self.client.chat_postMessage.call_args))
        self.assertEqual(self.state.twitter_video_source("C", "notice"), "reply")
        self.bot.media = queue
        with patch(
            "bleau.replies.fetch_video", return_value=video_stream(b"ok")
        ) as fetch:
            self.click("twitter_retry_video", ts="reply", event_id="wrong")
            self.click(
                "twitter_retry_video",
                ts="notice",
                event_id="blocked",
                team={"id": "other"},
            )
            fetch.assert_not_called()
            self.click("twitter_retry_video", ts="notice", event_id="valid")
            self.click("twitter_retry_video", ts="notice", event_id="repeat")
            fetch.assert_called_once_with(VIDEO1)
        self.assertIsNone(self.state.twitter_video_source("C", "notice"))
        self.assertNotIn("Retry videos", str(self.client.chat_update.call_args))
        self.assertNotIn(HINT, str(self.client.chat_update.call_args))
        self.assertIn("Delete", str(self.client.chat_update.call_args))
        self.assertEqual(self.client.chat_update.call_args.kwargs["ts"], "notice")
        self.client.files_completeUploadExternal.assert_called_once()

    def test_no_videos_posts_notice_and_consumes_tv(self):
        self.http.getresponse.return_value = response(tweet(102))
        self.legacy_link()
        self.client.chat_postMessage.return_value = {"ts": "notice"}
        with patch("bleau.replies.fetch_video") as fetch:
            self.tv()
        fetch.assert_not_called()
        notice = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("didn't find any downloadable videos", notice["text"])
        self.assertIn(HINT, notice["text"])
        self.assertIsNone(self.state.claim_twitter_tv("C", "reply"))
        self.assertEqual(
            self.state.history.local("C", "root")["by_feature"]["twitter_tv"][
                "skipped"
            ],
            1,
        )

    def test_partial_failure_continues_and_reports_missing(self):
        self.http.getresponse.return_value = response(
            tweet(102, [VIDEO1]),
            [tweet(103, [VIDEO2], parent=102)],
        )
        self.legacy_link()
        self.client.chat_postMessage.return_value = {"ts": "notice"}
        with patch(
            "bleau.replies.fetch_video",
            side_effect=[MediaFailure("no_video"), video_stream(b"two")],
        ):
            self.tv()
        report = self.state.history.local("C", "root")
        self.assertEqual(report["by_feature"]["twitter_video"]["skipped"], 1)
        self.assertEqual(report["by_feature"]["twitter_video"]["success"], 1)
        self.assertEqual(report["by_feature"]["twitter_tv"]["failed"], 1)
        notice = self.client.chat_postMessage.call_args.kwargs
        self.assertIn("1 of 2", notice["text"])
        self.assertIn("no playable video track", notice["text"])
        self.assertIn("Retry videos", str(notice["blocks"]))
        self.assertIn("Delete", str(notice["blocks"]))
        self.assertNotIn(HINT, str(notice))

    def test_oversize_worker_response_explains_size_in_one_thread_reply(self):
        self.http.getresponse.return_value = response(tweet(102, [VIDEO1]))
        self.legacy_link()
        self.client.chat_postMessage.reset_mock()
        self.client.chat_postMessage.return_value = {"ts": "notice"}
        size = MAX_BYTES + 256 * 1024**2
        body = FakeResponse(length=size)
        with (
            patch(
                "workers.threads_video.HTTPSConnection",
                return_value=FakeCDNConnection(body),
            ),
            local_workers(media.download, 1),
        ):
            self.tv()
        self.assertEqual(body.data.tell(), 0)
        self.client.files_getUploadURLExternal.assert_not_called()
        self.client.chat_postMessage.assert_called_once_with(
            channel="C",
            thread_ts="root",
            text="The Twitter video is 1.25 GB, over Slack’s 1 GB limit. "
            "Retrying the same file won’t help. Use a smaller video.",
            unfurl_links=False,
            unfurl_media=False,
            blocks=ANY,
        )
        self.assertIsNotNone(self.state.lookup("C", "notice"))
        child = self.state.history.local("C", "root")["recent"][0]
        self.assertEqual((child["reason"], child["file_bytes"]), ("too_large", size))

    def test_size_notice_handles_missing_or_barely_over_limit_sizes(self):
        self.http.getresponse.return_value = response(tweet(102, [VIDEO1]))
        self.legacy_link()
        with patch(
            "bleau.replies.fetch_video",
            side_effect=[
                MediaFailure("too_large"),
                MediaFailure("too_large", file_bytes=MAX_BYTES + 1),
            ],
        ):
            for key in ("missing", "small"):
                self.tv(key)
                text = self.client.chat_postMessage.call_args.kwargs["text"]
                self.assertIn("exceeds Slack’s 1 GB limit", text)
                self.assertNotIn("retry", text)

    def test_mixed_errors_share_one_safe_notice(self):
        self.http.getresponse.return_value = response(tweet(102, [VIDEO1, VIDEO2]))
        self.legacy_link()
        self.client.chat_postMessage.reset_mock()
        self.client.files_getUploadURLExternal.side_effect = SlackApiError(
            "private credentials", {"error": "missing_scope"}
        )
        with patch(
            "bleau.replies.fetch_video",
            side_effect=[
                MediaFailure("access_denied"),
                video_stream(b"second"),
            ],
        ):
            self.tv()
        self.client.chat_postMessage.assert_called_once()
        notice = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(notice["thread_ts"], "root")
        self.assertIn("Video 1 — X denied access", notice["text"])
        self.assertIn(
            "Video 2 — Slack says I’m missing a required file permission",
            notice["text"],
        )
        self.assertNotIn("private", notice["text"])
        self.assertNotIn("https://", notice["text"])

    def test_unknown_slack_error_identifies_stage_without_leaking_text(self):
        self.http.getresponse.return_value = response(tweet(102, [VIDEO1]))
        self.legacy_link()
        self.client.files_getUploadURLExternal.side_effect = SlackApiError(
            VIDEO1, {"error": "<!channel> private"}
        )
        with patch("bleau.replies.fetch_video", return_value=video_stream(b"v")):
            self.tv()
        text = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("asking Slack for an upload URL", text)
        self.assertNotIn("private", text)
        self.assertNotIn("<!channel>", text)
        self.assertNotIn("https://", text)

    def test_many_failed_videos_group_repeated_causes_in_one_reply(self):
        videos = [VIDEO1.replace("one.mp4", f"{i}.mp4") for i in range(24)]
        self.http.getresponse.return_value = response(tweet(102, videos))
        self.legacy_link()
        self.client.chat_postMessage.reset_mock()
        with patch(
            "bleau.replies.fetch_video",
            side_effect=[
                *[MediaFailure("timeout") for _ in range(23)],
                MediaFailure("validation_failed"),
            ],
        ):
            self.tv()
        self.client.chat_postMessage.assert_called_once()
        notice = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("24 of 24", notice)
        self.assertIn("23 videos", notice)
        self.assertEqual(notice.count("timed out"), 1)
        self.assertIn("Video 24", notice)
        self.assertIn("playable", notice)

    def test_queue_full_posts_retry_notice_in_original_thread(self):
        self.legacy_link()
        self.client.chat_postMessage.reset_mock()
        self.bot.media = Mock()
        self.bot.media.submit.return_value = False
        self.tv()
        notice = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual((notice["channel"], notice["thread_ts"]), ("C", "root"))
        self.assertIn("queue is full", notice["text"])
        self.assertIn("Retry videos", str(notice["blocks"]))
        self.assertIn("Delete", str(notice["blocks"]))
        self.assertNotIn(HINT, str(notice))
        self.assertIsNotNone(self.state.lookup("C", "reply"))
        self.assertIsNotNone(self.state.claim_twitter_tv("C", "reply"))
        self.state.release_twitter_tv("C", "reply")

    def test_actual_worker_handles_partial_failure_retry_and_duplicate(self):
        anchor = tweet(102, [VIDEO1])
        thread = [tweet(103, [VIDEO2], parent=102)]
        self.http.getresponse.side_effect = [
            response(anchor, thread),
            response(anchor, thread),
        ]
        self.client.chat_postMessage.side_effect = [
            {"ts": "reply"},
            {"ts": "notice"},
        ]
        self.upload_ids("F2", "F1")
        failed = FakeCDNConnection(FakeResponse(status=429))
        second = FakeCDNConnection(FakeResponse(data=b"two"))
        retry = FakeCDNConnection(FakeResponse(data=b"one"))
        with (
            patch(
                "workers.threads_video.HTTPSConnection",
                side_effect=[failed, second, retry],
            ) as cdn,
            patch(
                "workers.media.run",
                return_value=b'{"streams":[{"codec_type":"video","width":12,"height":12}]}',
            ) as probe,
            local_workers(media.download, 3) as factory,
        ):
            self.send(LINK, thread_ts="root")
            self.assertIsNotNone(self.state.lookup("C", "reply"))
            self.assert_partial_progress()
            notice = self.client.chat_postMessage.call_args_list[1].kwargs
            self.assertEqual(notice["thread_ts"], "root")
            self.assertIn("1 of 2", notice["text"])
            self.assertIn("X is temporarily limiting video downloads", notice["text"])
            self.assertIn("Retry videos", str(notice["blocks"]))
            self.assertNotIn(HINT, str(notice))
            self.click("twitter_retry_video", "notice", "retry")
            self.click(
                "twitter_retry_video", "notice", "duplicate", user={"id": "another"}
            )
        self.assertEqual(factory.call_count, 3)
        self.assertEqual(cdn.call_count, 3)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(self.http.getresponse.call_count, 2)
        self.assertEqual(self.client.files_completeUploadExternal.call_count, 2)
        self.assertEqual(
            self.connection.send.call_args_list, [call(b"two"), call(b"one")]
        )
        self.assertTrue(failed.request_args[1].endswith("one.mp4?tag=12"))
        self.assertTrue(second.request_args[1].endswith("two.mp4"))
        self.assertTrue(retry.request_args[1].endswith("one.mp4?tag=12"))
        self.assertEqual(failed.tunnel, ("video.twimg.com", 443))
        self.assertTrue(failed.closed and second.closed and retry.closed)
        self.assertIsNone(self.state.claim_twitter_tv("C", "reply"))

    def test_uploaded_progress_survives_restart_and_retry_skips_it(self):
        self.client.chat_postMessage.side_effect = [
            {"ts": "reply"},
            {"ts": "notice"},
        ]
        self.upload_ids("F2", "F1")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite"
            state = State(path)
            self.bot.state = self.bot.replies.state = self.state = state
            anchor = tweet(102, [VIDEO1])
            thread = [tweet(103, [VIDEO2], parent=102)]
            self.http.getresponse.side_effect = [
                response(anchor, thread),
                response(anchor, thread),
            ]
            with patch(
                "bleau.replies.fetch_video",
                side_effect=[
                    MediaFailure("no_video"),
                    video_stream(b"two"),
                    video_stream(b"one"),
                ],
            ) as fetch:
                self.send(LINK, thread_ts="root")
                self.assertIsNotNone(self.state.lookup("C", "reply"))
                self.assert_partial_progress()
                state.db.close()
                reopened = State(path)
                self.bot.state = self.bot.replies.state = self.state = reopened
                try:
                    self.click("twitter_retry_video", "notice", "retry")
                    self.click(
                        "twitter_retry_video",
                        "notice",
                        "duplicate",
                        user={"id": "another"},
                    )
                    self.assertEqual(
                        fetch.call_args_list,
                        [call(VIDEO1), call(VIDEO2), call(VIDEO1)],
                    )
                    self.assertIsNone(reopened.claim_twitter_tv("C", "reply"))
                    self.assertEqual(
                        self.client.files_completeUploadExternal.call_count, 2
                    )
                    self.assertEqual(self.http.getresponse.call_count, 2)
                finally:
                    reopened.db.close()

    def test_changed_queries_and_incomplete_retries_keep_original_clips(self):
        refreshed = VIDEO1.replace("tag=12", "tag=99")
        second = VIDEO2 + "?token=private"
        new_clip = VIDEO2.replace("two.mp4", "later.mp4")
        self.http.getresponse.side_effect = [
            response(tweet(102, [VIDEO1, refreshed, VIDEO2])),
            response(tweet(102, [second])),
            response(tweet(102)),
            response(tweet(102, [new_clip, second, refreshed])),
        ]
        self.upload_ids("F2", "F1")
        self.legacy_link()
        self.client.chat_postMessage.return_value = {"ts": "notice"}
        with patch(
            "bleau.replies.fetch_video",
            side_effect=[
                MediaFailure("timeout"),
                video_stream(b"2"),
                video_stream(b"1"),
            ],
        ) as fetch:
            for key in ("first", "short", "empty"):
                self.tv(key)
                self.assert_partial_progress()
                self.assertIn(
                    "1 of 2", self.client.chat_postMessage.call_args.kwargs["text"]
                )
                self.assertIn(
                    "timed out"
                    if key == "first"
                    else "didn’t return the original video",
                    self.client.chat_postMessage.call_args.kwargs["text"],
                )
            self.assertNotIn("video.twimg.com/", "".join(self.state.db.iterdump()))
            self.tv("complete")
            self.tv("duplicate")
        self.assertEqual(
            fetch.call_args_list, [call(VIDEO1), call(VIDEO2), call(refreshed)]
        )
        self.assertEqual(self.client.files_completeUploadExternal.call_count, 2)
        self.assertIsNone(self.state.claim_twitter_tv("C", "reply"))

    @staticmethod
    def shared(file="F1", channel="C", thread="root"):
        entry = {"thread_ts": thread, "ts": "shared"}
        return {"file": {"id": file, "shares": {"private": {channel: [entry]}}}}

    def test_lost_confirmation_survives_restart_and_checks_exact_share(self):
        directory = self.enterContext(TemporaryDirectory())
        path = Path(directory) / "state.sqlite"
        self.state = self.bot.state = self.bot.replies.state = State(path)
        self.addCleanup(self.state.db.close)
        self.http.getresponse.return_value = response(tweet(102, [VIDEO1]))
        self.legacy_link()
        self.client.chat_postMessage.return_value = {"ts": "notice"}
        self.client.files_completeUploadExternal.side_effect = TimeoutError()
        with patch(
            "bleau.replies.fetch_video", return_value=video_stream(b"1")
        ) as fetch:
            self.tv("first")
            self.assertIn(
                "unconfirmed", self.client.chat_postMessage.call_args.kwargs["text"]
            )
            self.assertIn(
                "timed out while asking Slack to share",
                self.client.chat_postMessage.call_args.kwargs["text"],
            )
            self.state.db.close()
            self.state = self.bot.state = self.bot.replies.state = State(path)
            self.addCleanup(self.state.db.close)
            self.client.files_info.side_effect = [
                TimeoutError(),
                {"file": {"id": "F1"}},
                self.shared(file="other"),
                self.shared(channel="D"),
                self.shared(thread="another"),
                self.shared(),
            ]
            for i in range(5):
                self.tv(f"ambiguous-{i}")
                self.assertIsNone(self.state.lookup(file="F1"))
                self.assertIn(
                    "unconfirmed", self.client.chat_postMessage.call_args.kwargs["text"]
                )
            self.tv("confirmed")
            self.tv("again")
        self.assertEqual(self.state.lookup(file="F1"), ("C", "shared", "F1"))
        self.assertIsNone(self.state.claim_twitter_tv("C", "reply"))
        self.assertEqual(self.client.files_info.call_args_list, [call(file="F1")] * 6)
        self.client.files_completeUploadExternal.assert_called_once()
        self.client.files_getUploadURLExternal.assert_called_once()
        fetch.assert_called_once_with(VIDEO1)

    def test_confirmed_rejection_retries_while_unconfirmed_clip_is_held(self):
        self.http.getresponse.side_effect = [
            response(tweet(102, [VIDEO1, VIDEO2])),
            response(tweet(102, [VIDEO1, VIDEO2])),
        ]
        self.legacy_link()
        self.client.chat_postMessage.return_value = {"ts": "notice"}
        self.upload_ids("F1", "F2", "F3")
        self.client.files_completeUploadExternal.side_effect = [
            TimeoutError(),
            SlackApiError("rejected", {"ok": False, "error": "ratelimited"}),
            {"files": [{"id": "F3"}]},
        ]
        self.client.files_info.return_value = {"file": {"id": "F1", "shares": {}}}
        with patch(
            "bleau.replies.fetch_video", side_effect=lambda url: video_stream(b"v")
        ) as fetch:
            self.tv("first")
            self.tv("second")
        self.assertEqual(
            fetch.call_args_list, [call(VIDEO1), call(VIDEO2), call(VIDEO2)]
        )
        self.client.files_info.assert_called_once_with(file="F1")
        self.assertEqual(
            self.state.twitter_tv_progress("C", "reply"),
            [
                (twitter_videos.clip_id(VIDEO1), "F1", 0),
                (twitter_videos.clip_id(VIDEO2), None, 1),
            ],
        )
        self.state.forget("C", "reply", None)
        self.assertEqual(self.state.twitter_tv_progress("C", "reply"), [])

    def test_failed_ticket_save_prevents_final_share(self):
        self.legacy_link()
        self.http.getresponse.return_value = response(tweet(102, [VIDEO1]))
        with (
            patch("bleau.replies.fetch_video", return_value=video_stream(b"1")),
            patch.object(self.state, "twitter_tv_sharing", side_effect=OSError()),
        ):
            self.tv("first")
        self.client.files_completeUploadExternal.assert_not_called()
        self.assertEqual(
            self.state.twitter_tv_progress("C", "reply"),
            [(twitter_videos.clip_id(VIDEO1), None, 0)],
        )

    def test_local_save_failure_after_share_does_not_trigger_reupload(self):
        self.legacy_link()
        self.client.chat_postMessage.return_value = {"ts": "notice"}
        self.http.getresponse.return_value = response(tweet(102, [VIDEO1]))
        self.client.files_info.return_value = self.shared()
        with patch(
            "bleau.replies.fetch_video", return_value=video_stream(b"1")
        ) as fetch:
            with patch.object(self.bot.replies, "_save_upload", side_effect=OSError()):
                self.tv("first")
            self.tv("second")
        fetch.assert_called_once_with(VIDEO1)
        self.client.files_completeUploadExternal.assert_called_once()
        self.assertEqual(self.state.lookup(file="F1"), ("C", "shared", "F1"))

    def test_tv_and_thread_claims_are_independent(self):
        state = State(":memory:")
        self.addCleanup(state.db.close)
        ctx = Context("C", "root", True)
        state.save("C", "reply", twitter=(ctx, "102"), twitter_tv=(ctx, "102", {}))
        self.assertIsNotNone(state.claim_twitter_tv("C", "reply"))
        state.release_twitter_tv("C", "reply")
        state.consume_twitter_tv("C", "reply")
        self.assertIsNone(state.claim_twitter_tv("C", "reply"))
        self.assertIsNotNone(state.claim_twitter("C", "reply"))
        state.release_expansion("C", "reply")


class TwitterVideoExtractionTest(BotFixture):
    def test_only_https_video_twimg_mp4_urls_are_used(self):
        posts = [
            {
                "media": {
                    "videos": [
                        {"url": VIDEO1},
                        {"url": "http://video.twimg.com/a.mp4"},
                        {"url": "https://video.twimg.com.evil.test/a.mp4"},
                        {"url": "https://video.twimg.com/a.m3u8"},
                        {"url": "https://user@video.twimg.com/a.mp4"},
                        {"url": "https://video.twimg.com/a.mp4#frag"},
                        {"url": VIDEO1},
                        {"url": VIDEO2},
                    ]
                }
            },
            {"media": {"videos": [{"url": "https://evil.test/a.mp4"}]}},
        ]
        self.assertEqual(list(twitter_videos.clips(posts).values()), [VIDEO1, VIDEO2])

    def test_direct_twitter_video_is_for_worker_not_normal_listener(self):
        url = parse(VIDEO1)
        self.assertEqual(video_site(url), "video.twimg.com")
        self.assertIsNone(video_listener.match(url, {}))

    def test_bot_and_worker_agree_on_mp4_extension(self):
        from workers.threads_video import twitter_video_url

        url = VIDEO1.replace(".mp4", ".MP4")
        self.assertEqual(twitter_videos.video_url(url), url)
        self.assertEqual(twitter_video_url(url), url)


class TwitterMediaWorkerTest(unittest.TestCase):
    def test_direct_mp4_accepts_large_clips_up_to_slacks_limit(self):
        from workers.threads_video import _size

        for length in (661_864_904, 1_073_741_824):
            with self.subTest(length=length):
                self.assertEqual(_size(FakeResponse(length=length)), length)

    def test_downloads_twitter_mp4_through_proxy_and_requires_video(self):
        with TemporaryDirectory() as directory:
            tmp = Path(directory)
            cdn = FakeCDNConnection(FakeResponse(data=b"clip"))
            with (
                patch(
                    "workers.threads_video.HTTPSConnection", return_value=cdn
                ) as https,
                patch(
                    "workers.media.run",
                    return_value=b'{"streams":[{"codec_type":"video","width":12,"height":12}]}',
                ) as probe,
            ):
                path = media.download({"url": VIDEO1}, tmp)
            self.assertEqual(path, tmp / "clip.mp4")
            self.assertEqual(path.read_bytes(), b"clip")
            https.assert_called_once_with("proxy", 8080, timeout=30)
            self.assertEqual(cdn.tunnel, ("video.twimg.com", 443))
            self.assertEqual(cdn.request_args[0], "GET")
            self.assertEqual(
                cdn.request_args[1],
                "/ext_tw_video/1/pu/vid/720x1280/one.mp4?tag=12",
            )
            args = probe.call_args.args[0]
            self.assertEqual(args[0], "ffprobe")
            self.assertEqual(args[args.index("-f") + 1], "mov")
            self.assertTrue(cdn.closed)

    def test_rejects_oversized_and_invalid_twitter_urls_before_validation(self):
        with TemporaryDirectory() as directory:
            tmp = Path(directory)
            cdn = FakeCDNConnection(FakeResponse(length=MAX_BYTES + 1))
            with (
                patch("workers.threads_video.HTTPSConnection", return_value=cdn),
                patch("workers.media.run") as probe,
                self.assertRaisesRegex(media.Rejected, "too_large"),
            ):
                media.download({"url": VIDEO1}, tmp)
            probe.assert_not_called()
            self.assertTrue(cdn.closed)
        with (
            TemporaryDirectory() as directory,
            patch("workers.threads_video.HTTPSConnection") as https,
            patch("workers.media.run") as probe,
        ):
            tmp = Path(directory)
            for url, error in [
                ("http://video.twimg.com/a.mp4", media.Rejected),
                ("https://video.twimg.com/a.m3u8", media.Rejected),
                ("https://video.twimg.com/a.mp4#frag", media.Rejected),
                ("https://video.twimg.com.evil.test/a.mp4", None),
                ("https://user@video.twimg.com/a.mp4", None),
            ]:
                with self.subTest(url=url):
                    if error is None:
                        self.assertIsNone(media.download({"url": url}, tmp))
                    else:
                        with self.assertRaises(error):
                            media.download({"url": url}, tmp)
            https.assert_not_called()
            probe.assert_not_called()
            self.assertEqual(list(tmp.iterdir()), [])
