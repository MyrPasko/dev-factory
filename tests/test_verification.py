import hashlib
import json
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from devfactory.adapters import git
from devfactory.cli import build
from devfactory.fixture import make_fixture
from devfactory.prepared import PreparedStory


SCENARIO = "DEMO-RETAINED-01"
OBSERVATION = "deleted participants are excluded while their responses remain"
REQUIRED_STATE = {"participant_present": False, "response_retained": True}
APPROVALS = [{"authority": "product_owner", "reference": "DEMO-1/decision-1"},
             {"authority": "verification_owner", "reference": "DEMO-1/decision-2"}]

# A genuine HTTP request and response over a connected Unix socket pair. This works
# where the test sandbox prevents binding a loopback TCP port.
VERIFIER = '''
import hashlib
import http.client
import http.server
import json
import os
import socket
import sys
import threading
from pathlib import Path

inputs = json.loads(Path(os.environ["DEV_FACTORY_INPUT"]).read_text())
trees = {k: Path(p) for k, p in json.loads(os.environ["DEV_FACTORY_TREES"]).items()}
mode = Path(sys.argv[1]).read_text()
rows = [{"name": "display-items", "passed": True, "facts": {"AC1-outcome": 1}}]
for name, item in inputs["verification"]["required"].items():
    fixture = dict(item["fixture"])
    raw = (trees[fixture["repo"]] / fixture["path"]).read_bytes()
    fixture["sha256"] = hashlib.sha256(raw).hexdigest()
    state = json.loads(raw)["state"]
    if mode == "marker":
        rows.append({"name": name, "passed": True,
                     "facts": {item["observation"]: item["control"]["response"]}})
        continue

    class Service(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = {"visible_count": int(state["participant_present"]),
                    "response_retained": state["response_retained"]}
            data = json.dumps(body).encode()
            self.send_response(200 if self.path == "/retained" else 404)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    client, server = socket.socketpair()
    with client, server:
        worker = threading.Thread(target=Service, args=(server, ("local", 0), None), daemon=True)
        worker.start()
        connection = http.client.HTTPConnection("fixture.invalid", timeout=5)
        connection.sock = client
        connection.request("GET", "/retained")
        response = connection.getresponse()
        body = json.loads(response.read())
        worker.join(timeout=5)
        connection.close()
    rows.append({"name": name, "passed": True, "facts": {item["observation"]: body}, "proof": {
        "type": "http", "fixture": fixture, "precondition": state,
        "request": {"method": "GET", "path": "/retained"},
        "response": {"status": response.status, "body": body}}})

Path(os.environ["DEV_FACTORY_REPORT"]).write_text(json.dumps({
    "contract": inputs["contract"], "environment": "synthetic-python", "revisions": inputs["revisions"],
    "verification_binding": inputs["verification_binding"], "scenarios": rows,
}))
'''


class VerificationTests(unittest.TestCase):
    def profile(self, tmp, *, with_fixture, mode="http", stand_ready=True):
        root = make_fixture(tmp)
        if with_fixture:
            checkout = root / "api-tests"
            (checkout / "retained.json").write_text(json.dumps({"state": REQUIRED_STATE}))
            git(checkout, "add", "retained.json")
            git(checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "add fixture")
            git(checkout, "push", root / "api-tests.git", "main")
        runner = root / "verifier.py"
        runner.write_text(VERIFIER)
        mode_file = root / "mode"
        mode_file.write_text(mode)
        cfg = json.loads((root / "profile.json").read_text())
        cfg["integration"]["argv"] = [sys.executable, "-B", str(runner), str(mode_file)]
        cfg["integration"]["evidence"].update(
            scenarios=["display-items", SCENARIO], verification_runner="joint_verifier",
            observation_marker_prefix="marker-",
            scenario_policies={SCENARIO: {"repositories": ["api", "api-tests"], "prerequisites": ["stand"],
                                          "fixtures": {"retained": {"repo": "api-tests", "path": "retained.json"}}}})
        cfg["preflight"] = {
            "assets": {"joint_verifier": {"path": runner.name, "sha256": hashlib.sha256(runner.read_bytes()).hexdigest()}},
            "probes": [{"id": "stand", "argv": [sys.executable, "-c", f"raise SystemExit({int(not stand_ready)})"],
                        "integration_only": True}],
        }
        (root / "profile.json").write_text(json.dumps(cfg))
        story = json.loads((root / "prepared/DEMO-1.json").read_text())
        story["verification"] = {"schema_version": 1, "revision": story["revision"], "scenarios": {SCENARIO: {
            "criterion": "AC1", "observation": OBSERVATION, "evidence_type": "http", "disposition": "required",
            "fixture": "retained", "required_state": REQUIRED_STATE, "control": {
                "method": "GET", "path": "/retained", "status": 200,
                "response": {"visible_count": 0, "response_retained": True},
            },
        }}}
        controller = build(root)
        worker = controller.worker.run
        calls = []

        def observed(role, request, checkout):
            calls.append((request["scope"], role))
            output = worker(role, request, checkout)
            if request["scope"] == "product" and role == "planner":
                output["clauses"][0]["observations"].append(OBSERVATION)
            return output

        controller.worker.run = observed
        assignments = json.loads((root / "assignments.json").read_text())
        return controller, story, assignments, calls

    @staticmethod
    def defer(story, approvals):
        result = deepcopy(story)
        result["revision"] = "2"
        result["verification"] = {"schema_version": 1, "revision": "2", "revises": "1", "approvals": approvals,
                                  "scenarios": {SCENARIO: {"criterion": "AC1", "observation": OBSERVATION,
                                      "evidence_type": "http", "disposition": "deferred",
                                      "reason": "Fixture belongs to another delivery schedule.", "owner": "QA owner",
                                      "follow_up": "DEMO-2"}}}
        return result

    def test_missing_pinned_fixture_blocks_workers_and_approved_deferral_keeps_the_same_bases(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, story, assignments, calls = self.profile(tmp, with_fixture=False)
            paused = c.start("DEMO-1", assignments, product=True, run="missing", prepared=story)
            self.assertEqual(paused["reason"], "verification_feasibility", paused.get("detail"))
            failure = paused["detail"]["failures"][0]
            self.assertEqual((failure["code"], failure["scenario"], failure["criterion"]),
                             ("fixture_missing_at_pinned_revision", SCENARIO, "AC1"))
            self.assertEqual(calls, [])
            self.assertFalse(paused["children"])
            with self.assertRaisesRegex(ValueError, "deferral requires"):
                c.supply(paused, self.defer(story, APPROVALS[:1]))
            approved = self.defer(story, APPROVALS)
            self.assertTrue(c.supply(paused, approved))
            state = c.resume("missing")
            self.assertEqual(state["status"], "done", state.get("detail"))
            self.assertEqual(state["prepared_revision"], "2")
            self.assertEqual(state["initial_git"], failure["pinned_revisions"])
            self.assertEqual(state["checked"]["inputs"]["scenarios"], ["display-items"])
            self.assertEqual(state["story_review"]["deferred"][SCENARIO]["follow_up"], "DEMO-2")
            self.assertEqual([claim["fact"] for claim in state["story_review"]["claims"]], ["AC1-outcome"])

    def test_http_exchange_proves_the_exact_observation_and_marker_does_not(self):
        for mode, status in (("http", "done"), ("marker", "paused")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                c, story, assignments, _ = self.profile(tmp, with_fixture=True, mode=mode)
                state = c.start("DEMO-1", assignments, product=True, run=mode, prepared=story)
                self.assertEqual(state["status"], status, state.get("detail"))
                if mode == "http":
                    check = state["checked"]
                    proof = check["evidence"]["scenarios"][SCENARIO]["proof"]
                    self.assertEqual(proof["fixture"]["sha"], check["inputs"]["revisions"]["api-tests"])
                    self.assertEqual(proof["fixture"]["base_sha"], state["initial_git"]["api-tests"])
                    self.assertEqual(proof["precondition"], REQUIRED_STATE)
                    self.assertEqual(proof["request"], {"method": "GET", "path": "/retained"})
                    self.assertEqual(proof["response"], {"status": 200, "body": {"visible_count": 0, "response_retained": True}})
                    self.assertTrue(state["story_review"]["accepted"])
                else:
                    self.assertEqual(state["reason"], "integration_evidence")
                    self.assertIn("lacks the revision-bound http proof", state["detail"]["diagnostic"])
                    self.assertFalse(state["publications"])

    def test_required_stand_probe_blocks_before_planning(self):
        with tempfile.TemporaryDirectory() as tmp:
            c, story, assignments, calls = self.profile(tmp, with_fixture=True, stand_ready=False)
            state = c.start("DEMO-1", assignments, product=True, run="stand", prepared=story)
            self.assertEqual(state["reason"], "verification_feasibility", state.get("detail"))
            self.assertEqual(state["detail"]["failures"][0]["prerequisite"], "stand")
            self.assertEqual(calls, [])

    def test_package_identity_is_tied_to_the_prepared_revision(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, story, _, _ = self.profile(tmp, with_fixture=False)
            story["verification"]["revision"] = "stale"
            with self.assertRaisesRegex(ValueError, "match the prepared revision"):
                PreparedStory.model_validate(story).snapshot("DEMO-1")
