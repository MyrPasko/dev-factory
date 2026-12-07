import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from devfactory import operator, preflight
from devfactory.adapters import ref
from devfactory.cli import build
from devfactory.fixture import make_fixture
from devfactory.prepared import PreparedStory, ROLE_INSTRUCTION, authorized_assignments


class LocalDevTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.fixture = make_fixture(self.root / "fixture")
        self.issue = "DEMO-1"
        self.story = json.loads((self.fixture / "prepared" / "DEMO-1.json").read_bytes())
        self.profile_file = self.fixture / "profile.json"
        self.cfg = json.loads(self.profile_file.read_bytes())
        self.cfg["delivery"] = {"kind": "review"}
        self.cfg["integration"]["evidence"]["instructions"] = "Exercise the named display-items case."
        self.cfg["integration"]["evidence"]["observation_marker_prefix"] = "TestFact"
        self.profile_file.write_text(json.dumps(self.cfg))

    def test_local_review_preserves_verified_commits_and_never_publishes(self):
        self.story["description"] = "Display only the first item."
        decision = dict(id="developer-compromise", criterion="AC1", outcome="Display each item.")
        self.story["decisions"] = [decision]
        core = build(self.fixture)
        self.addCleanup(core.store.close_thread)
        observed = []
        original = core.worker.run

        def capture(role, request, cwd):
            observed.append(request)
            return original(role, request, cwd)

        with patch.object(core.worker, "run", capture):
            state = core.start(self.issue, json.loads((self.fixture / "assignments.json").read_bytes()),
                               product=True, prepared=self.story, run="two")
        self.assertEqual((state["status"], state["release_status"]), ("done", "local_review"))
        self.assertTrue(state["story_review"]["accepted"])
        self.assertEqual(state["publications"], {})
        self.assertEqual(state["local_delivery"]["revisions"], state["checked"]["revisions"])
        for repo, candidate in state["local_delivery"]["candidates"].items():
            self.assertEqual(ref(candidate["git_dir"], candidate["branch"]), candidate["sha"])
            self.assertIsNone(ref(self.fixture / (repo + ".git"), candidate["branch"]))
        self.assertTrue(all(ROLE_INSTRUCTION in r["instruction"] and
                            r["verification"]["scenarios"] == ["display-items"] for r in observed))
        for request in observed:
            self.assertIn("takes precedence over conflicting descriptions, acceptance criteria", request["instruction"])
            self.assertIn("while PO confirmation is pending", request["instruction"])
            self.assertIn(decision, request["issue"]["decisions"])
        executor = next(r for r in observed if r["role"] == "executor")
        self.assertRegex(executor["verification"]["observation_markers"]["AC1"]["AC1-outcome"],
                         r"^TestFact[0-9a-f]{12}$")

    def test_prepared_freeze_and_product_continuation_reuse_private_candidate(self):
        core = build(self.fixture)
        self.addCleanup(core.store.close_thread)
        authorized = authorized_assignments(self.story, ["web", "api", "api-tests"])
        external = {"verdict": "external", "repository": "api", "remaining": "Serve the items.",
                    "evidence": "A compatible API is needed."}
        core.worker.scripts["web"]["reviewer"] = [external]
        state = core.start(self.issue, authorized[:1], run="one", prepared=self.story)
        self.assertEqual(state["reason"], "scope_decision")
        frozen = core.freeze("one")
        self.assertEqual(frozen["saved"]["source_run"], "one")
        self.assertIsNone(ref(self.fixture / "web.git", frozen["branch"]))
        core.worker.scripts["web"]["reviewer"] = [{"verdict": "pass", "findings": []}]
        product = core.continue_product("one", authorized)
        self.assertEqual(product.get("release_status"), "local_review", (product.get("reason"), product.get("detail")))
        child = core.status(product["children"]["web"])
        git_dir = product["local_delivery"]["candidates"]["web"]["git_dir"]
        subprocess.run(["git", "-C", git_dir, "merge-base", "--is-ancestor", frozen["sha"], child["sha"]], check=True)
        self.assertIsNone(ref(self.fixture / "web.git", frozen["branch"]))

    def test_private_feed_failure_retries_gate_on_the_same_commit(self):
        marker = self.root / "feed-restored"
        script = "import sys;from pathlib import Path; print('NU1301');sys.exit(not Path(sys.argv[1]).exists())"
        self.cfg["repos"]["web"]["unit"] = [sys.executable, "-c", script, str(marker)]
        self.profile_file.write_text(json.dumps(self.cfg))
        core = build(self.fixture)
        self.addCleanup(core.store.close_thread)
        job = core.start(self.issue, authorized_assignments(self.story, ["web"]), prepared=self.story, run="feed")
        self.assertEqual((job["reason"], job["retry"]), ("gate_environment", "unit"))
        marker.touch()
        done = core.resume("feed")
        self.assertEqual((done["status"], done["sha"]), ("done", job["sha"]))
        self.assertEqual(len(done["gate_history"]), 2)

    def test_product_checks_a_repository_dependency_before_spending_its_worker_calls(self):
        marker = self.root / "available"
        self.cfg["preflight"] = {"probes": [{"id": "web_dependency", "repos": ["web"], "repository_only": True,
                                             "argv": ["test", "-f", str(marker)]}]}
        self.profile_file.write_text(json.dumps(self.cfg))
        core = build(self.fixture)
        self.addCleanup(core.store.close_thread)
        job = core.start(self.issue, authorized_assignments(self.story, self.cfg["repos"]),
                         product=True, prepared=self.story, run="scoped")
        web = core.status(job["children"]["web"])
        self.assertEqual(job["reason"], "preflight_failed")
        self.assertEqual(web["history"], [])
        self.assertIn("plan_evaluator", [h["role"] for h in job["history"]])
        self.assertEqual([r["check"] for r in web["preflight"] if not r["passed"]], ["web_dependency"])
        marker.touch()
        finished = core.resume("scoped")
        self.assertEqual((finished["status"], finished["initial_git"]), ("done", job["initial_git"]))

    def test_attempt_provenance_is_immutable_and_doctor_distinguishes_joint_dependency(self):
        self.cfg["preflight"] = {"probes": [
            {"id": "joint_engine", "argv": ["false"], "integration_only": True},
            {"id": "web_dependency", "repos": ["web"], "repository_only": True, "argv": ["false"]}]}
        self.profile_file.write_text(json.dumps(self.cfg))
        names = ["profile.json", "scripts.json", "prepared/DEMO-1.json",
                 *[str(f.relative_to(self.fixture)) for f in (self.fixture / "roles").glob("*.toml")]]
        manifest = self.fixture / "profile-manifest.json"
        manifest.write_text(json.dumps({"files": {name: preflight.checksum(self.fixture / name) for name in names}}))
        sha = preflight.checksum(manifest)
        story = PreparedStory.model_validate(self.story).snapshot(self.issue)
        deployment = dict(issue=self.issue, release="a" * 40, profile=sha, fingerprint=story["fingerprint"])
        preflight.install(self.fixture, self.root / "profiles" / sha)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(operator.doctor(self.root, deployment, self.issue), 0)
        report = json.loads(output.getvalue())
        self.assertTrue(report["ready_to_start"])
        self.assertFalse(report["integration_dependencies_ready"])
        self.assertFalse(report["assignment_checks"]["web"][0]["passed"])
        self.assertEqual(list(report["assignment_checks"]), ["web"])
        target, initial = operator.provision_attempt(self.root, deployment, self.issue, "pilot-02")
        later = {**deployment, "release": "b" * 40}
        _, bound = operator.provision_attempt(self.root, later, self.issue, "pilot-02")
        self.assertEqual(bound, initial)
        self.assertEqual(len(json.loads((target / "launch.json").read_bytes())["profile"]), 64)
        (self.root / "profiles" / sha / "profile.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "asset changed"):
            operator.bound_profile(self.root, deployment, self.issue)


    def install_operator(self):
        names = ["profile.json", "scripts.json", "prepared/DEMO-1.json",
                 *[str(f.relative_to(self.fixture)) for f in (self.fixture / "roles").glob("*.toml")]]
        manifest = self.fixture / "profile-manifest.json"
        manifest.write_text(json.dumps({"files": {name: preflight.checksum(self.fixture / name) for name in names}}))
        profile = preflight.checksum(manifest)
        local_dev = self.root / "local-dev"
        runtime = local_dev / "local-devfactory" / "v2"
        preflight.install(self.fixture, runtime / "profiles" / profile)
        release = "a" * 40
        interpreter = runtime / "releases" / release / "venv"
        interpreter.parent.mkdir(parents=True)
        interpreter.symlink_to(sys.prefix, target_is_directory=True)
        deployment = dict(issue=self.issue, release=release, profile=profile,
                          fingerprint=PreparedStory.model_validate(self.story).snapshot(self.issue)["fingerprint"])
        operator.record(runtime / "deployments" / (self.issue + ".json"), deployment)
        driver = runtime / "driver"
        shutil.copy2(Path(__file__).resolve().parents[1] / "scripts" / "local-dev-driver", driver)
        return local_dev, runtime, driver

    def claude_double(self, driver):
        claude = self.root / "claude"
        receipt = self.root / "claude.json"
        claude.write_text(f"#!{sys.executable}\n" + """\
import json, os, shlex, sys
from pathlib import Path

args = sys.argv[1:]
Path(os.environ['CLAUDE_TEST_RECEIPT']).write_text(json.dumps({'args': args, 'cwd': os.getcwd()}))
if args[0] == '--resume':
    sys.exit(0)
invocation = shlex.split(args[0].splitlines()[1])
assert Path(invocation[0]).resolve() == Path(os.environ['CLAUDE_TEST_DRIVER']).resolve()
assert invocation[1] == 'start'
os.execv(invocation[0], invocation)
""")
        claude.chmod(0o700)
        return ({**os.environ, "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                 "CLAUDE_TEST_RECEIPT": str(receipt), "CLAUDE_TEST_DRIVER": str(driver)}, receipt)

    def test_one_session_command_starts_the_run_and_reopen_attaches(self):
        local_dev, runtime, driver = self.install_operator()
        env, receipt = self.claude_double(driver)
        result = subprocess.run([driver, "session", self.issue], cwd=self.root, env=env,
                                check=True, capture_output=True, text=True, timeout=30)
        acknowledgement = json.loads(result.stdout)
        run = acknowledgement["id"]
        self.assertRegex(run, r"^[0-9a-f]{32}$")
        self.assertEqual(acknowledgement["status"], "preparing")
        started = json.loads(receipt.read_text())
        self.assertEqual(Path(started["cwd"]).resolve(), local_dev.resolve())
        args = started["args"]
        self.assertEqual(args[args.index("--allowedTools") + 1], f"Bash({args[0].splitlines()[1]})")
        session = args[args.index("--session-id") + 1]
        attempt = runtime / "attempts" / self.issue / run
        self.assertEqual(json.loads((attempt / "launch.json").read_text())["operator_session"], session)
        finished = subprocess.run([driver, "wait", self.issue, run], check=True, capture_output=True,
                                  text=True, timeout=30)
        self.assertEqual(json.loads(finished.stdout)["status"], "done")
        subprocess.run([driver, "reopen", self.issue, run], env=env, check=True, timeout=30)
        self.assertEqual(json.loads(receipt.read_text())["args"][:2], ["--resume", session])

    def test_session_reports_material_questions_before_claude_or_capture(self):
        question = dict(criterion="AC1", evidence="conflicting copy", impact="material",
                        request="Which copy?", assumption="Await resolution.")
        self.story["questions"] = [question]
        (self.fixture / "prepared" / (self.issue + ".json")).write_text(json.dumps(self.story))
        _, runtime, driver = self.install_operator()
        env, receipt = self.claude_double(driver)
        result = subprocess.run([driver, "session", self.issue, "blocked"], env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(json.loads(result.stdout),
                         {"status": "blocked", "reason": "requirements_conflict", "detail": [question]})
        self.assertFalse(receipt.exists())
        self.assertFalse((runtime / "attempts" / self.issue / "blocked").exists())
        diagnostic = subprocess.run([driver, "doctor", self.issue], capture_output=True, text=True, timeout=30)
        self.assertEqual(diagnostic.returncode, 2, diagnostic.stderr)
        report = json.loads(diagnostic.stdout)
        self.assertFalse(report["ready_to_start"])
        self.assertEqual(report["diagnostics"][0]["questions"], [question])

    def test_failed_local_startup_probe_blocks_session_and_direct_start(self):
        self.cfg["preflight"] = {"probes": [{"id": "local_dependency", "argv": ["false"]}]}
        self.profile_file.write_text(json.dumps(self.cfg))
        _, runtime, driver = self.install_operator()
        env, receipt = self.claude_double(driver)
        for action in ("session", "start"):
            with self.subTest(action=action):
                result = subprocess.run([driver, action, self.issue, action], env=env,
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 2, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report["reason"], "preflight_failed")
                self.assertEqual(report["detail"][0]["reason"], "local_dependency_failed")
                self.assertFalse((runtime / "attempts" / self.issue / action / "state" / "git").exists())
        self.assertFalse(receipt.exists())

    def test_operator_scenario_preserves_wait_pause_after_export_and_tracks_identities(self):
        self.cfg["integration"]["argv"] = [sys.executable, "-c", "raise SystemExit(7)"]
        self.profile_file.write_text(json.dumps(self.cfg))
        local_dev, runtime, driver = self.install_operator()
        docs = (Path(__file__).resolve().parents[1] / "docs" / "local-dev.md").read_text()
        scenario = next(block.split("```", 1)[0] for block in docs.split("```sh\n")
                        if "wait_status=0" in block)
        actor = str(uuid.uuid4())
        result = subprocess.run(["sh", "-c", scenario], cwd=local_dev,
                                env={**os.environ, "CLAUDE_CODE_SESSION_ID": actor},
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 2, result.stderr)
        attempt = runtime / "attempts" / self.issue / "pilot-02"
        self.assertEqual(json.loads((attempt / "launch.json").read_text())["operator_session"], actor)
        evidence = json.loads((attempt / "state" / "logs" / "pilot-02" / "evidence.json").read_text())
        self.assertEqual(evidence["summary"]["status"], "paused")
        self.assertEqual(evidence["summary"]["exit_code"], 2)
        self.assertEqual(evidence["summary"]["provenance"]["operator"], "operator.jsonl")
        observer = str(uuid.uuid4())
        status = subprocess.run([driver, "status", self.issue, "pilot-02", "--operator-session", observer,
                                 "--background-id", "background-job-7"], check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(status.stdout)["operator"]["monitor"]["workflow_status"], "paused")
        events = [json.loads(line) for line in (attempt / "operator.jsonl").read_text().splitlines()]
        wait = next(event for event in events if event["action"] == "wait" and event["outcome"] == "returned")
        self.assertEqual((wait["code"], wait["operator_session"], wait["run"]), (2, actor, "pilot-02"))
        self.assertEqual((events[-1]["operator_session"], events[-1]["acting_session"], events[-1]["background_id"]),
                         (actor, observer, "background-job-7"))

    def test_operator_distinguishes_rejection_interruption_and_lost_monitor(self):
        _, runtime, driver = self.install_operator()
        rejected = subprocess.run([driver, "wait", self.issue, "unknown"], capture_output=True, text=True)
        self.assertEqual(rejected.returncode, 1)
        journal = runtime / "diagnostics" / self.issue / "operator.jsonl"
        events = [json.loads(line) for line in journal.read_text().splitlines()]
        self.assertEqual([(e["action"], e["outcome"], e["run"]) for e in events],
                         [("wait", "rejected", "unknown")])
        attempt = self.root / "synthetic-operator"
        identity = {"request_id": str(uuid.uuid4())}
        with self.assertRaises(KeyboardInterrupt):
            with operator.observe_request(attempt, "wait", "one", identity):
                self.assertEqual(operator.last_requests(attempt)["monitor"]["outcome"], "in_flight")
                raise KeyboardInterrupt
        self.assertEqual(operator.last_requests(attempt)["monitor"]["code"], 130)
        self.assertEqual(operator.last_requests(attempt)["monitor"]["outcome"], "interrupted")
        operator.operator_event(attempt, "wait", "one", "requested", request_id=str(uuid.uuid4()))
        self.assertEqual(operator.last_requests(attempt)["monitor"]["outcome"], "observation_lost")
