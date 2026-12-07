import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from devfactory.fixture import make_fixture


class MonitorTests(unittest.TestCase):
    def test_launch_reattach_two_monitors_one_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            profile = root / "profile.json"
            cfg = json.loads(profile.read_text())
            cfg["repos"]["web"]["unit"] = [sys.executable, "-c", "import time; time.sleep(.8)"]
            profile.write_text(json.dumps(cfg))
            cli = [sys.executable, "-m", "devfactory.cli", tmp]
            launch = subprocess.run([*cli, "start", "DEMO-1", "--repo", "web", "--id", "job"],
                                    capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(launch.stdout)["status"], "preparing")
            with subprocess.Popen([*cli, "attach", "job", "--follow"], stdout=subprocess.PIPE, text=True) as initial:
                self.assertIn("cursor", json.loads(initial.stdout.readline()))
                initial.terminate()
                initial.wait(timeout=5)
            with subprocess.Popen([*cli, "attach", "job", "--follow"], stdout=subprocess.PIPE, text=True) as a:
                with subprocess.Popen([*cli, "attach", "job", "--follow"], stdout=subprocess.PIPE, text=True) as b:
                    subprocess.run([*cli, "resume", "job"], stdout=subprocess.DEVNULL, check=True)
                    events_a = [json.loads(x) for x in a.communicate(timeout=25)[0].splitlines()]
                    events_b = [json.loads(x) for x in b.communicate(timeout=25)[0].splitlines()]
            self.assertEqual(events_a, events_b)
            self.assertEqual(events_a[-1]["status"], "done")
            events = events_a[:-1]
            self.assertEqual(len([e for e in events if e["step"] == "publish"]), 1)
            after = events[-2]["cursor"]
            tail = subprocess.check_output([*cli, "attach", "job", "--after", str(after)], text=True)
            self.assertEqual([json.loads(x) for x in tail.splitlines()][:-1], events[-1:])
            journal = json.loads(subprocess.check_output([*cli, "journal", "job"]))
            self.assertEqual(sum(c["kind"] == "worker" and c["name"] == "executor" for c in journal), 1)

    def test_same_id_is_owned_once_and_can_resume_after_the_driver_dies_mid_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = make_fixture(base / "fixture")
            bin_dir = base / "bin"
            bin_dir.mkdir()
            started, release = base / "fetch-started", base / "release-fetch"
            real_git = shutil.which("git")
            shim = bin_dir / "git"
            shim.write_text(f"""#!{sys.executable}
import os
import sys
import time
from pathlib import Path

started = Path({str(started)!r})
release = Path({str(release)!r})
if "fetch" in sys.argv and any(arg.endswith("/api.git") for arg in sys.argv) and not started.exists():
    started.write_text(str(os.getpid()))
    deadline = time.monotonic() + 30
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])
""")
            shim.chmod(0o700)
            env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
            cli = [sys.executable, "-m", "devfactory.cli", str(root)]

            def command(*args, check=True):
                return subprocess.run([*cli, *args], env=env, capture_output=True, text=True, check=check, timeout=30)

            launch = ("start", "DEMO-1", "--product", "--id", "retry")
            first = json.loads(command(*launch).stdout)
            self.assertEqual(first["status"], "preparing")
            try:
                deadline = time.monotonic() + 15
                while not started.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(started.exists())
                duplicate = json.loads(command(*launch).stdout)
                self.assertEqual(duplicate["progress"]["status"], "preparing")
                self.assertEqual(duplicate["progress"]["repository"], "api")
                progress = duplicate["progress"]["preparation"]
                self.assertIn("web", progress["members"])
                self.assertFalse(progress["members"].get("api"))
                self.assertFalse(json.loads(command("evidence", "retry").stdout)["attempts"])
                log = root / "state" / "logs" / "retry" / "driver.log"
                spawned = [row for line in log.read_text().splitlines()
                           if (row := json.loads(line))["event"] == "spawned"]
                self.assertEqual(len(spawned), 1)
                calls = [json.loads(line) for line in command("attach", "retry", "--calls").stdout.splitlines()][:-1]
                pending = next(item["call"]["id"] for item in calls
                               if item["call"]["name"] == "snapshot" and item["call"]["repo"] == "api")
                os.kill(spawned[0]["pid"], signal.SIGKILL)
                lost = command("wait", "retry", check=False)
                self.assertEqual(lost.returncode, 1)
                self.assertEqual(json.loads(lost.stdout)["reason"], "controller_exited")
                command("resume", "retry")
                finished = json.loads(command("wait", "retry").stdout)
                self.assertEqual(finished["status"], "done")
                self.assertEqual(finished["initial_git"]["web"], progress["members"]["web"]["sha"])
                updates = [json.loads(line) for line in command("attach", "retry", "--calls", "--after-call",
                           str(max(item["call_cursor"] for item in calls))).stdout.splitlines()][:-1]
                self.assertTrue(any(item.get("call", {}).get("id") == pending
                                    and item["call"]["outcome"] == "observation_lost" for item in updates))
                self.assertEqual(json.loads(command("status", "retry", "--detail").stdout)["manifest"]["policy"], "pinned-v1")
            finally:
                release.touch()
