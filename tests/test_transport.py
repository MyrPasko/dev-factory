"""Observe Python socket attempts even on hosts which prohibit loopback listeners."""

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from devfactory.smoke import trace_sink

ROOT = Path(__file__).resolve().parents[1]
AUDIT = """
import os, sys
def monitor(event, args):
    if event == "socket.getaddrinfo" or (event == "socket.connect" and isinstance(args[1], tuple)):
        with open(os.environ["PROBE_ATTEMPTS"], "a") as log:
            log.write(event + "\\n")
        raise OSError("transport probe intercepted an outbound attempt")
sys.addaudithook(monitor)
"""
CHILD = """
import json, os, sys
from pathlib import Path
request = json.load(sys.stdin)
if os.environ.get("TRACE_TO_LANGSMITH") != "false":
    import socket
    socket.create_connection(("127.0.0.1", 9), 0.2)
assert os.environ["LANGSMITH_TRACING"] == "false"
assert os.environ["LANGCHAIN_TRACING_V2"] == "false"
assert "LANGSMITH_API_KEY" not in os.environ
assert "--safe-mode" in sys.argv and "--strict-mcp-config" in sys.argv
assert json.loads(sys.argv[sys.argv.index("--settings")+1])["disableAllHooks"]
schema = json.loads(sys.argv[sys.argv.index("--json-schema")+1])
assert "response" in schema["properties"] and "$defs" in schema
print(json.dumps({"subtype":"success", "structured_output":{"response":request["scripted"]}}))
"""
SCENARIOS = """
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from devfactory.cli import build
from devfactory.fixture import ScriptedWorker, make_fixture
from devfactory.repository_gate import measure
from devfactory.workers import ClaudeWorker
root = make_fixture(Path(sys.argv[1])/"fixture")
assignments = json.loads((root/"assignments.json").read_text())
core = build(root)
scripted = core.worker
adapter = ClaudeWorker(sys.argv[2])
class Worker:
    def run(self, role, request, checkout):
        reply = scripted.run(role, request, checkout)
        request = {**request, "scripted":reply}
        return adapter.run(role, request, checkout)
core.worker = Worker()
def check_repository_environment(argv, cwd, env, timeout):
    assert os.environ["OTEL_SDK_DISABLED"] == "true"
    assert env["OTEL_SDK_DISABLED"] == "false"
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"].startswith("http://127.0.0.1:")
    assert "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT" not in env
    for signal in ("TRACES", "METRICS", "LOGS"):
        assert env["OTEL_" + signal + "_EXPORTER"] == "none"
    return measure(argv, cwd, env, timeout)
with patch("devfactory.repository_gate.measure", side_effect=check_repository_environment) as gate:
    assert core.start("DEMO-1", assignments[:1])["status"] == "done"
assert gate.call_count == 1
product = build(make_fixture(Path(sys.argv[1])/"product"))
product.worker = Worker()
assert product.start("DEMO-1", assignments, product=True)["status"] == "done"
scripted.scripts["web"]["executor"] = [{"verdict":"complete","edits":[],"evidence":["unchanged"]}]
assert core.start("DEMO-1", assignments[:1])["reason"] == "unit_failed"
assert core.store.db.execute("SELECT count(*) FROM events WHERE outcome='failed'").fetchone()[0] > 0
"""


class TransportTests(unittest.TestCase):
    def test_attempts_through_controller_worker_and_shutdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "attempts"
            (root / "sitecustomize.py").write_text(textwrap.dedent(AUDIT))
            worker = root / "fixture-claude"
            worker.write_text("#!" + sys.executable + "\n" + textwrap.dedent(CHILD))
            worker.chmod(0o700)
            env = dict(
                os.environ,
                PYTHONPATH=os.pathsep.join([tmp, str(ROOT)]),
                PROBE_ATTEMPTS=str(log),
                LANGSMITH_TRACING="true",
                TRACE_TO_LANGSMITH="true",
                LANGCHAIN_TRACING_V2="true",
                LANGSMITH_API_KEY="synthetic-test-value",
            )
            positive = subprocess.run(
                [sys.executable, "-c", "import socket; socket.socket().connect(('127.0.0.1', 9))"],
                env=env,
                capture_output=True,
            )
            self.assertNotEqual(positive.returncode, 0)
            self.assertEqual(log.read_text(), "socket.connect\n")
            log.write_text("")
            proc = subprocess.run(
                [sys.executable, "-c", SCENARIOS, tmp, str(worker)],
                env=env,
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(log.read_text(), "")

    def test_loopback_receiver(self):
        import urllib.request

        try:
            with trace_sink() as hits:
                url = "http://127.0.0.1:" + os.environ["DEV_FACTORY_TRACE_PROBE_PORT"]
                with urllib.request.urlopen(url, timeout=2) as response:
                    self.assertEqual(response.status, 204)
                self.assertEqual(hits, ["GET"])
                hits.clear()
                with tempfile.TemporaryDirectory() as tmp:
                    worker = Path(tmp) / "fixture-claude"
                    worker.write_text("#!" + sys.executable + "\n" + CHILD)
                    worker.chmod(0o700)
                    env = dict(
                        os.environ,
                        LANGSMITH_TRACING="true",
                        TRACE_TO_LANGSMITH="true",
                        LANGCHAIN_TRACING_V2="true",
                        LANGSMITH_API_KEY="synthetic-test-value",
                    )
                    subprocess.run(
                        [sys.executable, "-c", SCENARIOS, tmp, str(worker)],
                        cwd=ROOT,
                        env=env,
                        check=True,
                        timeout=120,
                    )
                self.assertEqual(hits, [])
        except PermissionError as exc:
            self.skipTest(f"loopback listener unavailable: {exc.strerror}")
