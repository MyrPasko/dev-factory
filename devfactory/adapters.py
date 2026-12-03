"""Issue and delivery ports. The executable fixture publishes only to local Git remotes."""

from __future__ import annotations

import json
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Protocol

from .contracts import Question, digest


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


def git(path, *args):
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(path), *map(str, args)],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if proc.returncode:
        raise RuntimeError(f"git {args[0]} failed ({proc.returncode})")
    return proc.stdout.strip()


def ref(path, branch):
    matches = git(path, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/" + branch)
    return dict(line.split() for line in matches.splitlines()).get("refs/heads/" + branch)


class GitRepo:
    """Operate on a private bare clone. Every worker and check sees a fresh checkout."""

    def __init__(self, path, source):
        self.path = Path(path)
        self.source = Path(source).resolve(strict=True)
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.path.parent) as tmp:
                stage = Path(tmp) / "repo"
                git(tmp, "clone", "--bare", "--no-local", self.source, stage)
                stage.rename(self.path)

    @contextmanager
    def checkout(self, sha):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "tree"
            git(tmp, "clone", "--quiet", "--no-local", "--no-checkout", self.path, path)
            git(path, "checkout", "--quiet", "--detach", sha)
            yield path

    def session_checkout(self, directory, sha):
        directory.parent.mkdir(parents=True, exist_ok=True)
        if not directory.exists():
            with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
                stage = Path(tmp) / "tree"
                git(tmp, "clone", "--quiet", "--no-local", "--no-checkout", self.path, stage)
                stage.rename(directory)
        git(directory, "fetch", "--quiet", "--no-tags", self.path, sha)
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
            for edit in edits:
                rel = PurePosixPath(edit["path"])
                dest = path / rel
                if (
                    not rel.parts
                    or rel.is_absolute()
                    or ".." in rel.parts
                    or any(part.casefold() == ".git" for part in rel.parts)
                    or dest.resolve() != dest
                    or dest.is_symlink()
                ):
                    raise ValueError("invalid edit path or symbolic link")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(edit["content"])
                git(path, "add", "--", rel)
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
            git(self.path, "fetch", "--quiet", path, f"{revision}:refs/heads/{branch}")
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
