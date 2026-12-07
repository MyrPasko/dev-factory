import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from devfactory.budget import BudgetStop, Ledger
from devfactory.cli import build
from devfactory.fixture import make_fixture
from devfactory.journal import COUNTERS, latest_activity, operation, run_process, summarize_usage, usage_listener
from devfactory.monitor import spawn
from devfactory.store import Store
from devfactory.workers import ClaudeWorker


def run_worker(directory, body, request, timeout=10):
    path = directory / "test-claude"
    path.write_text("#!" + sys.executable + "\n" + textwrap.dedent(body))
    path.chmod(0o700)
    store = Store(directory / "state")
    try:
        with operation(store, {"id":"audit"}, "worker", "planner", "fixture", {"driver":"test"}):
            return ClaudeWorker(str(path), timeout=timeout).run(
                "planner", dict(schema={"type":"object"}, instruction="private-prompt",
                                tools=["Read", "Agent"], **request), directory)
    finally:
        store.close_thread()


class ObservabilityTests(unittest.TestCase):
    def test_recovery_nested_tools_and_operator_environment(self):
        body = """
            import json, os, sys
            payload = json.load(sys.stdin)
            assert sys.argv[sys.argv.index("--output-format")+1] == "stream-json"
            assert "--verbose" in sys.argv and "--safe-mode" in sys.argv
            for key in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
                        "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
                        "CLAUDE_CODE_BRIDGE_SESSION_ID", "CLAUDE_ENV_FILE", "TRACEPARENT", "BETA_TRACING_ENDPOINT"):
                assert key not in os.environ
            for key in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "AWS_PROFILE", "CLAUDE_CONFIG_DIR"):
                assert os.environ[key] == "private-provider"
            assert os.environ["ENABLE_BETA_TRACING_DETAILED"] == "0"
            assert os.environ["OTEL_SDK_DISABLED"] == "true"
            if "--resume" in sys.argv:
                assert "context" not in payload and "prior" not in payload
                print("No conversation found: private-parent", file=sys.stderr)
                sys.exit(3)
            assert sys.argv[sys.argv.index("--session-id")+1] == "own-role-session"
            assert payload["context"] == "private-context"
            def emit(event):
                print(json.dumps(event), flush=True)
            def message(kind, block, parent=None):
                emit({"type":kind, "message":{"content":[block]}, "parent_tool_use_id":parent})
            emit({"type":"system", "subtype":"init", "cwd":"private-directory", "claude_code_version":"2.1.99",
                  "session_id":"7c7bd97a-1bd4-4aa7-b400-e470a4d4a399"})
            message("assistant", {"type":"tool_use", "id":"private-agent", "name":"Agent",
                                   "input":{"private-key":"private-value"}})
            message("assistant", {"type":"tool_use", "id":"private-read", "name":"Read"}, "private-agent")
            emit({"type":"result", "parent_tool_use_id":"private-agent", "usage":{"input_tokens":99},
                  "structured_output":{"response":{"text":"private-subagent-answer"}}})
            message("user", {"type":"tool_result", "tool_use_id":"private-read",
                             "is_error":True, "content":"private-diagnostic"}, "private-agent")
            message("user", {"type":"tool_result", "tool_use_id":"private-agent", "content":"private-result"})
            emit({"type":"result", "subtype":"success", "modelUsage":{"claude-test":{}, "private-model-alias":{}},
                  "usage":{"input_tokens":1,"cache_creation_input_tokens":2,"cache_read_input_tokens":3,"output_tokens":4},
                  "num_turns":4, "duration_api_ms":10, "total_cost_usd":0.25,
                  "structured_output":{"response":{"verdict":"accepted","text":"private-answer"}}})
            emit({"type":"system", "subtype":"status", "message":"private-postamble"})
        """
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            inherited = dict.fromkeys(("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
                                       "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
                                       "CLAUDE_CODE_BRIDGE_SESSION_ID", "CLAUDE_ENV_FILE", "TRACEPARENT",
                                       "BETA_TRACING_ENDPOINT", "ENABLE_BETA_TRACING_DETAILED"), "private-parent")
            inherited.update(dict.fromkeys(("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
                                            "AWS_PROFILE", "CLAUDE_CONFIG_DIR"), "private-provider"))
            with patch.dict(os.environ, inherited):
                answer = run_worker(directory, body, {"session":{"id":"own-role-session", "resume":True},
                                                      "prior":"private-prior", "context":"private-context"})
            self.assertEqual(answer["text"], "private-answer")
            store = Store(directory / "state", read_only=True)
            self.addCleanup(store.close_thread)
            rows = store.calls("audit")
            self.assertNotIn("private-", json.dumps(rows))
            self.assertEqual([row["name"] for row in rows], ["planner", "claude", "claude", "Agent", "Read"])
            worker, previous, fresh, agent, read = rows
            self.assertEqual([previous["reason"], fresh["reason"]], ["resume", "session_recovery"])
            self.assertEqual([previous["exit"], fresh["exit"]], [3, 0])
            self.assertTrue(all(row["pid"] > 0 and row["parent"] == worker["id"] for row in (previous, fresh)))
            self.assertEqual((fresh["tool_coverage"], previous["tool_coverage"]), ("cli_stream", "unreported"))
            self.assertEqual((agent["parent"], read["parent"]), (fresh["id"], agent["id"]))
            self.assertEqual((agent["outcome"], read["outcome"]), ("returned", "error"))
            self.assertEqual(read["parent_tool_ref"], agent["tool_ref"])
            self.assertEqual(worker["usage"]["cache_read_input_tokens"], 3)
            self.assertEqual((worker["coverage"], worker["reported_models"], worker["num_turns"]),
                             ("reported", ["claude-test"], 4))
            self.assertEqual((fresh["total_cost_usd"], worker["duration_api_ms"]), (.25, 10))
            self.assertEqual(worker["unrecognized_model_count"], 1)
            self.assertEqual((fresh["cli_version"], fresh["reported_session"]),
                             ("2.1.99", "7c7bd97a-1bd4-4aa7-b400-e470a4d4a399"))
            summary = summarize_usage(rows)
            self.assertEqual((summary["invocations"], summary["worker_only_invocations"]), (2, 0))
            self.assertEqual(summary["reported_subtotals"]["tool_calls"], 2)
            self.assertEqual(summary["reported_subtotals"]["total_cost_usd"], .25)
            self.assertEqual(summary["reported_subtotals"]["input_tokens"], 1)
            self.assertEqual(summary["totals"]["wall_ns"], previous["duration_ns"] + fresh["duration_ns"])
            self.assertIsNone(summary["totals"]["tool_calls"])
            self.assertEqual(summary["missing_metrics"]["tool_calls"], 1)

    def test_preparation_durations_and_latest_activity_include_updated_call_ids(self):
        calls = [
            {"id": 1, "attempt": "audit", "repo": "web", "kind": "git", "name": "snapshot",
             "outcome": "completed", "started_ns": 41, "updated_ns": 66, "duration_ns": 25},
            {"id": 2, "attempt": "audit", "repo": "web", "kind": "process", "name": "git",
             "outcome": "observation_lost", "started_ns": 47, "recovered_ns": 61},
        ]
        summary = summarize_usage(calls, preparation={"requested_ns": 10, "acknowledged_ns": 40,
            "members": {"web": {"captured_ns": 65, "refs": ["private-ref"]}}})
        self.assertEqual(summary["preparation"], {"acknowledgement_ns": 30, "captured_ns": {"web": 65},
            "snapshots": [{"id": 1, "attempt": "audit", "repo": "web", "outcome": "completed",
                           "started_ns": 41, "duration_ns": 25}]})
        self.assertEqual(latest_activity(calls), {"call_id": 1, "time_ns": 66, "role": None, "attempt": "audit",
            "repo": "web", "kind": "git", "name": "snapshot", "outcome": "completed"})
        self.assertNotIn("private-ref", json.dumps(summary))
        self.assertIsNone(summary["totals"]["total_cost_usd"])

    def test_timeout_preserves_reported_tools_without_fabricating_usage(self):
        body = """
            import json, sys, time
            json.load(sys.stdin)
            event = {"type":"tool_use", "id":"private-orphan", "name":"unexpected-private-tool"}
            print(json.dumps({"type":"assistant","message":{"content":[event]}}), flush=True)
            time.sleep(30)
        """
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with self.assertRaises(subprocess.TimeoutExpired):
                run_worker(directory, body, {}, timeout=.8)
            store = Store(directory / "state", read_only=True)
            self.addCleanup(store.close_thread)
            worker, process, tool = store.calls("audit")
            self.assertEqual((worker["coverage"], worker["usage"]), ("timeout_before_usage", {}))
            self.assertEqual((process["outcome"], process["tool_coverage"]), ("TimeoutExpired", "cli_stream"))
            self.assertLess(process["exit"], 0)
            self.assertEqual((tool["name"], tool["outcome"]), ("unlisted_tool", "result_unobserved"))
            self.assertNotIn("duration_ns", tool)
            self.assertNotIn("private", json.dumps([worker, process, tool]))

    def test_usage_received_before_a_hung_exit_reaches_the_budget_and_journal(self):
        body = """
            import json, sys, time
            json.load(sys.stdin)
            print(json.dumps({"type":"result", "subtype":"error_during_execution", "is_error":True,
                              "usage":{"input_tokens":4}}), flush=True)
            time.sleep(30)
        """
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            reported = []
            token = usage_listener.set(reported.append)
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    run_worker(directory, body, {}, timeout=.8)
            finally:
                usage_listener.reset(token)
            store = Store(directory / "state", read_only=True)
            self.addCleanup(store.close_thread)
            worker, process = store.calls("audit")
            self.assertEqual(reported, [{"input_tokens":4}])
            self.assertEqual((worker["usage"], worker["coverage"]), (reported[0], "partial_or_missing"))
            self.assertEqual(process["result_subtype"], "error_during_execution")

    def test_budget_sums_distinct_failed_and_recovered_invocations_once(self):
        body = """
            import json, sys
            payload = json.load(sys.stdin)
            previous = "--resume" in sys.argv
            count = 2 if previous else 3
            usage = dict.fromkeys(("input_tokens", "output_tokens", "cache_read_input_tokens",
                                   "cache_creation_input_tokens"), count)
            if previous and payload.get("missing"):
                del usage["output_tokens"]
            event = dict(type="result", is_error=previous, usage=usage,
                         subtype="error_during_execution" if previous else "success",
                         structured_output={"response":{"outcome":"done"}})
            if previous:
                event["result"] = "No conversation found"
            for _ in range(2):
                print(json.dumps(event), flush=True)
            sys.exit(1 if previous else 0)
        """
        for incomplete in (False, True):
            with self.subTest(incomplete=incomplete), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                ledger = Ledger(directory / "budget.jsonl", dict.fromkeys(COUNTERS, 100), "claude")
                class Retry:
                    def run(self, *args):
                        return run_worker(directory, body, {"session":{"id":"own", "resume":True},
                                                             "missing":incomplete})
                worker = ledger.wrap(Retry())
                if incomplete:
                    with self.assertRaisesRegex(BudgetStop, "missing model usage"):
                        worker.run("planner", {}, directory)
                else:
                    self.assertEqual(worker.run("planner", {}, directory), {"outcome":"done"})
                receipt = json.loads((directory / "budget.jsonl").read_text().splitlines()[-1])
                store = Store(directory / "state", read_only=True)
                self.addCleanup(store.close_thread)
                summary = summarize_usage(store.calls("audit"))
                self.assertEqual(summary["totals"]["input_tokens"], 5)
                self.assertEqual(summary["totals"]["output_tokens"], None if incomplete else 5)
                self.assertEqual(summary["reported_subtotals"]["output_tokens"], 3 if incomplete else 5)
                self.assertEqual(receipt["reported_subtotals"]["input_tokens"], 5)
                self.assertEqual(ledger.tokens["output_tokens"], 3 if incomplete else 5)
                if incomplete:
                    self.assertNotIn("output_tokens", receipt["usage"])
                else:
                    self.assertEqual(receipt["usage"], dict.fromkeys(COUNTERS, 5))

    def test_adapter_command_receipt_excludes_arguments_and_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            self.addCleanup(store.close_thread)
            with operation(store, {"id":"receipt"}, "command", "preflight", "fixture", {}):
                with self.assertRaises(subprocess.CalledProcessError) as failure:
                    run_process("probe", "configured_probe",
                                [sys.executable, "-c", "print('private-content');exit(4)", "private-argument"],
                                check=True, capture_output=True)
            self.assertNotIn("private", str(failure.exception))
            command, process = store.calls("receipt")
            self.assertEqual((process["parent"], process["exit"], process["outcome"]),
                             (command["id"], 4, "CalledProcessError"))
            self.assertGreater(process["pid"], 0)
            self.assertNotIn("private", json.dumps(process))

    def test_root_resume_marks_a_dead_controllers_open_calls(self):
        body = """
            import os, sys
            from devfactory.store import Store
            from devfactory.journal import child_process, operation
            store = Store(sys.argv[1])
            with operation(store, {"id":sys.argv[2]}, "worker", "planner", "fixture", {}):
                with child_process("claude", "new"):
                    os._exit(71)
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            controller = build(root)
            self.addCleanup(controller.store.close_thread)
            selected = json.loads((root / "assignments.json").read_text())[:1]
            controller.prepare("one", "DEMO-1", selected, product=False)
            for run in ("one", "two"):
                code = subprocess.run([sys.executable, "-c", textwrap.dedent(body), root / "state", run]).returncode
                self.assertEqual(code, 71)
            before = [row for row in controller.store.calls("one") if row["outcome"] == "running"]
            self.assertEqual(len(before), 2)
            self.assertEqual(controller.resume("one")["status"], "done")
            recovered = [row for row in controller.store.calls("one") if row["outcome"] == "observation_lost"]
            self.assertEqual([r["id"] for r in before], [r["id"] for r in recovered])
            self.assertTrue(all("duration_ns" not in r and "recovered_ns" in r for r in recovered))
            self.assertEqual(recovered[0]["coverage"], "interrupted_before_usage")
            self.assertTrue(all(r["outcome"] == "running" for r in controller.store.calls("two")))

    def test_two_detached_runs_use_private_separate_files_and_the_launchers_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            profile = make_fixture(base / "profile")
            controller = build(profile)
            self.addCleanup(controller.store.close_thread)
            selected = json.loads((profile / "assignments.json").read_text())
            poison = base / "unrelated-project"
            (poison / "devfactory").mkdir(parents=True)
            (poison / "devfactory" / "__init__.py").write_text('raise RuntimeError("private-import")')
            for run, assignment in zip(("first", "second"), selected):
                with controller.store.exclusive(run) as lock:
                    controller.prepare(run, "DEMO-1", [assignment], product=False)
                    with patch.dict(os.environ, {"PYTHONPATH":str(poison), "CLAUDE_CODE_SESSION_ID":"private-parent"}):
                        spawn(profile, run, lock)
            cli = [sys.executable, "-m", "devfactory.cli", str(profile)]
            for run in ("first", "second"):
                result = json.loads(subprocess.check_output([*cli, "wait", run], timeout=35))
                self.assertEqual(result["status"], "done")
                log = profile / "state" / "logs" / run / "driver.log"
                self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(log.parent.stat().st_mode), 0o700)
                records = [json.loads(line) for line in log.read_text().splitlines()]
                self.assertEqual(records[0]["event"], "spawn_requested")
                self.assertCountEqual([r["event"] for r in records[1:-1]], ["spawned", "controller_started"])
                self.assertEqual(records[-1]["event"], "controller_finished")
                self.assertEqual(len({r["pid"] for r in records[1:]}), 1)
                self.assertEqual({r["run"] for r in records}, {run})
                self.assertEqual(records[-1]["status"], "done")
            self.assertFalse((profile / "state" / "driver.log").exists())
            with self.assertRaises(ValueError):
                spawn(profile, "../unsafe", None)
