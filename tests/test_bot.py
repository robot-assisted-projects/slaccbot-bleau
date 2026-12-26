import json
import tomllib
import unittest
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from unittest.mock import ANY, Mock, patch

from bleau.bot import Bot
from bleau.channels import MODIFICATIONS
from bleau.replies import HINT
from bleau.services import MediaFailure, VideoStream
from bleau.state import State


def video_stream(data):
    return nullcontext(VideoStream(len(data), BytesIO(data)))


class Synchronous:
    def submit(self, fn, *args):
        fn(*args)
        return True


class BotFixture(unittest.TestCase):
    def setUp(self):
        # Offline by default. Thread tests install their own HTTP fixtures.
        self.enterContext(
            patch("bleau.fxtwitter.HTTPSConnection", side_effect=TimeoutError)
        )
        self.fxthreads = self.enterContext(
            patch("bleau.fxthreads.HTTPSConnection", side_effect=TimeoutError)
        )
        self.client = Mock()
        self.client.chat_postMessage.return_value = {"ts": "reply"}
        self.client.conversations_info.return_value = {
            "channel": {"name": MODIFICATIONS}
        }
        self.client.files_getUploadURLExternal.return_value = {
            "file_id": "F1",
            "upload_url": "https://files.slack.com/upload/v1/private",
        }
        self.client.files_completeUploadExternal.return_value = {
            "files": [{"id": "F1"}]
        }
        self.connection = self.enterContext(
            patch("bleau.uploads.http.client.HTTPSConnection")
        ).return_value
        self.connection.getresponse.return_value.__enter__.return_value.status = 200
        self.github = Mock()
        self.github.draft.return_value = "https://github.com/example/a/pull/7"
        self.settings = tomllib.loads(Path("listeners.toml").read_text())
        self.state = State(":memory:")
        self.addCleanup(self.state.db.close)
        self.bot = Bot(
            self.client, self.state, self.settings, "team", "BOT", self.github
        )
        self.bot.quick = self.bot.media = self.bot.proposals = Synchronous()
        self.bot.previews = self.bot.notices = Synchronous()
        self.bot.support.queue = Synchronous()

    def click(self, action, ts="reply", event_id="click", **changes):
        payload = dict(
            type="block_actions",
            team={"id": "team"},
            user={"id": "member"},
            channel={"id": "C"},
            container={"type": "message", "channel_id": "C", "message_ts": ts},
            message={"ts": ts, "user": "BOT"},
            actions=[{"type": "button", "action_id": action}],
        )
        self.bot.handle_action(payload | changes, event_id)

    def send(self, text, event_id="event", **extra):
        event = dict(
            channel_type="channel",
            channel="C",
            ts="parent",
            user="user",
            text=text,
            type="message",
        )
        self.bot.handle(dict(event=event | extra, team_id="team", event_id=event_id))


class BotTest(BotFixture):
    @patch("bleau.fxtwitter.read", return_value=[])
    def test_slack_threads_and_retries(self, read):
        for _ in range(2):
            self.send(
                "<https://twitter.com/slug/status/4?a=1&amp;b=2|Twitter> https://x.com/slug/status/4?s=other",
                thread_ts="root",
            )
        read.assert_called_once_with(
            "4", requests=self.bot.replies.twitter_reads, issues=[]
        )
        self.client.chat_postMessage.assert_called_once()
        reply = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual((reply["channel"], reply["thread_ts"]), ("C", "root"))
        self.assertIn("Unrolling", reply["text"])
        self.client.chat_update.assert_called_once()
        reply = self.client.chat_update.call_args.kwargs
        self.assertEqual((reply["channel"], reply["ts"]), ("C", "reply"))
        self.assertIn("xnotme.com/i/status/4", reply["text"])
        self.assertNotIn("b=2", str(reply))
        self.assertIn("Retry thread", str(reply["blocks"]))
        self.client.reactions_add.assert_not_called()
        self.assertEqual(self.state.lookup("C", "reply"), ("C", "reply", None))

    def test_archive_link(self):
        self.send(
            "See (https://www.nytimes.com/story?token=secret#hash).",
            channel_type="group",
        )
        self.assertEqual(
            self.client.chat_postMessage.call_args.kwargs["text"],
            "<https://archive.is/newest/https://www.nytimes.com/story>\n" + HINT,
        )

    def test_spoofed_hosts_and_non_posts(self):
        self.send(
            "https://twitter.com.evil.test/x https://notwsj.com/a https://evil@x.com/x https://x.com:8080/post https://[bad/ https://youtube.com/playlist?list=123 https://www.reddit.com/r/videos/"
        )
        self.assertFalse(self.client.mock_calls)

    @patch("bleau.replies.fetch_video", return_value=video_stream(b"mp4"))
    def test_denylist_is_independent(self, fetch):
        for config in self.settings.values():
            self.assertEqual(config["channels"], [])
            self.assertEqual(config["users"], [])
        self.settings["twitter"]["channels"] = ["C"]
        self.settings["archive"]["users"] = ["user"]
        self.send(
            "https://nytimes.com/a https://x.com/a https://youtu.be/test", thread_ts="t"
        )
        self.client.chat_postMessage.assert_not_called()
        self.client.files_getUploadURLExternal.assert_called_once_with(
            filename="video.mp4", length=3
        )
        self.connection.send.assert_called_once_with(b"mp4")
        self.client.files_completeUploadExternal.assert_called_once_with(
            channel_id="C",
            thread_ts="t",
            initial_comment=HINT,
            files=[{"id": "F1", "title": "Video"}],
        )
        self.settings["video"]["users"] = ["user"]
        self.send("https://youtu.be/test", "again")
        fetch.assert_called_once()

    @patch("bleau.replies.fetch_video", side_effect=MediaFailure("no_video"))
    def test_video_candidates(self, fetch):
        for n, link in enumerate(
            [
                "instagram.com/reel/abc/",
                "www.youtube.com/shorts/a",
                "tiktok.com/@someone/video/123",
                "vm.tiktok.com/abc",
                "old.reddit.com/r/test/comments/abc/title",
                "www.reddit.com/r/cats/s/abc",
                "v.redd.it/test",
                "reddit.com/comments/123",
                "vimeo.com/123",
                "streamable.com/abc",
                "clips.twitch.tv/Test",
                "www.dailymotion.com/video/test",
            ]
        ):
            self.send("https://" + link, str(n))
            fetch.assert_called_with("https://" + link)
        self.client.files_getUploadURLExternal.assert_not_called()

    def test_delete_hint_uses_real_emoji(self):
        self.assertIn("❌", HINT)
        self.assertNotIn("react with x", HINT)

    def test_only_owned_replies_deleted(self):
        self.state.save("C", "reply")
        item = {"type": "message", "channel": "C", "ts": "reply"}
        self.send("", "a", type="reaction_added", reaction="heart", item=item)
        self.send(
            "", "b", type="reaction_added", reaction="x", item_user="other", item=item
        )
        self.client.reactions_get.return_value = {"message": {"user": "BOT"}}
        self.send(
            "", "c", type="reaction_added", reaction="x", item=item | {"ts": "pr"}
        )
        self.client.chat_delete.assert_not_called()
        self.send("", "d", type="reaction_added", reaction="x", item=item)
        self.client.chat_delete.assert_called_once_with(channel="C", ts="reply")
        self.assertIsNone(self.state.lookup("C", "reply"))

    def test_video_share_delayed(self):
        self.state.save("C", file="F1")
        self.client.reactions_get.return_value = {
            "message": {"user": "BOT", "files": [{"id": "F1"}]}
        }
        self.send(
            "",
            type="reaction_added",
            reaction="x",
            item={"type": "message", "channel": "C", "ts": "reply"},
        )
        self.client.files_delete.assert_called_once_with(file="F1")
        self.client.chat_delete.assert_called_once_with(channel="C", ts="reply")

    def test_file_reaction(self):
        self.state.save("C", "ts", "F1")
        self.send(
            "", type="reaction_added", reaction="x", item={"type": "file", "file": "F1"}
        )
        self.client.files_delete.assert_called_once_with(file="F1")

    def test_future_dm_route_cannot_propose_or_reply(self):
        manifest = json.loads(Path("slack-manifest.json").read_text())
        self.assertIn(
            "message.im", manifest["settings"]["event_subscriptions"]["bot_events"]
        )
        self.assertIn("im:history", manifest["oauth_config"]["scopes"]["bot"])
        self.assertFalse(
            manifest["features"]["app_home"]["messages_tab_read_only_enabled"]
        )
        self.bot.direct_message = Mock()
        self.send("<@BOT> change https://x.com/test", channel_type="im")
        self.bot.direct_message.assert_called_once()
        self.github.draft.assert_not_called()
        self.assertFalse(self.client.mock_calls)

    def test_reject_unauthorized_requests(self):
        self.bot.handle(dict(team_id="wrong", event_id="a", event={"type": "message"}))
        for n, extra in enumerate(
            [
                dict(bot_id="bot"),
                dict(app_id="app"),
                dict(user="BOT"),
                dict(channel_type="mpim"),
                dict(subtype="message_changed"),
                dict(user_team="external"),
            ]
        ):
            self.send("<@BOT> change", str(n), **extra)
        self.send("Please change this @Slaccbot Bleau")
        self.client.conversations_info.assert_not_called()
        self.client.conversations_info.return_value = {
            "channel": {"name": "slaccbot_bleau"}
        }
        self.send("<@BOT> change", "wrong")
        self.assertIn(
            "automatic summary", self.client.chat_postMessage.call_args.kwargs["text"]
        )
        self.client.chat_postMessage.reset_mock()
        self.client.conversations_info.return_value = {
            "channel": {"name": MODIFICATIONS, "is_ext_shared": True}
        }
        self.send("<@BOT> change", "external")
        self.github.draft.assert_not_called()
        self.client.chat_postMessage.assert_not_called()

    def test_mention_to_draft_in_same_channel(self):
        self.send("<@BOT> improve this")
        self.github.draft.assert_called_once_with("improve this", step=ANY)
        posts = [c.kwargs for c in self.client.chat_postMessage.call_args_list]
        self.assertTrue(
            any(
                p["thread_ts"] is None
                and p["channel"] == "C"
                and "/pull/7" in p["text"]
                for p in posts
            )
        )
        self.send("<@BOT> do it again", "too-soon")
        self.github.draft.assert_called_once()
        self.send("<@BOT> another", "new-user", user="different")
        self.assertEqual(self.github.draft.call_count, 2)

    def test_join_all_pages_and_new_public_channels(self):
        self.client.conversations_list.side_effect = [
            {
                "channels": [{"id": "A", "is_member": True}],
                "response_metadata": {"next_cursor": "next"},
            },
            {"channels": [{"id": "B"}, {"id": "C", "is_private": True}]},
        ]
        self.bot.subscribe()
        self.client.conversations_join.assert_called_once_with(channel="B")
        self.send("", type="channel_created", channel={"id": "D"})
        self.client.conversations_join.assert_called_with(channel="D")
