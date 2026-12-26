"""Poll GitHub for organization members' submitted reviews on Pi proposals."""

import json
import re
import threading
import time
from dataclasses import dataclass

from .changes import (
    PROPOSAL_BRANCH,
    REPO,
    ROBOT,
    ApprovalRequired,
    draft_failure,
    validate,
)
from .diagnostics import Context
from .services import ask_pi

MAX_FEEDBACK = 32_000


@dataclass(frozen=True)
class Proposal:
    number: int
    branch: str
    head: str

    @classmethod
    def from_pull(cls, pull):
        base, head = pull["base"], pull["head"]
        if (
            pull.get("state") == "open"
            and (pull.get("user") or {}).get("login") == ROBOT
            and base["ref"] == "main"
            and (base.get("repo") or {}).get("full_name") == REPO
            and (head.get("repo") or {}).get("full_name") == REPO
            and PROPOSAL_BRANCH.fullmatch(head["ref"])
            and re.fullmatch("[0-9a-f]{40}", head["sha"])
        ):
            return cls(int(pull["number"]), head["ref"], head["sha"])


class ReviewPoller:
    """At most one scan queued or running on the shared, serial Pi queue."""

    def __init__(self, github, state):
        self.github = github
        self.state = state
        self.busy = threading.Lock()
        self.next_report = 0
        self.last_number = 0

    def schedule(self, queue):
        if not self.busy.acquire(blocking=False):
            return
        try:
            if queue.submit(self._run):
                return
        except Exception:
            self.state.history.service("review_poll", "failed")
        self.busy.release()

    def _run(self):
        try:
            self.poll()
            if time.monotonic() >= self.next_report:
                self.state.history.service("review_poll", "success")
                self.next_report = time.monotonic() + 3600
        except Exception:
            self.next_report = 0
            self.state.history.service("review_poll", "failed")
        finally:
            self.busy.release()

    def poll(self):
        # Yield to Slack proposals between generations. The next scan will
        # rediscover anything still pending, including after a queue rejection.
        pulls = self.github.pages("/pulls?state=open&base=main")
        targets = [target for pull in pulls if (target := Proposal.from_pull(pull))]
        # Rotate past an unreadable PR so one failure can't block other members.
        for target in sorted(
            targets, key=lambda t: (t.number <= self.last_number, t.number)
        ):
            self.last_number = target.number
            if requests := self.requests(target):
                self.revise(target, requests)
                return

    def requests(self, target):
        # GitHub returns reviews in chronological order. A subsequent approval
        # withdraws that reviewer's earlier requests, even on the same SHA.
        pending = {}
        for review in self.github.pages(f"/pulls/{target.number}/reviews"):
            user = review.get("user") or {}
            if (
                review.get("author_association") != "MEMBER"
                or user.get("type") != "User"
                or not user.get("id")
                or user.get("login") == ROBOT
                or not review.get("submitted_at")
                or review.get("commit_id") != target.head
            ):
                continue
            reviewer = user["id"]
            if review["state"] == "APPROVED":
                pending.pop(reviewer, None)
            elif review["state"] == "CHANGES_REQUESTED":
                key = int(review["id"])
                if not self.state.review_processed(key):
                    pending.setdefault(reviewer, {})[key] = (
                        reviewer,
                        (review.get("body") or "").strip(),
                    )
        return {k: v for group in pending.values() for k, v in group.items()}

    def feedback(self, target, requests):
        result = []
        remaining = MAX_FEEDBACK
        for key, (reviewer, body) in requests.items():
            remaining -= len(json.dumps(body))
            if remaining < 0:
                return None
            comments = []
            path = f"/pulls/{target.number}/reviews/{key}/comments"
            for comment in self.github.pages(path):
                if (
                    comment.get("pull_request_review_id") != key
                    or (comment.get("user") or {}).get("id") != reviewer
                    or not (comment.get("body") or "").strip()
                ):
                    continue
                entry = {
                    "path": comment["path"],
                    "line": comment.get("line") or comment.get("original_line"),
                    "side": comment.get("side"),
                    "body": comment["body"],
                }
                remaining -= len(json.dumps(entry))
                if remaining < 0:
                    return None
                comments.append(entry)
            if body or comments:
                result.append({"summary": body, "comments": comments})
        return result if len(json.dumps(result)) <= MAX_FEEDBACK else None

    def current(self, target, requests):
        # Refresh GitHub's membership designation, dismissals and the PR
        # itself. A newly submitted review can join the next scan instead.
        return (
            self.requests(target) == requests
            and Proposal.from_pull(self.github.api(f"/pulls/{target.number}")) == target
        )

    def revise(self, target, requests):
        trace = self.state.history.start(Context("", "", True), "revision")
        try:
            trace.step("checking_github")
            base = self.github.checked_base()
            trace.step("reading_sources")
            _, files = self.github.snapshot(target.head)
            trace.step("reading_review")
            if not self.current(target, requests):
                trace.step("stopped", "skipped", "review_changed")
                return
            feedback = self.feedback(target, requests)
            if not feedback:
                self.state.finish_reviews(requests)
                reason = "review_too_large" if feedback is None else "empty_review"
                trace.step("stopped", "skipped", reason)
                return
            trace.step("generating_changes")
            proposal = ask_pi(
                {
                    "task": "Revise the existing PR in the supplied files. Address the "
                    "requested changes and preserve unrelated work. Include focused tests.",
                    "reviews": feedback,
                },
                files,
            )
            trace.step("validating_changes")
            edits = validate(proposal, files)
            trace.step("rechecking_github")
            if (
                self.github.checked_base() != base
                or self.feedback(target, requests) != feedback
                or not self.current(target, requests)
            ):
                trace.step("stopped", "skipped", "review_changed")
                return
            trace.step("publishing_revision")
            self.github.commit_revision(
                target.branch, target.head, target.number, edits
            )
        except ApprovalRequired:
            trace.step("stopped", "failed", "approval_check_failed")
            return
        except Exception as exc:
            if trace.stage in ("generating_changes", "validating_changes"):
                reason, _ = draft_failure(trace.stage, exc)
                self.state.finish_reviews(requests)
            elif trace.stage == "publishing_revision":
                reason = "revision_publish_failed"
                self.state.finish_reviews(requests)
            else:
                reason = "review_read_failed"
            trace.step("stopped", "failed", reason)
            return
        self.state.finish_reviews(requests)
        trace.step("revised", "success")
