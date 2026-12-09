"""Publish a private pause notice and deliver it independently of Claude."""

import json
import shutil
import subprocess

from .contracts import digest
from .privacy import worker_environment
from .requirements_sources import _write_artifact
from .store import run_log_directory

APPLESCRIPT = """on run argv
    display notification (item 2 of argv) with title (item 1 of argv)
end run"""


def human_pause(state):
    return state.get("issue", {}).get("purifier") and state["status"] == "paused" and state.get("blocked")


def notify(controller, state):
    if not human_pause(state):
        return
    notice = {"run_id": state["id"], "issue": state["key"], "reason": state["reason"],
              "blocker": state["blocked"]["id"], "detail": state.get("detail"), "next_action": "Publish a Purifier resolution, then run resume."}
    identity = digest([state["id"], state["prepared_revision"], notice])
    if controller.store.get_effect("pause_notice", identity):
        return
    folder = run_log_directory(controller.store.root, state["id"])
    payload = json.dumps(notice, ensure_ascii=False).encode()
    _write_artifact(folder / "pause-notice.json", payload + b"\n")
    argv = controller.profile.get("pause_notification", {}).get("argv")
    if not argv and shutil.which("osascript"):
        argv = ["osascript", "-e", APPLESCRIPT, "Dev Factory " + state["id"],
                f"{notice['blocker']}. {notice['next_action']}"]
    delivered = False
    if argv:
        try:
            result = subprocess.run(argv, input=payload, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=10, check=False, env=worker_environment({}))
            delivered = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            pass
    if delivered:
        controller.store.effect("pause_notice", identity, {"delivered": True})
    controller.store.event(state, "notification", "delivered" if delivered else "local_notice", "pause-notice.json")
