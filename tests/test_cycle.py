import json
import tempfile
import unittest
from unittest.mock import patch

from devfactory.cli import build
from devfactory.fixture import make_fixture


class RepositoryCycleTests(unittest.TestCase):
    def setup_run(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = make_fixture(temp.name)
        controller = build(root)
        assignment = json.loads((root / "assignments.json").read_text())[:1]
        return controller, lambda: controller.start("DEMO-1", assignment, run="cycle")

    def test_requirements_correct_own_report_six_times(self):
        controller, start = self.setup_run()
        calls = []
        original = controller.worker.run
        def worker(role, request, tree):
            calls.append((role, request["candidate"], request.get("session", {}).get("id")))
            result = original(role, request, tree)
            if role == "requirements" and sum(r == role for r, _, _ in calls) <= 6:
                result["evidence"]["verification-note"] = "Incorrect key"
            return result
        controller.worker.run = worker
        self.assertEqual(start()["reason"], "invalid_result")
        self.assertEqual(controller.resume("cycle")["reason"], "invalid_result")
        self.assertEqual(controller.resume("cycle")["status"], "done")
        observed = [entry for entry in calls if entry[0] == "requirements"]
        self.assertEqual((len(observed), len(set(observed))), (7, 1))
        self.assertEqual([entry[0] for entry in calls].count("executor"), 1)

    def test_code_and_plan_gap_return_to_owner(self):
        for verdict, owner in (("gap", "executor"), ("plan_gap", "planner")):
            with self.subTest(verdict=verdict):
                controller, start = self.setup_run()
                original = controller.worker.run
                def worker(role, request, tree):
                    out = original(role, request, tree)
                    if role == "requirements" and request["role_attempt"] == 1:
                        out["verdict"] = verdict
                    return out
                controller.worker.run = worker
                state = start()
                self.assertEqual(state["status"], "done")
                roles = [h["role"] for h in state["history"]]
                self.assertEqual(roles[roles.index("requirements") + 1], owner)

    def test_polish_disposition_and_gate_retry(self):
        for impact in ("no_change", "mechanical", "behavior", "tests"):
            with self.subTest(impact=impact):
                controller, start = self.setup_run()
                original = controller.worker.run
                def worker(role, request, tree):
                    out = original(role, request, tree)
                    if role == "polisher" and impact != "no_change":
                        out["edits"] = [{"path": "notes.txt", "content": "Use stable display order."}]
                    if role == "reviewer":
                        if request["polish_change"]:
                            out["polish_impact"] = impact
                        else:
                            out = {"verdict": "repair", "findings": [{
                                "id": "await-check", "severity": "blocking", "kind": "pending_gate",
                                "expected": "Run lint", "observed": "Pending", "reproduction": "At gate"}]}
                    return out
                controller.worker.run = worker
                with patch.object(controller, "_check_repo", side_effect=OSError("runner unavailable")):
                    pending = start()
                self.assertEqual(pending["retry"], "unit")
                done = controller.resume("cycle")
                self.assertEqual(done["status"], "done")
                roles = [h["role"] for h in done["history"]]
                self.assertEqual(roles.count("executor"), 1)
                self.assertEqual(roles.count("polisher"), 1)
                following = roles[roles.index("polisher") + 1:]
                expected = [] if impact == "no_change" else ["reviewer"]
                if impact in ("behavior", "tests"):
                    expected += ["requirements", "test_writer"]
                self.assertEqual(following, expected)
