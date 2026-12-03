import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from devfactory.cli import build
from devfactory.fixture import make_fixture
from devfactory.roles import RoleConfigError, RoleConfigs
from devfactory.workers import ClaudeWorker


class RoleTests(unittest.TestCase):
    def test_toml_controls_actual_process_and_missing_document(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            config = root / "roles" / "repository-planner.toml"
            data = config.read_text().replace('web = ["web/conventions"]', 'web = []')
            data = data.replace('Plan local changes', 'UPDATED: plan local changes').replace('"Glob", ', '')
            data = data.replace('model = "claude-opus-5-5"', 'model = "claude-sonnet-5-5"').replace('effort = "high"', 'effort = "max"')
            config.write_text(data)
            (root / "web" / "CLAUDE.md").write_text("parent canary")
            observed = []
            def intercept(argv, **kwargs):
                payload = json.loads(kwargs["input"])
                observed.append((argv, payload))
                return subprocess.CompletedProcess(argv, 0, json.dumps({
                    "subtype": "success", "modelUsage": {argv[argv.index("--model")+1].split("[")[0]: {}},
                    "structured_output": {"response": {
                        "verdict": "needs_human", "reason": "captured"}}}))
            driver = build(root, ClaudeWorker("probe"))
            real_run = subprocess.run
            def dispatch(argv, *args, **kwargs):
                if argv[0] == "probe":
                    return intercept(argv, **kwargs)
                return real_run(argv, *args, **kwargs)
            assignments = json.loads((root / "assignments.json").read_text())
            with patch("subprocess.run", side_effect=dispatch):
                standalone = driver.start("DEMO-1", assignments[:1])
                product_job = driver.start("DEMO-1", assignments, product=True)
            repo, product = observed
            for job, (args, _) in zip((standalone, product_job), observed):
                row = next(r for r in driver.store.calls(job["id"]) if r["kind"] == "worker")
                model = args[args.index("--model")+1]
                self.assertEqual((row["configured_model"], row["requested_model"]), (model, model))
                self.assertEqual(row["requested_effort"], args[args.index("--effort")+1])
                self.assertEqual(row["reported_models"], [model.split("[")[0]])
            self.assertIn("UPDATED:", repo[0][repo[0].index("--system-prompt")+1])
            self.assertEqual(repo[0][repo[0].index("--tools")+1], "Read,Grep,StructuredOutput")
            self.assertEqual(repo[1]["context"], {"web": []})
            self.assertEqual(repo[0][repo[0].index("--model")+1], "claude-sonnet-5-5")
            self.assertEqual(repo[0][repo[0].index("--effort")+1], "max")
            self.assertEqual(product[0][product[0].index("--model")+1], "claude-fable-5-2[1m]")
            self.assertEqual(product[0][product[0].index("--effort")+1], "max")
            self.assertNotIn("model", repo[1])
            self.assertIn("--safe-mode", repo[0])
            self.assertIn("--strict-mcp-config", repo[0])
            self.assertNotIn("parent canary", json.dumps(observed))
            self.assertEqual(product[1]["context"]["api-tests"][0]["source"], "api-tests/conventions")
            self.assertEqual(product[1]["context"]["web"][0]["text"], "Use the web conventions.\n")
            config.write_text(data.replace('web = []', 'web = ["missing.rule"]'))
            result = build(root).start("DEMO-1", assignments[:1])
            self.assertEqual(result["reason"], "role_config")
            self.assertIn("missing.rule", result["detail"])

    def test_packaged_defaults_legacy_profiles_and_benchmark_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            roles = root / "roles"
            profile = RoleConfigs(roles)
            self.assertEqual(len(profile.configs), 10)
            for path in roles.glob("*.toml"):
                values = tomllib.loads(path.read_text())
                self.assertIn(values["effort"], {"high", "max"})
                self.assertTrue(values["model"].startswith("claude-"))
            path = roles / "repository-executor.toml"
            original = path.read_text()
            old = "\n".join(line for line in original.splitlines() if not line.startswith(("model =", "effort =")))
            path.write_text(old)
            inherited = RoleConfigs(roles)
            self.assertEqual(inherited.version, profile.version)
            self.assertEqual(inherited.configs["repository", "executor"]["model"], "claude-opus-5-5")
            for bad in (original.replace('effort = "high"', 'effort = "extreme"'),
                        original.replace('model = "claude-opus-5-5"', 'model = ""')):
                path.write_text(bad)
                with self.assertRaises(RoleConfigError):
                    RoleConfigs(roles)
            worker = ClaudeWorker("probe", model="claude-opus-5-5", effort="high")
            request = dict(schema={"type":"object"}, instruction="Synthetic.", model="claude-sonnet-5-5",
                           effort="max", session={"id":"same", "resume":True})
            answer = json.dumps({"subtype":"success", "structured_output":{"response":{}}})
            with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, answer, "")) as invoke:
                worker.run("polisher", request, root)
            argv = invoke.call_args.args[0]
            self.assertEqual(argv[argv.index("--model")+1], "claude-opus-5-5")
            self.assertEqual(argv[argv.index("--effort")+1], "high")
            self.assertEqual(argv[argv.index("--resume")+1], "same")
