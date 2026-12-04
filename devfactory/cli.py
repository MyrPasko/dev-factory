import argparse
import json
import sqlite3
import uuid

from pydantic import TypeAdapter
from .contracts import Identifier
from .prepared import authorized_assignments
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


def main():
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
    child = sub.add_parser("_drive", help=argparse.SUPPRESS)
    child.add_argument("run")
    child.add_argument("descriptor", type=int)
    for name in ["status", "resume", "reconcile", "freeze", "continue-product"]:
        action = sub.add_parser(name)
        action.add_argument("run")
        if name == "resume":
            action.add_argument("--prepared", type=Path)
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
                            events=args.action == "attach")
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
            file = args.prepared or args.directory / "prepared" / (key + ".json")
            prepared = json.loads(file.read_text())
            selected = authorized_assignments(prepared, controller.profile["repos"] if args.product else [args.repo])
            if args.foreground:
                state = controller.start(args.issue, selected, product=args.product, run=args.id, prepared=prepared, reuse_from=args.reuse_from)
            else:
                run = args.id or uuid.uuid4().hex
                with controller.store.exclusive(run) as lock:
                    state = controller.prepare(run, args.issue, selected, product=args.product, prepared=prepared, reuse_from=args.reuse_from)
                    if state["status"] == "running":
                        spawn(args.directory.resolve(), run, lock)
        elif args.action == "resume":
            try:
                with controller.store.exclusive(args.run) as lock:
                    state = controller.status(args.run)
                    if state["parent"]:
                        raise ValueError("resume through the product run")
                    if args.prepared:
                        restart = controller.supply(state, json.loads(args.prepared.read_text()))
                    else:
                        restart = state["status"] in ("running", "paused") and not state.get("blocked")
                    if restart:
                        spawn(args.directory.resolve(), args.run, lock)
            except BlockingIOError:
                state = controller.status(args.run)
                if args.prepared:
                    from .prepared import PreparedStory
                    incoming = PreparedStory.model_validate_json(args.prepared.read_text()).snapshot(state["key"])
                    if incoming["fingerprint"] != state["issue"]["fingerprint"]:
                        raise ValueError("active run owns a different revision")
        elif args.action == "continue-product":
            original = controller.status(args.run)
            assignments = authorized_assignments(original["issue"], controller.profile["repos"])
            state = controller.continue_product(args.run, assignments)
        else:
            state = getattr(controller, args.action)(args.run)
    print(
        json.dumps(
            {
                k: state[k]
                for k in (
                    "id",
                    "status",
                    "reason",
                    "detail",
                    "sha",
                    "blocked",
                    "prepared_revision",
                    "initial_git",
                    "manifest",
                    "saved",
                    "checked",
                    "story_review",
                    "release_status",
                    "local_delivery",
                    "release_inputs",
                    "publications",
                    "version",
                )
                if k in state
            },
            indent=None if args.action == "attach" else 2,
        )
    )
    accepted = state["status"] in ("done", "ready", "frozen") or args.action in ("status", "attach", "resume")
    return 0 if accepted or (args.action == "start" and state["status"] == "running") else 2


if __name__ == "__main__":
    raise SystemExit(main())
