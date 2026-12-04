"""Immutable copies of upstream references owned by a single attempt."""

from pathlib import Path

from pydantic import TypeAdapter

from .adapters import git
from .contracts import Identifier


def capture(directory, config):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if not (directory / "HEAD").exists():
        git(directory, "init", "--bare", "--quiet")
    prefix = "refs/devfactory/start/"
    base = "refs/heads/" + config["base"]
    git(directory, "check-ref-format", base)
    def refs():
        lines = git(directory, "for-each-ref", "--format=%(refname) %(objectname)", prefix)
        return {"refs/" + key.removeprefix(prefix): sha for key, sha in
                (line.split() for line in lines.splitlines())}
    saved = refs()
    if not saved:
        remote = config.get("fetch_remote") or config.get("remote") or config["source"]
        git(directory, "fetch", "--atomic", "--no-tags", "--", remote,
            "+refs/heads/*:" + prefix + "heads/*", "+refs/tags/*:" + prefix + "tags/*")
        saved = refs()
    if base not in saved:
        raise ValueError("upstream base missing from captured references")
    return dict(base=config["base"], sha=saved[base], refs=saved)


def manifest(controller, state, names):
    if state["parent"]:
        return controller.status(state["parent"])["manifest"]
    dependencies = controller.profile.get("read_only", {})
    if set(names).intersection(dependencies):
        raise ValueError("overlapping target and read-only repository")
    members = {}
    for name in [*names, *dependencies]:
        TypeAdapter(Identifier).validate_python(name)
        cfg = dependencies.get(name) or controller.profile["repos"][name]
        path = controller.store.root / "git" / state["id"] / name
        with controller._operation(state, "git", "snapshot", "pin upstream references") as call:
            member = capture(path, cfg)
            call.update(repo=name, sha=member["sha"])
        members[name] = {**member, "access": "read" if name in dependencies else "write"}
    return dict(policy="pinned-v1", members=members)
