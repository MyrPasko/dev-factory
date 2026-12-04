import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from devfactory.cli import build
from devfactory.fixture import make_fixture
from devfactory.journal import record_usage


class JournalTests(unittest.TestCase):
    def test_order_retries_usage_and_timeout_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            driver = build(root)
            assignments = json.loads((root / "assignments.json").read_text())[:1]
            with patch.object(driver.worker, "run", side_effect=subprocess.TimeoutExpired("worker", 1)):
                self.assertEqual(driver.start("DEMO-1", assignments, run="audit")["status"], "paused")
            original = driver.worker.run
            def worker(*args):
                record_usage({"usage": {"input_tokens": 0, "output_tokens": 4}})
                return original(*args)
            with patch.object(driver.worker, "run", worker):
                state = driver.resume("audit")
            self.assertEqual(state["status"], "done")
            driver._check_repo(state)
            driver.store.db.close()
            calls = json.loads(subprocess.check_output(
                [sys.executable, "-m", "devfactory.cli", tmp, "journal", "audit"]))
            units = [c for c in calls if c["kind"] == "command" and c["name"] == "unit"]
            self.assertEqual([c["sha"] for c in units], [state["sha"]]*2)
            self.assertLess(units[0]["id"], units[1]["id"])
            workers = [c for c in calls if c["kind"] == "worker"]
            self.assertEqual(workers[0]["coverage"], "timeout_before_usage")
            self.assertEqual(workers[0]["usage"], {})
            self.assertEqual(workers[1]["usage"], {"input_tokens": 0, "output_tokens": 4})
            self.assertTrue(all(c["parent"] and c["versions"]["profile"] for c in workers))
