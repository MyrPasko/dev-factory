import argparse
import hashlib
import json
import os
import sqlite3
import time
import uuid

from pydantic import TypeAdapter
from .contracts import Identifier, digest
from .prepared import PreparedStory, authorized_assignments, load_prepared
from .requirements_sources import prepared_path
from .preflight import check as preflight_check, figma_checks, install
from .profile import read_profile
from .monitor import drive_owned, monitor, spawn
from pathlib import Path

from .adapters import FixtureJira, LocalPublication
from .controller import Controller
from .fixture import ScriptedWorker, make_fixture
from .store import Store
from .workers import ClaudeWorker
from .services import GitHubDelivery
from .notification import notify
from .purifier import JiraHandoff, PublicationError
from .recovery import adopt


def build(directory, worker=None):
    root = Path(directory)
    profile = read_profile(root)
    store = Store(root / "state")
    jira = FixtureJira(root / "issues.json", store)
    target = profile.get("delivery", {})
    mode = target.get("kind", "local")
    if mode == "github":
        delivery = GitHubDelivery(target["targets"])
    elif mode == "local":
        delivery = LocalPublication({k: v["remote"] for k, v in profile["repos"].items()}, store)
    elif mode == "review":
        delivery = None
    else:
        raise ValueError(f"unknown delivery mode {mode}")
    if worker is None and profile.get("worker", {}).get("kind") == "claude":
        worker = ClaudeWorker(profile["worker"].get("executable", "claude"))
    return Controller(
        profile,
        store,
        jira,
        delivery,
        worker or ScriptedWorker(json.loads((root / "scripts.json").read_text())),
    )


def _spawn(controller, directory, state, lock):
    preparation = controller.store.preparation(state["id"]) if state["status"] in (
        "preparation_failed", "preparing") else None
    if preparation is not None and state["status"] == "preparation_failed":
        preparation["state"].update(status="preparing", reason=None)
        preparation.pop("failure", None)
        controller.store.save_preparation(preparation)
    try:
        spawn(directory.resolve(), state["id"], lock)
    except OSError as exc:
        if preparation is not None:
            controller.store.fail_preparation(preparation, "controller_spawn_failed", type(exc).__name__)
        raise



def publication(profile, key, previous=None, transport=None):
    try:
        reader = JiraHandoff.from_profile(profile, transport)
    except PublicationError:
        raise
    except (ValueError, KeyError, TypeError):
        raise PublicationError("publication_unverifiable", "Check the profile's Jira origin and publisher settings.") from None
    # Only the intake reader needs the credential. Probes and detached workers never inherit it.
    os.environ.pop("DEV_FACTORY_JIRA_AUTHORIZATION", None)
    return reader.read(key, previous)



def remember_publication(controller, issue):
    """Reject mutated bytes even when another attempt saw this revision first."""
    package = issue["purifier"]
    record = package["record"]
    config = controller.profile["jira_handoff"]
    attempt = controller.store.root.parent
    installed = (attempt / "launch.json").is_file() and attempt.parent.parent.name == "attempts"
    registry = Store(attempt.parents[2] / "intake") if installed else controller.store
    identity = digest([config.get("origin"), record["story"]["id"], record["revision"]])
    from .purifier import compare_publication
    try:
        with registry.transaction():
            previous = registry.get_effect("publication_revision", identity)
            compare_publication(record, previous)
            registry.effect("publication_revision", identity, {"record": record})
    finally:
        if installed:
            registry.close_thread()


def require_figma_access(controller, issue):
    failed = [row for row in figma_checks(controller.profile, issue, controller.worker) if row["status"] == "failed"]
    if failed:
        detail = " ".join(
            f"{row['source']} at node {row['node_id'] or 'unknown'}: {row['reason']}. {row['next_action']}"
            for row in failed
        )
        raise PublicationError("figma_preflight_failed", detail, next_action=failed[0]["next_action"])


def v3_start(controller, args, requested, transport):
    key = args.issue
    run = args.id or ("launch-" + hashlib.sha256(f"{key}/{args.operation}".encode()).hexdigest()[:40]
                      if args.operation else uuid.uuid4().hex)
    TypeAdapter(Identifier).validate_python(run)
    if args.prepared:
        raise PublicationError("invalid_arguments", "This profile reads the current Jira publication.")
    # A caller racing intake waits until a durable checkpoint exists. The driver
    # retains the same lock while running, so duplicate callers never spawn it.
    deadline = time.monotonic() + 60
    while True:
        try:
            with controller.store.exclusive(run) as lock:
                try:
                    state = controller.status(run)
                except KeyError:
                    issue = publication(controller.profile, key, transport=transport)
                    selected = authorized_assignments(issue, controller.profile["repos"] if args.product else [args.repo])
                    state = controller.start_input(run, key, selected, product=args.product,
                                                   reuse_from=args.reuse_from, verified_issue=issue)
                    if not issue["purifier_blockers"]:
                        require_figma_access(controller, issue)
                        from .operator import start_context
                        environment, context = start_context(args.directory, controller.profile)
                        context.update(kind=state["kind"], assignments=state["assignments"])
                        failures = [row for row in preflight_check(environment, context, before_snapshot=True) if not row["passed"]]
                        if failures:
                            raise PublicationError("preflight_failed", "Run doctor to inspect the failed start checks.")
                        if not issue["criteria"]:
                            raise PublicationError("empty_effective_scope", "The current publication has no effective work.")
                    state["launch_operation"] = args.operation
                    remember_publication(controller, issue)
                    state = controller.begin(state, requested_ns=requested)
                else:
                    check_start_identity(state, key, args)
                    os.environ.pop("DEV_FACTORY_JIRA_AUTHORIZATION", None)
                if state["status"] in ("preparing", "preparation_failed"):
                    if args.foreground:
                        state = controller._resume(state)
                    else:
                        _spawn(controller, args.directory, state, lock)
                if state["status"] == "paused":
                    notify(controller, state)
                return controller.store.progress(run, owned=not args.foreground and state["status"] in
                                                 ("preparing", "preparation_failed"))
        except BlockingIOError:
            try:
                state = controller.status(run)
            except KeyError:
                if time.monotonic() >= deadline:
                    raise PublicationError("launch_pending", "Jira intake is in progress. Retry this same operation.") from None
                time.sleep(0.05)
            else:
                check_start_identity(state, key, args)
                return controller.store.progress(run, owned=controller.store.active(run))


def check_start_identity(state, key, args):
    kind = "product" if args.product else "repository"
    if (state["key"] != key or state["kind"] != kind or state.get("launch_operation") != args.operation or
            not args.product and state["authorized"] != [args.repo]):
        raise PublicationError("launch_identity_conflict", "This run ID already belongs to another launch operation.")


def v3_resume(controller, args, transport):
    if args.prepared:
        raise PublicationError("invalid_arguments", "Manual resume reads the current Jira publication.")
    try:
        with controller.store.exclusive(args.run) as lock:
            try:
                state = controller.status(args.run)
            except KeyError:
                raise PublicationError("unknown_run", "No accepted Jira-backed run has that ID.") from None
            if state["parent"]:
                raise PublicationError("invalid_arguments", "Resume through the product run.")
            issue = publication(controller.profile, state["key"], state["issue"]["purifier"], transport)
            if state["status"] not in ("done", "ready", "frozen") and not issue["purifier_blockers"]:
                require_figma_access(controller, issue)
            remember_publication(controller, issue)
            restarting = (state["status"] not in ("done", "ready", "frozen") and adopt(controller, state, issue))
            if restarting:
                _spawn(controller, args.directory, state, lock)
            else:
                notify(controller, state)
            return controller.store.progress(args.run, owned=restarting)
    except BlockingIOError:
        return controller.store.progress(args.run, owned=True)


def main(jira_transport=None):
    requested = time.time_ns()
    parser = argparse.ArgumentParser(description="Run the local Dev Factory skeleton")
    parser.add_argument("directory", type=Path, help="local fixture directory")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("init", help="create a disposable product and synthetic records")
    installer = sub.add_parser("install-profile")
    installer.add_argument("source", type=Path)
    start = sub.add_parser("start")
    start.add_argument("issue")
    scope = start.add_mutually_exclusive_group(required=True)
    scope.add_argument("--repo")
    scope.add_argument("--product", action="store_true")
    start.add_argument("--id")
    start.add_argument("--operation", type=TypeAdapter(Identifier).validate_python)
    start.add_argument("--prepared", type=Path)
    start.add_argument("--reuse-from")
    start.add_argument("--foreground", action="store_true")
    for action in ("wait", "attach"):
        watcher = sub.add_parser(action)
        watcher.add_argument("run")
        watcher.add_argument("--after", type=int, default=0)
        watcher.add_argument("--follow", action="store_true")
        if action == "attach":
            watcher.add_argument("--calls", action="store_true", help="include call updates alongside workflow events")
            watcher.add_argument("--after-call", type=int, default=0, help="resume after this call revision cursor")
    child = sub.add_parser("_drive", help=argparse.SUPPRESS)
    child.add_argument("run")
    child.add_argument("descriptor", type=int)
    for name in ["status", "resume", "reconcile", "freeze", "continue-product"]:
        action = sub.add_parser(name)
        action.add_argument("run")
        if name == "resume":
            action.add_argument("--prepared", type=Path)
        if name == "status":
            action.add_argument("--detail", action="store_true", help="include the full pinned manifest and other check details")
    journal = sub.add_parser("journal")
    journal.add_argument("run")
    journal.add_argument("--after", type=int, default=0)
    evidence = sub.add_parser("evidence", help="export one run, its product continuation and repository history")
    evidence.add_argument("run")
    evidence.add_argument("--save", action="store_true", help="refresh state/logs/RUN/evidence.json")
    args = parser.parse_args()
    if args.action == "install-profile":
        install(args.source, args.directory)
        return 0
    if args.action == "init":
        make_fixture(args.directory)
        return
    if args.action in ("journal", "evidence"):
        store = Store(args.directory / "state", read_only=True)
        try:
            if args.action == "journal":
                print(json.dumps(store.calls(args.run, args.after), indent=2))
            elif args.save:
                print(store.save_evidence(args.run))
            else:
                print(json.dumps(store.evidence(args.run), ensure_ascii=False, indent=2))
        except (ValueError, OSError, sqlite3.Error) as exc:
            parser.error(str(exc))
        finally:
            store.close_thread()
        return 0
    if args.action in ("status", "wait", "attach"):
        store = Store(args.directory / "state", read_only=True)
        try:
            state = monitor(store, args.run, getattr(args, "after", 0),
                            follow=args.action == "wait" or getattr(args, "follow", False),
                            events=args.action == "attach", calls=getattr(args, "calls", False),
                            after_call=getattr(args, "after_call", 0))
        except (ValueError, OSError, sqlite3.Error) as exc:
            parser.error(str(exc))
        finally:
            store.close_thread()
    else:
        controller = build(args.directory)
        if args.action == "_drive":
            drive_owned(controller, args.run, args.descriptor)
            return 0
        if args.action in ("start", "resume") and "jira_handoff" in controller.profile:
            try:
                state = (v3_start(controller, args, requested, jira_transport) if args.action == "start" else
                         v3_resume(controller, args, jira_transport))
            except PublicationError as exc:
                print(json.dumps({"status": "blocked", **exc.diagnostic()}, indent=2))
                return 2
        elif args.action == "start":
            key = TypeAdapter(Identifier).validate_python(args.issue)
            file = args.prepared or prepared_path(args.directory, key)
            prepared = load_prepared(file, key)
            selected = authorized_assignments(prepared, controller.profile["repos"] if args.product else [args.repo])
            run = args.id or uuid.uuid4().hex
            proposal = controller.start_input(run, key, selected, product=args.product, prepared=prepared,
                                              reuse_from=args.reuse_from)
            try:
                with controller.store.exclusive(run) as lock:
                    state = controller.begin(proposal, requested_ns=requested)
                    if state["status"] in ("preparing", "preparation_failed"):
                        if args.foreground:
                            try:
                                state = controller._resume(state)
                            except Exception:
                                failed = controller.status(run)
                                if failed["status"] != "preparation_failed":
                                    raise
                                state = failed
                        else:
                            _spawn(controller, args.directory, state, lock)
                    state = controller.store.progress(run, owned=not args.foreground and state["status"] in (
                        "preparing", "preparation_failed"))
            except BlockingIOError:
                if controller._existing_start(proposal) is None:
                    parser.error("run is being registered; check its status")
                state = monitor(controller.store, run, 0, follow=False, events=False)
        elif args.action == "resume":
            try:
                with controller.store.exclusive(args.run) as lock:
                    state = controller.status(args.run)
                    if state["parent"]:
                        raise ValueError("resume through the product run")
                    preparing = state["status"] in ("preparing", "preparation_failed")
                    if args.prepared:
                        prepared = load_prepared(args.prepared, state["key"])
                        if preparing:
                            if PreparedStory.model_validate(prepared).snapshot(state["key"])["fingerprint"] != state["issue"]["fingerprint"]:
                                raise ValueError("preparation owns a different revision")
                            restart = True
                        else:
                            restart = controller.supply(state, prepared)
                    else:
                        restart = preparing or state["status"] in ("running", "paused") and not state.get("blocked")
                    if restart:
                        _spawn(controller, args.directory, state, lock)
                    state = controller.store.progress(args.run, owned=restart)
            except BlockingIOError:
                state = monitor(controller.store, args.run, 0, follow=False, events=False)
                if args.prepared:
                    incoming = PreparedStory.model_validate(load_prepared(args.prepared, state["key"])).snapshot(state["key"])
                    if incoming["fingerprint"] != state["issue"]["fingerprint"]:
                        raise ValueError("active run owns a different revision")
            except KeyError:
                parser.error("no preparation checkpoint; use start to validate legacy journal provenance")
        elif args.action == "continue-product":
            original = controller.status(args.run)
            assignments = authorized_assignments(original["issue"], controller.profile["repos"])
            state = controller.continue_product(args.run, assignments)
        else:
            state = getattr(controller, args.action)(args.run)
    fields = ["id", "launch_operation", "status", "reason", "detail", "sha", "blocked", "prepared_revision", "initial_git",
              "release_status", "local_delivery", "version", "progress", "publications"]
    detailed = (args.action in ("continue-product", "freeze", "reconcile")
                or getattr(args, "foreground", False) or getattr(args, "detail", False))
    if detailed or state["status"] in ("paused", "done", "ready", "frozen"):
        fields += ["saved", "checked", "story_review", "release_inputs", "publication_history", "replan_report", "local_delivery"]
    if detailed:
        fields.append("manifest")
    print(json.dumps({key: state[key] for key in fields if key in state},
                     indent=None if args.action == "attach" else 2))
    if args.action in ("status", "attach", "resume"):
        return 0
    if args.action == "start" and state["progress"]["active"]:
        return 0
    if state["status"] in ("done", "ready", "frozen"):
        return 0
    return state.get("progress", {}).get("exit_code") or 2


if __name__ == "__main__":
    raise SystemExit(main())
