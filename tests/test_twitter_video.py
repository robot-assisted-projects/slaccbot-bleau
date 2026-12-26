import json
from unittest.mock import MagicMock, call, patch

from bleau import fxtwitter, twitter_videos
from bleau.diagnostics import Context
from bleau.links import parse, video_site
from bleau.listeners import video as video_listener
from bleau.replies import HINT, TV_HINT
from bleau.services import MediaFailure
from bleau.state import State
from tests.test_bot import BotFixture, video_stream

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


class TwitterVideoTest(BotFixture):
    def setUp(self):
        super().setUp()
        self.connect = self.enterContext(patch("bleau.fxtwitter.HTTPSConnection"))
        self.http = self.connect.return_value
        self.http.getresponse.return_value = response(tweet(102))

    def tv(self, key="click", **extra):
        self.send(
            "",
            key,
            type="reaction_added",
            reaction="tv",
            item=ITEM,
            item_user="BOT",
            user="member",
            **extra,
        )

    def test_tv_reaction_downloads_each_thread_video(self):
        self.http.getresponse.return_value = response(
            tweet(102, [VIDEO1]),
            [tweet(103, [VIDEO2], parent=102), tweet(104)],
        )
        self.send(LINK, thread_ts="root")
        self.client.reactions_add.assert_has_calls(
            [
                call(channel="C", timestamp="reply", name="thread"),
                call(channel="C", timestamp="reply", name="tv"),
            ]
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
            self.tv()
        self.assertEqual(fetch.call_args_list, [call(VIDEO1), call(VIDEO2)])
        self.connection.send.assert_has_calls([call(b"one"), call(b"two")])
        self.assertEqual(self.client.files_completeUploadExternal.call_count, 2)
        report = self.state.history.local("C", "root")
        self.assertEqual(report["by_feature"]["twitter_tv"]["success"], 1)
        self.assertEqual(report["by_feature"]["twitter_video"]["success"], 2)
        self.assertIsNone(self.state.claim_twitter_tv("C", "reply"))
        self.assertIsNotNone(self.state.claim_twitter("C", "reply"))
        self.state.release_twitter("C", "reply")
        link = self.client.chat_postMessage.call_args_list[0].kwargs["text"]
        self.assertIn(TV_HINT, link)

    def test_no_videos_posts_notice_and_consumes_tv(self):
        self.http.getresponse.return_value = response(tweet(102))
        self.send(LINK, thread_ts="root")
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
        self.send(LINK, thread_ts="root")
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
        self.assertIn(HINT, notice["text"])

    def test_tv_and_thread_claims_are_independent(self):
        state = State(":memory:")
        self.addCleanup(state.db.close)
        state.save("C", "reply", twitter=(Context("C", "root", True), "102"))
        self.assertIsNotNone(state.claim_twitter_tv("C", "reply"))
        state.release_twitter_tv("C", "reply")
        state.consume_twitter_tv("C", "reply")
        self.assertIsNone(state.claim_twitter_tv("C", "reply"))
        self.assertIsNotNone(state.claim_twitter("C", "reply"))
        state.release_twitter("C", "reply")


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
        self.assertEqual(twitter_videos.urls(posts), [VIDEO1, VIDEO2])

    def test_direct_twitter_video_is_for_worker_not_normal_listener(self):
        url = parse(VIDEO1)
        self.assertEqual(video_site(url), "video.twimg.com")
        self.assertIsNone(video_listener.match(url, {}))
