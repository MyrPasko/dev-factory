import json
import sys
import tempfile
import unittest
from pathlib import Path

from devfactory.adapters import git
from devfactory.cli import build
from devfactory.fixture import make_fixture

RUNNER = """
import json, sys
from pathlib import Path
action = sys.argv[1]
if action == 'run' and Path(sys.argv[0]).with_name('flake').exists():
    marker = Path(sys.argv[0]).with_name('flake')
    if marker.read_text() == 'once':
        marker.unlink()
    print('known intermittent worker error')
    sys.exit(1)
if action in ('list', 'run'):
    report, *files = sys.argv[2:]
    cases = [(str(Path(p).resolve()), n) for p in files for n in Path(p).read_text().splitlines()]
    if action == 'list':
        data = [dict(file=p, name=n) for p,n in cases]
    else:
        data = {'testResults': [
            {'name':p,'assertionResults':[{'fullName':n,'status':'passed'} for f,n in cases if f==p]}
            for p in sorted({f for f,n in cases})]}
    Path(report).write_text(json.dumps(data))
elif action == 'typecheck':
    marker = Path(sys.argv[2])
    if marker.exists():
        print(marker.read_text())
        sys.exit(1)
"""


class GateTests(unittest.TestCase):
    def fixture(self, changed=True):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = make_fixture(temp.name)
        runner = root / "runner.py"
        runner.write_text(RUNNER)
        seed = root / "web"
        for name in ("existing", "moved", "extended"):
            (seed / (name + ".test.ts")).write_text("one\ntwo\nthree\n")
        git(seed, "add", ".")
        git(seed, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "test cases")
        git(seed, "push", root / "web.git", "HEAD:main")
        cfg = json.loads((root / "profile.json").read_text())
        command = [sys.executable, str(runner)]
        cfg["repos"]["web"]["web_gate"] = {
            "list": command + ["list", "{report}"], "vitest": command + ["run", "{report}"],
            "lint": command + ["lint"], "typecheck": command + ["typecheck", str(root / "error")],
            "failures": [{"command":"vitest", "kind":"unrelated_flaky", "pattern":"intermittent worker error",
                          "reason":"This synthetic worker failure reproduces on the untouched base."}]}
        (root / "profile.json").write_text(json.dumps(cfg))
        if changed:
            scripts = json.loads((root / "scripts.json").read_text())
            scripts["web"]["executor"][0]["edits"] += [
                {"path":"new.test.ts","content":"new case\n"},
                {"path":"existing.test.ts","content":"one\ntwo\nthree\nadded\n"},
                {"op":"delete","path":"moved.test.ts"}, {"path":"copy.test.ts","content":"one\ntwo\nthree\n"},
                {"op":"delete","path":"extended.test.ts"}, {"path":"relocated.test.ts","content":"one\ntwo\nthree\nfour\n"}]
            (root / "scripts.json").write_text(json.dumps(scripts))
        c = build(root)
        a = json.loads((root / "assignments.json").read_text())[:1]
        return root, c, lambda: c.start("DEMO-1", a, run="gate")

    def test_renamed_and_new_full_files_environment_and_code_recovery(self):
        root, c, start = self.fixture()
        marker = root / "error"
        marker.write_text("JavaScript heap out of memory")
        state = start()
        self.assertEqual(state["reason"], "gate_environment")
        first = state["sha"]
        check = state["checked"]
        self.assertEqual(check["selected"], ["existing.test.ts","new.test.ts","relocated.test.ts"])
        vitest = next(r for r in check["commands"] if r["name"] == "vitest")
        self.assertEqual(len(vitest["cases"]["existing.test.ts"]), 4)
        self.assertEqual(len(vitest["cases"]["relocated.test.ts"]), 4)
        self.assertGreater(vitest["peak_rss_bytes"], 0)
        marker.write_text("error TS2739 missing field")
        original = c.worker.run
        def repair(role, req, cwd):
            out = original(role, req, cwd)
            if role == "executor" and req["role_attempt"] > 1:
                self.assertIn("TS2739", str(req["feedback"]))
                marker.unlink()
                out["edits"] = [{"path":"fixture.ts","content":"export const fixture = {field: 1};"}]
            return out
        c.worker.run = repair
        state = c.resume("gate")
        self.assertEqual(state["status"], "done")
        self.assertEqual([g["sha"] for g in state["gate_history"]][:2], [first, first])
        self.assertNotEqual(state["sha"], first)

    def test_empty_selection_and_one_persisted_flake_retry(self):
        root, c, start = self.fixture(changed=False)
        check = start()["checked"]
        self.assertEqual(check["selected_count"], 0)
        self.assertEqual([r["name"] for r in check["commands"]], ["typecheck", "lint"])
        for mode in ("once", "always"):
            with self.subTest(mode=mode):
                root, c, start = self.fixture()
                (root / "flake").write_text(mode)
                state = start()
                self.assertEqual(len(state["gate_history"]), 2)
                self.assertEqual(len({g["sha"] for g in state["gate_history"]}), 1)
                self.assertEqual(state["status"], "done" if mode == "once" else "paused")
                if mode == "always":
                    self.assertEqual(state["reason"], "gate_operator")
