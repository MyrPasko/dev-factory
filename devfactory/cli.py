import argparse
import json
import sqlite3
import time
import uuid

from pydantic import TypeAdapter
from .contracts import Identifier
from .prepared import PreparedStory, authorized_assignments, load_prepared
from .requirements_sources import prepared_path
from .preflight import install
from .profile import read_profile
from .monitor import drive_owned, monitor, spawn
from pathlib import Path

from .adapters import FixtureJira, LocalPublication
from .controller import Controller
from .fixture import ScriptedWorker, make_fixture
from .store import Store
from .workers import ClaudeWorker
from .services import GitHubDelivery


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


def main():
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
        if args.action == "start":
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
    fields = ["id", "status", "reason", "detail", "sha", "blocked", "prepared_revision", "initial_git",
              "release_status", "local_delivery", "version", "progress", "publications"]
    detailed = (args.action in ("continue-product", "freeze", "reconcile")
                or getattr(args, "foreground", False) or getattr(args, "detail", False))
    if detailed or state["status"] in ("paused", "done", "ready", "frozen"):
        fields += ["saved", "checked", "story_review", "release_inputs"]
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
