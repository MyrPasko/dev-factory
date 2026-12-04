import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devfactory.cli import build
from devfactory.fixture import make_fixture
from devfactory.workers import ClaudeWorker


class RoleTests(unittest.TestCase):
    def test_toml_controls_actual_process_and_missing_document(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            config = root / "roles" / "repository-planner.toml"
            data = config.read_text().replace('web = ["web/conventions"]', 'web = []')
            data = data.replace('Plan local changes', 'UPDATED: plan local changes').replace('"Glob", ', '')
            config.write_text(data)
            (root / "web" / "CLAUDE.md").write_text("parent canary")
            observed = []
            def intercept(argv, **kwargs):
                payload = json.loads(kwargs["input"])
                observed.append((argv, payload))
                return subprocess.CompletedProcess(argv, 0, json.dumps({
                    "subtype": "success", "structured_output": {"response": {
                        "verdict": "needs_human", "reason": "captured"}}}))
            driver = build(root, ClaudeWorker("probe"))
            real_run = subprocess.run
            def dispatch(argv, *args, **kwargs):
                if argv[0] == "probe":
                    return intercept(argv, **kwargs)
                return real_run(argv, *args, **kwargs)
            assignments = json.loads((root / "assignments.json").read_text())
            with patch("subprocess.run", side_effect=dispatch):
                driver.start("DEMO-1", assignments[:1])
                driver.start("DEMO-1", assignments, product=True)
            repo, product = observed
            self.assertIn("UPDATED:", repo[0][repo[0].index("--system-prompt")+1])
            self.assertEqual(repo[0][repo[0].index("--tools")+1], "Read,Grep,StructuredOutput")
            self.assertEqual(repo[1]["context"], {"web": []})
            self.assertIn("--safe-mode", repo[0])
            self.assertIn("--strict-mcp-config", repo[0])
            self.assertNotIn("parent canary", json.dumps(observed))
            self.assertEqual(product[1]["context"]["api-tests"][0]["source"], "api-tests/conventions")
            self.assertEqual(product[1]["context"]["web"][0]["text"], "Use the web conventions.\n")
            config.write_text(data.replace('web = []', 'web = ["missing.rule"]'))
            result = build(root).start("DEMO-1", assignments[:1])
            self.assertEqual(result["reason"], "role_config")
            self.assertIn("missing.rule", result["detail"])
