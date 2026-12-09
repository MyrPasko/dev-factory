"""Issue and delivery ports. The executable fixture publishes only to local Git remotes."""

from __future__ import annotations

import json
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

from .contracts import Delete, Question, digest
from .edits import validate_batch
from .journal import run_process


class Jira(Protocol):
    def read(self, key: str) -> dict: ...
    def clarify(self, key: str, identity: str, question: dict) -> None: ...


class Delivery(Protocol):
    def push(self, repo: str, branch: str, sha: str, source: Path) -> dict: ...
    def publish(self, repo: str, branch: str, sha: str, source: Path) -> dict: ...


class FixtureJira:
    """Normalized synthetic records. The port deliberately offers no requirements mutation."""

    def __init__(self, records, store):
        self.records, self.store = records, store

    def read(self, key):
        issue = json.loads(Path(self.records).read_text())[key]
        if issue["type"] not in ("Story", "Bug"):
            raise ValueError("unsupported issue type")
        comments = [c for c in issue["comments"] if c["author"] in issue["pm_ids"]]
        superseded = {ref for c in comments for ref in c.get("supersedes", [])}
        active = [c for c in comments if c["id"] not in superseded]
        snapshot = {
            "key": key,
            "type": issue["type"],
            "revision": issue["revision"],
            "description": issue["description"],
            "criteria": issue["criteria"],
            "answers": active,
            "specifications": issue.get("specifications", []),
        }
        # Each fixture key denotes one criterion under one set of conditions.
        outcomes = {k: {v} if v else set() for k, v in issue["criteria"].items()}
        questions = []
        for answer in active:
            if answer["criterion"] not in outcomes:
                raise ValueError("PM answer references an unknown criterion")
            outcomes[answer["criterion"]].add(answer["outcome"])
        for criterion, choices in outcomes.items():
            if len(choices) > 1:
                refs = [c["id"] for c in active if c["criterion"] == criterion]
                questions.append(
                    Question(
                        criterion=criterion,
                        impact="material",
                        evidence=f"{key}@{issue['revision']} and {', '.join(refs)}: {sorted(choices)}",
                        request="Which outcome applies under these conditions?",
                        assumption="Paused pending consistent issue evidence.",
                    ).model_dump()
                )
        return {**snapshot, "fingerprint": digest(snapshot), "questions": questions}

    def clarify(self, key, identity, question):
        self.store.effect("comment", f"{key}/{identity}", question)


class GitCommandError(RuntimeError):
    def __init__(self, command, returncode):
        super().__init__(f"git {command} failed ({returncode})")
        self.returncode = returncode


def git(path, *args, stdin=None, strip=True):
    # Git options, ref names, paths and remote URLs may contain private data.
    verbs = {"add", "cat-file", "check-ref-format", "checkout", "clean", "clone", "commit", "diff",
             "fetch", "for-each-ref", "init", "ls-files", "ls-remote", "ls-tree", "merge-base", "push",
             "rev-parse", "show", "status", "symbolic-ref", "update-ref", "bundle"}
    verb = next((arg for arg in args if arg in verbs), "other")
    proc = run_process("git", verb,
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(path), *map(str, args)],
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
        stdin=stdin,
        timeout=90,
    )
    if proc.returncode:
        raise GitCommandError(verb, proc.returncode)
    return proc.stdout.strip() if strip else proc.stdout


def ref(path, branch):
    matches = git(path, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/" + branch)
    return dict(line.split() for line in matches.splitlines()).get("refs/heads/" + branch)


class GitRepo:
    """Operate on a private bare clone. Every worker and check sees a fresh checkout."""

    def __init__(self, path, source):
        self.path = Path(path)
        if not self.path.exists():
            self.source = Path(source).resolve(strict=True)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.path.parent) as tmp:
                stage = Path(tmp) / "repo"
                git(tmp, "clone", "--bare", "--no-local", self.source, stage)
                stage.rename(self.path)

    @contextmanager
    def checkout(self, sha):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "tree"
            git(tmp, "clone", "--quiet", "--shared", "--no-checkout", self.path, path)
            git(path, "checkout", "--quiet", "--detach", sha)
            yield path

    def session_checkout(self, directory, sha):
        directory.parent.mkdir(parents=True, exist_ok=True)
        if not directory.exists():
            with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
                stage = Path(tmp) / "tree"
                git(tmp, "clone", "--quiet", "--shared", "--no-checkout", self.path, stage)
                stage.rename(directory)
        git(directory, "checkout", "--quiet", "--force", "--detach", sha)
        git(directory, "clean", "-fdx")
        return directory

    def start(self, branch, sha):
        git(self.path, "check-ref-format", "refs/heads/" + branch)
        if not ref(self.path, branch):
            git(self.path, "update-ref", "refs/heads/" + branch, sha, "0" * len(sha))
        elif ref(self.path, branch) != sha:
            raise ValueError("existing task branch has a different revision")
        return sha

    def baseline_text(self, base, paths):
        blobs = {}
        for name in paths:
            row = git(self.path, "--literal-pathspecs", "ls-tree", "-z", base, "--", name)
            entry, _, exact = row.partition("\t")
            if exact.rstrip("\0") != name or not entry.startswith(("100644 blob ", "100755 blob ")):
                continue
            raw = run_process("git", "cat-file", ["git", "-C", self.path, "cat-file", "blob", entry.split()[-1]],
                              stdout=subprocess.PIPE, check=True).stdout
            try:
                blobs[name] = raw.decode()
            except UnicodeDecodeError:
                continue
        return blobs

    def apply(self, branch, base, edits, operation):
        tip = ref(self.path, branch)
        message = "Dev Factory change " + operation
        if tip != base:
            if git(self.path, "show", "-s", "--format=%s %P", tip) == f"{message} {base}":
                return tip
            raise RuntimeError("task branch changed outside the recorded operation")
        if not edits:
            return base
        with self.checkout(base) as path:
            entries = git(path, "ls-files", "--stage", "-z").split("\0")
            index = {row.split("\t", 1)[1]: row.split(" ", 1)[0] for row in entries if row}
            for dest, edit in validate_batch(path, edits, index):
                if isinstance(edit, Delete):
                    dest.unlink()
                else:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(edit.content.encode())
                stage_options = ("--update",) if edit.path in index else ()
                git(path, "--literal-pathspecs", "add", *stage_options, "--", edit.path)
            if not git(path, "diff", "--cached", "--name-only"):
                return base
            git(
                path,
                "-c",
                "user.name=Dev Factory",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgSign=false",
                "commit",
                "-qm",
                message,
            )
            revision = git(path, "rev-parse", "HEAD")
            git(self.path, "fetch", "--quiet", "--no-tags", path, revision)
            git(self.path, "update-ref", "refs/heads/" + branch, revision, base)
            return revision


class LocalPublication:
    """Push to configured disposable bare repositories and model PRs by branch identity."""

    def __init__(self, remotes, store):
        self.remotes, self.store = remotes, store

    def push(self, repo, branch, sha, source):
        remote = Path(self.remotes[repo]).resolve(strict=True)
        if git(remote, "rev-parse", "--is-bare-repository") != "true":
            raise ValueError("fixture publication requires a local bare repository")
        if ref(remote, branch) != sha:
            git(source, "push", "--quiet", remote, f"{sha}:refs/heads/{branch}")
        if ref(remote, branch) != sha:
            raise RuntimeError("published revision mismatch")
        return {
            "repo": repo,
            "branch": branch,
            "sha": sha,
            "commit_url": f"fixture://{repo}/commit/{sha}",
        }

    def publish(self, repo, branch, sha, source):
        result = self.push(repo, branch, sha, source)
        result.update(
            url=f"fixture://{repo}/pull/{digest(branch)[:12]}", state="open", draft=False, ci="unknown"
        )
        self.store.effect("pr", f"{repo}/{branch}", result, replace=True)
        return result
