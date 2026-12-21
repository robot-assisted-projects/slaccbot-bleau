"""Trusted GitHub client. The model supplies file contents only, never git operations."""

import base64
import json
import re
import secrets
import tomllib
from urllib.request import Request, urlopen

from .services import ask_pi

REPO = "robot-assisted-projects/slaccbot-bleau"
OWNER = "fine-fiddle"
ROBOT = "robot-assistant"


class ApprovalRequired(Exception):
    pass


def editable(path):
    return path in {"listeners.toml", "README.md"} or bool(
        re.fullmatch(
            r"(?:bleau|tests)/(?:[a-z_][a-z_0-9]*/)*[a-z_][a-z_0-9]*\.py", path
        )
    )


def validate(edits, sources):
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
        raise ValueError("empty change")
    return changes


class GitHub:
    def __init__(self, token):
        self.token = token

    def api(self, path, **body):
        prefix = "" if path == "/user" else "/repos/" + REPO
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
            or sum(e.get("size", 0) for e in entries) > 200_000
        ):
            raise ValueError("unexpected source tree")
        files = {}
        for entry in entries:
            if entry["mode"] != "100644":
                raise ValueError("only plain files can be proposed")
            blob = self.api("/git/blobs/" + entry["sha"])
            files[entry["path"]] = base64.b64decode(blob["content"]).decode()
        return tree["sha"], files

    def draft(self, request):
        base = self.checked_base()
        tree, files = self.snapshot(base)
        edits = validate(ask_pi(request, files), files)
        if self.checked_base() != base:
            raise ApprovalRequired("main changed while drafting")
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
