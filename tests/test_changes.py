import base64
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from bleau.changes import REPO, ApprovalRequired, GitHub, validate
from bleau.proposal_limits import (
    MODEL_TUNNEL_TIMEOUT,
    PROPOSAL_CLIENT_TIMEOUT,
    PROPOSAL_REQUEST_BYTES,
    PROPOSAL_SOURCE_BYTES,
    PROPOSAL_TIMEOUT,
)
from bleau.services import ask_pi
from tests.test_bot import BotFixture
from tests.test_streaming import local_worker
from workers import pi


class ChangesTest(unittest.TestCase):
    def setUp(self):
        self.github = GitHub("test")
        self.policy = json.loads(Path("owner-ruleset.json").read_text())
        self.history = json.loads(Path("main-history-ruleset.json").read_text())
        self.login = "robot-assistant"
        self.owner = Path(".github/CODEOWNERS").read_text()
        self.writes = []
        self.github.api = self.api

    def api(self, path, **body):
        if body:
            self.writes.append((path, body))
            return {"sha": "sha", "number": 7}
        data = {
            "/user": {"login": self.login},
            "/git/ref/heads/main": {"object": {"sha": "base"}},
            "/contents/.github/CODEOWNERS?ref=base": {
                "content": base64.b64encode(self.owner.encode())
            },
            "/collaborators/fine-fiddle/permission": {"permission": "admin"},
            "/rules/branches/main": [
                dict(r, ruleset_source=REPO, ruleset_id=3) for r in self.policy["rules"]
            ]
            + [
                dict(r, ruleset_source=REPO, ruleset_id=4)
                for r in self.history["rules"]
            ],
            "/rulesets/3": self.policy,
            "/rulesets/4": self.history,
            "/git/trees/base?recursive=1": {
                "sha": "tree",
                "truncated": False,
                "tree": [
                    {
                        "path": "bleau/bot.py",
                        "sha": "example",
                        "mode": "100644",
                        "size": 10,
                    },
                    {"path": ".env"},
                    {"path": "workers/pi.py"},
                    {"path": ".github/CODEOWNERS"},
                ],
            },
            "/git/blobs/example": {"content": base64.b64encode(b"print(123)")},
        }
        return data[path]

    @patch("bleau.changes.ask_pi", return_value={"bleau/bot.py": "print(42)"})
    def test_only_draft_on_fresh_branch(self, pi):
        self.policy["bypass_actors"] = [
            {"actor_type": "DeployKey", "bypass_mode": "always"}
        ]
        self.assertEqual(
            self.github.draft("sample"), f"https://github.com/{REPO}/pull/7"
        )
        pi.assert_called_once_with("sample", {"bleau/bot.py": "print(123)"})
        self.assertEqual(
            [p for p, b in self.writes],
            ["/git/trees", "/git/commits", "/git/refs", "/pulls"],
        )
        pr = self.writes[-1][1]
        self.assertTrue(pr["draft"])
        self.assertEqual(pr["base"], "main")
        self.assertTrue(pr["head"].startswith("bleau/"))
        self.assertEqual(self.writes[2][1]["ref"], "refs/heads/" + pr["head"])

    @patch("bleau.changes.ask_pi")
    def test_unprotected_refuses_before_model_call(self, pi):
        self.login = "someone"
        with self.assertRaises(ApprovalRequired):
            self.github.draft("test")
        self.login = "robot-assistant"
        self.owner += "\n*.py @someone"
        with self.assertRaises(ApprovalRequired):
            self.github.draft("test")
        self.owner = "* @fine-fiddle"
        self.policy["bypass_actors"] = [{"actor_type": "Team"}]
        with self.assertRaises(ApprovalRequired):
            self.github.draft("test")
        self.policy["bypass_actors"] = []
        self.policy["rules"] = []
        with self.assertRaises(ApprovalRequired):
            self.github.draft("test")
        pi.assert_not_called()
        self.assertFalse(self.writes)

    def test_deploy_key_does_not_exempt_the_robot(self):
        key = {"actor_type": "DeployKey", "actor_id": None, "bypass_mode": "always"}
        self.policy["bypass_actors"] = [key]
        self.assertEqual(self.github.checked_base(), "base")
        for entry in [
            {"actor_type": "User", "actor_id": 357545019, "bypass_mode": "always"},
            {"actor_type": "RepositoryRole", "actor_id": 5, "bypass_mode": "always"},
            {**key, "bypass_mode": "exempt"},
        ]:
            for bypass in [[entry], [key, entry]]:
                self.policy["bypass_actors"] = bypass
                with self.subTest(bypass=bypass), self.assertRaises(ApprovalRequired):
                    self.github.checked_base()
        del self.policy["bypass_actors"]
        with self.assertRaises(ApprovalRequired):
            self.github.checked_base()

    def test_deploy_key_requires_independent_history_protection(self):
        key = {"actor_type": "DeployKey", "bypass_mode": "always"}
        self.policy["bypass_actors"] = [key]
        clean = self.history
        for override in [
            {"enforcement": "evaluate"},
            {"bypass_actors": [key]},
            {"rules": [{"type": "deletion"}]},
            {"rules": [{"type": "non_fast_forward"}]},
            {"rules": []},
        ]:
            self.history = {**clean, **override}
            with self.subTest(override=override), self.assertRaises(ApprovalRequired):
                self.github.checked_base()

    def test_original_policy_works_without_an_extra_ruleset(self):
        self.history["rules"] = []
        self.assertEqual(self.github.checked_base(), "base")

    def test_history_protection_removed_during_draft(self):
        self.policy["bypass_actors"] = [
            {"actor_type": "DeployKey", "bypass_mode": "always"}
        ]

        def remove_rule(*args):
            self.history["rules"] = []
            return {"bleau/bot.py": "print(42)"}

        with (
            patch("bleau.changes.ask_pi", side_effect=remove_rule),
            self.assertRaises(ApprovalRequired),
        ):
            self.github.draft("test")
        self.assertFalse(self.writes)

    def test_protection_rechecked(self):
        def change(*args):
            self.policy["rules"] = []
            return {"bleau/bot.py": "print(42)"}

        with (
            patch("bleau.changes.ask_pi", side_effect=change),
            self.assertRaises(ApprovalRequired),
        ):
            self.github.draft("test")
        self.assertFalse(self.writes)

    def test_snapshot_prompt_and_validator_include_only_media_workers(self):
        allowed = {"workers/media.py", "workers/threads_video.py"}
        tree = self.api("/git/trees/base?recursive=1")
        tree["tree"] = [
            {"path": str(p), "mode": "100644", "sha": "example", "size": 10}
            for p in Path("workers").glob("*.py")
        ]
        blob = self.api("/git/blobs/example")
        with patch.object(self.github, "api", side_effect=[tree, blob, blob]):
            _, files = self.github.snapshot("base")
        self.assertEqual(set(files), allowed)
        for path in allowed:
            self.assertIn(path, pi.SYSTEM)
            with self.assertRaises(SyntaxError):
                validate({path: "broken = ("}, files)
        edits = dict.fromkeys(allowed, "value = 1")
        self.assertEqual(validate(edits, files), edits)

    def test_model_may_not_edit_integrations_or_traverse_paths(self):
        for name in [
            ".env",
            "workers/pi.py",
            "workers/http_worker.py",
            "workers/proxy.py",
            "workers/another.py",
            "workers/media.py/../pi.py",
            "workers/threads_video.py.bak",
            "deploy/deploy.py",
            "requirements-media.txt",
            "secrets/github",
            ".github/CODEOWNERS",
            "bleau/../example.py",
            "bleau/.git/hooks/pre-receive",
            "/bleau/test.py",
            ".github/workflows/deploy.yml",
            "Dockerfile",
            "slack-manifest.json",
            "compose.yaml",
        ]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate({name: "hello"}, {})
        for edits in [
            {},
            {"bleau/a.py": ""},
            {"bleau/a.py": "x" * 49000},
            {"README.md": "same"},
        ]:
            with self.assertRaises(ValueError):
                validate(edits, {"README.md": "same"})
        with self.assertRaises(SyntaxError):
            validate({"bleau/a.py": "("}, {})

    def test_never_executes_proposals(self):
        source = {"bleau/a.py": "raise Exception('do not run')"}
        self.assertEqual(validate(source, {}), source)

    def test_source_limit_leaves_room_for_growth(self):
        tree = self.api("/git/trees/base?recursive=1")
        with patch.object(self.github, "api", return_value=tree) as api:
            tree["tree"][0]["size"] = 1_000_001
            with self.assertRaises(ValueError):
                self.github.snapshot("base")
            api.assert_called_once()
            tree["tree"][0]["size"] = 1_000_000
            api.side_effect = [tree, self.api("/git/blobs/example")]
            self.assertIn("bleau/bot.py", self.github.snapshot("base")[1])

    def test_full_snapshot_with_json_escaping_and_feedback_reaches_pi(self):
        self.assertEqual(PROPOSAL_SOURCE_BYTES, 1_000_000)
        files = {"README.md": "\x1f" * 999_998, "listeners.toml": "é"}
        request = {"reviews": [{"summary": "a" * 31_950}]}
        with (
            patch("workers.pi.invoke", return_value=b"{}") as invoke,
            local_worker(pi.propose, max_request_bytes=PROPOSAL_REQUEST_BYTES),
        ):
            self.assertEqual(ask_pi(request, files), {})
        self.assertEqual(
            invoke.call_args.args[0], {"request": request, "sources": files}
        )

    def test_worker_rejects_one_extra_source_byte_before_model(self):
        files = {"README.md": "x" * 999_999, "listeners.toml": "é"}
        with patch("workers.pi.invoke") as invoke:
            with self.assertRaisesRegex(pi.Rejected, "source_too_large"):
                pi.propose({"sources": files}, None)
            invoke.assert_not_called()


class ProposalFailures(BotFixture):
    def setUp(self):
        super().setUp()
        self.github = self.bot.github = GitHub("test")
        self.github.checked_base = Mock(return_value="base")
        self.github.snapshot = Mock(return_value=("tree", {"bleau/a.py": "x = 1"}))
        self.github.api = Mock(side_effect=RuntimeError("secret"))

    def test_worker_timeout_reaches_slack_without_request_or_error_text(self):
        self.assertEqual(PROPOSAL_TIMEOUT, 3600)
        self.assertGreater(MODEL_TUNNEL_TIMEOUT, PROPOSAL_TIMEOUT)
        self.assertGreater(PROPOSAL_CLIENT_TIMEOUT, PROPOSAL_TIMEOUT)
        with (
            patch(
                "workers.pi.invoke",
                side_effect=subprocess.TimeoutExpired("secret", PROPOSAL_TIMEOUT),
            ) as invoke,
            local_worker(pi.propose) as factory,
            self.assertLogs("bleau.bot", "ERROR") as logs,
        ):
            self.send("<@BOT> secret")
        self.assertEqual(invoke.call_args.args[-1], PROPOSAL_TIMEOUT)
        factory.assert_called_once_with("pi", 8080, timeout=PROPOSAL_CLIENT_TIMEOUT)
        self.github.api.assert_not_called()
        report = self.state.history.local("C")["recent"][0]
        self.assertEqual(report["reason"], "proposal_timeout")
        self.assertIn("generating_changes", report["steps_ms"])
        self.assertNotIn("validating_changes", report["steps_ms"])
        messages = str(self.client.chat_postMessage.call_args_list)
        self.assertIn("ran out of time", messages)
        self.assertNotIn("secret", messages + str(report) + str(logs.output))

    def test_draft_failure_reasons_are_specific_and_sanitized(self):
        for i, (proposal, reason) in enumerate(
            [
                ({}, "no_changes"),
                ({"bleau/a.py": "x = ("}, "invalid_proposal"),
                (RuntimeError("secret"), "proposal_worker_failed"),
                ({"bleau/a.py": "x = 2"}, "draft_publish_failed"),
            ]
        ):
            with (
                self.subTest(reason=reason),
                patch("bleau.changes.ask_pi", side_effect=[proposal]),
                self.assertLogs("bleau.bot", "ERROR"),
            ):
                self.send("<@BOT> example", str(i), user=f"member{i}")
                result = self.state.history.local("C")["recent"][0]
                self.assertEqual(result["reason"], reason)
                self.assertNotIn(
                    "secret",
                    str(result) + str(self.client.chat_postMessage.call_args_list),
                )
        self.github.api.assert_called_once()
