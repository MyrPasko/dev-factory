import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from devfactory.adapters import git
from devfactory.cli import build
from devfactory.fixture import make_fixture


GH = """
import json, subprocess, sys
from pathlib import Path
root=Path(__file__).resolve().parent
if sys.argv[1]=='api':
    print(json.dumps({'permissions':{'push':True}}))
    sys.exit()
slug=sys.argv[sys.argv.index('--repo')+1]
repo=slug.split('/')[1]
record=root/('pr-'+repo)
branch=sys.argv[sys.argv.index('--head')+1]
base=sys.argv[sys.argv.index('--base')+1]
if sys.argv[2]=='create':
    with record.open('x') as f:
        f.write(json.dumps({'head':branch,'base':base}))
else:
    rows=[]
    if record.exists():
        data=json.loads(record.read_text())
        tip=subprocess.check_output(['git','-C',str(root/(repo+'.git')),'rev-parse','refs/heads/'+branch],text=True).strip()
        rows=[dict(state='OPEN',isDraft=False,isCrossRepository=False,headRefOid=tip,headRefName=data['head'],
                   baseRefName=data['base'],url='https://example.invalid/'+slug+'/pull/1',statusCheckRollup=['PENDING'])]
    print(json.dumps(rows))
"""

ARTIFACT = """
import hashlib, json, os, sys
from pathlib import Path
root=Path(__file__).resolve().parent
version=(root/'registry').read_text()
raw=('synthetic package '+version).encode()
identity=dict(version=version,digest=hashlib.sha256(raw).hexdigest())
if sys.argv[1]=='observe':
    print(json.dumps({repo:{'packages':{'sdk':identity}} for repo in ['api','web']}))
else:
    import runpy
    trees=json.loads(os.environ['DEV_FACTORY_TREES'])
    runpy.run_path(str(Path(trees['api-tests'])/'suite.py'),run_name='__main__')
    input=json.loads(Path(os.environ['DEV_FACTORY_INPUT']).read_text())
    path=Path(os.environ['DEV_FACTORY_REPORT'])
    receipt=json.loads(path.read_text())
    output=Path(os.environ['DEV_FACTORY_ARTIFACTS'])
    (output/'archive').write_bytes(raw)
    (output/'client-archive').write_bytes(raw)
    receipt['packages']={'sdk':{**identity,'producer_sha':input['revisions']['api'],
        'consumers':{'web':{**identity,'sha':input['revisions']['web']}}}}
    path.write_text(json.dumps(receipt))
"""

CRASH = """
import json, os, sys
from pathlib import Path
from devfactory.cli import build
root=Path(sys.argv[1])
c=build(root)
publish=c.delivery.publish
def fault(*args):
    receipt=publish(*args)
    if len(list(root.glob('pr-*')))==2:
        os._exit(83)
    return receipt
c.delivery.publish=fault
profile=json.loads((root/'profile.json').read_text())
assignments=[dict(repo=n,criteria=['AC1'],task='Implement and verify') for n in profile['repos']]
c.start('DEMO-1',assignments,product=True,run='delivery',
        prepared=json.loads((root/'prepared/DEMO-1.json').read_text()))
"""


def hosted_fixture(directory):
    root = make_fixture(directory)
    cfg = json.loads((root / "profile.json").read_text())
    scripts = json.loads((root / "scripts.json").read_text())
    auth = root / "auth.git"
    git(root, "clone", "--bare", root / "api", auth)
    cfg["repos"]["auth"] = dict(cfg["repos"]["api"], remote=str(auth))
    for role in (root / "roles").glob("*.toml"):
        with role.open("a") as out:
            out.write("\nauth = []\n")
    scripts["auth"] = {"executor":[
        {"verdict":"complete", "edits":[*scripts["api"]["executor"][0]["edits"],{"path":"key","content":"key-85"}],
         "evidence":["key"]},
        {"verdict":"complete","edits":[{"path":"key","content":"key-86"}],"evidence":["new unique key"]}]}
    (root / "scripts.json").write_text(json.dumps(scripts))
    gh = root / "gh"
    gh.write_text("#!" + sys.executable + "\n" + GH)
    gh.chmod(0o700)
    probe = root / "artifacts.py"
    probe.write_text(ARTIFACT)
    (root / "registry").write_text("1")
    cfg["integration"]["argv"] = [sys.executable,str(probe),"verify"]
    cfg["integration"]["evidence"].update(
        packages={"sdk":{"producer":"api","built":"archive","consumers":{"web":"client-archive"}}},
        unique_keys=[{"repo":"auth","path":"key","pattern":r"key-\d+"}])
    cfg["delivery"] = {"kind":"github","observe_inputs":[sys.executable,str(probe),"observe"],
        "targets":{n:{"repository":"example/"+n,"base":"main","git_remote":r["remote"],"gh":str(gh),
                        "pr_permission_probe":[sys.executable,"-c","print('allowed')"]} for n,r in cfg["repos"].items()}}
    (root / "profile.json").write_text(json.dumps(cfg))
    return root


def advance(root, name, branch, files=None):
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / "checkout"
        git(root, "clone", "--branch", branch, root/(name+".git"), tree)
        for path, data in (files or {}).items():
            (tree/path).write_text(data)
            git(tree,"add",path)
        git(tree,"-c","user.name=Fixture","-c","user.email=fixture@example.invalid",
            "commit","--allow-empty","-qm","New delivery inputs")
        git(tree,"push","origin","HEAD:refs/heads/"+branch)
        return git(tree,"rev-parse","HEAD")


class DeliveryTests(unittest.TestCase):
    def test_four_prs_recover_then_reconcile_heads_keys_and_packages(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = hosted_fixture(tmp)
            auth = root / "auth.git"
            base = git(auth, "rev-parse", "refs/heads/main")
            tree = git(auth, "rev-parse", f"{base}^{{tree}}")
            other = git(auth, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "-c", "commit.gpgSign=false", "commit-tree", tree, "-p", base, "-m", "Case-only refs")
            git(auth, "update-ref", "refs/heads/Key-Check", base)
            git(auth, "update-ref", "refs/tags/Release", base)
            # Packing the first spellings makes this fixture valid even on a
            # case-insensitive volume with Git's default files backend.
            git(auth, "pack-refs", "--all")
            git(auth, "update-ref", "refs/heads/key-check", other)
            git(auth, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "tag.gpgSign=false", "tag", "-a", "release", other, "-m", "Synthetic release")
            case_refs = {"refs/heads/Key-Check": base, "refs/heads/key-check": other, "refs/tags/Release": base,
                         "refs/tags/release": git(auth, "rev-parse", "refs/tags/release")}
            crash = subprocess.run([sys.executable,"-c",CRASH,tmp],check=False)
            self.assertEqual(crash.returncode,83)
            c = build(root)
            self.assertEqual(len(list(root.glob("pr-*"))),2)
            self.assertEqual(len(c.status("delivery")["publications"]),1)
            done = c.resume("delivery")
            self.assertEqual(done["status"],"done",done.get("detail"))
            self.assertEqual(done["release_status"],"verified")
            initial_refs = done["manifest"]["members"]["auth"]["refs"]
            live_refs = done["release_refs"]["auth"]
            self.assertEqual({name: initial_refs[name] for name in case_refs}, case_refs)
            self.assertEqual({name: live_refs[name] for name in case_refs}, case_refs)
            self.assertEqual(len(done["publications"]),4)
            original = done["local_delivery"]["revisions"]
            for repo, result in done["publications"].items():
                self.assertEqual((result["sha"],result["base"],result["state"],result["draft"]),
                                 (original[repo],"main","open",False))
                self.assertEqual(result["ci"],["PENDING"])
            changed = advance(root,"web","feature/DEMO-1")
            advance(root,"auth","main",{"key":"key-85"})
            (root/"registry").write_text("2")
            run = subprocess.run([sys.executable,"-m","devfactory.cli",tmp,"reconcile","delivery"],
                                 capture_output=True,text=True)
            self.assertEqual(run.returncode,0,run.stdout+run.stderr)
            final = c.status("delivery")
            self.assertEqual(final["release_status"],"verified")
            self.assertEqual(final["local_delivery"]["revisions"], original)
            self.assertNotEqual(final["sessions"]["reviewer"]["id"], done["sessions"]["reviewer"]["id"])
            self.assertEqual(final["checked"]["revisions"]["web"],changed)
            self.assertEqual(final["checked"]["evidence"]["packages"]["sdk"]["version"],"2")
            self.assertEqual(len(c.status(final["children"]["api-tests"])["gate_history"]),1)
            auth = c.status(final["children"]["auth"])
            self.assertEqual(git(c._repo(auth).path,"show",auth["sha"]+":key"),"key-86")
            self.assertEqual(set(final["checked"]["revisions"].values()),{r["sha"] for r in final["publications"].values()})
            self.assertEqual(len(list(root.glob("pr-*"))),4)

    def test_autonomous_cli_publishes_only_the_authorized_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = hosted_fixture(tmp)
            cli = [sys.executable, "-m", "devfactory.cli", tmp]
            subprocess.run([*cli, "start", "DEMO-1", "--repo", "web", "--id", "single"], check=True, capture_output=True)
            result = subprocess.run([*cli, "wait", "single"], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            status = json.loads(result.stdout)
            self.assertEqual(status["release_status"], "verified")
            self.assertEqual(list(status["publications"]), ["web"])
            self.assertEqual(status["publications"]["web"]["sha"], status["checked"]["sha"])
            self.assertEqual(len(list(root.glob("pr-*"))), 1)
