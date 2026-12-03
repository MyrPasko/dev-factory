import json
import tempfile
import unittest

from devfactory.adapters import git
from devfactory.cli import build
from devfactory.fixture import make_fixture


class PlanningTests(unittest.TestCase):
    def test_evaluator_reads_post_and_get_and_refuses_unresolved_consumers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=make_fixture(tmp)
            api=root/"api"
            (api/"routes.py").write_text("POST_CLOSED = 403\nGET_CLOSED = 200\n")
            (api/"routes_test.py").write_text("assert POST_CLOSED == 403\nassert GET_CLOSED == 200\n")
            git(api,"add","routes.py","routes_test.py")
            git(api,"-c","user.name=Fixture","-c","user.email=f@example.invalid","-c","commit.gpgSign=false","commit","-qm","document routes")
            git(api,"push",str(root/"api.git"),"main")
            core=build(root)
            base=core.worker.run
            seen=[]
            def worker(role,req,cwd):
                out=base(role,req,cwd)
                if req["scope"]!="product":
                    return out
                turn=req["role_attempt"]
                code=(cwd/"api/routes.py").read_text()
                test=(cwd/"api/routes_test.py").read_text()
                sha=req["sources"]["api"]["sha"]
                refs=[dict(repo="api",sha=sha,path=p,quote=q,kind=k) for p,q,k in (
                    ("routes.py","POST_CLOSED = 403","code"),("routes_test.py","GET_CLOSED == 200","test"))]
                seen.append((role,sha))
                if role=="planner":
                    c=out["clauses"][0]
                    c.update(existing=True,sources=refs,behavior="POST 409 / GET 200" if turn==1 else "POST 403 / GET 200")
                    if turn==2: c["actions"]["api-tests"]="undecided"
                    if turn==3: c["consumers"].append("missing-consumer")
                elif role=="plan_evaluator":
                    out["sources"]=refs
                    if "409" in req["plan"]["clauses"][0]["behavior"]:
                        self.assertIn("POST_CLOSED = 403",code)
                        self.assertIn("GET_CLOSED == 200",test)
                        out.update(verdict="revise",reason="POST must return 403; GET remains available",
                                   corrections=["Correct POST status"],consequences="Client handles forbidden.")
                return out
            core.worker.run=worker
            issue=json.loads((root/"prepared/DEMO-1.json").read_text())
            result=core.start("DEMO-1",json.loads((root/"assignments.json").read_text()),product=True,prepared=issue)
            self.assertEqual(result["status"],"done")
            self.assertEqual([h["verdict"] for h in result["history"] if h["role"]=="plan_evaluator"],
                             ["revise","revise","revise","accept"])
            planning = {sha for role, sha in seen if role in ("planner", "plan_evaluator")}
            self.assertEqual(planning, {result["initial_git"]["api"]})
            self.assertEqual([sha for role, sha in seen if role == "reviewer"],
                             [result["checked"]["revisions"]["api"]])
