"""Local Dev entry points for an installed, versioned driver and its private attempts."""

import argparse
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

from pydantic import TypeAdapter

from . import candidate_checks, preflight
from .contracts import Identifier
from .prepared import PreparedStory, load_prepared, material_questions, prepared_path
from .profile import read_profile
from .requirements_sources import declared_assets, source_problems
from .roles import RoleConfigs
from .purifier import PublicationError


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
    if deployment.get("driver_version") == "v3":
        if "jira_handoff" not in read_profile(directory):
            raise ValueError("the v3 profile requires Jira handoff configuration")
        return directory, None
    path = prepared_path(directory, issue)
    snapshot = PreparedStory.model_validate(load_prepared(path, issue)).snapshot(issue)
    declared_assets(snapshot, directory, files, path)
    if snapshot["fingerprint"] != deployment["fingerprint"]:
        raise ValueError("prepared story fingerprint differs from deployment")
    return directory, snapshot


def start_context(directory, profile):
    controller = SimpleNamespace(profile=profile, store=SimpleNamespace(root=directory / "state"),
                                 _operation=lambda *args: nullcontext({}))
    state = {"kind": "product", "assignments": [{"repo": repo} for repo in profile["repos"]]}
    return controller, state


def launch_blocker(directory, story, *, session=False):
    if questions := material_questions(story):
        return "requirements_conflict", questions
    profile = read_profile(directory)
    figma_enabled = profile.get("requirements_sources", {}).get("figma_mcp") is True
    if problems := [p for p in source_problems(story, figma_enabled=figma_enabled) if p["status"] == "failed"]:
        return "prepared_source_unavailable", problems
    if session and not shutil.which("claude"):
        return "claude_unavailable", "Claude Code was not found on PATH."
    controller, state = start_context(directory, profile)
    if failures := [p for p in preflight.check(controller, state, before_snapshot=True) if not p["passed"]]:
        return "preflight_failed", failures
    return None


def report_launch_blocker(blocker, response):
    reason, detail = blocker
    print(json.dumps({"status": "blocked", "reason": reason, "detail": detail}, indent=2, ensure_ascii=False))
    response.update(code=2, workflow_status="blocked")
    return 2


def doctor(root, deployment, issue, output=None, directory=None):
    directory, story = bound_profile(root, deployment, issue, directory)
    profile = read_profile(directory)
    publication_problem = None
    if deployment.get("driver_version") == "v3":
        try:
            from .cli import publication
            story = publication(profile, issue)
        except PublicationError as exc:
            publication_problem = {"check": "jira_publication", "status": "failed", **exc.diagnostic()}
            story = {"questions": [], "criteria": {}, "decisions": [], "revision": None, "fingerprint": None}
    roles = RoleConfigs(profile["role_configs"])
    figma_enabled = profile.get("requirements_sources", {}).get("figma_mcp") is True
    sources, problems, checked_refs = {}, source_problems(story, figma_enabled=figma_enabled), {}
    if publication_problem:
        problems.insert(0, publication_problem)
    if deployment.get("driver_version") == "v3":
        if not story.get("purifier_blockers"):
            problems.extend(preflight.figma_checks(profile, story))
        problems.extend({"check": "candidate_runner", "status": "failed", "reason": "verification_feasibility",
                         "detail": detail} for detail in candidate_checks.capability_errors(profile))
    if blockers := story.get("purifier_blockers"):
        problems.insert(0, {"check": "requirements", "status": "failed", "reason": "purifier_decision",
                            "blockers": blockers})
    if questions := material_questions(story):
        problems.insert(0, {"check": "requirements", "status": "failed", "reason": "requirements_conflict",
                            "questions": questions})
    for name, config in {**profile["repos"], **profile.get("read_only", {})}.items():
        source = config.get("fetch_remote") or config.get("remote") or config["source"]
        path = Path(source)
        base_ref = "refs/heads/" + config["base"]
        ref_origin = "local_upstream"
        if not path.is_absolute() or not path.is_dir():
            problems.append({"repo": name, "check": "upstream_refs", "status": "deferred_to_capture"})
            path = Path(config["source"])
            ref_origin = "local_source"
        if not path.is_dir():
            problems.append({"repo": name, "check": "base", "status": "failed", "reason": "local_source_unavailable",
                             "ref": base_ref, "origin": ref_origin})
            continue
        try:
            if ref_origin == "local_source":
                tracking = "refs/remotes/origin/" + config["base"]
                if preflight.probe(["git", "show-ref", "--verify", "--quiet", tracking],
                                   path, "doctor_local_tracking_ref").returncode == 0:
                    base_ref = tracking
            sha = preflight.probe(["git", "rev-parse", "--verify", base_ref + "^{commit}"], path, "doctor_base_ref")
        except (OSError, ValueError, subprocess.SubprocessError):
            problems.append({"repo": name, "check": "base", "status": "failed", "reason": "git_probe_unavailable",
                             "ref": base_ref, "origin": ref_origin})
            continue
        if sha.returncode:
            problems.append({"repo": name, "check": "base", "status": "failed", "reason": "git_ref_unavailable",
                             "ref": base_ref, "origin": ref_origin})
        else:
            sources[name] = (path, sha.stdout.strip())
            checked_refs[name] = {"ref": base_ref, "sha": sha.stdout.strip(), "origin": ref_origin}
    for scope, role in roles.configs:
        try:
            selected = sources if scope == "product" else {r: s for r, s in sources.items() if r in profile["repos"]}
            roles.context(scope, role, selected)
        except ValueError as exc:
            problems.append({"role": role, "scope": scope, "check": "role_documents", "status": "failed",
                             "reason": "role_source_unavailable", "detail": str(exc)})
    delivery = profile.get("delivery", {}).get("kind", "local")
    if delivery == "github":
        problems.append({"check": "github_permissions", "status": "deferred_to_capture"})
    controller, state = start_context(directory, profile)
    start = preflight.check(controller, state, before_snapshot=True)
    joint = preflight.check(controller, state, integration=True)
    config = profile.get("preflight", {})
    scoped = [p for p in config.get("probes", []) if p.get("repository_only")]
    checks = {"probes": scoped}
    if config.get("docker"):
        checks["docker"] = config["docker"]
    diagnostics = SimpleNamespace(profile={"preflight": checks}, store=controller.store,
                                  _operation=controller._operation)
    assignments = {}
    for name in profile["repos"]:
        applicable = {p["id"] for p in scoped if not p.get("repos") or name in p["repos"]}
        if applicable:
            assignments[name] = preflight.check(diagnostics, {"kind": "repository", "assignments": [{"repo": name}]},
                                                only=applicable)
    ready = not any(p["status"] == "failed" for p in problems) and all(p["passed"] for p in start)
    report = dict(issue=issue, release=deployment["release"], profile=deployment["profile"],
                  prepared_revision=story["revision"], fingerprint=story["fingerprint"],
                  criteria=len(story["criteria"]), decision_links=len(story["decisions"]),
                  questions=len(story["questions"]), delivery=delivery, roles=len(roles.configs),
                  local_refs_checked=checked_refs, diagnostics=problems, start_checks=start, ready_to_start=ready,
                  assignment_checks=assignments,
                  integration_checks=joint, integration_dependencies_ready=all(p["passed"] for p in joint))
    if deployment.get("driver_version") == "v3":
        report["candidate_runners"] = list(profile.get("candidate_runners", {}))
    if output:
        report["diagnostic_file"] = str(output)
        record(output, report)
    print(json.dumps(report, indent=2))
    return 0 if ready else 2


def operator_event(directory, action, run, outcome, **fields):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    log = directory / "operator.jsonl"
    event = dict(schema_version=2, time_ns=time.time_ns(), action=action, run=run, outcome=outcome, **fields)
    with log.open("a", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps(event) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def session_id(value):
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None


def last_requests(directory):
    groups = {"start": "execution", "resume": "execution", "wait": "monitor", "attach": "monitor"}
    try:
        with (directory / "operator.jsonl").open(encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            latest, requests = {}, {}
            for line in stream:
                try:
                    row = json.loads(line)
                    group = groups.get(row.get("action"))
                    request = row.get("request_id")
                    if group and request and session_id(request) == request:
                        if request not in requests:
                            latest[group] = request
                        requests[request] = row
                except (ValueError, AttributeError):
                    continue
    except FileNotFoundError:
        return {}
    for group, request in latest.items():
        row = requests[request]
        outcome = row["outcome"]
        if outcome == "requested":
            # The request lock describes the observer, independently of the driver lock.
            try:
                with (directory / "requests" / row["request_id"]).open("rb") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        outcome = "in_flight"
                    else:
                        outcome = "observation_lost"
            except FileNotFoundError:
                outcome = "observation_lost"
        latest[group] = {key: row.get(key) for key in ("action", "request_id", "operator_session", "acting_session",
                                                       "background_id", "code", "workflow_status")}
        latest[group]["outcome"] = outcome
    return latest


@contextmanager
def observe_request(directory, action, run, identity):
    lock_dir = directory / "requests"
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = lock_dir / identity["request_id"]
    result = {}
    finished = False
    try:
        with path.open("xb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            operator_event(directory, action, run, "requested", **identity)
            try:
                yield result
            except KeyboardInterrupt:
                operator_event(directory, action, run, "interrupted", code=130, **identity)
                finished = True
                raise
            except (ValueError, OSError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
                outcome = "rejected" if isinstance(exc, (ValueError, KeyError)) else "error"
                operator_event(directory, action, run, outcome, code=1, error=type(exc).__name__, **identity)
                finished = True
                raise
            else:
                operator_event(directory, action, run, "returned", **result, **identity)
                finished = True
    finally:
        if finished:
            path.unlink(missing_ok=True)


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
    meta = dict(**deployment, run=run, prepared_revision=story["revision"] if story else None,
                created_ns=time.time_ns())
    record(provenance, meta)
    return target, meta


def controller(directory, *arguments, response, identity):
    command = arguments[0]
    state_command = command in ("start", "resume", "status", "wait")
    result = subprocess.run([sys.executable, "-I", "-m", "devfactory.cli", str(directory), *arguments],
                            stdout=subprocess.PIPE if state_command else None, text=True)
    if state_command and result.stdout:
        try:
            state = json.loads(result.stdout)
        except ValueError:
            print(result.stdout, end="")
        else:
            status = state.get("status")
            if isinstance(status, str) and re.fullmatch(r"[a-z_]{1,48}", status):
                response["workflow_status"] = status
            if command == "status":
                state["operator"] = {**last_requests(directory), "operator_session": identity["operator_session"]}
            print(json.dumps(state, indent=2))
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


class OperatorParser(argparse.ArgumentParser):
    def error(self, message):
        words = getattr(self, "operator_arguments", [])
        if len(words) >= 3 and words[1] in COMMANDS and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", words[2]):
            root, issue = Path(words[0]).resolve(), words[2]
            run = words[3] if len(words) >= 4 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", words[3]) else None
            target = root / "attempts" / issue / run if run else None
            directory = target if target and (target / "launch.json").is_file() else root / "diagnostics" / issue
            operator_event(directory, words[1], run, "rejected", code=2, reason="invalid_arguments",
                           issue=issue, request_id=str(uuid.uuid4()))
        super().error(message)


COMMANDS = ("doctor", "session", "reopen", "start", "resume", "wait", "status", "attach", "evidence")


def claude_arguments(root, command, issue, run, session):
    arguments = ["claude"]
    if command == "session":
        driver = str(root / "driver")
        invocation = shlex.join([driver, "start", issue, run, "--operator-session", session])
        arguments.append(
            "Start the requested Dev Factory run now. Use Bash to run this exact command once:\n"
            f"{invocation}\n"
            "If start reports a blocker or error, show its reason and any open question. Otherwise report the run "
            "ID from the driver's response. Stop after reporting that result."
        )
        # A Bash rule interprets wildcards. Unusual install paths inherit Claude's normal permissions.
        if re.fullmatch(r"[A-Za-z0-9_./ -]+", driver):
            arguments += ["--allowedTools", f"Bash({invocation})"]
    option = "--resume" if command == "reopen" else "--session-id"
    return [*arguments, option, session, "--name", f"DevFactory {issue} {run}"]


def main(argv=None):
    raw = sys.argv[1:] if argv is None else argv
    parser = OperatorParser(description="Use a versioned driver from a Local Dev Claude Code session")
    parser.operator_arguments = raw
    parser.add_argument("root", type=Path, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=OperatorParser)
    for name in COMMANDS:
        command = commands.add_parser(name)
        command.operator_arguments = raw
        command.add_argument("issue", type=identifier)
        command.add_argument("run", nargs="?" if name in ("doctor", "session") else None, type=identifier)
        command.add_argument("--operator-session", help="UUID of the invoking Claude session when explicitly known")
        command.add_argument("--background-id", type=identifier, help="background job ID when known by the operator")
        if name == "start":
            command.add_argument("--operation", type=identifier)
        if name == "resume":
            command.add_argument("--prepared", type=Path)
        if name == "status":
            command.add_argument("--detail", action="store_true")
        if name == "attach":
            command.add_argument("--follow", action="store_true")
            command.add_argument("--calls", action="store_true")
            command.add_argument("--after-call", type=int)
        if name == "evidence":
            command.add_argument("--save", action="store_true")
    os.umask(0o077)
    args = parser.parse_args(raw)
    root, issue, command, run = args.root.resolve(), args.issue, args.command, args.run
    if command == "session" and run is None:
        run = uuid.uuid4().hex
    identity = {"request_id": str(uuid.uuid4()), "issue": issue, "operator_session": None,
                "acting_session": session_id(args.operator_session or os.environ.get("CLAUDE_CODE_SESSION_ID")),
                "background_id": args.background_id}
    directory = root / "diagnostics" / issue
    deployment_path = root / "deployments" / (issue + ".json")
    if run is None:
        with observe_request(directory, command, run, identity) as response:
            if args.operator_session and not identity["acting_session"]:
                raise ValueError("invalid operator session UUID")
            meta = json.loads(deployment_path.read_text())
            code = doctor(root, meta, issue, directory / (str(time.time_ns()) + ".json"))
            response["code"] = code
            return code
    try:
        with attempt_lock(root, issue, run):
            target = root / "attempts" / issue / run
            launch = target / "launch.json"
            existing = launch.is_file()
            if existing:
                directory = target
                meta = json.loads(launch.read_text())
            elif command in ("start", "session", "doctor"):
                meta = json.loads(deployment_path.read_text())
            else:
                raise ValueError(f"unknown attempt {issue}/{run}")
            if meta["issue"] != issue or (existing and meta["run"] != run):
                raise ValueError("attempt identity mismatch")
            if args.operator_session and not identity["acting_session"]:
                raise ValueError("invalid operator session UUID")
            # A concurrent deployment can change the default between the bootstrap and this lock.
            interpreter = root / "releases" / meta["release"] / "venv" / "bin" / "python"
            if Path(sys.prefix).resolve() != interpreter.parents[1].resolve():
                os.execv(str(interpreter), [str(interpreter), "-I", "-m", "devfactory.operator", *raw])
            if command == "session":
                profile, story = bound_profile(root, meta, issue, target if existing else None)
                if story and (blocker := launch_blocker(profile, story, session=True)):
                    with observe_request(directory, command, run, identity) as response:
                        return report_launch_blocker(blocker, response)
            if not existing:
                target, meta = provision_attempt(root, meta, issue, run)
                directory = target
            pinned = session_id(meta.get("operator_session"))
            if not pinned and command in ("session", "start", "resume"):
                pinned = str(uuid.uuid4()) if command == "session" else identity["acting_session"]
                if pinned:
                    meta["operator_session"] = pinned
                    record(launch, meta)
            identity["operator_session"] = pinned
    except (ValueError, OSError, RuntimeError, KeyError) as exc:
        operator_event(directory, command, run, "rejected", code=1, error=type(exc).__name__, **identity)
        raise
    try:
        with observe_request(directory, command, run, identity) as response:
            if command == "doctor":
                code = doctor(root, meta, issue, target / "diagnostics" / (str(time.time_ns()) + ".json"), target)
            elif command in ("session", "reopen"):
                if not identity["operator_session"]:
                    raise ValueError("no Claude operator session has been associated with this attempt")
                arguments = claude_arguments(root, command, issue, run, identity["operator_session"])
                os.chdir(meta.get("session_directory", root.parent.parent))
                # exec transfers control and the request lock is closed by the kernel on success.
                operator_event(directory, command, run, "handed_off", **identity)
                (directory / "requests" / identity["request_id"]).unlink()
                os.execvp("claude", arguments)
            elif command in ("status", "wait") and not (target / "state" / "runs.sqlite").is_file():
                progress = last_requests(target)
                reason = "preparation_not_acknowledged" if progress.get("execution") else "start_required"
                progress["operator_session"] = identity["operator_session"]
                launch_progress = {"schema": 1, "id": run, "status": "unstarted", "reason": reason,
                                   "stage": "preparation", "scope": "product", "active": False, "next_action": "start",
                                   "provenance": {"launch": "launch.json"}, "exit_code": None}
                snapshot = {"id": run, "status": "unstarted", "reason": reason,
                            "prepared_revision": meta["prepared_revision"], "operator": progress,
                            "progress": launch_progress}
                print(json.dumps(snapshot, indent=2))
                code = 0 if command == "status" else 2
                response["workflow_status"] = "unstarted"
            else:
                if command in ("start", "resume"):
                    profile, story = bound_profile(root, meta, issue, target)
                    if story and command == "start" and not (target / "state" / "runs.sqlite").is_file():
                        # The controller records a prepared requirements pause so the run can accept a revision.
                        if not material_questions(story) and (blocker := launch_blocker(profile, story)):
                            return report_launch_blocker(blocker, response)
                arguments = ["start", issue, "--product", "--id", run] if command == "start" else [command, run]
                if command == "start" and args.operation:
                    arguments += ["--operation", args.operation]
                if command == "resume" and args.prepared:
                    arguments += ["--prepared", str(args.prepared.resolve())]
                for option in ("save", "follow", "detail", "calls"):
                    if getattr(args, option, False):
                        arguments.append("--" + option)
                if getattr(args, "after_call", None) is not None:
                    arguments += ["--after-call", str(args.after_call)]
                code = controller(target, *arguments, response=response, identity=identity)
            response["code"] = code
            return code
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(f"driver: {exc}")
