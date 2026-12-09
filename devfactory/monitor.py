"""Detached controller ownership and read-only monitoring."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from .privacy import worker_environment
from .store import run_log_directory


def lifecycle(log, event, run, **fields):
    log.write(json.dumps({"event":event, "run":run, "time_ns":time.time_ns(), **fields}) + "\n")
    log.flush()


def spawn(directory, run, lock):
    folder = run_log_directory(directory / "state", run)
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
    with os.fdopen(os.open(folder / "driver.log", flags, 0o600), "a") as log:
        lifecycle(log, "spawn_requested", run)
        try:
            # The operator may launch from Local Dev, whose cwd or PYTHONPATH can contain a different release.
            package_root = str(Path(__file__).resolve().parents[1])
            bootstrap = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
                         "from devfactory.monitor import main; sys.exit(main())")
            child = subprocess.Popen(
                [sys.executable, "-I", "-c", bootstrap, package_root, str(directory), run, str(lock.fileno()),
                 str(log.fileno())],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                pass_fds=(lock.fileno(), log.fileno()),
                start_new_session=True, close_fds=True, env=worker_environment(os.environ),
            )
        except OSError as exc:
            lifecycle(log, "spawn_failed", run, error=type(exc).__name__)
            raise
        lifecycle(log, "spawned", run, pid=child.pid)
        # An embedded launcher may stay alive after the controller exits.
        threading.Thread(target=child.wait, daemon=True).start()


def drive_owned(controller, run, descriptor):
    with os.fdopen(descriptor) as owner:
        return resume_owned(controller, run, owner)


def resume_owned(controller, run, owner):
    if not os.path.samestat(os.fstat(owner.fileno()), controller.store.lock_path(run).stat()):
        raise ValueError("invalid controller lock")
    from .notification import notify
    state = controller._resume(controller.status(run))
    notify(controller, state)
    return state


def monitor(store, run, after, *, follow, events, calls=False, after_call=0):
    while True:
        owned = store.active(run)
        if events:
            for event in store.stream(run, after):
                after = event["cursor"]
                print(json.dumps(event), flush=True)
        if calls:
            for revision in store.revised_calls(run, after_call):
                after_call = revision["call_cursor"]
                print(json.dumps(revision), flush=True)
        if not follow or not owned:
            return store.progress(run, owned=owned)
        time.sleep(0.15)


def main():
    directory, run, descriptor, log_descriptor = sys.argv[1:]
    pid = os.getpid()
    with os.fdopen(int(descriptor)) as owner, os.fdopen(int(log_descriptor), "a") as log:
        lifecycle(log, "controller_started", run, pid=pid)
        try:
            from .cli import build
            state = resume_owned(build(Path(directory)), run, owner)
        except Exception as exc:
            lifecycle(log, "controller_failed", run, pid=pid, error=type(exc).__name__, code=1)
            return 1
        code = 0 if state["status"] in ("done", "ready", "frozen") else 2
        lifecycle(log, "controller_finished", run, pid=pid, status=state["status"], code=code)
    return code


if __name__ == "__main__":
    sys.exit(main())
