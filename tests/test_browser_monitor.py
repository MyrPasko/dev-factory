import json
import tempfile
import unittest
from pathlib import Path

from devfactory.store import Store
from monitor.observe import Observation


class BrowserMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.profile = Path(self.temp.name)
        self.store = Store(self.profile / "state")
        self.addCleanup(self.store.close_thread)
        self.view = Observation(self.profile, "demo")

    def save(self, run, kind="repository", **options):
        state = dict(id=run, kind=kind, status="running", manifest={}, next="planner",
                     key="DEMO-1", issue={"body": "private issue canary"})
        state.update(options)
        self.store.save(state)
        return state

    def call(self, attempt, name, outcome="running", **fields):
        entry = dict(run="demo", attempt=attempt, kind="step", name=name, outcome=outcome,
                     argv=["private process canary"])
        entry.update(fields)
        cursor = self.store.db.execute("INSERT INTO calls(run,body) VALUES(?,?)", ("demo", json.dumps(entry)))
        return cursor.lastrowid, entry

    def test_projects_concurrent_children_and_preserves_a_waiting_dependency(self):
        web, api, api_tests = (f"demo~repo~{name}" for name in ("web", "api", "api-tests"))
        self.save("demo", "product", next="delegate", assignments=[
            {"repo": "web"}, {"repo": "api"},
            {"repo": "api-tests", "inputs": {"artifacts": {"api": ["private artifact"]}}, "requires": ["web"]},
        ])
        for child in (web, api, api_tests):
            self.save(child, parent="demo", repo=child.split("~")[-1])
        delegate, _ = self.call("demo", "delegate")
        prior_step, _ = self.call(api, "unit", "executor", duration_ns=9_000_000_000)
        web_step, _ = self.call(web, "reviewer", parent=delegate, started_ns=1_000_000_000)
        api_step, api_row = self.call(api, "unit", parent=delegate, started_ns=2_000_000_000)
        with self.store.exclusive("demo"), self.store.exclusive(web), self.store.exclusive(api):
            first = self.view.payload(-1)
            self.assertTrue(first["reset"])
            self.assertEqual(first["root"]["current"], "delegate")
            self.assertEqual([row["current"] for row in first["branches"]], ["reviewer", "unit", None])
            self.assertEqual(first["branches"][-1]["status"], "waiting")
            self.assertEqual(first["branches"][-1]["requires"], ["api", "web"])
            self.assertEqual([row["id"] for row in first["operations"]], [delegate, prior_step, web_step, api_step])
            self.assertEqual(first["branches"][0]["timings"], {"reviewer": {"started_ms": 1000}})
            self.assertEqual(first["branches"][1]["timings"], {"unit": {"started_ms": 2000}})
            self.assertEqual(first["branches"][2]["timings"], {})
            self.assertNotIn("private", json.dumps(first))
            self.assertIsNone(self.view.payload(first["revision"]))
            api_row.update(outcome="operation_failed", exit=1, duration_ns=4_500_000_000)
            self.store.db.execute("UPDATE calls SET body=? WHERE id=?", (json.dumps(api_row), api_step))
            api_state = self.save(api, parent="demo", repo="api", status="paused", reason="operation_failed")
            self.store.event({**api_state, "turn": 1, "version": "fixture"}, "unit", "operation_failed",
                             f"checkpoint/{api}/unit")
            delta = self.view.payload(first["revision"])
            self.assertFalse(delta["reset"])
            self.assertEqual(delta["branches"][1]["nodes"]["unit"], "alarm")
            self.assertEqual(delta["branches"][1]["timings"], {"unit": {"duration_ms": 4500}})
            self.assertEqual([row["id"] for row in delta["operations"]], [api_step])
        interrupted = self.view.payload(delta["revision"])
        self.assertEqual(interrupted["root"]["status"], "interrupted")
        self.assertEqual(interrupted["branches"][0]["timings"], {})

    def test_active_edge_requires_a_handoff_within_the_same_drive(self):
        root = self.save("demo", "product", next="planner")
        drive, _ = self.call("demo", "drive", kind="controller")
        self.call("demo", "plan_evaluator", outcome="planner", parent=drive)
        self.store.event({**root, "turn": 1, "version": "fixture"}, "plan_evaluator", "planner",
                         "checkpoint/demo/plan_evaluator")
        moved, entry = self.call("demo", "planner", parent=drive)
        with self.store.exclusive("demo"):
            first = self.view.payload(-1)
            self.assertEqual(first["root"]["incoming"], ["plan_evaluator", "planner"])
            self.assertEqual(first["root"]["edges"], [["plan_evaluator", "planner", 1]])
            entry["outcome"] = "observation_lost"
            self.store.db.execute("UPDATE calls SET body=? WHERE id=?", (json.dumps(entry), moved))
            # A separate drive can start in the same position after a manual resume.
            resumed, _ = self.call("demo", "drive", kind="controller")
            self.call("demo", "planner", parent=resumed)
            again = Observation(self.profile, "demo").payload(-1)
            self.assertIsNone(again["root"]["incoming"])
            self.assertEqual(again["root"]["current"], "planner")

    def test_repository_clock_preserves_every_measured_visit_across_pause_and_resume(self):
        child = "demo~repo~api"
        self.save("demo", "product", next="delegate", assignments=[{"repo": "api"}])
        self.save(child, parent="demo", repo="api")
        self.call(child, "preflight", "planner", duration_ns=1_000_000_000)
        planner, _ = self.call(child, "planner", "plan_evaluator", duration_ns=7_000_000_000)
        self.call(child, "planner", "completed", kind="worker", parent=planner, duration_ns=6_000_000_000)
        visit, entry = self.call(child, "planner", started_ns=30_000_000_000)

        with self.store.exclusive("demo"), self.store.exclusive(child):
            running = self.view.payload(-1)["branches"][0]
            self.assertEqual(running["timings"]["planner"], {"started_ms": 30_000})
            self.assertEqual(running["work_time"], {"duration_ms": 8000, "started_ms": 30_000})

            entry.update(outcome="developer_decision", duration_ns=3_000_000_000)
            self.store.db.execute("UPDATE calls SET body=? WHERE id=?", (json.dumps(entry), visit))
            self.save(child, parent="demo", repo="api", status="paused", reason="developer_decision",
                      next="__end__", retry="planner")
            paused = self.view.payload(-1)["branches"][0]
            self.assertEqual(paused["status"], "paused")
            self.assertEqual(paused["timings"]["planner"], {"duration_ms": 3000})
            self.assertEqual(paused["work_time"], {"duration_ms": 11000})

            self.save(child, parent="demo", repo="api")
            self.call(child, "planner", started_ns=90_000_000_000)
            resumed = Observation(self.profile, "demo").payload(-1)["branches"][0]
            self.assertEqual(resumed["timings"]["planner"], {"started_ms": 90_000})
            self.assertEqual(resumed["work_time"], {"duration_ms": 11000, "started_ms": 90_000})

        interrupted = self.view.payload(-1)["branches"][0]
        self.assertEqual(interrupted["status"], "interrupted")
        self.assertEqual(interrupted["work_time"], {"duration_ms": 11000, "incomplete": True})

    def test_preparation_pause_has_no_active_planner(self):
        state = dict(id="demo", kind="product", status="paused", retry="planner",
                     next="__end__", reason="purifier_decision")
        self.store.save_preparation({"state": state})
        view = self.view.payload(-1)["root"]
        self.assertEqual(view["nodes"], {"snapshot": "paused"})
        self.assertEqual(view["current"], "snapshot")

    def test_terminal_handoff_marks_the_final_executed_step_done(self):
        state = self.save("demo", "product", status="done", next="__end__")
        self.call("demo", "publish", outcome="__end__")
        self.store.event({**state, "turn": 1, "version": "fixture"}, "publish", "__end__",
                         "checkpoint/demo/publish")
        view = self.view.payload(-1)
        self.assertEqual(view["root"]["nodes"]["publish"], "done")
        self.assertEqual(view["root"]["nodes"]["end"], "done")
        self.assertEqual(view["root"]["edges"], [["publish", "end", 1]])
        self.assertEqual(view["operations"][0]["outcome"], "__end__")

    def test_missing_database_is_waiting_without_creating_a_file(self):
        directory = self.profile / "unregistered"
        observation = Observation(directory, "absent")
        self.assertEqual(observation.payload(-1)["root"]["status"], "waiting")
        self.assertFalse(directory.exists())
