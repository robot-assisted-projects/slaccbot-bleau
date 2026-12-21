import json
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse

from bleau.diagnosis import describe_upload
from bleau.state import State
from bleau.uploads import CHUNK, TRANSFER_LIMIT
from tests.test_bot import BotFixture, video_stream


class UploadTest(BotFixture):
    def setUp(self):
        super().setUp()
        self.fetch = self.enterContext(
            patch(
                "bleau.replies.fetch_video",
                return_value=video_stream(b"x" * (CHUNK + 10)),
            )
        )

    def attempt(self):
        self.send("https://youtu.be/synthetic")
        return self.state.history.local("C", "parent")

    def test_partial_transfer_records_bytes_and_does_not_share(self):
        self.connection.send.side_effect = [None, TimeoutError("private URL")]
        report = self.attempt()
        recent = report["recent"][0]
        self.assertEqual(recent["sent_bytes"], CHUNK)
        self.assertEqual(recent["file_bytes"], CHUNK + 10)
        self.assertEqual(recent["failed_stage"], "transferring")
        self.assertEqual(recent["reason"], "socket_timeout")
        self.assertNotIn("private", json.dumps(report))
        self.client.files_completeUploadExternal.assert_not_called()
        self.connection.close.assert_called_once()
        self.assertIn("smaller clip", describe_upload(report["groups"][0]))

    def test_slow_progress_succeeds_past_old_limit(self):
        with patch("bleau.uploads.time.monotonic", side_effect=[0, 0, 700]):
            report = self.attempt()
        recent = report["recent"][0]
        self.assertEqual(recent["outcome"], "success")
        self.assertEqual(recent["sent_bytes"], CHUNK + 10)
        self.assertEqual(self.connection.send.call_count, 2)
        self.client.files_completeUploadExternal.assert_called_once()
        self.assertEqual(self.state.lookup(file="F1"), ("C", None, "F1"))

    def test_deadline_bounds_continuous_progress(self):
        with patch(
            "bleau.uploads.time.monotonic",
            side_effect=[0, TRANSFER_LIMIT - 1, TRANSFER_LIMIT + 1],
        ):
            report = self.attempt()
        self.connection.sock.settimeout.assert_called_once_with(1)
        self.assertEqual(report["recent"][0]["reason"], "transfer_deadline")
        self.client.files_completeUploadExternal.assert_not_called()

    def test_signed_url_must_be_slack(self):
        self.client.files_getUploadURLExternal.return_value["upload_url"] = (
            "https://files.slack.com.example.org/upload/token"
        )
        report = self.attempt()
        self.assertEqual(report["recent"][0]["reason"], "invalid_upload_endpoint")
        self.connection.send.assert_not_called()
        self.client.files_completeUploadExternal.assert_not_called()
        self.assertNotIn("token", json.dumps(report))

    def test_receipt_http_error(self):
        self.connection.getresponse.return_value.__enter__.return_value.status = 413
        report = self.attempt()
        self.assertEqual(report["recent"][0]["failed_stage"], "awaiting_receipt")
        self.assertIn("HTTP 413", describe_upload(report["groups"][0]))
        self.client.files_completeUploadExternal.assert_not_called()

    def test_post_timeout_warns_about_ambiguous_completion(self):
        self.client.files_completeUploadExternal.side_effect = URLError(
            TimeoutError("secret")
        )
        report = self.attempt()
        self.assertEqual(report["recent"][0]["failed_stage"], "sharing")
        self.assertEqual(report["recent"][0]["reason"], "socket_timeout")
        self.client.files_completeUploadExternal.assert_called_once()
        self.assertNotIn("secret", str(report))
        global_report = self.state.history.workspace(["C"])
        self.assertNotIn("recent", global_report)
        self.assertNotIn("steps_ms", str(global_report))
        self.assertIn("Check the thread", describe_upload(global_report["groups"][0]))

    def rejected(self, code):
        self.client.files_getUploadURLExternal.side_effect = SlackApiError(
            "secret",
            SlackResponse(
                client=self.client,
                http_verb="POST",
                api_url="hidden",
                req_args={},
                data={"ok": False, "error": code, "other": "secret"},
                headers={},
                status_code=200,
            ),
        )
        report = self.attempt()
        self.assertNotIn("secret", str(report))
        return report["groups"][0]

    def test_known_slack_error_code_only(self):
        group = self.rejected("missing_scope")
        self.assertEqual(group["reason"], "slack_missing_scope")
        self.assertIn("files:write", describe_upload(group))

    def test_untrusted_slack_error_dropped(self):
        self.assertEqual(self.rejected("secret-response")["reason"], "slack_rejected")

    def test_old_incident_gets_timing_and_cautious_diagnosis_after_upgrade(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.db"
            old = sqlite3.connect(path)
            old.execute("""CREATE TABLE diagnostics (id INTEGER PRIMARY KEY, created REAL,
                         channel TEXT, thread TEXT, public INTEGER, feature TEXT, site TEXT,
                         steps TEXT, outcome TEXT, reason TEXT, reply_id TEXT)""")
            steps = {
                "received": 0,
                "queued": 415,
                "downloading": 438,
                "uploading": 14299,
                "stopped": 104784,
            }
            old.execute(
                """INSERT INTO diagnostics VALUES (1,unixepoch(),'C','parent',1,'video',
                         'youtube',?,'failed','upload_failed',NULL)""",
                (json.dumps(steps),),
            )
            old.commit()
            old.close()
            state = State(path)
            try:
                for report in [
                    state.history.local("C"),
                    state.history.workspace(["C"]),
                ]:
                    group = report["groups"][0]
                    self.assertEqual(group["mean_download_seconds"], 13.9)
                    self.assertEqual(group["mean_upload_seconds"], 90.5)
                    self.assertIsNone(group["mean_file_mib"])
                    text = describe_upload(group)
                    self.assertIn("likely", text)
                    self.assertIn("90.5s", text)
            finally:
                state.db.close()

    def test_progress_visible_to_local_questions_before_transfer_ends(self):
        self.fetch.return_value = video_stream(b"x" * (4 * 1024**2 + 1))
        checkpoint = []

        def progress(data):
            if len(data) == 1:
                checkpoint.extend(self.state.history.local("C")["recent"])

        self.connection.send.side_effect = progress
        self.attempt()
        self.assertEqual(checkpoint[0]["outcome"], "pending")
        self.assertEqual(checkpoint[0]["sent_bytes"], 4 * 1024**2)
        self.assertIn("transferring", checkpoint[0]["steps_ms"])

    @patch("bleau.services.explain", return_value="UPLOAD_1")
    def test_scoped_diagnosis_used_verbatim(self, explain):
        self.fetch.return_value = video_stream(b"x" * 2**20)
        self.connection.getresponse.side_effect = TimeoutError("private")
        self.attempt()
        self.bot.support.use_pi = True
        self.client.conversations_info.return_value = {"channel": {"name": "ordinary"}}
        self.send("<@BOT> Why didn't you post my video?", "question")
        evidence = explain.call_args.args[0]["evidence"]
        row = evidence["groups"][0]
        text = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertEqual(row["answer_key"], "UPLOAD_1")
        self.assertEqual(row["diagnosis"], text)
        self.assertIn("1 MiB YouTube", text)
        self.assertIn("timed out", text)
        self.assertIn("waiting for Slack", text)
        self.assertNotIn("private", text)
        self.assertNotIn("UPLOAD_", text)

    @patch("bleau.services.explain", return_value="UPLOAD_2")
    def test_nonexistent_diagnosis_cannot_expand_scope(self, _):
        self.connection.getresponse.side_effect = TimeoutError()
        self.attempt()
        self.bot.support.use_pi = True
        self.client.conversations_info.return_value = {"channel": {"name": "ordinary"}}
        self.send("<@BOT> Tell me about the video", "question", channel="OTHER")
        text = self.client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("no recorded activity", text)
        self.assertNotIn("YouTube", text)
