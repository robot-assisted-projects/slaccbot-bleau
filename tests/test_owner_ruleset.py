import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class OwnerRulesetTest(unittest.TestCase):
    def test_saved_owner_approval_policy(self):
        owners = [
            line.strip()
            for line in (ROOT / ".github/CODEOWNERS").read_text().splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertEqual(owners, ["* @fine-fiddle"])

        policy = json.loads((ROOT / "owner-ruleset.json").read_text())
        self.assertEqual(policy["enforcement"], "active")
        refs = policy["conditions"]["ref_name"]
        self.assertEqual(refs["include"], ["refs/heads/main"])
        self.assertEqual(refs.get("exclude", []), [])
        self.assertEqual(policy.get("bypass_actors", []), [])

        rule = next(r for r in policy["rules"] if r["type"] == "pull_request")
        params = rule["parameters"]
        self.assertGreaterEqual(params["required_approving_review_count"], 1)
        self.assertTrue(params["require_code_owner_review"])
        self.assertTrue(params["dismiss_stale_reviews_on_push"])


if __name__ == "__main__":
    unittest.main()
