"""Run a check with bounded local output and process-specific resource accounting."""

import os
import signal
import subprocess
import sys
import tempfile
import time

from .journal import active, persist


def measure(argv, cwd, env, timeout=120):
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
        raise ValueError("expected a command argument array")
    started = time.monotonic()
    # Nested checks share the paired runner's process group so the outer wall limit reaches descendants.
    nested = "DEV_FACTORY_PAIR_DEADLINE" in os.environ
    if nested:
        timeout = min(timeout, max(0.0, float(os.environ["DEV_FACTORY_PAIR_DEADLINE"]) - time.time()))
    with tempfile.TemporaryFile() as output:
        try:
            child = subprocess.Popen(argv, cwd=cwd, env=env, stdout=output, stderr=subprocess.STDOUT,
                                     start_new_session=not nested)
        except OSError as exc:
            return {"exit": 127, "duration_s": time.monotonic() - started, "peak_rss_bytes": None,
                    "diagnostic": str(exc), "unavailable": True}
        timed_out = False
        try:
            call = active.get()
            if call is not None and call["kind"] == "command":
                call["pid"] = child.pid
                persist(call)
            while True:
                pid, status, usage = os.wait4(child.pid, os.WNOHANG)
                if pid:
                    break
                if time.monotonic() - started >= timeout:
                    try:
                        if nested:
                            child.kill()
                        else:
                            os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    _, status, usage = os.wait4(child.pid, 0)
                    timed_out = True
                    break
                time.sleep(.02)
        finally:
            if 'status' in locals() and (pid or timed_out):
                child.returncode = os.waitstatus_to_exitcode(status)
            else:
                child.kill()
                child.wait()
        output.seek(max(0, output.tell() - 32768))
        return {"exit": 124 if timed_out else child.returncode, "duration_s": time.monotonic() - started,
                "peak_rss_bytes": usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024),
                "diagnostic": output.read().decode(errors="replace").strip(), "timed_out": timed_out}
