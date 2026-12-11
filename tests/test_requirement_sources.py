import base64
import json
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from devfactory.cli import build
from devfactory.contracts import digest
from devfactory.fixture import make_fixture
from devfactory.journal import active, operation
from devfactory.prepared import PreparedStory, authorized_assignments, load_prepared, prepared_path
from devfactory.requirements_sources import FIGMA_TOOLS, bytes_digest, declared_assets, expected_claims, source_problems
from devfactory.store import Store
from devfactory.workers import ClaudeWorker

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
                       "/x8AAwMCAO+aXioAAAAASUVORK5CYII=")
ISSUE = "DEMO-1"


class RequirementSourcesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = make_fixture(temp.name)
        legacy = self.root / "prepared/DEMO-1.json"
        self.story = json.loads(legacy.read_bytes())
        legacy.unlink()
        self.path = legacy.with_suffix(".yaml")
        self.image = self.path.parent / "empty-state.png"
        self.image.write_bytes(PNG)
        self.artifact = {"path": self.image.name, "sha256": bytes_digest(PNG)}
        self.story.update(schema="purifier-v1", requirement_sources={
            "issue": {"kind": "jira", "reference": "DEMO-1#description"},
            "frame": {"kind": "figma", "file_key": "Fixture", "node_id": "30:4", "capture": self.artifact},
            "image": {"kind": "attachment", "attachment_id": "123", **self.artifact},
        })
        self.controller = build(self.root)
        self.addCleanup(self.controller.store.close_thread)

    def prepare(self):
        self.path.write_text(yaml.safe_dump(self.story), encoding="utf-8")
        self.assertEqual(prepared_path(self.root, ISSUE), self.path)
        return load_prepared(self.path, ISSUE)

    def start(self):
        prepared = self.prepare()
        result = self.controller.start(
            ISSUE, authorized_assignments(prepared, self.controller.profile["repos"]),
            product=True, prepared=prepared, run="suite",
        )
        return result

    def inspect_worker(self):
        base = self.controller.worker.run
        observed = []

        def run(role, request, cwd):
            result = base(role, request, cwd)
            staged = request.get("requirement_evidence")
            if not staged:
                self.assertNotIn("local_bundle", request["issue"])
                return result
            observed.append((role, staged))
            result["inspected_sources"] = list(staged)
            self.assertEqual((cwd / staged["purifier_yaml"]["path"]).read_bytes(), self.path.read_bytes())
            for identity in ("frame", "image"):
                if identity in staged:
                    self.assertEqual((cwd / staged[identity]["path"]).read_bytes(), PNG)
                    self.assertEqual(staged[identity]["revision"], request["issue"]["revision"])
            if role == "planner":
                claims = list(expected_claims(request["issue"]).values())
                result["requirement_claims"] = claims
                for clause in result["clauses"]:
                    for claim in claims:
                        if clause["criterion"] == claim["criterion"]:
                            clause["behavior"] += " " + claim["behavior"]
            return result

        self.controller.worker.run = run
        return observed

    def test_figma_and_screenshot_only_behaviors_reach_both_roles(self):
        self.story["findings"] = [
            {"id": identity, "kind": "behavior", "criteria": ["AC1"], "sources": [source],
             "behavior": behavior, "observation": "AC1-outcome", "consequence": "Visible list state"}
            for identity, source, behavior in [
                ("F1", "frame", "Show the empty state"), ("F2", "image", "Show an error state"),
            ]
        ]
        observed = self.inspect_worker()
        result = self.start()
        self.assertEqual(result["status"], "done")
        self.assertEqual([role for role, _ in observed], ["planner", "plan_evaluator"])
        self.assertEqual(observed[0][1], observed[1][1])
        self.assertEqual({f["finding"]: f["sources"] for f in result["contract"]["requirement_claims"]},
                         {"F1": ["frame"], "F2": ["image"]})

    def test_conflict_requires_resolution_and_only_scoped_compromise_applies(self):
        self.story["findings"] = [self.conflict("F1", "Label"), self.conflict("F2", "Color")]
        self.story["decisions"] = [self.resolution("working", "developer_compromise")]
        observed = self.inspect_worker()
        result = self.start()
        self.assertEqual(result["status"], "paused")
        self.assertEqual(result["reason"], "requirements_conflict")
        self.assertEqual(result["detail"], [self.story["findings"][1]["question"]])
        self.assertEqual(observed, [])
        self.assertEqual(result["children"], {})
        self.assertNotIn("initial_git", result)
        self.assertFalse(any(call["name"] == "snapshot" for call in self.controller.store.calls("suite")))

        self.story.update(
            revision="2", resolves=[result["blocked"]["id"]],
            findings=self.story["findings"][:1],
            decisions=[{**self.resolution("final", "po"), "supersedes": "working"}],
        )
        self.assertTrue(self.controller.supply(result, self.prepare()))
        updated = self.controller.resume("suite")
        self.assertEqual(updated["status"], "done")
        self.assertTrue(updated["initial_git"])
        claim, = updated["contract"]["requirement_claims"]
        self.assertEqual(claim["behavior"], "Use final label")
        self.assertEqual(claim["sources"], ["frame", "issue"])

    def test_single_compromise_allows_progress_pending_po(self):
        self.story["findings"] = [self.conflict("F1", "Label")]
        self.story["decisions"] = [self.resolution("working", "developer_compromise")]
        self.inspect_worker()
        result = self.start()
        self.assertEqual(result["status"], "done")
        claim, = result["contract"]["requirement_claims"]
        self.assertEqual(claim["behavior"], "Use working label")

    def test_unavailable_asset_pauses_before_delegation_and_same_id_can_retry(self):
        observed = self.inspect_worker()
        self.image.write_bytes(b"changed")
        result = self.start()
        self.assertEqual(result["reason"], "prepared_source_unavailable")
        self.assertEqual(result["detail"]["source"], "frame")
        self.assertEqual(result["detail"]["reason"], "artifact_digest_mismatch")
        self.assertEqual(result["children"], {})
        self.assertEqual(observed, [])
        self.image.write_bytes(PNG)
        updated = self.controller.resume("suite")
        self.assertEqual(updated["status"], "done")
        self.assertEqual(updated["initial_git"], result["initial_git"])

    def test_resumed_planner_retries_missing_staged_read_once(self):
        self.inspect_worker()
        worker = self.controller.worker.run
        sessions = []

        def replay(role, request, cwd):
            if role != "planner" or not request.get("requirement_evidence"):
                return worker(role, request, cwd)
            sessions.append(request["session"].copy())
            if len(sessions) == 1:
                raise subprocess.TimeoutExpired("claude", request["timeout_seconds"])
            if len(sessions) == 3:
                self.assertIn("purifier_yaml", request["source_read_retry"])
                return worker(role, request, cwd)
            active.get()["unobserved_requirement_source"] = "purifier_yaml"
            return {"verdict": "source_unavailable", "source": "purifier_yaml"}

        self.controller.worker.run = replay
        result = self.start()
        self.assertEqual(result["status"], "done")
        self.assertEqual([session["resume"] for session in sessions], [False, True, True])
        self.assertEqual(len({session["id"] for session in sessions}), 1)
        calls = self.controller.store.calls("suite")
        self.assertEqual(len([call for call in calls if call["reason"] == "source_read_retry"]), 1)

    def test_manifest_and_legacy_fingerprint_compatibility(self):
        prepared = self.prepare()
        story = PreparedStory.model_validate(prepared).snapshot(ISSUE)
        root = self.root
        assets = {path.relative_to(root).as_posix(): bytes_digest(path.read_bytes())
                  for path in (self.path, self.image)}
        declared_assets(story, root, assets, self.path)
        self.assertEqual(source_problems(story), [])
        with self.assertRaisesRegex(ValueError, "must match"):
            declared_assets(story, root, {self.path.relative_to(root).as_posix(): assets["prepared/DEMO-1.yaml"]}, self.path)
        self.path.write_text(self.path.read_text() + "\nrevision: repeated\n")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            load_prepared(self.path, ISSUE)
        legacy = {key: value for key, value in self.story.items() if key not in {"schema", "requirement_sources"}}
        legacy.update(decisions=[], questions=[], resolves=[])
        self.assertEqual(PreparedStory.model_validate(legacy).snapshot(ISSUE)["fingerprint"], digest(legacy))

    @staticmethod
    def conflict(identity, topic):
        return {"id": identity, "kind": "conflict", "criteria": ["AC1"], "sources": ["issue", "frame"],
                "consequence": f"{topic} differs.",
                "question": {"criterion": "AC1", "evidence": f"issue and frame differ on {topic}.",
                             "request": f"Which {topic.lower()}?", "impact": "material", "assumption": "Wait."}}

    @staticmethod
    def resolution(identity, authority):
        return {"id": identity, "criterion": "AC1", "finding": "F1", "source": "issue", "scope": "List label",
                "authority": authority, "outcome": f"Use {identity} label", "observation": "AC1-outcome"}


class HeadlessEvidenceTransportTests(unittest.TestCase):
    def test_figma_preflight_requires_a_tool_result_for_the_exact_node(self):
        targets = {"frame": {"file_key": "Fixture", "node_id": "14:22"}}
        worker = ClaudeWorker()

        def run(observed_node, error=False, server="connected"):
            def invoke(args, payload, cwd, timeout, tools, mode, *, observer):
                self.assertIn("--no-session-persistence", args)
                self.assertEqual(args[args.index("--allowedTools") + 1], FIGMA_TOOLS[0])
                observer({"type": "system", "subtype": "init",
                          "mcp_servers": [{"name": "figma", "status": server}]})
                observer({"type": "tool_use", "name": FIGMA_TOOLS[0], "id": "tool1",
                          "input": {"fileKey": "Fixture", "nodeId": observed_node}})
                observer({"type": "tool_result", "tool_use_id": "tool1",
                          "content": [{"type": "text", "text": "node metadata"}], "is_error": error})
                return 0, {"subtype": "success", "structured_output": {"response": {"verdict": "checked"}}}, False
            with patch("devfactory.workers.invoke", side_effect=invoke):
                return worker.probe_figma(targets)

        self.assertEqual(run("14-22"), {})
        self.assertEqual(run("14:23"), {"frame": "figma_source_not_verified"})
        self.assertEqual(run("14:22", error=True, server="needs-auth"), {"frame": "figma_auth_required"})

    def test_product_roles_require_observed_reads_and_exact_figma_version(self):
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            (cwd / "state.png").write_bytes(PNG)
            (cwd / "story.yaml").write_text("revision: fixture")
            executable = cwd / "scripted-claude"
            executable.write_text("#!" + sys.executable + "\n" + textwrap.dedent(r'''
                import json
                import sys
                from pathlib import Path

                request = json.load(sys.stdin)
                tools = sys.argv[sys.argv.index("--allowedTools") + 1].split(",")
                assert tools == ["mcp__figma__get_metadata", "mcp__figma__get_design_context", "mcp__figma__get_screenshot"]
                assert "--restricted" in sys.argv and "--safe-mode" not in sys.argv
                assert "--strict-mcp-config" in sys.argv
                assert sys.argv[sys.argv.index("--permission-mode") + 1] == "dontAsk"
                cfg = json.loads(sys.argv[sys.argv.index("--mcp-config") + 1])
                assert cfg["mcpServers"] == {"figma": {"type": "http", "url": "https://mcp.figma.com/mcp"}}
                assert sys.argv[sys.argv.index("--tools") + 1] == "Read,Grep,Glob"
                assert Path("state.png").read_bytes().startswith(b"\x89PNG")
                assert Path("story.yaml").read_text() == "revision: fixture"

                def emit(kind, block):
                    print(json.dumps({"type": kind, "message": {"content": [block]}}), flush=True)

                def tool(tool_name, args, identity, result):
                    emit("assistant", {"type": "tool_use", "name": tool_name, "input": args, "id": identity})
                    emit("user", {"type": "tool_result", "tool_use_id": identity, "content": result})

                tool("Read", {"file_path": "state.png"}, "image", [{"type": "image"}])
                tool("Read", {"file_path": "story.yaml"}, "yaml", [{"type": "text", "text": "revision: fixture"}])
                tool(tools[1], {"fileKey": "Fixture", "nodeId": request["node"]}, "frame",
                     {"version": request["version"]})
                print(json.dumps({"type": "result", "subtype": "success",
                    "structured_output": {"response": {"verdict": "accept"}}}), flush=True)
            '''))
            executable.chmod(0o700)
            worker = ClaudeWorker(str(executable))
            store = Store(cwd / "journal")
            self.addCleanup(store.close_thread)
            evidence = {
                "image": {"kind": "attachment", "path": "state.png", "required": True},
                "purifier_yaml": {"kind": "yaml", "path": "story.yaml", "required": True},
                "frame": {"kind": "figma", "file_key": "Fixture", "node_id": "30:4",
                          "version": "7", "required": True, "live": True},
            }
            request = {"schema": {"type": "object"}, "instruction": "Synthetic", "scope": "product",
                       "requirement_evidence": evidence, "tools": ["Read", "Grep", "Glob", "Edit"]}
            for role, node, version, verdict in (("planner", "30:4", "7", "accept"),
                                                 ("plan_evaluator", "30:5", "7", "source_unavailable"),
                                                 ("plan_evaluator", "30:4", "8", "source_unavailable")):
                with operation(store, {"id": "test"}, "worker", role, "fixture", {}) as call:
                    response = worker.run(role, dict(request, node=node, version=version), cwd)
                self.assertEqual(response["verdict"], verdict)
                if verdict == "source_unavailable":
                    self.assertEqual(response["source"], "frame")
                    self.assertEqual(call["unobserved_requirement_source"], "frame")
            payload = json.dumps(store.calls("test"))
            self.assertIn(FIGMA_TOOLS[1], payload)
            self.assertNotIn("Fixture", payload)
            self.assertNotIn("state.png", payload)
