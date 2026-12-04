import json
import subprocess
import sys
import tempfile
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
            self.assertEqual(json.loads(launch.stdout)["status"], "running")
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
