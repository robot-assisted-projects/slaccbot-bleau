"""Trusted GitHub client. The model supplies file contents only, never git operations."""

import base64
import json
import re
import secrets
import tomllib
from urllib.request import Request, urlopen

from .proposal_limits import PROPOSAL_SOURCE_BYTES, PROPOSAL_TIMEOUT
from .services import ask_pi

REPO = "robot-assisted-projects/slaccbot-bleau"
OWNER = "fine-fiddle"
ROBOT = "robot-assistant"
PROPOSAL_BRANCH = re.compile(r"bleau/[a-f0-9]{20}")

COMMIT_REVISION = """
mutation Revise($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input: $input) { commit { oid } }
}
"""


class ApprovalRequired(Exception):
    pass


class NoChanges(ValueError):
    pass


def draft_failure(stage, exc):
    """Return only fixed diagnostic codes and messages, never worker or API text."""
    if stage in ("checking_github", "rechecking_github"):
        return (
            "github_check_failed",
            "I couldn't complete the GitHub access and review checks.",
        )
    if stage == "reading_sources":
        return "source_read_failed", "I couldn't load the repository files for Pi."
    if stage == "generating_changes":
        if isinstance(exc, TimeoutError):
            return (
                "proposal_timeout",
                f"Pi ran out of time preparing the draft. Try a smaller request (limit {PROPOSAL_TIMEOUT // 60} minutes).",
            )
        if isinstance(exc, ValueError):
            return (
                "invalid_proposal",
                "Pi returned an unreadable draft. Try a smaller request.",
            )
        return (
            "proposal_worker_failed",
            "I couldn't get a complete response from the Pi worker.",
        )
    if stage == "validating_changes":
        if isinstance(exc, NoChanges):
            return (
                "no_changes",
                "Pi proposed no changes. Try specifying the feature and expected behavior.",
            )
        return (
            "invalid_proposal",
            "Pi's draft failed the file or syntax checks. Try a smaller request.",
        )
    if stage == "publishing_draft":
        return (
            "draft_publish_failed",
            "I couldn't confirm publication. Check GitHub before retrying.",
        )
    return "draft_failed", "I couldn't prepare this draft."


def editable(path):
    # The media image also runs the shared HTTP server. Only the two
    # downloader modules are in scope for proposals and review revisions.
    return path in {
        "listeners.toml",
        "README.md",
        "workers/media.py",
        "workers/threads_video.py",
    } or bool(
        re.fullmatch(
            r"(?:bleau|tests)/(?:[a-z_][a-z_0-9]*/)*[a-z_][a-z_0-9]*\.py", path
        )
    )


def validate(edits, sources):
    if edits == {}:
        raise NoChanges("empty change")
    if not isinstance(edits, dict) or not 1 <= len(edits) <= 10:
        raise ValueError("expected 1 to 10 changed files")
    changes = {}
    for path, content in edits.items():
        if (
            not editable(path)
            or not isinstance(content, str)
            or not content.strip()
            or len(content.encode()) > 48_000
            or "\0" in content
        ):
            raise ValueError("invalid proposed file")
        if content != sources.get(path):
            if path.endswith(".py"):
                compile(content, path, "exec", dont_inherit=True)
            elif path.endswith(".toml"):
                tomllib.loads(content)
            changes[path] = content
    if not changes:
        raise NoChanges("empty change")
    return changes


class GitHub:
    def __init__(self, token):
        self.token = token

    def api(self, path, **body):
        prefix = "" if path in ("/user", "/graphql") else "/repos/" + REPO
        req = Request(
            "https://api.github.com" + prefix + path,
            json.dumps(body).encode() if body else None,
            headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
            },
        )
        with urlopen(req, timeout=20) as response:
            return json.load(response)

    def pages(self, path):
        separator = "&" if "?" in path else "?"
        for page in range(1, 11):
            rows = self.api(f"{path}{separator}per_page=100&page={page}")
            if not isinstance(rows, list):
                raise ValueError("expected GitHub list")
            yield from rows
            if len(rows) < 100:
                return
        raise ValueError("GitHub result too large")

    def commit_revision(self, branch, head, number, edits):
        """Only append to the exact commit reviewed, even if a push races us."""
        if not PROPOSAL_BRANCH.fullmatch(branch):
            raise ApprovalRequired("unexpected revision branch")
        additions = [
            {"path": path, "contents": base64.b64encode(text.encode()).decode()}
            for path, text in edits.items()
        ]
        result = self.api(
            "/graphql",
            query=COMMIT_REVISION,
            variables={
                "input": {
                    "branch": {"repositoryNameWithOwner": REPO, "branchName": branch},
                    "expectedHeadOid": head,
                    "message": {"headline": f"Address review feedback on PR #{number}"},
                    "fileChanges": {"additions": additions},
                }
            },
        )
        if (
            result.get("errors")
            or not result["data"]["createCommitOnBranch"]["commit"]["oid"]
        ):
            raise RuntimeError("revision not confirmed")

    def checked_base(self):
        if self.api("/user")["login"] != ROBOT:
            raise ApprovalRequired("wrong GitHub identity")
        commit = self.api("/git/ref/heads/main")["object"]["sha"]
        owners = self.api(f"/contents/.github/CODEOWNERS?ref={commit}")
        if base64.b64decode(owners["content"]).decode().strip() != f"* @{OWNER}":
            raise ApprovalRequired("unexpected code owners")
        if self.api(f"/collaborators/{OWNER}/permission")["permission"] not in (
            "admin",
            "write",
            "maintain",
        ):
            raise ApprovalRequired("code owner lacks write access")
        rules = self.api("/rules/branches/main")
        for rule in rules:
            params = rule.get("parameters", {})
            if (
                rule["type"] == "pull_request"
                and rule.get("ruleset_source") == REPO
                and params.get("require_code_owner_review")
                and params.get("dismiss_stale_reviews_on_push")
                and params.get("required_approving_review_count", 0) >= 1
            ):
                policy = self.api(f"/rulesets/{int(rule['ruleset_id'])}")
                if policy.get("enforcement") != "active":
                    continue
                bypass = policy.get("bypass_actors")
                if bypass == [] or self._maintenance_exception(
                    bypass, rules, rule["ruleset_id"]
                ):
                    return commit
        raise ApprovalRequired("missing enforced owner ruleset")

    def _maintenance_exception(self, bypass, rules, review_rule_id):
        """Only the SSH deploy-key actor can skip review. The Slack PAT cannot."""
        if not isinstance(bypass, list) or len(bypass) != 1:
            return False
        actor = bypass[0]
        if (
            actor.get("actor_type") != "DeployKey"
            or actor.get("bypass_mode") != "always"
            or actor.get("actor_id") is not None
        ):
            return False
        # A bypass covers every rule in its ruleset. Check for independent
        # history protection among the rules GitHub actually applies to main.
        required = {"deletion", "non_fast_forward"}
        history = {}
        for rule in rules:
            if rule.get("ruleset_source") != REPO or rule["type"] not in required:
                continue
            rule_id = rule["ruleset_id"]
            if rule_id != review_rule_id:
                history.setdefault(rule_id, set()).add(rule["type"])
        for rule_id, protections in history.items():
            policy = self.api(f"/rulesets/{int(rule_id)}")
            if (
                policy.get("enforcement") == "active"
                and policy.get("bypass_actors") == []
            ):
                required -= protections
                if not required:
                    return True
        return False

    def snapshot(self, base):
        tree = self.api(f"/git/trees/{base}?recursive=1")
        entries = [entry for entry in tree["tree"] if editable(entry["path"])]
        if (
            tree["truncated"]
            or not 0 < len(entries) <= 80
            or sum(e.get("size", 0) for e in entries) > PROPOSAL_SOURCE_BYTES
        ):
            raise ValueError("unexpected source tree")
        files = {}
        for entry in entries:
            if entry["mode"] != "100644":
                raise ValueError("only plain files can be proposed")
            blob = self.api("/git/blobs/" + entry["sha"])
            files[entry["path"]] = base64.b64decode(blob["content"]).decode()
        return tree["sha"], files

    def draft(self, request, *, step=lambda stage: None):
        step("checking_github")
        base = self.checked_base()
        step("reading_sources")
        tree, files = self.snapshot(base)
        step("generating_changes")
        proposal = ask_pi(request, files)
        step("validating_changes")
        edits = validate(proposal, files)
        step("rechecking_github")
        if self.checked_base() != base:
            raise ApprovalRequired("main changed while drafting")
        step("publishing_draft")
        entries = [
            {"path": p, "content": content, "type": "blob", "mode": "100644"}
            for p, content in edits.items()
        ]
        new_tree = self.api("/git/trees", base_tree=tree, tree=entries)
        title = "Slaccbot Bleau proposal for " + ", ".join(sorted(edits))[:120]
        commit = self.api(
            "/git/commits", message=title, tree=new_tree["sha"], parents=[base]
        )
        branch = "bleau/" + secrets.token_hex(10)
        self.api("/git/refs", ref="refs/heads/" + branch, sha=commit["sha"])
        pr = self.api(
            "/pulls",
            head=branch,
            base="main",
            title=title,
            draft=True,
            body=f"Proposed by Pi. Review and test before marking ready. Only @{OWNER} can satisfy the required owner review. No code was executed or deployed.",
        )
        return f"https://github.com/{REPO}/pull/{int(pr['number'])}"
