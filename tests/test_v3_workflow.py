import concurrent.futures
import contextlib
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from devfactory import candidate_checks, cli, delegation, jira_snapshot, joint, operator, preflight
from devfactory.adapters import git
from devfactory.contracts import digest
from devfactory.fixture import ScriptedWorker, make_fixture
from devfactory.store import Store
from test_purifier import MockJira


class ProductWorker(ScriptedWorker):
    def run(self, role, request, checkout):
        result = super().run(role, request, checkout)
        if request["scope"] == "product" and role in ("planner", "plan_evaluator"):
            inspected = []
            for identity, source in request.get("requirement_evidence", {}).items():
                if source["kind"] != "jira":
                    continue
                path = source.get("path")
                if not path:
                    return {"verdict": "source_unavailable", "source": identity}
                contents = json.loads((checkout / path).read_bytes())
                if jira_snapshot.json_digest(contents) != source["sha256"]:
                    return {"verdict": "source_unavailable", "source": identity}
                inspected.append(identity)
            result = {**result, "inspected_sources": inspected}
        if request["scope"] == "product" and role == "planner":
            claims = [{**row, "finding": row["id"], "criterion": row["criteria"][0]}
                      for row in request["issue"]["findings"]]
            result["requirement_claims"] = [{key: row[key] for key in
                                              ("finding", "criterion", "behavior", "observation", "sources")}
                                             for row in claims]
            result["candidate_checks"] = {}
            for assignment in result["assignments"]:
                assignment["inputs"] = {"artifacts": {}, "verification": []}
            for clause, claim in zip(result["clauses"], claims):
                criterion, observation = claim["criterion"], claim["observation"]
                clause.update(observations=[observation], proof_types={observation: ["scenario"]})
                result["candidate_checks"][criterion] = dict(criterion=criterion, observation=observation,
                    repo="api-tests", runner="python", test=f"scenarios/{criterion}.py",
                    fixtures=[f"scenarios/{criterion}.json"])
        if role == "executor" and request["assignments"][0]["repo"] == "api":
            result["edits"] = [dict(path="service.py", content="""def response():
    return {"items": ["one"]}


def remove_participant(cycle, participant):
    cycle.pop(participant)


def summarize(cycle):
    return {"participants": list(cycle), "scores": list(cycle.values()), "count": len(cycle)}
""")]
        if role == "test_writer" and request["assignments"][0]["repo"] == "api-tests":
            result = {**result, "edits": list(result["edits"])}
            for name, check in request["contract"]["candidate_checks"].items():
                test = """import json, os, runpy
from pathlib import Path
trees = json.loads(os.environ["DEV_FACTORY_TREES"])
fixtures = json.loads(os.environ["DEV_FACTORY_CHECK_FIXTURES"])
data = json.loads(Path(fixtures[0]).read_text())
api = runpy.run_path(f"{trees['api']}/service.py")
api["remove_participant"](data["cycle"], "pat")
"""
                assertions = {
                    "ITEM-001": 'assert list(data["cycle"]) == ["sam"]',
                    "ITEM-002": 'assert api["summarize"](data["cycle"]) == data["expected"]',
                }
                test += assertions[check["criterion"]] + "\n"
                if marker := request["verification"]["case_markers"].get(name):
                    test += f"print({marker!r})\n"
                fixture = {"cycle": {"pat": 10, "sam": 20},
                           "expected": {"participants": ["sam"], "scores": [20], "count": 1}}
                result["edits"] += [dict(path=check["test"], content=test),
                                    dict(path=check["fixtures"][0], content=json.dumps(fixture))]
        return result


class V3Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fixture = self.root / "profile"
        make_fixture(self.fixture)
        path = self.fixture / "profile.json"
        config = json.loads(path.read_text())
        self.notice = self.root / "received.json"
        config["jira_handoff"] = {"trusted_publishers": ["acct-dev-dan"], "criteria_field": "customfield_10028"}
        config["pause_notification"] = {"argv": [sys.executable, "-c",
            "import sys; from pathlib import Path; Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())",
            str(self.notice)]}
        config["delivery"] = {"kind": "review"}
        config["candidate_runners"] = {"python": {"argv": [sys.executable, "-B", "{test}"],
                                               "repos": ["api-tests"], "paths": ["scenarios"], "create": True}}
        config["integration"]["evidence"]["scenarios"] = []
        config["integration"]["argv"] = [sys.executable, "-c", """import json, os
from pathlib import Path
inputs = json.loads(Path(os.environ["DEV_FACTORY_INPUT"]).read_text())
Path(os.environ["DEV_FACTORY_REPORT"]).write_text(json.dumps({
    "environment": "synthetic-python", "revisions": inputs["revisions"],
    "contract": inputs["contract"], "scenarios": [],
}))
"""]
        path.write_text(json.dumps(config))
        scripts = json.loads((self.fixture / "scripts.json").read_text())
        self.controller = cli.build(self.fixture, worker=ProductWorker(scripts))
        self.mock = MockJira()
        self.addCleanup(self.controller.store.close_thread)

    def invoke(self, *args):
        with patch.object(sys, "argv", ["dev-factory", str(self.fixture), *args]), contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.main(self.mock)
        return code, json.loads(out.getvalue())

    def test_jira_ignores_local_package_and_paused_resume_reuses_id(self):
        local = self.fixture / "prepared" / "DEMO-42.json"
        local.parent.mkdir(exist_ok=True)
        local.write_text('{"revision": "old-local-invalid"}')
        code, result = self.invoke("start", "DEMO-42", "--product", "--operation", "test-request-1")
        self.assertEqual((code, result["status"], result["prepared_revision"]), (2, "paused", "1"))
        run = result["id"]
        self.assertEqual(result["progress"]["next_action"], "resume")
        self.assertNotIn("initial_git", result)
        self.assertEqual(json.loads(self.notice.read_text())["blocker"], "B-PRE-001")
        self.assertFalse(Store(self.fixture / "state", read_only=True).active(run))
        self.assertEqual(self.invoke("resume", run)[1]["status"], "paused")
        self.mock.use("revision-2")
        # A stale Jira publication cannot use the old local file as a fallback.
        self.mock.story["fields"]["summary"] = "Source drift"
        self.assertEqual(self.invoke("resume", run)[1]["reason"], "stale_analysis")
        self.assertEqual(cli.build(self.fixture).status(run)["prepared_revision"], "1")
        self.mock = MockJira("revision-2")
        with patch.object(cli, "spawn") as spawn:
            resumed = self.invoke("resume", run)[1]
            spawn.assert_called_once()
        self.assertEqual((resumed["id"], resumed["prepared_revision"]), (run, "2"))
        self.assertNotIn("initial_git", resumed)
        adopted = cli.build(self.fixture).status(run)
        self.assertEqual(len(adopted["publication_history"]), 1)
        self.assertEqual(adopted["publication_history"][0]["resolved_blockers"], ["B-PRE-001"])

    def test_unknown_scope_pauses_and_interrupted_adoption_rolls_back(self):
        def unknown(analysis, _):
            analysis["blockers"][0]["affected_requirements"] = []
        self.mock.rewrite_package(unknown)
        code, result = self.invoke("start", "DEMO-42", "--product", "--id", "unscoped")
        self.assertEqual(code, 2)
        self.assertTrue(result["detail"]["B-PRE-001"]["unknown_scope"])
        self.assertNotIn("initial_git", result)
        self.mock.use("revision-2")
        code, result = self.invoke("resume", "unscoped")
        self.assertEqual((code, result["reason"]), (2, "resume_blocker_unresolved"))

        # An authorized, explicit availability marker can resolve unknown scope.
        self.mock.use("revision-4")
        with patch.object(Store, "save_preparation", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.invoke("resume", "unscoped")
        state = self.controller.status("unscoped")
        self.assertEqual((state["status"], state["prepared_revision"]), ("paused", "1"))
        self.assertIsNone(self.controller.store.get_effect("purifier_package", "unscoped/4"))
        with patch.object(cli, "spawn") as spawn:
            self.assertEqual(self.invoke("resume", "unscoped")[1]["prepared_revision"], "4")
            self.assertEqual(self.invoke("resume", "unscoped")[1]["prepared_revision"], "4")
        self.assertEqual(len(self.controller.status("unscoped")["publication_history"]), 1)

    def test_manual_resume_keeps_git_pins_and_checks_the_scope_again(self):
        from argparse import Namespace
        from devfactory.purifier import PublicationError
        self.mock.use("revision-2")
        args = Namespace(product=True, id="pinned-resume", operation=None, prepared=None, directory=self.fixture,
                         issue="DEMO-42", repo=None, foreground=True, reuse_from=None)
        driver = self.controller
        worker = driver.worker.run
        def ask(role, request, checkout):
            if role == "planner" and request["scope"] == "repository" and request["assignments"][0]["repo"] == "api-tests":
                return {"verdict": "clarify", "question": {"criterion": "ITEM-001", "evidence": "Q-91",
                        "request": "Can the admin remove a participant from a small cycle?",
                        "impact": "material", "assumption": "ask Purifier"}}
            return worker(role, request, checkout)
        with patch.object(driver.worker, "run", side_effect=ask):
            paused = cli.v3_start(driver, args, time.time_ns(), self.mock)
        original = paused["initial_git"]
        self.assertEqual(paused["reason"], "worker_clarification")
        api = self.fixture / "api"
        git(api, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-m", "Unrelated upstream change")
        git(api, "push", str(self.fixture / "api.git"), "main")
        self.assertNotEqual(git(api, "rev-parse", "HEAD"), original["api"])
        self.mock.use("revision-3")
        with self.assertRaisesRegex(PublicationError, "does not resolve"):
            cli.v3_resume(driver, Namespace(run=paused["id"], prepared=None, directory=self.fixture), self.mock)
        def clarify(analysis, _):
            analysis["questions"].append({"id": "Q-91", "question": "Can the admin remove a participant from a small cycle?",
                                           "why": "The scenario came up in the repository.", "affected_requirements": ["ITEM-001"],
                                           "status": "answered", "answered_by": "CLAR-091"})
            analysis["clarifications"].append({"id": "CLAR-091", "authority": "po", "author_account_id": "acct-po-olivia",
                "statement": "An admin may remove a participant even from a two-person cycle.", "question_id": "Q-91",
                "affected_requirements": ["ITEM-001"], "supersedes": [{"id": "ITEM-001", "kind": "requirement"}],
                "sources": [{"source": "DEMO-42/comment/10101"}]})
        self.mock.rewrite_package(clarify)
        # Simulate a later publication after the previously observed revision 3.
        block = self.mock.comments[-1]["body"]["content"][-1]["content"][0]
        record = json.loads(block["text"])
        record["revision"] = 4
        block["text"] = json.dumps(record)
        resume = Namespace(run=paused["id"], prepared=None, directory=self.fixture)
        with patch.object(cli, "spawn", side_effect=lambda *args: driver._resume(driver.status(paused["id"]))):
            result = cli.v3_resume(driver, resume, self.mock)
        self.assertEqual(result["status"], "done", result.get("detail"))
        self.assertEqual(result["initial_git"], original)
        self.assertEqual(result["publication_history"][0]["affected_requirements"], ["ITEM-001"])
        self.assertTrue(result["story_review"]["accepted"])
        self.assertEqual(result["checked"]["evidence"]["scenarios"]["ITEM-001"]["revisions"]["api"],
                         result["local_delivery"]["candidates"]["api"]["sha"])

    def test_approved_new_test_and_fixture_execute_through_joint_gate(self):
        self.mock.use("revision-2")
        calls = dict(product=True, id="review-v3", operation=None, prepared=None,
                     directory=self.fixture, issue="DEMO-42", repo=None, foreground=True, reuse_from=None)
        from argparse import Namespace
        with patch.object(self.controller.worker, "run", wraps=self.controller.worker.run) as worker:
            outcome = cli.v3_start(self.controller, Namespace(**calls), time.time_ns(), self.mock)
        self.assertEqual(outcome["status"], "done", outcome.get("detail") or outcome.get("feedback"))
        review_timeouts = [
            request.get("timeout_seconds")
            for role, request, _ in (call.args for call in worker.call_args_list)
            if role == "reviewer" and request["scope"] == "product"
        ]
        self.assertEqual(review_timeouts, [3600])
        check = outcome["checked"]
        receipt = check["evidence"]["scenarios"]["ITEM-002"]
        candidate = outcome["local_delivery"]["candidates"]["api-tests"]
        self.assertEqual(receipt["revisions"]["api-tests"], candidate["sha"])
        self.assertEqual(receipt["files"].keys(), {"scenarios/ITEM-002.py", "scenarios/ITEM-002.json"})
        self.assertEqual(git(candidate["git_dir"], "ls-tree", candidate["base"], "--", "scenarios"), "")
        self.assertEqual(outcome["replan_report"][0]["label"], "Replaced by replan")
        self.assertEqual(outcome["replan_report"][1]["label"], "Outside the scope of this run")

    def test_figma_story_links_require_preflight_before_dispatch(self):
        from argparse import Namespace
        from devfactory.purifier import PublicationError

        self.mock.use("revision-4")
        url = "https://www.figma.com/design/GuardFixture/Report?node-id=14-22"
        description = self.mock.story["fields"]["description"]
        description["content"].append({"type": "paragraph", "content": [
            {"type": "text", "text": "Report design",
             "marks": [{"type": "link", "attrs": {"href": url}}]},
        ]})

        def refresh(analysis, _):
            snap = analysis["source_snapshot"]
            ref = "DEMO-42/field/description"
            documents = jira_snapshot.documents(self.mock.story, self.mock.epic, self.mock.original_comments,
                                                 snap["selection"])
            for source in snap["sources"]:
                if source["id"] == ref:
                    source["digest"] = jira_snapshot.json_digest(json.loads(documents[ref]))
            snap["digest"] = jira_snapshot.json_digest(snap["sources"])

        self.mock.rewrite_package(refresh)
        issue = cli.publication(self.controller.profile, "DEMO-42", transport=self.mock)
        target = next(iter(issue["figma_preflight_targets"].values()))
        self.assertEqual(target, {"file_key": "GuardFixture", "node_id": "14:22",
                                  "reference": "DEMO-42/field/description"})
        self.assertEqual(preflight.figma_checks(self.controller.profile, issue)[0]["reason"],
                         "figma_mcp_not_authorized")
        deployment = {"driver_version": "v3", "release": "driver", "profile": "fixture"}
        with patch.object(operator, "bound_profile", return_value=(self.fixture, None)), \
                patch.object(cli, "publication", return_value=issue), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(operator.doctor(self.root, deployment, "DEMO-42"), 2)
        report = json.loads(out.getvalue())
        self.assertFalse(report["ready_to_start"])
        self.assertIn("figma_mcp_not_authorized", [row.get("reason") for row in report["diagnostics"]])

        args = Namespace(product=True, id="figma-guard", operation=None, prepared=None,
                         directory=self.fixture, issue="DEMO-42", repo=None, foreground=False, reuse_from=None)
        self.controller.profile["requirements_sources"] = {"figma_mcp": True}
        denied = dict.fromkeys(issue["figma_preflight_targets"], "figma_auth_required")
        with patch.object(self.controller.worker, "probe_figma", create=True, return_value=denied) as probe, \
                patch.object(cli, "spawn") as spawn:
            with self.assertRaises(PublicationError) as error:
                cli.v3_start(self.controller, args, time.time_ns(), self.mock)
            self.assertEqual(error.exception.reason, "figma_preflight_failed")
            self.assertIn("claude mcp login figma", error.exception.diagnostic()["next_action"])
            self.assertIsNone(self.controller.store.preparation(args.id))
            spawn.assert_not_called()
            probe.assert_called_once_with(issue["figma_preflight_targets"])
            probe.return_value = {}
            result = cli.v3_start(self.controller, args, time.time_ns(), self.mock)
            self.assertEqual(result["status"], "preparing")
            spawn.assert_called_once()
            probe.return_value = denied
            previous = self.controller.status(args.id)
            with self.assertRaises(PublicationError):
                cli.v3_resume(self.controller, Namespace(run=args.id, prepared=None, directory=self.fixture),
                              self.mock)
            self.assertEqual(self.controller.status(args.id), previous)
            self.assertEqual(spawn.call_count, 1)

    def test_missing_runner_pauses_before_repository_dispatch(self):
        from argparse import Namespace
        profile = self.fixture / "profile.json"
        config = json.loads(profile.read_text())
        config.pop("candidate_runners")
        config["integration"]["evidence"]["scenarios"] = ["legacy-soft-delete"]
        profile.write_text(json.dumps(config))
        driver = cli.build(self.fixture, worker=self.controller.worker)
        self.mock.use("revision-2")
        args = Namespace(product=True, id="without-runner", operation=None, prepared=None,
                         directory=self.fixture, issue="DEMO-42", repo=None, foreground=True, reuse_from=None)
        result = cli.v3_start(driver, args, time.time_ns(), self.mock)
        self.assertEqual(result["reason"], "verification_feasibility")
        self.assertEqual(result["children"], {})
        self.assertTrue(result["detail"]["failures"])

    def test_joint_verification_uses_the_replan_and_repairs_a_missing_fixture(self):
        from argparse import Namespace
        profile = self.fixture / "profile.json"
        config = json.loads(profile.read_text())
        config["candidate_runners"]["python"].pop("argv")
        config["candidate_runners"]["python"]["joint_lane"] = "api"
        config["integration"]["evidence"].update(
            scenarios=["legacy-soft-delete"], optional_scenarios=["legacy-retry"], instructions="Require soft delete.")
        config["integration"]["argv"] = [sys.executable, "-c", """import hashlib, json, os, subprocess, sys
from pathlib import Path
expected = json.loads(Path(os.environ["DEV_FACTORY_INPUT"]).read_text())
assert "legacy-soft-delete" not in expected["scenarios"]
assert set(expected["scenarios"]) == {"ITEM-001", "ITEM-002"}
trees = json.loads(os.environ["DEV_FACTORY_TREES"])
results = []
for name, check in expected["scenario_checks"].items():
    cwd = Path(trees[check["repo"]])
    assert all(hashlib.sha256((cwd / path).read_bytes()).hexdigest() == sha for path, sha in check["files"].items())
    env = dict(os.environ, DEV_FACTORY_CHECK_FIXTURES=json.dumps(check["fixtures"]))
    data = subprocess.check_output([sys.executable, "-B", check["test"]], cwd=cwd, env=env)
    assert data.decode().strip() == check["marker"]
    results.append(dict(name=name, passed=True, facts={check["observation"]: {
        "marker": check["marker"], "lane": check["lane"], "executed": 1,
        "report_sha256": hashlib.sha256(data).hexdigest(),
    }}))
Path(os.environ["DEV_FACTORY_REPORT"]).write_text(json.dumps({
    "environment": "synthetic-python", "revisions": expected["revisions"],
    "contract": expected["contract"], "scenarios": results,
}))
"""]
        profile.write_text(json.dumps(config))
        driver = cli.build(self.fixture, worker=self.controller.worker)
        normal_worker = driver.worker.run
        writes, planner_checks = [], []

        def worker(role, request, checkout):
            out = normal_worker(role, request, checkout)
            if role == "planner" and request["scope"] == "product":
                planner_checks.append(request["verification"])
            if role == "test_writer" and request["assignments"][0]["repo"] == "api-tests":
                writes.append(request["feedback"])
                if len(writes) == 1:
                    out["edits"] = [row for row in out["edits"] if row["path"].endswith(".py")]
            return out

        args = Namespace(product=True, id="scoped-joint", operation=None, prepared=None,
                         directory=self.fixture, issue="DEMO-42", repo=None, foreground=True, reuse_from=None)
        self.mock.use("revision-2")
        run_joint = joint.run

        def run_saved_stand_plan(core, state, *args):
            contract = state["contract"]
            annotated = {
                name: {**check, "test": check["test"] + " :: " + candidate_checks.marker(name, check)}
                for name, check in contract["candidate_checks"].items()
            }
            return run_joint(core, {**state, "contract": {**contract, "candidate_checks": annotated}}, *args)

        with patch.object(driver.worker, "run", side_effect=worker), patch.object(joint, "run", run_saved_stand_plan):
            outcome = cli.v3_start(driver, args, time.time_ns(), self.mock)
        self.assertEqual(outcome["status"], "done", outcome.get("detail"))
        self.assertTrue(planner_checks)
        self.assertNotIn("legacy-soft-delete", json.dumps(planner_checks))
        self.assertNotIn("Require soft delete", json.dumps(planner_checks))
        self.assertEqual(len(writes), 2)
        self.assertIn("Missing pinned test or fixture", writes[-1]["planned_test_failures"]["ITEM-002"])
        receipt = outcome["checked"]["evidence"]["scenarios"]["ITEM-002"]
        self.assertEqual(receipt["criterion"], "ITEM-002")
        candidate = outcome["local_delivery"]["candidates"]["api-tests"]
        self.assertEqual(receipt["revisions"]["api-tests"], candidate["sha"])
        self.assertEqual(git(candidate["git_dir"], "ls-tree", candidate["base"], "--", "scenarios"), "")

    def test_candidate_check_paths_are_strict_and_saved_test_notes_retain_marker_binding(self):
        tree = self.fixture / "api-tests"
        file = tree / "scenarios/report.py"
        file.parent.mkdir()
        check = {"criterion": "AC1", "observation": "approved evidence", "repo": "api-tests",
                 "runner": "python", "test": "scenarios/report.py"}
        name = "report"
        approved_marker = candidate_checks.marker(name, check)
        file.write_text("# " + approved_marker + "\n")
        git(tree, "add", check["test"])
        state = {"kind": "product", "issue": {"purifier": {"format": "fixture"}},
                 "assignments": [{"repo": "api-tests", "criteria": ["AC1"]}]}
        plan = {"clauses": [{"criterion": "AC1", "observations": ["approved evidence"],
                            "proof_types": {"approved evidence": ["scenario"]}}],
                "candidate_checks": {name: check}}
        self.assertEqual(candidate_checks.plan_errors(self.controller, state, plan), [])
        normalized = candidate_checks.files(check, tree, approved_marker)
        annotated = {**check, "test": check["test"] + " :: " + approved_marker + " " + "details " * 60}
        oversized = {**check, "test": "scenarios/" + "é" * 130 + ".py"}
        for bad in (annotated, oversized):
            with self.subTest(path=bad["test"][:40]):
                invalid = {**plan, "candidate_checks": {name: bad}}
                self.assertIn("only exact repository-relative test and fixture paths",
                              candidate_checks.plan_errors(self.controller, state, invalid)[0])
        self.assertEqual(candidate_checks.files(annotated, tree, approved_marker), normalized)
        with self.assertRaisesRegex(ValueError, "exact repository-relative"):
            candidate_checks.files(annotated, tree, "DFCHKincorrect")
        file.write_text("# wrong marker\n")
        with self.assertRaisesRegex(ValueError, "missing the approved case marker"):
            candidate_checks.files(annotated, tree, approved_marker)

    def test_planned_joint_scenario_needs_a_matching_execution_receipt(self):
        check = {"criterion": "ITEM-002", "observation": "Exclude removed participants", "lane": "api",
                 "marker": "DFCHK012345", "files": {"test.py": "a" * 64}}
        expected = {"revisions": {"api": "b" * 40}, "contract": "contract", "scenarios": ["report"],
                    "scenario_checks": {"report": check}}
        proof = {"lane": "api", "marker": check["marker"], "executed": 1, "report_sha256": "c" * 64}
        for change in ({"lane": "browser"}, {"marker": "legacy"}, {"executed": 0}):
            with self.subTest(change=change):
                row = {"name": "report", "passed": True, "facts": {check["observation"]: {**proof, **change}}}
                report = {"environment": "synthetic", "contract": "contract", "revisions": expected["revisions"],
                          "scenarios": [row]}
                with self.assertRaisesRegex(ValueError, "lacks an executed receipt"):
                    joint.accept_report(report, expected, {}, self.root)

    def test_concurrent_launch_reuses_one_dispatch_and_deliberate_launch_is_distinct(self):
        from argparse import Namespace
        self.mock.use("revision-2")
        binder = threading.Barrier(2)
        def launch(operation, concurrent=False):
            driver = cli.build(self.fixture)
            args = Namespace(product=True, id=None, operation=operation, prepared=None, directory=self.fixture,
                             issue="DEMO-42", repo=None, foreground=False, reuse_from=None)
            if concurrent:
                binder.wait(timeout=5)
            try:
                return cli.v3_start(driver, args, time.time_ns(), self.mock)
            finally:
                driver.store.close_thread()
        # Retain the inherited lock until both duplicate callers have acknowledged.
        import os
        descriptors = []
        with patch.object(cli, "spawn", side_effect=lambda directory, run, lock: descriptors.append(os.dup(lock.fileno()))):
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    jobs = [pool.submit(launch, "same-operation", True) for _ in range(2)]
                    ids = [job.result(timeout=10)["id"] for job in jobs]
                self.assertEqual(len(set(ids)), 1)
                self.assertEqual(launch("same-operation")["id"], ids[0])
                self.assertNotEqual(launch("new-operation")["id"], ids[0])
                self.assertEqual(len(descriptors), 2)
            finally:
                for descriptor in descriptors:
                    os.close(descriptor)

    def test_scheduler_drains_active_worker_after_human_block_and_stops_dispatch(self):
        driver = self.controller
        driver.profile["parallelism"] = 2
        seen = []
        active = threading.Barrier(2)
        def child(name):
            return {"id": name, "status": "running", "assignments": [{"repo": name, "inputs": {
                "artifacts": {}, "verification": []}}]}
        state = {"id": "test", "issue": {"fingerprint": digest("issue")}}
        signal = state["id"] + "/" + state["issue"]["fingerprint"]
        def run(row):
            seen.append(row["id"])
            active.wait(timeout=5)
            if row["id"] == "first":
                row["blocked"] = {"id": "worker-question"}
                driver.store.effect("blocked_product", signal, row["blocked"])
                row["status"] = "paused"
            else:
                deadline = time.monotonic() + 5
                while not driver.store.get_effect("blocked_product", signal) and time.monotonic() < deadline:
                    time.sleep(.01)
                row["status"] = "ready"
            return row
        with patch.object(driver, "_resume", side_effect=run):
            status, details = delegation.scheduled_wave(driver, state, {
                n: child(n) for n in ("first", "active", "waiting")})
        self.assertEqual(status, "worker_clarification")
        self.assertEqual(details["waiting"], ["waiting"])
        self.assertCountEqual(seen, ["first", "active"])

    def test_technical_blocker_leaves_transitive_dependents_and_allows_independent_work(self):
        driver = self.controller
        driver.profile["parallelism"] = 1
        requirements = {"first": [], "direct": ["first"], "transitive": ["direct"], "independent": []}
        rows = {name: {"id": name, "status": "running", "assignments": [
            {"repo": name, "requires": requires, "inputs": {"artifacts": {}, "verification": []}}]}
                for name, requires in requirements.items()}
        state = {"id": "test", "issue": {"fingerprint": digest("issue")}}
        seen = []
        def run(row):
            name = row["id"]
            seen.append(name)
            return {**row, "status": "paused", "reason": "gate_environment"} if name == "first" else {
                **row, "status": "ready"}
        with patch.object(driver, "_resume", side_effect=run):
            status, details = delegation.scheduled_wave(driver, state, rows)
        self.assertEqual(status, "gate_environment")
        self.assertEqual(details["waiting"], ["direct", "transitive"])
        self.assertEqual(seen, ["first", "independent"])
