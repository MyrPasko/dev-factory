import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devfactory import acceptance
from devfactory.adapters import git
from devfactory.cli import build
from devfactory.fixture import make_fixture


VERIFIER = """
import json,os,runpy
from pathlib import Path
data=json.loads(Path(os.environ['DEV_FACTORY_INPUT']).read_text())
trees={n:Path(p) for n,p in json.loads(os.environ['DEV_FACTORY_TREES']).items()}
api=runpy.run_path(str(trees['api']/'service.py'))
response,status=api['deny']()
assert status==403 and api['read']()==[]
asset=(trees['web']/'display.js').read_text()
rows=[dict(name='api',passed=True,facts={'status':status,'readback':api['read']()}),
      dict(name='bundle',passed=True,facts={'served':asset})]
if 'message' in data['scenarios']:
    # Controlled renderer for the optional UI protocol. A live profile supplies its browser runner.
    text=runpy.run_path(str(trees['web']/'message.py'))['render_error'](response)
    assert text=='The action is closed.'
    rows.append(dict(name='message',passed=True,facts={'message':text}))
Path(os.environ['DEV_FACTORY_REPORT']).write_text(json.dumps(dict(environment='fixture',contract=data['contract'],
                    revisions=data['revisions'],scenarios=rows)))
"""


class AcceptanceTests(unittest.TestCase):
    def test_v3_missing_evidence_goes_back_to_planning_without_old_optional_scenarios(self):
        state = {"issue": {"purifier": True}, "checked": {"binding": "candidate"},
                 "contract": {"revision": "plan", "clauses": [{"criterion": "R1", "observations": ["fact"]}]}}
        claim = {"criterion": "R1", "fact": "fact", "decision": "missing", "check": "old-scenario"}
        with patch.object(acceptance, "current", return_value=({}, "candidate")):
            route, _ = acceptance.conclude(None, state, [claim])
            self.assertEqual(route, "contract_defect")
            route, _ = acceptance.conclude(None, state, [claim])
            self.assertEqual(route, "product_evidence_needed")
        self.assertNotIn("requested_scenarios", state)

    def test_server_facts_survive_a_request_for_the_specific_ui_observation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            cfg = json.loads((root / "profile.json").read_text())
            (root / "verifier.py").write_text(VERIFIER)
            cfg["integration"] = {"cwd":"api-tests", "argv":[sys.executable,str(root/"verifier.py")],
                                  "evidence":{"environment":"fixture","scenarios":["api","bundle"],
                                              "optional_scenarios":["message"]}}
            (root / "profile.json").write_text(json.dumps(cfg))
            scripts = json.loads((root / "scripts.json").read_text())
            scripts["api"]["executor"][0]["edits"][0]["content"] += (
                "\ndef deny(): return {'reason':'closed'},403\ndef read(): return []\n")
            scripts["web"]["executor"][0]["edits"] += [
                {"path":"display.js","content":"export const message = 'The action is closed.';"},
                {"path":"message.py","content":"def render_error(result):\n    return 'The action is closed.' if result['reason']=='closed' else ''\n"}]
            (root / "scripts.json").write_text(json.dumps(scripts))
            story = json.loads((root / "prepared/DEMO-1.json").read_text())
            story["criteria"] = {"SERVER":"Deny the operation and retain the prior state.", "UI":"Show the closed message."}
            c = build(root)
            original = c.worker.run
            outstanding = []
            review_sessions = []
            def worker(role, request, cwd):
                out = original(role, request, cwd)
                if role == "planner" and request["scope"] == "product":
                    for clause in out["clauses"]:
                        clause["observations"] = ["status","readback"] if clause["criterion"] == "SERVER" else ["message"]
                if role == "reviewer" and request["scope"] == "product":
                    self.assertEqual(git(cwd/"web","rev-parse","HEAD"), request["joint"]["inputs"]["revisions"]["web"])
                    self.assertTrue((cwd/"joint-evidence.json").exists())
                    outstanding.append(request["outstanding"])
                    review_sessions.append((request["session"].copy(), cwd))
                    if len(outstanding) == 1:
                        ui = next(claim for claim in out["claims"] if claim["criterion"]=="UI")
                        ui.update(decision="proven", scenarios=["api","bundle"])
                return out
            c.worker.run = worker
            assignments = [dict(repo=n,criteria=list(story["criteria"]),task="Implement approved contract") for n in cfg["repos"]]
            s = c.start("DEMO-1", assignments, product=True, run="story", prepared=story)
            self.assertEqual(s["status"], "done", s.get("detail"))
            self.assertEqual(len(outstanding), 3)
            self.assertEqual(len({(session["id"], cwd) for session, cwd in review_sessions}), 1)
            self.assertEqual([session["resume"] for session, _ in review_sessions], [False, True, True])
            self.assertTrue(s["sessions"]["reviewer"]["closed"])
            self.assertEqual(outstanding[-1], [("UI","message")])
            self.assertEqual(len(s["joint_history"]), 2)
            self.assertEqual(s["story_review"]["binding"], s["checked"]["binding"])
            self.assertTrue(s["story_review"]["accepted"])
            self.assertEqual(len(s["publications"]), 3)
