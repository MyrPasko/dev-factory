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
                raise subprocess.TimeoutExpired("worker", request["timeout_seconds"])
            raise KeyboardInterrupt()
        with patch.object(first.worker, "run", stop), self.assertRaises(KeyboardInterrupt):
            first.start("DEMO-1", self.assignments, product=True, run="retry")
        self.assertEqual(first.status("retry")["planner_timeouts"], 1)
        second = build(self.root)
        with patch.object(second.worker, "run", side_effect=subprocess.TimeoutExpired("worker", 3600)):
            state = second.resume("retry")
        self.assertEqual(state["reason"], "product_planner_timeout")
        self.assertEqual(second.resume("retry")["planner_timeouts"], 2)
        self.assertEqual(seen, [3600, 3600])
        third = build(self.root)
        original = third.worker.run
        def recover(role, request, path):
            if role == "planner" and request["scope"] == "product" and not getattr(recover, "failed", False):
                recover.failed = True
                raise subprocess.TimeoutExpired("worker", request["timeout_seconds"])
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

    def test_product_planner_and_evaluator_reopen_separate_conversations_after_restart(self):
        story = json.loads((self.root / "prepared/DEMO-1.json").read_text())
        first = build(self.root)
        visits = []
        def instrument(controller, interrupt=False):
            scripted = controller.worker.run
            def visit(role, request, directory):
                if request["scope"] == "product" and role in ("planner", "plan_evaluator"):
                    self.assertEqual(request.get("timeout_seconds"), 3600)
                elif request["scope"] == "repository":
                    expected = {
                        "planner": 1800, "plan_evaluator": 3600, "executor": 3600,
                        "reviewer": 1800, "requirements": 3600, "test_writer": 1800, "polisher": 1800,
                    }
                    self.assertEqual(request.get("timeout_seconds"), expected[role])
                out = scripted(role, request, directory)
                if request["scope"] != "product":
                    return out
                visits.append((role, request["session"].copy(), directory))
                if role == "planner" and request["role_attempt"] == 1:
                    out["clauses"][0]["actions"]["web"] = "undecided"
                if interrupt and role == "plan_evaluator":
                    raise KeyboardInterrupt()
                return out
            controller.worker.run = visit
        instrument(first, interrupt=True)
        with self.assertRaises(KeyboardInterrupt):
            first.start("DEMO-1", self.assignments, product=True, run="product-restart", prepared=story)
        second = build(self.root)
        instrument(second)
        state = second.resume("product-restart")
        self.assertEqual(state["status"], "done", state.get("detail"))
        self.assertEqual([h["verdict"] for h in state["history"] if h["role"] == "plan_evaluator"], ["revise", "accept"])
        for role in ("planner", "plan_evaluator"):
            attempts = [(s, path) for name, s, path in visits if name == role]
            self.assertFalse(attempts[0][0]["resume"])
            self.assertTrue(all(s["resume"] for s, _ in attempts[1:]))
            self.assertEqual(len({(s["id"], path) for s, path in attempts}), 1)
        self.assertEqual(len({s["id"] for s in state["sessions"].values()}), 3)
        self.assertTrue(all(s["closed"] for s in state["sessions"].values()))

    def test_repository_role_timeout_override_survives_resume(self):
        first = build(self.root)
        scripted = first.worker.run

        def interrupt_executor(role, request, directory):
            if role == "executor":
                self.assertEqual(request["timeout_seconds"], 3600)
                raise KeyboardInterrupt()
            return scripted(role, request, directory)

        with patch.object(first.worker, "run", interrupt_executor), self.assertRaises(KeyboardInterrupt):
            first.start("DEMO-1", self.assignments[:1], run="timeout-override")
        checkpoint = first.store.load("timeout-override")
        checkpoint["next_role_timeout_seconds"] = {"executor": 7200}
        first.store.save(checkpoint)

        second = build(self.root)
        scripted = second.worker.run

        def retry_executor(role, request, directory):
            if role == "executor" and request["timeout_seconds"] == 7200:
                return {}
            return scripted(role, request, directory)

        with patch.object(second.worker, "run", retry_executor):
            result = second.resume("timeout-override")
        self.assertEqual(result["status"], "done", result.get("detail"))
        self.assertNotIn("executor", result["next_role_timeout_seconds"])
        calls = second.store.calls("timeout-override")
        self.assertEqual([row["timeout_seconds"] for row in calls
                          if row["kind"] == "worker" and row["name"] == "executor"], [3600, 7200, 3600])
        self.assertEqual({row["timeout_seconds"] for row in calls
                          if row["kind"] == "worker" and row["name"] == "reviewer"}, {1800})

    def test_product_revision_opens_a_fresh_planner_conversation(self):
        story = json.loads((self.root / "prepared/DEMO-1.json").read_text())
        first = build(self.root)
        issue = {"criterion":"AC1", "impact":"material", "evidence":"Missing output",
                 "request":"Which output?", "assumption":"Await a decision."}
        with patch.object(first.worker, "run", return_value={"verdict":"clarify", "question":issue}):
            paused = first.start("DEMO-1", self.assignments, product=True, run="revision", prepared=story)
        self.assertEqual(paused["reason"], "worker_clarification", paused.get("detail"))
        old = paused["sessions"]["planner"]["id"]
        story.update(revision="2", resolves=[paused["blocked"]["id"]],
                     decisions=[dict(id="decision", criterion="AC1", outcome="Show each item.")])
        second = build(self.root)
        self.assertTrue(second.supply(paused, story))
        final = second.resume("revision")
        self.assertEqual(final["status"], "done", final.get("detail"))
        self.assertNotEqual(final["sessions"]["planner"]["id"], old)
        self.assertEqual(final["initial_git"], paused["initial_git"])
