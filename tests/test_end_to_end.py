import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from devfactory.budget import BudgetStop, Ledger
from devfactory.cli import build
from devfactory.compare import compare_prepared_context, compare_results, demo, metrics, run_pair
from devfactory.journal import COUNTERS, record_usage
from devfactory.preflight import checksum
from test_delivery import hosted_fixture


class EndToEndTests(unittest.TestCase):
    def test_synthetic_prepared_context_pair_has_the_same_plan_and_bindings(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = compare_prepared_context(tmp)
            self.assertTrue(report["comparable"], report)
            self.assertEqual(report["mode"], "synthetic")
            self.assertTrue(all(saved > 0 for saved in report["story_bytes_saved"].values()))
            for arm in report["arms"].values():
                self.assertEqual(set(arm["roles"]), {"planner", "plan_evaluator"})
                self.assertEqual(arm["telemetry"]["claude_invocations"], 0)
                self.assertEqual(arm["telemetry"]["missing_metrics"]["input_tokens"], 2)
                self.assertIsNone(arm["telemetry"]["totals"]["total_cost_usd"])

    def test_clean_profile_contract_revision_monitor_loss_and_partial_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = hosted_fixture(Path(tmp)/"source")
            installed = Path(tmp)/"installed"
            scripts = json.loads((source/"scripts.json").read_text())
            cfg = json.loads((source/"profile.json").read_text())
            names = list(cfg["repos"])
            assignments = [dict(repo=n,criteria=["AC1"],task="Implement the items contract") for n in names]
            clause = dict(criterion="AC1",behavior="Display items",existing=False,producer="api",intermediaries=[],
                          consumers=["web","api-tests","auth"],actions={n:"change" for n in names},
                          observations=["AC1-outcome"],sources=[])
            plan = dict(verdict="propose",steps=["Expose and render items."],contract="items",assignments=assignments,
                        clauses=[clause],affected=names,evidence=["Prepared requirement"])
            unresolved = dict(plan,clauses=[dict(clause,actions={**clause["actions"],"web":"undecided"})])
            scripts["product"] = {"planner":[unresolved,plan]}
            (source/"scripts.json").write_text(json.dumps(scripts))
            gh = source/"gh"
            hook = "    if len(list(root.glob('pr-*')))==2 and not (root/'lost-ack').exists():\n        (root/'lost-ack').touch()\n        sys.exit(23)\n"
            gh.write_text(gh.read_text().replace("else:\n    rows=[]",hook+"else:\n    rows=[]"))
            files = ["profile.json","scripts.json","prepared/DEMO-1.json",*[str(p.relative_to(source)) for p in (source/"roles").glob("*.toml")]]
            (source/"profile-manifest.json").write_text(json.dumps({"files":{f:checksum(source/f) for f in files}}))
            cli = [sys.executable,"-m","devfactory.cli",str(installed)]
            subprocess.run([*cli,"install-profile",str(source)],check=True)
            subprocess.run([*cli,"start","DEMO-1","--product","--id","roundtrip"],check=True,capture_output=True)
            with subprocess.Popen([*cli,"attach","roundtrip","--follow"],stdout=subprocess.PIPE,text=True) as monitor:
                self.assertTrue(monitor.stdout.readline())
                monitor.terminate()
                monitor.wait(timeout=10)
            paused = subprocess.run([*cli,"wait","roundtrip"],capture_output=True,text=True)
            self.assertEqual(paused.returncode,2)
            self.assertEqual(len(json.loads(paused.stdout)["publications"]),1)
            subprocess.run([*cli,"resume","roundtrip"],check=True,capture_output=True)
            finished = subprocess.run([*cli,"wait","roundtrip"],capture_output=True,text=True)
            self.assertEqual(finished.returncode,0,finished.stdout + finished.stderr)
            state = build(installed).status("roundtrip")
            self.assertEqual([h["verdict"] for h in state["history"] if h["role"]=="plan_evaluator"],["revise","accept"])
            self.assertEqual(state["release_status"],"verified")
            self.assertTrue(state["story_review"]["accepted"])
            self.assertEqual(len(list(source.glob("pr-*"))),4)

    def test_independent_pair_and_stopped_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = demo(root/"demo")
            output = root/"pair.json"
            spec["first_arm"] = "clean"
            report = run_pair(spec,output)
            self.assertEqual(report["comparison"]["outcome"],"synthetic_only",report)
            self.assertEqual(report["order"], ["clean", "driver"])
            self.assertEqual(report["baseline_check"]["exit"], 3)
            a,b = (report["arms"][n] for n in ("driver","clean"))
            self.assertNotEqual(a["head"]["web"],b["head"]["web"])
            for arm in (a,b):
                self.assertEqual(arm["status"],"passed")
                self.assertEqual(arm["model_calls"],0)
                self.assertGreater(arm["peak_rss_bytes"],0)
                self.assertTrue(any(c["name"]=="common_oracle" and c["exit"]==0 for c in arm["checks"]))
            spec["limits"]["calls"] = 1
            stopped = run_pair(spec,output)
            self.assertEqual(stopped["arms"]["driver"]["status"],"budget_stop")
            self.assertEqual(stopped["arms"]["driver"]["worker_calls"],1)
            self.assertEqual(stopped["comparison"]["outcome"],"inconclusive")
            spec["limits"]["wall_seconds"] = 0.05
            expired = run_pair(spec, output)
            self.assertTrue(all(a["status"] == "budget_stop" for a in expired["arms"].values()))
            Path(spec["oracle"]).write_text("raise SystemExit(0)\n")
            weak = run_pair(spec, output)
            self.assertEqual(weak["comparison"]["outcome"], "inconclusive")
            self.assertEqual(weak["arms"], {})

    def test_missing_usage_and_actual_overshoot(self):
        for usage, expected in (({"input_tokens":4},"missing"),({k:6 for k in COUNTERS},"budget")):
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                ledger = Ledger(root/"events.jsonl", {k:5 for k in COUNTERS}, "claude")
                class Adapter:
                    def run(self,*args):
                        record_usage({"usage":usage})
                worker = ledger.wrap(Adapter())
                with self.assertRaisesRegex(BudgetStop,expected):
                    worker.run("solve",{},root)
                with self.assertRaises(BudgetStop):
                    worker.run("solve",{},root)
                measured = metrics(root,{"duration_s":1,"peak_rss_bytes":100,"diagnostic":"controlled stop"}, "claude")
                self.assertEqual(measured["worker_calls"],1)
                self.assertEqual(measured["tokens"]["input_tokens"],usage["input_tokens"])
                if expected=="missing":
                    self.assertIsNone(measured["tokens"]["output_tokens"])
                self.assertEqual(compare_results({"driver":measured,"clean":measured},1.2)["outcome"],"inconclusive")

    def test_existing_source_and_repository_receipts_can_close_static_claims(self):
        from devfactory.fixture import make_fixture
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            controller = build(root)
            base = controller.worker.run
            def worker(role, request, directory):
                out = base(role, request, directory)
                if role == "planner" and request["scope"] == "product":
                    clause = out["clauses"][0]
                    clause["observations"] += ["public-shape", "repository-tests"]
                    clause["proof_types"] = {"public-shape":["source"], "repository-tests":["repository_gate"],
                                             "AC1-outcome":["scenario"]}
                if role == "reviewer" and request["scope"] == "product":
                    sha = request["sources"]["api"]["sha"]
                    for claim in out["claims"]:
                        if claim["fact"] == "public-shape":
                            claim.update(decision="proven", reason="The candidate declares this public function.",
                                         sources=[dict(repo="api", sha=sha, path="service.py", quote="def response():", kind="code")])
                        if claim["fact"] == "repository-tests":
                            claim.update(decision="proven", reason="The assigned unit check passed on this revision.",
                                         gates=[dict(repo="api", sha=sha, command="unit")])
                return out
            controller.worker.run = worker
            state = controller.start("DEMO-1",json.loads((root/"assignments.json").read_text()),product=True,
                                     prepared=json.loads((root/"prepared/DEMO-1.json").read_text()))
            self.assertEqual(state["status"], "done", state.get("detail"))
            self.assertEqual(len(state["joint_history"]), 1)
            self.assertEqual(len(state["story_review"]["claims"]), 3)
