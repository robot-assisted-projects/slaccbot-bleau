import unittest

from slack_sdk.errors import SlackApiError

from bleau.replies import HINT
from tests.test_bot import BotFixture

HOST = "https://example.slack.com"
CHANNEL = "C010DE9TQJH"
TS = "1798164955.689719"
DIGITS = "1798164955689719"
LINK = f"{HOST}/archives/{CHANNEL}/p{DIGITS}?thread_ts={TS}&amp;cid={CHANNEL}"


class SlackLinkTest(BotFixture):
    def setUp(self):
        super().setUp()
        self.client.conversations_history.return_value = {
            "messages": [
                {
                    "ts": TS,
                    "files": [
                        {
                            "mimetype": "image/png",
                            "url_private": "https://files.slack.com/files-pri/T-F/one.png",
                            "title": "One",
                        },
                        {
                            "mimetype": "image/jpeg",
                            "url_private": "https://files.slack.com/files-pri/T-F/two.jpg",
                            "name": "two.jpg",
                        },
                    ],
                }
            ]
        }
        self.client.conversations_replies.return_value = {"messages": []}

    def test_slack_permalink_unrolls_images_and_records_reply(self):
        self.send(
            f"{LINK} {HOST}/archives/{CHANNEL}/p{DIGITS}?cid={CHANNEL}",
            "slack-one",
        )
        self.client.conversations_history.assert_called_once_with(
            channel=CHANNEL,
            latest=TS,
            oldest=TS,
            inclusive=True,
            limit=1,
        )
        self.client.conversations_replies.assert_not_called()
        self.client.chat_postMessage.assert_called_once()
        kwargs = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(kwargs["channel"], "C")
        self.assertEqual(kwargs["thread_ts"], "parent")
        self.assertEqual(kwargs["text"], f"Images from the linked Slack message\n{HINT}")
        self.assertFalse(kwargs["unfurl_links"])
        self.assertFalse(kwargs["unfurl_media"])
        self.assertEqual(
            kwargs["blocks"],
            [
                {
                    "type": "image",
                    "image_url": "https://files.slack.com/files-pri/T-F/one.png",
                    "alt_text": "One",
                },
                {
                    "type": "image",
                    "image_url": "https://files.slack.com/files-pri/T-F/two.jpg",
                    "alt_text": "two.jpg",
                },
                {
                    "type": "context",
                    "elements": [{"type": "plain_text", "text": HINT}],
                },
            ],
        )
        self.assertEqual(self.state.lookup("C", "reply"), ("C", "reply", None))
        entry = self.state.history.local("C")["recent"][0]
        self.assertEqual(
            (entry["feature"], entry["site"], entry["outcome"]),
            ("slack", "slack.com", "success"),
        )
        self.assertIn("reading_message", entry["steps_ms"])
        self.assertIn("posting", entry["steps_ms"])

    def test_thread_reply_permalink_reads_only_target_message(self):
        parent = "1798164950.000001"
        reply = "1798164960.000002"
        digits = reply.replace(".", "")
        self.client.conversations_replies.return_value = {
            "messages": [
                {
                    "ts": parent,
                    "files": [
                        {
                            "mimetype": "image/png",
                            "url_private": "https://files.slack.com/files-pri/T-F/parent.png",
                        }
                    ],
                },
                {
                    "ts": reply,
                    "files": [
                        {
                            "mimetype": "image/png",
                            "url_private": "https://files.slack.com/files-pri/T-F/reply.png",
                            "title": "Reply",
                        }
                    ],
                },
            ]
        }
        self.send(
            f"{HOST}/archives/{CHANNEL}/p{digits}?thread_ts={parent}",
            "reply-one",
        )
        self.client.conversations_history.assert_not_called()
        self.client.conversations_replies.assert_called_once_with(
            channel=CHANNEL,
            ts=parent,
            oldest=reply,
            latest=reply,
            inclusive=True,
            limit=15,
        )
        blocks = self.client.chat_postMessage.call_args.kwargs["blocks"]
        self.assertEqual(
            [b for b in blocks if b["type"] == "image"],
            [
                {
                    "type": "image",
                    "image_url": "https://files.slack.com/files-pri/T-F/reply.png",
                    "alt_text": "Reply",
                }
            ],
        )

    def test_only_safe_image_files_are_unrolled_and_count_is_bounded(self):
        files = [
            {
                "mimetype": "text/plain",
                "url_private": "https://files.slack.com/a.txt",
            },
            {
                "mimetype": "image/svg+xml",
                "url_private": "https://files.slack.com/a.svg",
            },
            {
                "mimetype": "image/png",
                "url_private": "https://evil.test/a.png",
            },
            {
                "mimetype": "image/png",
                "url_private": "https://files.slack.com/files-pri/T-F/ok.png",
                "title": "",
            },
            {
                "mimetype": "image/png",
                "url_private": "https://files.slack.com/files-pri/T-F/deleted.png",
                "mode": "tombstone",
            },
        ]
        files.extend(
            {
                "mimetype": "image/png",
                "url_private": f"https://files.slack.com/files-pri/T-F/{i}.png",
            }
            for i in range(12)
        )
        self.client.conversations_history.return_value = {
            "messages": [{"ts": TS, "files": files}]
        }
        self.send(LINK, "filter")
        blocks = self.client.chat_postMessage.call_args.kwargs["blocks"]
        images = [b for b in blocks if b["type"] == "image"]
        self.assertEqual(len(images), 10)
        self.assertEqual(
            images[0],
            {
                "type": "image",
                "image_url": "https://files.slack.com/files-pri/T-F/ok.png",
                "alt_text": "Image",
            },
        )

    def test_no_images_and_unavailable_messages_skip(self):
        self.client.conversations_history.return_value = {
            "messages": [{"ts": TS, "text": "no files"}]
        }
        self.send(LINK, "no-images")
        self.client.chat_postMessage.assert_not_called()
        entry = self.state.history.local("C")["recent"][0]
        self.assertEqual(
            (entry["outcome"], entry["reason"]), ("skipped", "no_images")
        )
        self.client.conversations_history.side_effect = SlackApiError(
            "missing", {"error": "message_not_found"}
        )
        self.send(LINK, "unavailable")
        self.client.chat_postMessage.assert_not_called()
        entry = self.state.history.local("C")["recent"][0]
        self.assertEqual(
            (entry["outcome"], entry["reason"]),
            ("skipped", "message_unavailable"),
        )

    def test_only_slack_archive_permalinks_match_and_exclusions_apply(self):
        for n, link in enumerate(
            [
                "https://slack.com/archives/C010DE9TQJH/p1798164955689719",
                "https://example.slack.com.evil.test/archives/C010DE9TQJH/p1798164955689719",
                f"{HOST}/archives/{CHANNEL}/p123",
                f"{HOST}/archives/{CHANNEL}/p1798164955689719?thread_ts=bad",
                f"{HOST}/archives/{CHANNEL}/p1798164955689719/extra",
                f"{HOST}/archives/{CHANNEL}/",
            ]
        ):
            self.send(link, f"bad-{n}")
        self.client.conversations_history.assert_not_called()
        self.client.chat_postMessage.assert_not_called()
        self.settings["slack"]["channels"] = ["C"]
        self.send(LINK, "excluded")
        self.client.conversations_history.assert_not_called()
