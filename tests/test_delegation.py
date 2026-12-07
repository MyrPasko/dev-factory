import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from devfactory.cli import build
from devfactory.fixture import make_fixture

CHILD = """
import json,sys,time
from pathlib import Path
from devfactory.cli import build
root=Path(sys.argv[1])
c=build(root)
original=c.worker.run
def worker(role,req,cwd):
    if role=="planner" and req["scope"]=="repository":
        (root/("started-"+req["assignments"][0]["repo"])).touch()
        time.sleep(60)
    return original(role,req,cwd)
c.worker.run=worker
c.start("DEMO-1",json.loads((root/"assignments.json").read_text()),product=True,run="parallel",
        prepared=json.loads((root/"prepared/DEMO-1.json").read_text()))
"""


class DelegationTests(unittest.TestCase):
    def test_crash_after_independent_workers_started(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=make_fixture(tmp)
            with subprocess.Popen([sys.executable,"-c",CHILD,tmp]) as process:
                try:
                    deadline=time.monotonic()+20
                    while not all((root/("started-"+r)).exists() for r in ("api","web")):
                        self.assertLess(time.monotonic(),deadline)
                        time.sleep(.03)
                finally:
                    process.kill()
                    process.wait()
            controller=build(root)
            state=controller.resume("parallel")
            self.assertEqual(state["status"],"done")
            self.assertEqual(set(state["checked"]["revisions"]),set(state["children"]))
            self.assertEqual(controller.store.db.execute("SELECT count(*) FROM runs").fetchone()[0],4)

    def test_reuse_is_a_code_reviewer_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=make_fixture(tmp)
            c=build(root)
            a=json.loads((root/"assignments.json").read_text())[:1]
            story=json.loads((root/"prepared/DEMO-1.json").read_text())
            first=c.start("DEMO-1",a,run="first",prepared=story)
            second=c.start("DEMO-1",a,run="second",prepared=story,reuse_from="first")
            self.assertEqual(second["sha"], first["sha"])
            self.assertIn("adopt",[h["verdict"] for h in second["history"]])
            self.assertNotIn("executor",[h["role"] for h in second["history"]])
            changed=[dict(a[0],task="Reconsider implementation")]
            third=c.start("DEMO-1",changed,run="third",prepared=story,reuse_from="first")
            self.assertIn("implement",[h["verdict"] for h in third["history"]])
            revised = {**story, "criteria": {"AC1": "Use the revised display format."}, "revision": "r2"}
            fourth = c.start("DEMO-1", a, run="fourth", prepared=revised, reuse_from="first")
            self.assertIn("implement", [h["verdict"] for h in fourth["history"]])

    def test_one_assignment_reopens_while_other_gates_stand(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=make_fixture(tmp)
            c=build(root)
            original=c.worker.run
            def worker(role,req,path):
                out=original(role,req,path)
                if req["scope"]=="product" and role=="planner" and req.get("contract"):
                    for a in out["assignments"]:
                        if a["repo"]=="web": a["task"]+=" Verify empty state."
                if req["scope"]=="repository" and req["assignments"][0]["repo"]=="web" and role=="requirements" and req["role_attempt"]==1:
                    return {"verdict":"contract_gap","reason":"Missing empty state assignment."}
                return out
            c.worker.run=worker
            state=c.start("DEMO-1",json.loads((root/"assignments.json").read_text()),product=True,run="adjust",
                          prepared=json.loads((root/"prepared/DEMO-1.json").read_text()))
            self.assertEqual(state["status"],"done")
            gates=[r for r in c.store.calls("adjust") if r["kind"]=="command" and r["name"]=="unit"]
            self.assertEqual(sorted(r["repo"] for r in gates),["api","api-tests","web"])
            self.assertEqual([h["role"] for h in c.status(state["children"]["api"])["history"]].count("planner"),1)
