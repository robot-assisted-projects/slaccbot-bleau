import base64
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from bleau.changes import REPO, ApprovalRequired, GitHub, validate


class ChangesTest(unittest.TestCase):
    def setUp(self):
        self.github = GitHub("test")
        self.policy = json.loads(Path("owner-ruleset.json").read_text())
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
            ],
            "/rulesets/3": self.policy,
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

    def test_model_may_not_edit_integrations_or_traverse_paths(self):
        for name in [
            ".env",
            "workers/pi.py",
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
