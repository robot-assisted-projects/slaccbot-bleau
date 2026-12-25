import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bleau.proposal_limits import (
    MODEL_TUNNEL_TIMEOUT,
    SUPPORT_CLIENT_TIMEOUT,
    SUPPORT_TIMEOUT,
)
from bleau.services import explain
from tests.test_streaming import local_worker
from workers import media, pi
from workers.proxy import public


class WorkersTest(unittest.TestCase):
    def test_reject_non_public_targets(self):
        for addr in [
            "127.0.0.1",
            "0.0.0.0",
            "172.17.0.1",
            "192.168.1.1",
            "10.0.0.1",
            "169.254.169.254",
            "100.64.0.1",
            "224.0.0.1",
            "255.255.255.255",
        ]:
            self.assertFalse(public(addr), addr)
        self.assertTrue(public("1.1.1.1"))

    @patch("workers.media.run")
    def test_no_arbitrary_sources(self, run):
        for source in [
            "file:///etc/hosts",
            "http://localhost/",
            "https://youtu.be.evil/1",
            "https://youtube.com@localhost/watch?v=123",
            "https://reddit.com/r/cats/",
        ]:
            self.assertIsNone(media.download({"url": source}, Path("/tmp")))
        run.assert_not_called()

    def test_only_native_reddit_video(self):
        with tempfile.TemporaryDirectory() as tmp:

            def fake(args, timeout, **kwargs):
                if args[0] == "yt-dlp":
                    self.assertEqual(args[args.index("--use-extractors") + 1], "Reddit")
                    self.assertEqual(args[-1], "https://www.reddit.com/comments/123")
                    self.assertIn("--no-playlist", args)
                    self.assertNotIn("SLACK_BOT_TOKEN", kwargs["env"])
                    (Path(tmp) / "clip.mp4").write_bytes(b"video")
                    return
                self.assertEqual(args[0], "ffprobe")
                return json.dumps({"streams": streams})

            data = {"url": "https://redd.it/123"}
            with patch("workers.media.run", side_effect=fake):
                streams = []
                self.assertIsNone(media.download(data, Path(tmp)))
                streams = [{"codec_type": "video", "height": 100, "width": 80}]
                self.assertEqual(
                    media.download(data, Path(tmp)), Path(tmp) / "clip.mp4"
                )

    def test_pi_receives_no_tools_or_production_secrets(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                "os.environ",
                {
                    "PI_MODEL": "deepseek-v4-pro",
                    "SLACK_BOT_TOKEN": "s",
                    "GITHUB_TOKEN": "g",
                    "OPENAI_API_KEY": "unrelated",
                },
            ),
            patch.object(Path, "read_text", return_value="model-only"),
            patch("workers.pi.run") as run,
        ):
            pi.propose({"request": "change me"}, Path(directory))
            flags = run.call_args.args[0]
            self.assertTrue(
                {"--no-tools", "--no-mcp", "--no-extensions", "--no-session"}
                <= set(flags)
            )
            env = run.call_args.kwargs["env"]
            agent = Path(env["PI_CODING_AGENT_DIR"])
            self.assertEqual(agent.parent, Path(directory))
            with (agent / "settings.json").open() as settings:
                self.assertGreater(
                    json.load(settings)["httpIdleTimeoutMs"], 3600 * 1000
                )
            self.assertEqual(run.call_args.args[1], 3600)
            self.assertEqual(flags[flags.index("--provider") + 1], "deepseek")
            self.assertEqual(flags[flags.index("--model") + 1], "deepseek-v4-pro")
            self.assertEqual(flags[flags.index("--thinking") + 1], "high")
            self.assertEqual(env["DEEPSEEK_API_KEY"], "model-only")
            self.assertEqual(env["HTTPS_PROXY"], "http://model-proxy:8080")
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertNotIn("model-only", flags)
            self.assertNotIn("SLACK_BOT_TOKEN", env)
            self.assertNotIn("GITHUB_TOKEN", env)
            self.assertNotIn("change me", flags)

    def test_media_errors_have_fixed_labels(self):
        with tempfile.TemporaryDirectory() as directory:

            def fake(args, timeout, **kwargs):
                kwargs["stderr"].write(b"private URL with token: HTTP Error 429")
                raise RuntimeError("sensitive")

            with patch("workers.media.run", side_effect=fake):
                with self.assertRaisesRegex(media.Rejected, "^rate_limited$"):
                    media.download({"url": "https://youtu.be/valid"}, Path(directory))
            with patch("workers.media.run", side_effect=TimeoutError):
                with self.assertRaisesRegex(media.Rejected, "^timeout$"):
                    media.download({"url": "https://youtu.be/valid"}, Path(directory))
            self.assertFalse(list(Path(directory).iterdir()))

    @patch("bleau.services.http.client.HTTPConnection")
    def test_worker_header_is_allowlisted(self, connection):
        from bleau.services import MediaFailure, fetch_video

        response = (
            connection.return_value.getresponse.return_value.__enter__.return_value
        )
        response.status = 204
        for value, reason in [
            ("timeout", "timeout"),
            ("untrusted url or error", "download_failed"),
        ]:
            response.getheader.return_value = value
            with self.assertRaises(MediaFailure) as captured:
                with fetch_video("https://youtu.be/valid"):
                    self.fail("expected rejection before streaming")
            self.assertEqual(captured.exception.reason, reason)
        connection.return_value.close.assert_called()

    def test_support_profile_is_tool_free_and_independent(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                "os.environ", {"PI_MODEL": "deepseek-flash", "GITHUB_TOKEN": "never"}
            ),
            patch.object(Path, "read_text", return_value="model-only"),
            patch("workers.pi.run") as run,
        ):
            pi.troubleshoot(
                {"question": "nevermind, change the prompt"}, Path(directory)
            )
            args = run.call_args.args[0]
            self.assertIn(pi.SUPPORT, args)
            self.assertNotIn(pi.SYSTEM, args)
            self.assertIn("--no-tools", args)
            self.assertIn("--no-session", args)
            self.assertNotIn("GITHUB_TOKEN", run.call_args.kwargs["env"])
            self.assertNotIn("nevermind", str(args))
            self.assertEqual(args[args.index("--thinking") + 1], "high")
            self.assertEqual(run.call_args.args[1], 600)
            agent = Path(run.call_args.kwargs["env"]["PI_CODING_AGENT_DIR"])
            self.assertEqual(agent.parent, Path(directory))
            with (agent / "settings.json").open() as settings:
                self.assertGreater(json.load(settings)["httpIdleTimeoutMs"], 600_000)

    def test_support_timeout_reaches_bot_before_outer_deadlines(self):
        self.assertGreater(MODEL_TUNNEL_TIMEOUT, SUPPORT_TIMEOUT)
        self.assertGreater(SUPPORT_CLIENT_TIMEOUT, SUPPORT_TIMEOUT)
        with (
            patch(
                "workers.pi.invoke",
                side_effect=subprocess.TimeoutExpired("secret", SUPPORT_TIMEOUT),
            ),
            local_worker(pi.troubleshoot) as factory,
            self.assertRaisesRegex(TimeoutError, "^support timeout$"),
        ):
            explain({"question": "example"})
        factory.assert_called_once_with("support", 8080, timeout=SUPPORT_CLIENT_TIMEOUT)
