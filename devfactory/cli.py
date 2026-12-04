import argparse
import json
import uuid

from .monitor import drive_owned, monitor, spawn
from pathlib import Path

from .adapters import FixtureJira, LocalPublication
from .controller import Controller
from .fixture import ScriptedWorker, make_fixture
from .store import Store
from .workers import ClaudeWorker


def build(directory, worker=None):
    root = Path(directory)
    profile = json.loads((root / "profile.json").read_text())
    store = Store(root / "state")
    jira = FixtureJira(root / "issues.json", store)
    delivery = LocalPublication({k: v["remote"] for k, v in profile["repos"].items()}, store)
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
    start = sub.add_parser("start")
    start.add_argument("issue")
    scope = start.add_mutually_exclusive_group(required=True)
    scope.add_argument("--repo")
    scope.add_argument("--product", action="store_true")
    start.add_argument("--id")
    start.add_argument("--foreground", action="store_true")
    for action in ("wait", "attach"):
        watcher = sub.add_parser(action)
        watcher.add_argument("run")
        watcher.add_argument("--after", type=int, default=0)
        watcher.add_argument("--follow", action="store_true")
    child = sub.add_parser("_drive", help=argparse.SUPPRESS)
    child.add_argument("run")
    child.add_argument("descriptor", type=int)
    for name in ["status", "resume", "freeze", "continue-product"]:
        sub.add_parser(name).add_argument("run")
    journal = sub.add_parser("journal")
    journal.add_argument("run")
    journal.add_argument("--after", type=int, default=0)
    args = parser.parse_args()
    if args.action == "init":
        make_fixture(args.directory)
        return
    if args.action == "journal":
        print(json.dumps(Store(args.directory / "state").calls(args.run, args.after), indent=2))
        return 0
    if args.action in ("status", "wait", "attach"):
        store = Store(args.directory / "state")
        state = monitor(store, args.run, getattr(args, "after", 0),
                        follow=args.action == "wait" or getattr(args, "follow", False),
                        events=args.action == "attach")
    else:
        controller = build(args.directory)
        if args.action == "_drive":
            drive_owned(controller, args.run, args.descriptor)
            return 0
        if args.action in ("start", "continue-product"):
            assignments = json.loads((args.directory / "assignments.json").read_text())
        if args.action == "start":
            selected = assignments if args.product else [a for a in assignments if a["repo"] == args.repo]
            if args.foreground:
                state = controller.start(args.issue, selected, product=args.product, run=args.id)
            else:
                run = args.id or uuid.uuid4().hex
                with controller.store.exclusive(run) as lock:
                    state = controller.prepare(run, args.issue, selected, product=args.product)
                    if state["status"] == "running":
                        spawn(args.directory.resolve(), run, lock)
        elif args.action == "resume":
            try:
                with controller.store.exclusive(args.run) as lock:
                    state = controller.status(args.run)
                    if state["parent"]:
                        raise ValueError("resume through the product run")
                    if state["status"] in ("running", "paused"):
                        spawn(args.directory.resolve(), args.run, lock)
            except BlockingIOError:
                state = controller.status(args.run)
        elif args.action == "continue-product":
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
                    "saved",
                    "checked",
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
