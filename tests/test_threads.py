import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bleau.channels import MODIFICATIONS, TROUBLESHOOTING
from bleau.diagnostics import DAY, Context
from bleau.state import State
from tests.test_bot import BotFixture


class FollowupTest(BotFixture):
    def setUp(self):
        super().setUp()
        self.client.conversations_info.return_value = {
            "channel": {"name": "ordinary", "is_private": False}
        }
        self.client.conversations_replies.return_value = {"messages": []}
        self.bot.support.use_pi = True
        self.explain = self.enterContext(
            patch("bleau.services.explain", return_value="Slack upload failed.")
        )
        self.clock = self.enterContext(patch("time.time", return_value=100000))
        self.context = Context("C", "parent", True)

    def start(self, **extra):
        self.send("<@BOT> What happened?", "start", **extra)
        self.clock.return_value += 105
        self.client.chat_postMessage.reset_mock()
        self.explain.reset_mock()

    def follow(self, text="What else would you log?", key="follow", **extra):
        self.send(text, key, **({"thread_ts": "parent", "ts": key} | extra))

    def test_untagged_followup_keeps_channel_scope_and_only_last_addressed_pair(self):
        self.send("https://x.com/source", "source", ts="original-link")
        self.start()
        self.client.conversations_replies.return_value = {
            "messages": [
                {"ts": "parent", "user": "user", "text": "<@BOT> What happened?"},
                {
                    "ts": "unrelated",
                    "thread_ts": "parent",
                    "user": "user",
                    "text": "unrelated",
                },
                {
                    "ts": "bystander",
                    "thread_ts": "parent",
                    "user": "someone",
                    "text": "other sensitive",
                },
                {
                    "ts": "reply",
                    "thread_ts": "parent",
                    "user": "BOT",
                    "text": "Slack upload failed. https://example.org/private",
                },
            ]
        }
        self.client.chat_postMessage.return_value = {"ts": "answer2"}
        self.follow()
        self.follow()  # same Slack event retried
        self.explain.assert_called_once()
        payload = self.explain.call_args.args[0]
        self.assertEqual(payload["question"], "What else would you log?")
        self.assertEqual(payload["evidence"]["scope"], "channel")
        self.assertEqual(payload["evidence"]["by_feature"]["twitter"]["success"], 1)
        self.assertIn("What happened?", payload["previous_exchange"]["question"])
        self.assertIn("Slack upload failed", payload["previous_exchange"]["answer"])
        for term in ("example.org", "sensitive", "unrelated", "<@BOT>"):
            self.assertNotIn(term, json.dumps(payload))
        self.client.conversations_replies.assert_called_once_with(
            channel="C",
            ts="parent",
            oldest="parent",
            latest="reply",
            inclusive=True,
            limit=15,
        )
        self.client.chat_postMessage.assert_called_once()
        self.assertEqual(
            self.client.chat_postMessage.call_args.kwargs["thread_ts"], "parent"
        )
        prev = self.state.threads.previous(self.context, "user")
        self.assertEqual((prev.question_ts, prev.answer_ts), ("follow", "answer2"))
        self.assertNotIn("What happened", " ".join(self.state.db.iterdump()))
        self.github.draft.assert_not_called()

    def test_started_in_existing_thread_stays_there(self):
        self.send("https://x.com/source", "elsewhere", ts="different")
        self.start(thread_ts="parent", ts="first-mention")
        self.follow()
        report = self.explain.call_args.args[0]["evidence"]
        self.assertEqual(report["scope"], "thread")
        self.assertEqual(report["groups"], [])

    def test_repeat_mention_also_preserves_original_scope(self):
        self.start()
        self.follow("<@BOT> What happened next?")
        self.assertEqual(self.explain.call_args.args[0]["evidence"]["scope"], "channel")

    @patch("bleau.services.probe", return_value="reachable")
    def test_workspace_followup_remains_aggregated(self, _):
        self.bot.channels.troubleshooting_id = "C"
        self.client.conversations_info.return_value = {
            "channel": {"name": TROUBLESHOOTING, "is_private": False}
        }
        self.client.conversations_list.return_value = {
            "channels": [{"id": "C", "is_private": False}]
        }
        self.start()
        self.follow()
        report = self.explain.call_args.args[0]["evidence"]
        self.assertEqual(report["scope"], "public workspace")
        self.assertNotIn("recent", report)

    def test_no_ambient_followups_or_new_proposals(self):
        self.start()
        for n, extra in enumerate(
            [
                {"user": "another"},
                {"user_team": "other"},
                {"channel": "D"},
                {"thread_ts": "not-parent"},
                {"user": "BOT"},
                {"app_id": "app"},
                {"bot_id": "bot"},
                {"channel_type": "im"},
                {"channel_type": "group"},
                {"subtype": "thread_broadcast"},
                {"subtype": "message_changed"},
            ]
        ):
            self.follow(key=str(n), **extra)
        self.follow("<@OTHER> what do you think?", "someone-else")
        self.send("a new message", "new")
        self.client.conversations_info.return_value = {
            "channel": {"name": MODIFICATIONS}
        }
        self.follow("change the code", "renamed")
        self.client.chat_postMessage.assert_not_called()
        self.client.conversations_replies.assert_not_called()
        self.github.draft.assert_not_called()
        self.explain.assert_not_called()

    def test_draft_acknowledgements_do_not_open_conversations(self):
        self.client.conversations_info.return_value = {
            "channel": {"name": MODIFICATIONS}
        }
        self.start()
        self.follow("modify something again")
        self.github.draft.assert_called_once()
        self.client.chat_postMessage.assert_not_called()
        self.explain.assert_not_called()

    def test_link_replies_keep_normal_listener_behavior(self):
        self.send("https://x.com/video", "source")
        self.follow("just chatting", "chat")
        self.explain.assert_not_called()
        self.start()
        self.follow("<https://x.com/next>", "link")
        self.explain.assert_not_called()
        self.assertIn(
            "xnotme.com", self.client.chat_postMessage.call_args.kwargs["text"]
        )

    def test_missing_history_still_answers(self):
        self.start()
        self.client.conversations_replies.side_effect = RuntimeError("sensitive")
        self.follow()
        payload = self.explain.call_args.args[0]
        self.assertNotIn("previous_exchange", payload)
        self.assertEqual(payload["evidence"]["scope"], "channel")
        self.client.chat_postMessage.assert_called_once()

    def test_edited_or_wrong_author_context_is_ignored(self):
        self.start()
        self.client.conversations_replies.return_value = {
            "messages": [
                {
                    "ts": "parent",
                    "user": "user",
                    "edited": {"ts": "x"},
                    "text": "unsafe edit",
                },
                {
                    "ts": "reply",
                    "thread_ts": "parent",
                    "user": "different",
                    "text": "unsafe answer",
                },
            ]
        }
        self.follow()
        self.assertNotIn("previous_exchange", self.explain.call_args.args[0])

    def test_unanswered_or_expired_thread_does_not_trigger(self):
        self.client.chat_postMessage.side_effect = RuntimeError("unavailable")
        with self.assertRaises(RuntimeError):
            self.start()
        self.assertIsNone(self.state.threads.previous(self.context, "user"))
        self.client.chat_postMessage.side_effect = None
        self.clock.return_value += 16
        self.send("<@BOT> second attempt", "retry")
        self.clock.return_value += DAY
        self.explain.reset_mock()
        self.follow()
        self.explain.assert_not_called()
        self.client.conversations_replies.assert_not_called()


class ThreadStorageTest(unittest.TestCase):
    def test_survives_restart_and_idle_cleanup(self):
        ctx = Context("C", "root", True)
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("time.time", return_value=100000) as clock,
        ):
            path = Path(directory) / "db"
            state = State(path)
            state.threads.remember(ctx, "user", "channel", "q", "a")
            state.db.close()
            reopened = State(path)
            try:
                self.assertEqual(
                    reopened.threads.previous(ctx, "user").scope, "channel"
                )
                clock.return_value += DAY
                self.assertIsNone(reopened.threads.previous(ctx, "user"))
                reopened.purge()
                self.assertFalse(
                    reopened.db.execute("SELECT * FROM support_threads").fetchall()
                )
            finally:
                reopened.db.close()
