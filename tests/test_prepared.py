import json
import subprocess
import sys
import tempfile
import unittest

from devfactory.fixture import make_fixture


class PreparedTests(unittest.TestCase):
    def test_explicit_revision_resumes_only_its_blocked_story(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            cli = [sys.executable, "-m", "devfactory.cli", tmp]
            def call(*args, expected=0):
                p = subprocess.run([*cli,*args], capture_output=True, text=True)
                self.assertEqual(p.returncode, expected, p.stderr)
                return json.loads(p.stdout)
            path = root / "prepared" / "DEMO-1.json"
            story = json.loads(path.read_text())
            (root / "issues.json").unlink()
            (root / "assignments.json").unlink()
            story["questions"] = [dict(criterion="AC1", evidence="conflicting copy", impact="material",
                                       request="Which copy?", assumption="Await resolution.")]
            path.write_text(json.dumps(story))
            rejected = call("start", "DEMO-1", "--repo", "web", "--id", "one", expected=2)
            self.assertEqual(rejected["status"], "paused")
            self.assertEqual(rejected["progress"]["preparation"]["members"], {})
            self.assertFalse((root / "state" / "git" / "one").exists())
            start = call("wait", "one", expected=2)
            question = start["blocked"]["id"]
            self.assertEqual(start["reason"],"requirements_conflict")
            other = {**story, "questions":[], "key":"DEMO-2"}
            second = path.with_name("DEMO-2.json")
            second.write_text(json.dumps(other))
            call("start","DEMO-2","--repo","web","--id","two")
            self.assertEqual(call("wait","two")["status"],"done")
            story.update(revision="2",questions=[],resolves=[question],
                         decisions=[dict(id="choice",criterion="AC1",outcome="Show each item")])
            path.write_text(json.dumps(story))
            self.assertEqual(call("resume","one")["status"],"paused")
            self.assertEqual(call("status","one")["prepared_revision"],"1")
            wrong = subprocess.run([*cli,"resume","one","--prepared",str(second)],capture_output=True)
            self.assertNotEqual(wrong.returncode,0)
            call("resume","one","--prepared",str(path))
            result = call("wait","one")
            self.assertEqual(result["status"],"done")
            again = call("resume","one","--prepared",str(path))
            self.assertEqual(again["sha"],result["sha"])
            self.assertEqual(again["initial_git"],result["initial_git"])
            self.assertIn("web", result["initial_git"])
            self.assertEqual(again["prepared_revision"],"2")
