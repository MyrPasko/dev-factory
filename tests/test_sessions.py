import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from devfactory.cli import build
from devfactory.fixture import make_fixture


class SessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = make_fixture(tmp.name)
        self.assignments = json.loads((self.root / "assignments.json").read_text())

    def test_two_planner_timeouts_with_restart(self):
        first = build(self.root)
        seen = []
        def stop(role, request, path):
            seen.append(request["timeout_seconds"])
            if len(seen) == 1:
                raise subprocess.TimeoutExpired("worker", 900)
            raise KeyboardInterrupt()
        with patch.object(first.worker, "run", stop), self.assertRaises(KeyboardInterrupt):
            first.start("DEMO-1", self.assignments, product=True, run="retry")
        self.assertEqual(first.status("retry")["planner_timeouts"], 1)
        second = build(self.root)
        with patch.object(second.worker, "run", side_effect=subprocess.TimeoutExpired("worker", 900)):
            state = second.resume("retry")
        self.assertEqual(state["reason"], "product_planner_timeout")
        self.assertEqual(second.resume("retry")["planner_timeouts"], 2)
        self.assertEqual(seen, [900, 900])
        third = build(self.root)
        original = third.worker.run
        def recover(role, request, path):
            if role == "planner" and request["scope"] == "product" and not getattr(recover, "failed", False):
                recover.failed = True
                raise subprocess.TimeoutExpired("worker", 900)
            return original(role, request, path)
        with patch.object(third.worker, "run", recover):
            result = third.start("DEMO-1", self.assignments, product=True, run="recover")
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["history"][1]["role"], "plan_evaluator")

    def test_reviewer_resumes_same_conversation_in_stable_checkout(self):
        driver = build(self.root)
        original = driver.worker.run
        trace = []
        def first(role, request, path):
            if role == "reviewer":
                trace.append((request["session"].copy(), request["candidate"], path))
            if role == "requirements":
                raise KeyboardInterrupt()
            return original(role, request, path)
        with patch.object(driver.worker, "run", first), self.assertRaises(KeyboardInterrupt):
            driver.start("DEMO-1", self.assignments[:1], run="one")
        second = build(self.root)
        original = second.worker.run
        def more(role, request, path):
            if role == "test_writer":
                return {"verdict":"complete", "edits":[{"path":"added_test.py","content":"assert True\n"}],
                        "evidence":["test"]}
            if role == "reviewer":
                trace.append((request["session"].copy(), request["candidate"], path))
                self.assertIn("added_test.py", request["diff"])
            return original(role, request, path)
        with patch.object(second.worker, "run", more):
            final = second.resume("one")
        self.assertEqual(final["status"], "done")
        self.assertEqual(trace[0][0]["id"], trace[1][0]["id"])
        self.assertEqual(trace[0][2], trace[1][2])
        self.assertNotEqual(trace[0][1], trace[1][1])
        self.assertTrue(trace[1][0]["resume"])
        self.assertTrue(final["sessions"]["reviewer"]["closed"])
        another = second.start("DEMO-1", self.assignments[1:2], run="two")
        self.assertNotEqual(final["sessions"]["executor"]["id"], another["sessions"]["executor"]["id"])
