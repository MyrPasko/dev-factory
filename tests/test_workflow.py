import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from devfactory.adapters import git, ref
from devfactory.cli import build
from devfactory.fixture import ScriptedWorker, make_fixture


def finding(name, severity="blocking"):
    return {
        "id": name,
        "severity": severity,
        "expected": "List includes the item.",
        "observed": "Missing item.",
        "reproduction": "Render the one-item fixture.",
    }


def review(*findings):
    verdict = "repair" if any(f["severity"] == "blocking" for f in findings) else "pass"
    return {"verdict": verdict, "findings": list(findings)}


def change(path, content):
    return {"verdict": "complete", "edits": [{"path": path, "content": content}], "evidence": [path]}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = make_fixture(temp.name)
        self.assignments = self.read("assignments")
        self.scripts = self.read("scripts")
        self.core = build(self.root)
        self.addCleanup(self.core.store.db.close)
        self.web = self.assignments[:1]

    def read(self, name):
        return json.loads((self.root / (name + ".json")).read_text())

    def write(self, name, value):
        (self.root / (name + ".json")).write_text(json.dumps(value))

    def script(self, name, **roles):
        self.scripts.setdefault(name, {}).update(roles)
        self.core.worker = ScriptedWorker(self.scripts)
        self.write("scripts", self.scripts)

    def run_web(self):
        return self.core.start("DEMO-1", self.web, run="single")

    def test_reject_plan_then_advisory_and_exact_head_delivery(self):
        self.script(
            "web",
            plan_evaluator=[
                {"verdict": "revise", "reason": "Include AC1."},
                {"verdict": "accept", "reason": "AC1 covered."},
            ],
            reviewer=[review(finding("extract-helper", "advisory"))],
        )
        s = self.run_web()
        self.assertEqual(s["status"], "done")
        roles = [h["role"] for h in s["history"]]
        self.assertEqual(roles[:5], ["planner", "plan_evaluator"] * 2 + ["executor"])
        self.assertEqual(roles.count("executor"), 1)
        self.assertEqual(s["publications"]["web"]["sha"], s["checked"]["sha"])
        self.assertFalse(s["publications"]["web"]["draft"])
        self.assertEqual(ref(self.root / "web.git", s["branch"]), s["sha"])
        self.assertEqual(git(self.root / "web", "status", "--porcelain"), "")

    def test_two_repairs_replan_then_persistent_pause(self):
        f = finding("missing-item")
        self.script(
            "web",
            reviewer=[review(f)],
            executor=[change("view.py", f"# candidate {i}\n") for i in range(4)],
        )
        s = self.run_web()
        self.assertEqual(s["reason"], "persistent_finding")
        roles = [h["role"] for h in s["history"]]
        self.assertEqual(
            roles,
            [
                "planner",
                "plan_evaluator",
                "executor",
                "reviewer",
                "executor",
                "reviewer",
                "executor",
                "reviewer",
                "planner",
                "plan_evaluator",
                "executor",
                "reviewer",
            ],
        )
        record = s["repairs"]["missing-item"]
        self.assertEqual(len({o["sha"] for o in record["observations"]}), 4)
        self.assertTrue(all(a["to"] != a["from"] for a in record["attempts"]))
        self.assertFalse(s["publications"])

    def test_interrupted_repair_and_independent_finding(self):
        a, b = finding("a"), finding("b")
        fixed = self.scripts["web"]["executor"][0]
        self.script(
            "web",
            reviewer=[review(a), review(b), review(b), review()],
            executor=[
                change("view.py", "# base"),
                change("view.py", "# a"),
                change("view.py", "# b"),
                fixed,
            ],
        )
        real = self.core.worker.run

        def interrupted(role, request, path):
            if (
                role == "executor"
                and isinstance(request["feedback"], list)
                and request["feedback"][0]["id"] == "a"
            ):
                raise subprocess.TimeoutExpired("worker", 1)
            return real(role, request, path)

        with patch.object(self.core.worker, "run", interrupted):
            s = self.run_web()
        self.assertEqual(s["repairs"]["a"]["attempts"], [])
        other = build(self.root)
        self.addCleanup(other.store.db.close)
        s = other.resume("single")
        self.assertEqual(s["status"], "done")
        self.assertEqual([h["role"] for h in s["history"]].count("planner"), 1)

    def test_polish_or_test_edits_reopen_evidence(self):
        self.script(
            "web",
            test_writer=[change("test_case.py", "assert True\n")],
            polisher=[change("style.txt", "ok\n")],
        )
        s = self.run_web()
        self.assertEqual(s["status"], "done")
        for role in ("reviewer", "requirements"):
            self.assertEqual([h for h in s["history"] if h["role"] == role][-1]["sha"], s["sha"])

    def test_scope_freeze_resume_product_and_real_integration(self):
        external = {
            "verdict": "external",
            "repository": "api",
            "remaining": "Serve the items field.",
            "evidence": "The web unit fixture passes but the service omits items.",
        }
        self.script("web", reviewer=[external])
        s = self.run_web()
        self.assertEqual(s["reason"], "scope_decision")
        self.assertIsNone(ref(self.root / "web.git", s["branch"]))
        s = self.core.freeze("single")
        self.assertTrue(s["saved"]["checks"]["passed"])
        self.assertEqual(s["saved"]["sha"], ref(self.root / "web.git", s["branch"]))
        self.assertFalse(s["publications"])
        self.script("web", reviewer=[review()])
        product = self.core.continue_product("single", self.assignments)
        self.assertEqual(product["status"], "done")
        self.assertEqual(product["checked"]["revisions"]["web"], s["sha"])
        web = self.core.status(product["children"]["web"])
        self.assertNotIn("executor", [h["role"] for h in web["history"]])
        self.assertEqual(set(product["publications"]), {"web", "api", "api-tests"})
        for repo, pr in product["publications"].items():
            self.assertEqual(pr["sha"], product["checked"]["revisions"][repo])
        self.assertEqual(self.core.continue_product("single", self.assignments)["id"], product["id"])

    def test_conflict_pauses_entire_product_until_issue_consistent(self):
        records = self.read("issues")
        issue = records["DEMO-1"]
        issue["comments"].append(
            {"id": "m1", "criterion": "AC1", "author": "owner", "outcome": "Hide items."}
        )
        self.write("issues", records)
        s = self.core.start("DEMO-1", self.assignments, product=True)
        self.assertEqual(s["reason"], "requirements_conflict")
        self.assertFalse(s["children"])
        self.assertEqual(self.core.resume(s["id"])["status"], "paused")
        comment_count = self.core.store.db.execute(
            "SELECT count(*) FROM effects WHERE kind='comment'"
        ).fetchone()[0]
        self.assertEqual(comment_count, 1)
        issue["comments"].append(
            {
                "id": "m2",
                "criterion": "AC1",
                "author": "owner",
                "outcome": issue["criteria"]["AC1"],
                "supersedes": ["m1"],
            }
        )
        self.write("issues", records)
        self.assertEqual(self.core.resume(s["id"])["status"], "done")

    def test_minor_question_local_context_and_product_contract(self):
        q = {
            "verdict": "clarify",
            "question": {
                "criterion": "AC1",
                "impact": "minor",
                "evidence": "Existing empty state",
                "request": "Confirm wording.",
                "assumption": "Use existing copy.",
            },
        }
        self.script("web", reviewer=[q, review()])
        real = self.core.worker.run
        seen = []

        def record(role, request, path):
            seen.append(request)
            return real(role, request, path)

        with patch.object(self.core.worker, "run", record):
            s = self.core.start("DEMO-1", self.assignments, product=True)
        self.assertEqual(s["status"], "done")
        for req in seen:
            if req["scope"] == "repository":
                repo = req["assignments"][0]["repo"]
                self.assertEqual(set(req["context"]), {repo})
                sources = req["context"][repo]
                self.assertEqual(sources[0]["source"], f"{repo}/conventions")
                self.assertEqual(len(sources), 2 if req["role"] == "reviewer" else 1)
                self.assertIn("contract", req["contract"])
        self.assertEqual(
            self.core.store.db.execute("SELECT count(*) FROM effects WHERE kind='comment'").fetchone()[
                0
            ],
            1,
        )

    def test_invalid_output_stops_at_three_attempts(self):
        self.script("web", plan_evaluator=[{"verdict": "accept", "extra": "invalid"}])
        s = self.run_web()
        self.assertEqual(s["reason"], "invalid_result")
        count = self.core.store.db.execute(
            "SELECT count(*) FROM events WHERE outcome='invalid_result' AND evidence LIKE 'schema/%'"
        ).fetchone()[0]
        self.assertEqual(count, 3)
        self.assertEqual(s["base"], s["sha"])

    def test_failed_integration_blocks_every_publication(self):
        self.script("api-tests", test_writer=[change("suite.py", "raise SystemExit(7)")])
        s = self.core.start("DEMO-1", self.assignments, product=True)
        self.assertEqual(s["reason"], "integration_failed")
        self.assertEqual(s["checked"]["exit"], 7)
        self.assertFalse(s["publications"])

    def test_partial_publish_reconciled_after_lost_receipt(self):
        publish = self.core.delivery.publish

        def lost(repo, *args):
            result = publish(repo, *args)
            if repo == "api":
                raise RuntimeError("lost response")
            return result

        with patch.object(self.core.delivery, "publish", lost):
            s = self.core.start("DEMO-1", self.assignments, product=True)
        self.assertEqual(set(s["publications"]), {"web"})
        s = self.core.resume(s["id"])
        self.assertEqual(s["status"], "done")
        self.assertEqual(
            self.core.store.db.execute("SELECT count(*) FROM effects WHERE kind='pr'").fetchone()[0], 3
        )

    def test_dirty_or_escape_edit_never_reaches_source(self):
        self.script("web", executor=[change("../escaped", "bad")])
        s = self.run_web()
        self.assertEqual(s["reason"], "operation_failed")
        self.assertEqual(s["base"], s["sha"])

    def test_deliberately_failed_unit_is_locally_diagnosable(self):
        self.script("web", executor=[change("view.py", "def render(payload): return []\n")])
        s = self.run_web()
        self.assertEqual(s["reason"], "unit_failed")
        row = self.core.store.db.execute(
            "SELECT sha, outcome, evidence FROM events WHERE step='unit' AND outcome='failed'"
        ).fetchone()
        self.assertEqual(row, (s["sha"], "failed", "check/unit"))

    def test_worker_conflict_requires_relevant_pm_evidence(self):
        q = {
            "criterion": "AC1",
            "impact": "material",
            "evidence": "Two incompatible outcomes",
            "request": "Which outcome applies?",
            "assumption": "Waiting for PM.",
        }
        self.script("web", reviewer=[{"verdict": "clarify", "question": q}, review()])
        s = self.core.start("DEMO-1", self.assignments, product=True)
        self.assertEqual(s["reason"], "worker_clarification")
        self.assertNotIn("api", s["children"])
        issues = self.read("issues")
        issues["DEMO-1"]["revision"] = "2"
        issues["DEMO-1"]["description"] += " Editorial update."
        self.write("issues", issues)
        self.assertEqual(self.core.resume(s["id"])["reason"], "worker_clarification")
        issues["DEMO-1"]["comments"].append(
            {
                "id": "decision",
                "author": "owner",
                "criterion": "AC1",
                "outcome": issues["DEMO-1"]["criteria"]["AC1"],
            }
        )
        self.write("issues", issues)
        self.assertEqual(self.core.resume(s["id"])["status"], "done")

    def test_commit_survives_interruption_before_checkpoint(self):
        from devfactory.adapters import GitRepo

        original = GitRepo.apply

        class PowerLoss(BaseException):
            pass

        def crash(repo, *args):
            original(repo, *args)
            raise PowerLoss()

        with patch.object(GitRepo, "apply", crash), self.assertRaises(PowerLoss):
            self.run_web()
        interrupted = self.core.status("single")
        self.assertEqual(interrupted["next"], "apply")
        s = self.core.resume("single")
        self.assertEqual(s["status"], "done")
        self.assertEqual(s["base"], git(self.core._repo(s).path, "rev-parse", s["sha"] + "^"))

    def test_direct_product_continuation_without_completed_changes(self):
        dep = {
            "verdict": "external",
            "repository": "api",
            "remaining": "Service work.",
            "evidence": "Source.",
        }
        self.script("web", planner=[dep])
        s = self.run_web()
        self.assertEqual(s["sha"], s["base"])
        self.script("web", planner=[])
        result = self.core.continue_product(s["id"], self.assignments)
        self.assertEqual(result["status"], "done")
        self.assertNotIn("commit_url", self.core.status("single")["saved"])

    def test_modified_ref_invalidates_a_passing_check(self):
        real = self.core._publish

        def drift(s):
            git(self.core._repo(s).path, "update-ref", "refs/heads/" + s["branch"], s["base"])
            real(s)

        with patch.object(self.core, "_publish", drift):
            s = self.run_web()
        self.assertTrue(s["checked"]["passed"])
        self.assertEqual(s["reason"], "operation_failed")
        self.assertFalse(s["publications"])
