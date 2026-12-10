import json
import sys
import tempfile
import unittest
from pathlib import Path

from devfactory.adapters import git
from devfactory.cli import build
from devfactory.fixture import make_fixture

VERIFIER = """
import hashlib, json, os, runpy, sys
from pathlib import Path
expected = json.loads(Path(os.environ["DEV_FACTORY_INPUT"]).read_text())
trees = {n:Path(p) for n,p in json.loads(os.environ["DEV_FACTORY_TREES"]).items()}
build = Path(os.environ["DEV_FACTORY_ARTIFACTS"])
report = Path(os.environ["DEV_FACTORY_REPORT"])
mode = Path(sys.argv[1]).read_text().strip()
if mode in ('feed','file','platform'):
    report.write_text(json.dumps({'failure':{'kind':'environment','diagnostic': mode}}))
    sys.exit(1)
if mode == "missing-case":
    report.write_text(json.dumps({
        "failure": {"kind": "evidence", "diagnostic": "Required scenario report is missing."}
    }))
    sys.exit(2)
revisions = dict(expected["revisions"])
service = (trees["api"]/"service.py").read_bytes()
package = revisions["api"].encode() + service
identity = hashlib.sha256(package).hexdigest()
for name in ("built","gateway","api-tests"):
    (build/name).write_bytes(package if mode != 'package' or name != 'gateway' else b'wrong package')
image = 'sha256:'+hashlib.sha256(service+revisions['web'].encode()).hexdigest()
(build/'running-image').write_text(image)
render = runpy.run_path(str(trees['web']/'view.py'))['render']
cases = [{'name': 'items-'+str(i), 'passed': render({'items':list(range(i))}) == list(range(i)),
          'facts': {'AC1-outcome': i}} for i in range(26)]
if mode == 'sha':
    revisions['gateway'] = revisions['api-tests']
report.write_text(json.dumps({'environment':'isolated-fixture','revisions':revisions,'contract':expected['contract'],
    'packages':{'contract':{'producer_sha':revisions['api'],'version':'1.0','digest':identity,
      'consumers':{n:{'sha':revisions[n],'version':'1.0','digest':identity} for n in ['gateway','api-tests']}}},
    'images':{'web':{'sha':revisions['web'],'built':image,'running':image}},
    'scenarios':cases}))
"""


class JointTests(unittest.TestCase):
    def test_four_candidates_two_dependencies_and_exact_package_bindings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            cfg = json.loads((root / "profile.json").read_text())
            scripts = json.loads((root / "scripts.json").read_text())
            auth = root / "auth.git"
            git(root, "clone", "--bare", root / "api", auth)
            with tempfile.TemporaryDirectory() as directory:
                seed = Path(directory)
                git(root, "clone", auth, seed)
                (seed / "key.txt").write_text("seed-01")
                git(seed, "add", "key.txt")
                git(seed, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "other branch")
                git(seed, "push", auth, "HEAD:refs/heads/other")
            cfg["repos"]["auth"] = dict(cfg["repos"]["api"], remote=str(auth))
            cfg["read_only"] = {n: dict(cfg["repos"]["api"]) for n in ("gateway", "stack")}
            for role in (root / "roles").glob("*.toml"):
                with role.open("a") as out:
                    out.write('\nauth = []\ngateway = []\nstack = []\n')
            scripts["auth"] = {"executor": [
                {"verdict":"complete", "edits":[*scripts["api"]["executor"][0]["edits"],
                 {"path":"key.txt", "content":"seed-01"}], "evidence":["initial key"]},
                {"verdict":"complete", "edits":[{"path":"key.txt","content":"seed-02"}], "evidence":["unique key"]}]}
            marker = root / "mode"
            marker.write_text("feed")
            verifier = root / "joint.py"
            verifier.write_text(VERIFIER)
            cfg["integration"] = {"cwd":"api-tests","argv":[sys.executable,str(verifier),str(marker)],"evidence":{
                "environment":"isolated-fixture", "scenarios":["items-"+str(i) for i in range(26)],
                "packages":{"contract":{"producer":"api","built":"built","consumers":{"api-tests":"api-tests","gateway":"gateway"}}},
                "images":{"web":"running-image"}, "unique_keys":[{"repo":"auth","path":"key.txt","pattern":r"seed-\d+"}]}}
            (root / "profile.json").write_text(json.dumps(cfg))
            (root / "scripts.json").write_text(json.dumps(scripts))
            story = json.loads((root / "prepared/DEMO-1.json").read_text())
            assignments = json.loads((root / "assignments.json").read_text())
            assignments.append(dict(assignments[0], repo="auth"))
            c = build(root)
            state = c.start("DEMO-1", assignments, product=True, run="joint", prepared=story)
            self.assertEqual(state["reason"], "integration_environment", state.get("detail"))
            self.assertEqual(state["joint_history"][0]["failure"]["repo"], "auth")
            initial = {n: c.status(child)["sha"] for n, child in state["children"].items()}
            for mode, reason in (
                ("file", "environment"), ("platform", "environment"), ("sha", "evidence"),
                ("package", "evidence"), ("missing-case", "evidence"),
            ):
                marker.write_text(mode)
                state = c.resume("joint")
                self.assertEqual(state["reason"], "integration_"+reason)
                self.assertFalse(state["publications"])
                self.assertEqual(state["checked"]["revisions"], initial)
            self.assertEqual(state["checked"]["failure"]["diagnostic"], "Required scenario report is missing.")
            marker.write_text("pass")
            state = c.resume("joint")
            self.assertEqual(state["status"], "done", state.get("detail"))
            check = state["checked"]
            self.assertEqual(set(check["inputs"]["revisions"]), set(initial) | {"stack", "gateway"})
            self.assertEqual(len(check["evidence"]["scenarios"]), 26)
            for name, child in state["children"].items():
                self.assertEqual(len(c.status(child)["gate_history"]), 2 if name == "auth" else 1)
