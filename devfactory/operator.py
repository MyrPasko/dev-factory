"""Local Dev entry points for an installed, versioned driver and its private attempts."""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

from pydantic import TypeAdapter

from . import preflight
from .contracts import Identifier
from .prepared import PreparedStory
from .profile import read_profile
from .roles import RoleConfigs
from .store import Store


def identifier(value):
    return TypeAdapter(Identifier).validate_python(value)


def record(path, data):
    """Publish a small private JSON record atomically on the same filesystem."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    pending = path.with_name("." + uuid.uuid4().hex)
    try:
        with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as output:
            json.dump(data, output, indent=2)
            output.write("\n")
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


@contextmanager
def attempt_lock(root, issue, run):
    directory = root / "locks" / issue
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / run).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def bound_profile(root, deployment, issue, directory=None):
    directory = directory or root / "profiles" / deployment["profile"]
    if preflight.checksum(directory / "profile-manifest.json") != deployment["profile"]:
        raise ValueError("installed profile manifest changed")
    files = json.loads((directory / "profile-manifest.json").read_text())["files"]
    for name, expected in files.items():
        if preflight.checksum(preflight.asset(directory, name)) != expected:
            raise ValueError(f"installed profile asset changed: {name}")
    story = PreparedStory.model_validate_json((directory / "prepared" / (issue + ".json")).read_bytes())
    snapshot = story.snapshot(issue)
    if snapshot["fingerprint"] != deployment["fingerprint"]:
        raise ValueError("prepared story fingerprint differs from deployment")
    return directory, snapshot


def doctor(root, deployment, issue, output=None, directory=None):
    directory, story = bound_profile(root, deployment, issue, directory)
    profile = read_profile(directory)
    roles = RoleConfigs(profile["role_configs"])
    sources, problems, checked_refs = {}, [], {}
    for name, config in {**profile["repos"], **profile.get("read_only", {})}.items():
        source = config.get("fetch_remote") or config.get("remote") or config["source"]
        path = Path(source)
        base_ref = "refs/heads/" + config["base"]
        if not path.is_absolute() or not path.is_dir():
            problems.append({"repo": name, "check": "upstream_refs", "status": "deferred_to_capture"})
            path = Path(config["source"])
            tracking = "refs/remotes/origin/" + config["base"]
            if subprocess.run(["git", "-C", str(path), "show-ref", "--verify", "--quiet", tracking]).returncode == 0:
                base_ref = tracking
        cmd = ["git", "-C", str(path), "rev-parse", "--verify", base_ref + "^{commit}"]
        sha = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if sha.returncode:
            problems.append({"repo": name, "check": "base", "status": "failed"})
        else:
            sources[name] = (path, sha.stdout.strip())
            checked_refs[name] = {"ref": base_ref, "sha": sha.stdout.strip()}
    for scope, role in roles.configs:
        try:
            selected = sources if scope == "product" else {r: s for r, s in sources.items() if r in profile["repos"]}
            roles.context(scope, role, selected)
        except ValueError as exc:
            problems.append({"role": role, "scope": scope, "check": str(exc), "status": "failed"})
    delivery = profile.get("delivery", {}).get("kind", "local")
    if delivery == "github":
        # GitHub's actual dry-run permission probe uses a captured private git directory.
        profile = {**profile, "delivery": {}}
        problems.append({"check": "github_permissions", "status": "deferred_to_capture"})
    controller = SimpleNamespace(profile=profile, store=SimpleNamespace(root=directory / "state"),
                                 _operation=lambda *args: nullcontext({}))
    state = {"kind": "product", "assignments": [{"repo": repo} for repo in profile["repos"]]}
    start = preflight.check(controller, state)
    joint = preflight.check(controller, state, integration=True)
    scoped = [p for p in profile.get("preflight", {}).get("probes", []) if p.get("repository_only")]
    diagnostics = SimpleNamespace(profile={"preflight": {"probes": scoped}}, store=controller.store,
                                  _operation=controller._operation)
    assignments = {name: preflight.check(diagnostics, {"kind": "repository", "assignments": [{"repo": name}]})
                   for name in profile["repos"] if any(not p.get("repos") or name in p["repos"] for p in scoped)}
    ready = not any(p["status"] == "failed" for p in problems) and all(p["passed"] for p in start)
    report = dict(issue=issue, release=deployment["release"], profile=deployment["profile"],
                  prepared_revision=story["revision"], fingerprint=story["fingerprint"],
                  criteria=len(story["criteria"]), decision_links=len(story["decisions"]),
                  questions=len(story["questions"]), delivery=delivery, roles=len(roles.configs),
                  local_refs_checked=checked_refs, diagnostics=problems, start_checks=start, ready_to_start=ready,
                  assignment_checks=assignments,
                  integration_checks=joint, integration_dependencies_ready=all(p["passed"] for p in joint))
    if output:
        report["diagnostic_file"] = str(output)
        record(output, report)
    print(json.dumps(report, indent=2))
    return 0 if ready else 2


def operator_event(directory, action, run, outcome, **fields):
    log = directory / "operator.jsonl"
    event = dict(time_ns=time.time_ns(), action=action, run=run, outcome=outcome, **fields)
    with log.open("a", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps(event) + "\n")


def provision_attempt(root, deployment, issue, run):
    target = root / "attempts" / issue / run
    provenance = target / "launch.json"
    if provenance.is_file():
        return target, json.loads(provenance.read_text())
    source, story = bound_profile(root, deployment, issue)
    # install atomically and recover if an interruption happened before writing launch.json.
    if target.exists() and any(target.iterdir()):
        if (target / "state").exists() or preflight.checksum(target / "profile-manifest.json") != deployment["profile"]:
            raise ValueError("incomplete attempt has a different profile or existing evidence")
        files = json.loads((source / "profile-manifest.json").read_bytes())["files"]
        if any(preflight.checksum(preflight.asset(target, name)) != sha for name, sha in files.items()):
            raise ValueError("incomplete attempt contains changed assets")
    else:
        preflight.install(source, target)
    meta = dict(**deployment, run=run, prepared_revision=story["revision"], created_ns=time.time_ns())
    record(provenance, meta)
    return target, meta


def controller(directory, *arguments):
    return subprocess.run([sys.executable, "-I", "-m", "devfactory.cli", str(directory), *arguments]).returncode


def main(argv=None):
    parser = argparse.ArgumentParser(description="Use a versioned driver from a Local Dev Claude Code session")
    parser.add_argument("root", type=Path, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("doctor", "session", "reopen", "start", "resume", "wait", "status", "attach", "evidence"):
        command = commands.add_parser(name)
        command.add_argument("issue", type=identifier)
        if name == "doctor":
            command.add_argument("run", type=identifier, nargs="?")
        else:
            command.add_argument("run", type=identifier)
        if name == "resume":
            command.add_argument("--prepared", type=Path)
        if name == "attach":
            command.add_argument("--follow", action="store_true")
        if name == "evidence":
            command.add_argument("--save", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)
    root, issue, command = args.root.resolve(), args.issue, args.command
    if command == "doctor" and not args.run:
        deployment = json.loads((root / "deployments" / (issue + ".json")).read_text())
        return doctor(root, deployment, issue, root / "diagnostics" / issue / (str(time.time_ns()) + ".json"))
    run = args.run
    with attempt_lock(root, issue, run):
        target = root / "attempts" / issue / run
        if (target / "launch.json").exists():
            meta = json.loads((target / "launch.json").read_text())
        elif command in ("start", "session", "doctor"):
            deployment = json.loads((root / "deployments" / (issue + ".json")).read_text())
            target, meta = provision_attempt(root, deployment, issue, run)
        else:
            raise ValueError(f"unknown attempt {issue}/{run}")
        if meta["issue"] != issue or meta["run"] != run:
            raise ValueError("attempt identity mismatch")
        # A concurrent deploy can change the default between the bootstrap and this lock.
        interpreter = root / "releases" / meta["release"] / "venv" / "bin" / "python"
        if Path(sys.prefix).resolve() != interpreter.parents[1].resolve():
            os.execv(str(interpreter), [str(interpreter), "-I", "-m", "devfactory.operator", *sys.argv[1:]])
        if command == "doctor":
            operator_event(target, command, run, "requested")
            code = doctor(root, meta, issue, target / "diagnostics" / (str(time.time_ns()) + ".json"), target)
            operator_event(target, command, run, "returned", code=code)
            return code
        if command in ("session", "reopen"):
            if command == "reopen" and not meta.get("operator_session"):
                raise ValueError("no Claude operator session has been associated with this attempt")
            if not meta.get("operator_session"):
                meta["operator_session"] = str(uuid.uuid4())
                record(target / "launch.json", meta)
            option = "--resume" if command == "reopen" else "--session-id"
            arguments = ["claude", option, meta["operator_session"], "--name", f"DevFactory {issue} {run}"]
            operator_event(target, command, run, "requested", session_id=meta["operator_session"])
            print(" ".join(arguments), flush=True)
            os.chdir(meta.get("session_directory", root.parent.parent))
            os.execvp("claude", arguments)
        if command == "start":
            bound_profile(root, meta, issue, target)
            db = target / "state" / "runs.sqlite"
            if db.is_file():
                store = Store(db.parent, read_only=True)
                try:
                    if store.load(run):
                        return controller(target, "status", run)
                    if store.has_calls(run):
                        raise ValueError("preparation stopped with evidence; inspect this ID and choose a new ID to restart")
                finally:
                    store.close_thread()
            operator_event(target, command, run, "requested")
            try:
                code = controller(target, "start", issue, "--product", "--id", run)
            except OSError as exc:
                operator_event(target, command, run, "error", error=type(exc).__name__)
                raise
            operator_event(target, command, run, "returned", code=code)
            return code
    arguments = [command, run]
    if command == "resume" and args.prepared:
        arguments += ["--prepared", str(args.prepared.resolve())]
    if command == "evidence" and args.save:
        arguments.append("--save")
    if command == "attach" and args.follow:
        arguments.append("--follow")
    if command == "resume":
        bound_profile(root, meta, issue, target)
    operator_event(target, command, run, "requested")
    try:
        code = controller(target, *arguments)
    except OSError as exc:
        operator_event(target, command, run, "error", error=type(exc).__name__)
        raise
    operator_event(target, command, run, "returned", code=code)
    return code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(f"driver: {exc}")
