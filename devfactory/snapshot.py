"""Immutable copies of upstream references owned by a single attempt."""

import hashlib
import json
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from pydantic import TypeAdapter

from .adapters import GitCommandError, git
from .contracts import Identifier


START = "refs/devfactory/start/"
SNAPSHOT = "devfactory-snapshot.json"


class SnapshotError(ValueError):
    def __init__(self, code, message, *, process_exit=None):
        super().__init__(message)
        self.diagnostic_code = code
        self.process_exit = process_exit


def _recovery_path(bare):
    return bare.with_name(f".{bare.name}.recovered")


def bare_path(root, run, repo):
    bare = root / "git" / run / repo
    recovered = _recovery_path(bare)
    return recovered if (recovered / SNAPSHOT).is_file() else bare


def _read_refs(bare, prefix):
    try:
        rows = git(bare, "for-each-ref", "--format=%(refname)%09%(objectname)", prefix, strip=False)
    except GitCommandError as exc:
        if (bare / "reftable").is_dir():
            raise SnapshotError("reftable_unreadable", "use a compatible Git to read this reftable snapshot",
                                process_exit=exc.returncode) from exc
        raise
    return dict(row.split("\t", 1) for row in rows.split("\n") if row)


def _ref_slots(prefix, refs):
    # A files-backend ref name is a path. Git names can differ by case or Unicode
    # normalization even when a host filesystem would treat those paths as equal.
    return {name: prefix + hashlib.sha256(name.encode("utf-8", "surrogateescape")).hexdigest()
            for name in refs}


def fetch_refs(bare, remote, purpose):
    """Fetch one advertised view into a fresh namespace and keep Git's exact logical names."""
    bare = Path(bare)
    try:
        advertised = git(bare, "ls-remote", "--refs", "--", remote,
                         "refs/heads/*", "refs/tags/*", strip=False)
    except GitCommandError as exc:
        raise SnapshotError("upstream_refs_unavailable", "Git could not read the upstream refs",
                            process_exit=exc.returncode) from exc
    refs = {name: sha for sha, name in
            (row.split("\t", 1) for row in advertised.split("\n") if row)
            if name.startswith(("refs/heads/", "refs/tags/"))}
    prefix = f"refs/devfactory/{purpose}/by-name/{uuid4().hex}/"
    if not refs:
        return refs, prefix
    slots = _ref_slots(prefix, refs)
    with tempfile.TemporaryFile() as refspecs:
        for name, dest in slots.items():
            refspecs.write(f"+{name}:{dest}\n".encode("utf-8", "surrogateescape"))
        refspecs.seek(0)
        try:
            git(bare, "fetch", "--atomic", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
                "--stdin", "--", remote, stdin=refspecs)
        except GitCommandError as exc:
            raise SnapshotError("upstream_fetch_failed", "Git could not fetch the advertised refs",
                                process_exit=exc.returncode) from exc
    pinned = _read_refs(bare, prefix)
    if pinned != {slots[name]: sha for name, sha in refs.items()}:
        raise SnapshotError("upstream_refs_changed", "upstream references changed during capture; retry to pin a consistent view")
    return refs, prefix


def _saved(directory, base):
    record = directory / SNAPSHOT
    if record.is_file():
        try:
            data = json.loads(record.read_text())
            refs, prefix = data["refs"], data.pop("ref_namespace")
            if not isinstance(refs, dict) or not isinstance(prefix, str) or not prefix.startswith(START + "by-name/"):
                raise ValueError("invalid snapshot structure")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise SnapshotError("snapshot_integrity_failed", "saved Git snapshot record could not be read") from exc
        branch = "refs/heads/" + base
        if (data.get("base") != base or branch not in refs or data.get("sha") != refs[branch]
                or _read_refs(directory, prefix) != {slot: refs[name]
                                                     for name, slot in _ref_slots(prefix, refs).items()}):
            raise SnapshotError("snapshot_integrity_failed", "saved Git snapshot does not match its pinned references")
        return data
    if (directory / "HEAD").is_file() and (directory / "objects").is_dir():
        # Older drivers fetched into these refs atomically. A recorded base proves
        # that transaction was applied before the old driver lost its checkpoint.
        refs = {"refs/" + name.removeprefix(START): sha
                for name, sha in _read_refs(directory, START).items()}
        if (sha := refs.get("refs/heads/" + base)) is not None:
            return dict(base=base, sha=sha, refs=refs)
    return None


def saved_snapshot(root, run, repo, base):
    member = _saved(bare_path(root, run, repo), base)
    if member is None:
        raise SnapshotError("pinned_snapshot_missing", "restore the recorded pinned Git snapshot or use a new attempt ID")
    return member


def capture(directory, config):
    directory = Path(directory)
    base = config["base"]
    replacement = _recovery_path(directory)
    if replacement.exists():
        saved = _saved(replacement, base)
        if saved is None:
            raise SnapshotError("snapshot_integrity_failed", "recovered Git snapshot is incomplete")
        return saved
    if directory.exists():
        if (saved := _saved(directory, base)) is not None:
            return saved
        # A legacy fetch may still refer to the original path. Preserve that
        # directory and publish the new capture at a path it never owned.
        directory = replacement
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".snapshot-", dir=directory.parent) as tmp:
        stage = Path(tmp) / "bare"
        stage.mkdir()
        git(stage, "init", "--bare", "--quiet")
        branch = "refs/heads/" + base
        git(stage, "check-ref-format", branch)
        remote = config.get("fetch_remote") or config.get("remote") or config["source"]
        refs, prefix = fetch_refs(stage, remote, "start")
        if branch not in refs:
            raise SnapshotError("upstream_base_missing", "upstream base missing from captured references")
        member = dict(base=base, sha=refs[branch], refs=refs, captured_ns=time.time_ns())
        (stage / SNAPSHOT).write_text(json.dumps({**member, "ref_namespace": prefix}))
        stage.rename(directory)
    return member


def manifest(controller, state, names, *, members=None, on_member=None, before_member=None):
    if state["parent"]:
        return controller.status(state["parent"])["manifest"]
    dependencies = controller.profile.get("read_only", {})
    if set(names).intersection(dependencies):
        raise ValueError("overlapping target and read-only repository")
    members = dict(members or {})
    for name in [*names, *dependencies]:
        if name in members:
            continue
        TypeAdapter(Identifier).validate_python(name)
        cfg = dependencies.get(name) or controller.profile["repos"][name]
        path = controller.store.root / "git" / state["id"] / name
        if before_member is not None:
            before_member(name)
        with controller._operation({**state, "repo": name}, "git", "snapshot", "pin upstream references") as call:
            member = capture(path, cfg)
            call["sha"] = member["sha"]
        members[name] = {**member, "access": "read" if name in dependencies else "write"}
        if on_member is not None:
            on_member(name, members[name])
    return dict(policy="pinned-v1", members=members)
