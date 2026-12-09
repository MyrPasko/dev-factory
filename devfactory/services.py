"""Opt-in service adapters for issue inputs and revision-bound PR delivery."""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from urllib import request
from urllib.parse import quote, urlsplit

from .adapters import git
from .contracts import Identifier, Model, Question, Text, digest
from .journal import run_process


class Answer(Model):
    id: Text
    criterion: Identifier
    outcome: Text


class Assessment(Model):
    criteria: dict[Identifier, Text]
    answers: list[Answer]
    questions: list[Question]
    # Every applicable PM reply is either used or explicitly accounted for.
    historical_or_unrelated: dict[str, Text]


class JiraTransport:
    """Jira Cloud v3 JSON over HTTPS using an operator-provided Authorization header."""

    def __init__(self, origin: str, authorization: str):
        parsed = urlsplit(origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
        ):
            raise ValueError("expected a Jira HTTPS site origin")
        self.origin = origin.rstrip("/")
        self.authorization = authorization

    def __call__(self, method, path, body):
        binary = re.fullmatch(r"/rest/api/3/attachment/content/[0-9]+\?redirect=false", path)
        if not path.startswith("/rest/api/3/issue/") and not binary:
            raise ValueError("unexpected Jira API path")

        class NoRedirect(request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                return None

        message = request.Request(
            self.origin + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": self.authorization,
                "Accept": "application/octet-stream" if binary else "application/json",
                "Content-Type": "application/json",
            },
        )
        with request.build_opener(NoRedirect()).open(message, timeout=30) as response:
            return response.read() if binary else json.load(response)


class JiraCloud:
    """Use an operator-supplied authenticated Jira v3 transport (method, path, JSON body).

    The transport is bound to one authorized site. The requirements normalizer
    receives only the configured fields and comments authored by the designated PMs.
    """

    def __init__(self, transport, worker, pm_ids, criteria_field="description"):
        if not pm_ids:
            raise ValueError("configure authorized PM account IDs")
        self.transport, self.worker, self.pm_ids = transport, worker, set(pm_ids)
        self.criteria_field = criteria_field
        self.cache = {}

    @staticmethod
    def _path(key):
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", key):
            raise ValueError("invalid issue key")
        return "/rest/api/3/issue/" + key

    def _comments(self, key):
        index = 0
        while True:
            page = self.transport(
                "GET", f"{self._path(key)}/comment?startAt={index}&maxResults=100", None
            )
            if page["startAt"] != index:
                raise RuntimeError("unexpected Jira comment page")
            yield from page["comments"]
            index += len(page["comments"])
            if index >= page["total"]:
                return
            if not page["comments"]:
                raise RuntimeError("incomplete Jira comment page")

    def read(self, key):
        fields = sorted({"summary", "description", "issuetype", self.criteria_field})
        issue = self.transport("GET", self._path(key) + "?fields=" + quote(",".join(fields)), None)
        raw = issue["fields"]
        kind = raw["issuetype"]["name"]
        if kind not in ("Story", "Bug"):
            raise ValueError("unsupported issue type")
        pm = [
            {"id": str(c["id"]), "body": c["body"]}
            for c in self._comments(key)
            if c["author"]["accountId"] in self.pm_ids
        ]
        evidence = {
            "summary": raw["summary"],
            "description": raw["description"],
            "acceptance_criteria": raw[self.criteria_field],
            "pm_comments": pm,
        }
        revision = digest([key, kind, evidence])
        if revision in self.cache:
            return self.cache[revision]
        request = {
            "role": "intake",
            "evidence": evidence,
            "schema": Assessment.model_json_schema(),
            "instruction": "Normalize criteria to stable IDs, separating distinct conditions. Compare every PM "
            "answer with the applicable criteria and other active answers. Only explicit supersession counts. "
            "Account for all PM comment IDs. A material contradiction requires a material question naming "
            "both sources, its decision and impact. Minor gaps can continue under a stated assumption.",
        }
        with tempfile.TemporaryDirectory() as tmp:
            result = Assessment.model_validate(self.worker.run("intake", request, Path(tmp)))
        known = {c["id"] for c in pm}
        used = {a.id for a in result.answers}
        historical = set(result.historical_or_unrelated)
        if (
            not result.criteria
            or used | historical != known
            or used & historical
            or any(a.criterion not in result.criteria for a in [*result.answers, *result.questions])
        ):
            raise ValueError("incomplete issue evidence assessment")
        snapshot = {
            "key": key,
            "type": kind,
            "revision": revision,
            "description": raw["description"],
            **result.model_dump(),
            "pm_comments": pm,
        }
        snapshot["fingerprint"] = digest(snapshot)
        self.cache[revision] = snapshot
        return snapshot

    def clarify(self, key, identity, question):
        marker = f"[dev-factory:{identity}]"
        # Reconcile an acknowledged or interrupted POST against Jira before retry.
        for c in self._comments(key):
            if marker in json.dumps(c["body"]):
                return
        q = Question.model_validate(question)
        lines = [
            marker,
            f"Criterion: {q.criterion}",
            f"Evidence: {q.evidence}",
            f"Request: {q.request}",
            f"Impact: {q.impact}",
            f"Assumption or pause: {q.assumption}",
        ]
        body = {
            "type": "doc",
            "version": 1,
            "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": line}]} for line in lines
            ],
        }
        self.transport("POST", self._path(key) + "/comment", {"body": body})


class GitHubDelivery:
    """Publish a configured same-repository branch, then verify its open PR and CI snapshot."""

    def __init__(self, targets):
        self.targets = targets

    def push(self, repo, branch, sha, source):
        target = self.targets[repo]
        slug = target["repository"]
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", slug) or branch == target["base"]:
            raise ValueError("invalid task branch or repository")
        git(source, "check-ref-format", "refs/heads/" + branch)
        remote = target.get("git_remote") or f"https://github.com/{slug}.git"
        dest = "refs/heads/" + branch

        def remote_head():
            lines = git(source, "ls-remote", "--heads", remote, dest).splitlines()
            return {name: oid for oid, name in (line.split() for line in lines)}.get(dest)

        if remote_head() != sha:
            git(source, "push", remote, sha + ":" + dest)
        if remote_head() != sha:
            raise RuntimeError("unable to verify GitHub branch revision")
        return {
            "repo": repo,
            "branch": branch,
            "sha": sha,
            "commit_url": f"https://github.com/{slug}/commit/{sha}",
        }

    def _gh(self, slug, args):
        target = next(t for t in self.targets.values() if t["repository"] == slug)
        proc = run_process("gh", "pr_" + args[0], [target.get("gh", "gh"), "pr", *args, "--repo", slug],
                           capture_output=True, text=True, timeout=90, check=False)
        if proc.returncode:
            raise RuntimeError(f"gh pr {args[0]} exited with status {proc.returncode}")
        return proc.stdout

    def inspect(self, repo, branch):
        target = self.targets[repo]
        slug, base = target["repository"], target["base"]
        fields = "url,state,isDraft,baseRefName,headRefName,headRefOid,isCrossRepository,statusCheckRollup"
        rows = json.loads(self._gh(slug, ["list", "--state", "open", "--base", base,
                                        "--head", branch, "--json", fields]))
        rows = [r for r in rows if r["isCrossRepository"] is False]
        if not rows:
            return None
        if len(rows) != 1:
            raise RuntimeError("ambiguous open pull requests")
        pr = rows[0]
        if (pr["state"] != "OPEN" or pr["isDraft"] or pr["headRefName"] != branch or
                pr["baseRefName"] != base or not pr["url"] or not pr["headRefOid"]):
            raise RuntimeError("unexpected pull request identity or state")
        return dict(repo=repo, repository=slug, branch=branch, base=base, sha=pr["headRefOid"], url=pr["url"],
                    state="open", draft=False, ci=pr["statusCheckRollup"], checks_url=pr["url"]+"/checks")

    def publish(self, repo, branch, sha, source):
        result = self.push(repo, branch, sha, source)
        target = self.targets[repo]
        receipt = self.inspect(repo, branch)
        if receipt is None:
            self._gh(target["repository"], ["create", "--base", target["base"], "--head", branch,
                     "--title", branch, "--body", f"Stage 2 engineering checks completed for candidate {sha}."])
            receipt = self.inspect(repo, branch)
        if receipt is None or receipt["sha"] != sha:
            raise RuntimeError("published PR differs from the verified candidate")
        return {**result, **receipt}
