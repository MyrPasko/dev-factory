"""Detached controller ownership and read-only monitoring."""

import json
import os
import subprocess
import sys
import time


def spawn(directory, run, lock):
    with (directory / "state" / "driver.log").open("a", encoding="utf-8") as log:
        subprocess.Popen(
            [sys.executable, "-m", "devfactory.cli", str(directory), "_drive", run, str(lock.fileno())],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, pass_fds=(lock.fileno(),),
            start_new_session=True, close_fds=True,
        )


def drive_owned(controller, run, descriptor):
    with os.fdopen(descriptor) as owner:
        if not os.path.samestat(os.fstat(owner.fileno()), controller.store.lock_path(run).stat()):
            raise ValueError("invalid controller lock")
        return controller._resume(controller.status(run))


def monitor(store, run, after, *, follow, events):
    while True:
        owned = store.active(run)
        state = store.load(run)
        if state is None:
            raise ValueError("unknown run")
        if events:
            for event in store.stream(run, after):
                after = event["cursor"]
                print(json.dumps(event), flush=True)
        if not owned and state["status"] == "running":
            state = {**state, "status": "interrupted", "reason": "controller_exited"}
        if not follow or not owned:
            return state
        time.sleep(0.15)
