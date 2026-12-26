import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from bleau.changes import REPO, ROBOT, ApprovalRequired, GitHub
from bleau.reviews import MAX_FEEDBACK, ReviewPoller
from bleau.state import State
from tests.test_bot import Synchronous

HEAD = "1" * 40
BRANCH = "bleau/" + "a" * 20
MEMBER = {"id": 12, "login": "any-member", "type": "User"}
SOURCES = {"bleau/sample.py": "value = 1"}
NEW = {"bleau/sample.py": "value = 2"}


def review(key=23, **changes):
    return {
        "id": key,
        "commit_id": HEAD,
        "submitted_at": "2026-12-25T05:01:02Z",
        "state": "CHANGES_REQUESTED",
        "author_association": "MEMBER",
        "user": MEMBER,
        "body": "Fix the value",
    } | changes


def inline(**changes):
    return {
        "user": MEMBER,
        "pull_request_review_id": 23,
        "path": "bleau/sample.py",
        "line": 1,
        "side": "RIGHT",
        "body": "Use two",
    } | changes


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.path = (
            Path(self.enterContext(tempfile.TemporaryDirectory())) / "state.sqlite"
        )
        self.state = State(self.path)
        self.addCleanup(self.state.db.close)
        self.github = GitHub("test")
        self.github.checked_base = Mock(return_value="protected-main")
        self.github.snapshot = Mock(return_value=("tree", SOURCES))
        self.github.api = self.api
        self.poller = ReviewPoller(self.github, self.state)
        self.pi = self.enterContext(patch("bleau.reviews.ask_pi", return_value=NEW))
        self.pull = {
            "number": 5,
            "draft": True,
            "user": {"login": ROBOT},
            "state": "open",
            "head": {"repo": {"full_name": REPO}, "ref": BRANCH, "sha": HEAD},
            "base": {"repo": {"full_name": REPO}, "ref": "main"},
        }
        self.reviews = [review()]
        self.comments = {23: [inline()]}
        self.writes = []
        self.result = {"data": {"createCommitOnBranch": {"commit": {"oid": "2" * 40}}}}

    def api(self, url, **body):
        path, query = urlsplit(url).path, parse_qs(urlsplit(url).query)
        if body:
            self.writes.append((url, body))
            return self.result
        if path == "/pulls/5":
            return self.pull
        self.assertEqual(query["per_page"], ["100"])
        start = (int(query["page"][0]) - 1) * 100
        if path == "/pulls":
            self.assertEqual(query["state"], ["open"])
            self.assertEqual(query["base"], ["main"])
            rows = [self.pull]
        elif path == "/pulls/5/reviews":
            rows = self.reviews
        else:
            self.assertRegex(path, r"^/pulls/5/reviews/\d+/comments$")
            rows = self.comments.get(int(path.split("/")[-2]), [])
        return rows[start : start + 100]

    def report(self):
        return self.state.db.execute(
            "SELECT outcome, reason FROM diagnostics WHERE feature='revision' ORDER BY id DESC LIMIT 1"
        ).fetchone()

    def test_existing_draft_uses_reviewed_files_and_conditional_commit_once(self):
        self.poller.poll()
        self.github.snapshot.assert_called_once_with(HEAD)
        self.assertEqual(self.github.checked_base.call_count, 2)
        request, files = self.pi.call_args.args
        self.assertEqual(files, SOURCES)
        self.assertEqual(
            request["reviews"],
            [
                {
                    "summary": "Fix the value",
                    "comments": [
                        {
                            "path": "bleau/sample.py",
                            "line": 1,
                            "side": "RIGHT",
                            "body": "Use two",
                        }
                    ],
                }
            ],
        )
        [(path, data)] = self.writes
        self.assertEqual(path, "/graphql")
        self.assertIn("createCommitOnBranch", data["query"])
        inputs = data["variables"]["input"]
        self.assertEqual(
            inputs["branch"], {"repositoryNameWithOwner": REPO, "branchName": BRANCH}
        )
        self.assertEqual(inputs["expectedHeadOid"], HEAD)
        [file] = inputs["fileChanges"]["additions"]
        self.assertEqual(base64.b64decode(file["contents"]).decode(), NEW[file["path"]])
        self.assertEqual(self.report(), ("success", None))
        self.assertNotIn("Fix the value", "".join(self.state.db.iterdump()))
        self.state.db.close()
        reopened = State(self.path)
        self.addCleanup(reopened.db.close)
        again = ReviewPoller(self.github, reopened)
        again.poll()
        self.pi.assert_called_once()
        self.pull["head"]["sha"] = "2" * 40
        self.pull["draft"] = False
        self.reviews.append(review(99, commit_id="2" * 40, body="Another change"))
        again.poll()
        self.assertEqual(len(self.writes), 2)
        self.assertEqual(
            self.writes[-1][1]["variables"]["input"]["expectedHeadOid"], "2" * 40
        )
        self.assertNotIn("Fix the value", str(self.pi.call_args))

    def test_member_inline_only_and_multiple_requests_exclude_others(self):
        self.reviews = [review(n, state="COMMENTED") for n in range(100)]
        self.reviews.extend(
            [
                review(body=None),
                review(26, user=MEMBER | {"id": 16}, body="Another member"),
                review(27, author_association="COLLABORATOR", body="outside"),
            ]
        )
        self.comments[23] = [
            inline(user={"id": 56}, body="outside") for _ in range(100)
        ]
        self.comments[23].extend(
            [inline(pull_request_review_id=27, body="wrong"), inline()]
        )
        self.poller.poll()
        feedback = self.pi.call_args.args[0]["reviews"]
        self.assertEqual(len(feedback), 2)
        self.assertIn("Use two", str(feedback))
        self.assertIn("Another member", str(feedback))
        self.assertNotIn("outside", str(feedback))
        self.assertNotIn("wrong", str(feedback))
        self.assertEqual(len(self.writes), 1)

    def test_only_current_submitted_change_requests_from_members(self):
        for fields in (
            [
                {"author_association": v}
                for v in ("OWNER", "COLLABORATOR", "CONTRIBUTOR", "NONE", None)
            ]
            + [{"state": s} for s in ("COMMENTED", "APPROVED", "PENDING", "DISMISSED")]
            + [
                {"user": None},
                {"user": MEMBER | {"login": ROBOT}},
                {"user": MEMBER | {"type": "Bot"}},
                {"submitted_at": None},
                {"commit_id": "3" * 40},
            ]
        ):
            with self.subTest(fields=fields):
                self.reviews = [review(**fields)]
                self.poller.poll()
        self.reviews = [review(), review(24, state="APPROVED")]
        self.poller.poll()
        self.github.checked_base.assert_not_called()
        self.pi.assert_not_called()
        self.assertFalse(self.writes)

    def test_only_robot_owned_proposals_in_this_repo(self):
        good = self.pull
        for changes in [
            {"user": {"login": "outsider"}},
            {"state": "closed"},
            {"head": good["head"] | {"repo": {"full_name": "fork/repo"}}},
            {"head": good["head"] | {"repo": None}},
            {"head": good["head"] | {"ref": "main"}},
            {"head": good["head"] | {"ref": BRANCH + "/other"}},
            {"base": good["base"] | {"ref": "staging"}},
            {"base": good["base"] | {"repo": {"full_name": "other/repo"}}},
        ]:
            self.pull = good | changes
            self.poller.poll()
        self.pi.assert_not_called()
        self.assertFalse(self.writes)

    def test_abort_if_review_or_target_changes_during_generation(self):
        for change in (
            lambda: self.reviews[0].update(author_association="COLLABORATOR"),
            lambda: self.reviews[0].update(state="DISMISSED"),
            lambda: self.reviews[0].update(body="different"),
            lambda: self.comments[23][0].update(body="edited"),
            lambda: self.pull["head"].update(sha="3" * 40),
            lambda: self.pull.update(state="closed"),
            lambda: self.reviews.append(review(24)),
        ):
            self.reviews = [review()]
            self.comments[23] = [inline()]
            self.pull["state"] = "open"
            self.pull["head"]["sha"] = HEAD
            self.pi.side_effect = lambda *_: change() or NEW
            self.poller.poll()
            self.assertEqual(self.report(), ("skipped", "review_changed"))
            self.assertFalse(self.state.review_processed(23))
            self.assertFalse(self.writes)

    def test_owner_protection_still_required(self):
        self.github.checked_base.side_effect = [
            ApprovalRequired(),
            "base",
            ApprovalRequired(),
        ]
        self.poller.poll()
        self.pi.assert_not_called()
        self.poller.poll()
        self.pi.assert_called_once()
        self.assertFalse(self.writes)
        self.assertEqual(self.report(), ("failed", "approval_check_failed"))

    def test_media_worker_revision_uses_existing_proposal_branch(self):
        path = "workers/media.py"
        self.github.snapshot.return_value = ("tree", {path: "old = True"})
        self.pi.return_value = {path: "revised = True"}
        self.poller.poll()
        self.assertEqual(self.pi.call_args.args[1][path], "old = True")
        [(_, body)] = self.writes
        commit = body["variables"]["input"]
        self.assertEqual(commit["branch"]["branchName"], BRANCH)
        self.assertEqual(commit["fileChanges"]["additions"][0]["path"], path)

    def test_reject_unsafe_edits_without_repeating_on_each_poll(self):
        self.pi.return_value = {".github/CODEOWNERS": "* @other"}
        self.poller.poll()
        self.poller.poll()
        self.pi.assert_called_once()
        self.assertFalse(self.writes)
        self.assertEqual(self.report(), ("failed", "invalid_proposal"))

    def test_feedback_size_and_empty_reviews(self):
        self.comments.clear()
        for key, body, reason in [
            (21, " ", "empty_review"),
            (22, "a" * MAX_FEEDBACK, "review_too_large"),
        ]:
            self.reviews = [review(key, body=body)]
            self.poller.poll()
            self.assertTrue(self.state.review_processed(key))
            self.assertEqual(self.report(), ("skipped", reason))
        self.pi.assert_not_called()

    def test_bad_review_read_does_not_starve_next_pr(self):
        def read(url, **body):
            if url.startswith("/pulls?"):
                return [self.pull | {"number": 4}, self.pull]
            if url.startswith("/pulls/4/reviews?"):
                raise OSError()
            return self.api(url, **body)

        self.github.api = read
        self.poller.schedule(Synchronous())
        self.pi.assert_not_called()
        self.poller.schedule(Synchronous())
        self.pi.assert_called_once()
        self.assertEqual(len(self.writes), 1)

    def test_membership_loss_during_snapshot_stops_before_pi(self):
        def snapshot(head):
            self.reviews[0]["author_association"] = "NONE"
            return "tree", SOURCES

        self.github.snapshot.side_effect = snapshot
        self.poller.poll()
        self.pi.assert_not_called()
        self.assertFalse(self.writes)
        self.assertEqual(self.report(), ("skipped", "review_changed"))

    def test_new_review_can_retry_after_no_edits(self):
        self.pi.side_effect = [{}, NEW]
        self.poller.poll()
        self.assertEqual(self.report(), ("failed", "no_changes"))
        self.reviews.append(review(48, body="Use two instead"))
        self.poller.poll()
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(
            self.pi.call_args.args[0]["reviews"],
            [{"summary": "Use two instead", "comments": []}],
        )

    def test_ambiguous_publication_never_forces_or_reposts(self):
        self.result = {"errors": [{"message": "sensitive"}]}
        self.poller.poll()
        self.poller.poll()
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.report(), ("failed", "revision_publish_failed"))
        self.assertNotIn("sensitive", "".join(self.state.db.iterdump()))

    def test_schedule_survives_full_queue_and_outage_without_piling_up(self):
        queue = Mock()
        queue.submit.side_effect = [False, True]
        for _ in range(3):
            self.poller.schedule(queue)
        self.assertEqual(queue.submit.call_count, 2)
        with patch.object(self.github, "api", side_effect=OSError("secret")):
            queue.submit.call_args.args[0]()
        self.poller.schedule(Synchronous())
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(
            self.state.db.execute(
                "SELECT outcome FROM diagnostics WHERE reason='review_poll' ORDER BY id"
            ).fetchall(),
            [("failed",), ("success",)],
        )

    @patch("bleau.changes.urlopen")
    def test_graphql_endpoint_and_branch_guard(self, urlopen):
        github = GitHub("test")
        with self.assertRaises(ApprovalRequired):
            github.commit_revision("main", HEAD, 5, NEW)
        urlopen.assert_not_called()
        urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(
            self.result
        )
        github.commit_revision(BRANCH, HEAD, 5, NEW)
        req = urlopen.call_args.args[0]
        self.assertEqual(req.full_url, "https://api.github.com/graphql")
        self.assertEqual(req.get_method(), "POST")
