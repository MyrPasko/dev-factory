import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devfactory.cli import build
from devfactory.fixture import make_fixture
from devfactory.preflight import auth_reason, checksum, install


class PreflightTests(unittest.TestCase):
    def test_clean_install_and_retry_without_spending_worker_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(Path(tmp)/"original")
            files = ["profile.json","scripts.json","issues.json","assignments.json","prepared/DEMO-1.json",
                     *[p.relative_to(root).as_posix() for p in (root/"roles").glob("*.toml")]]
            verifier = root/"verify.py"
            verifier.write_text("print('verified')\n")
            files.append("verify.py")
            profile = json.loads((root/"profile.json").read_text())
            profile["preflight"] = {"assets":{"verifier":{"path":"verify.py","sha256":checksum(verifier)}},
                                    "probes":[{"id":"package_feed","argv":[sys.executable,"-c","print('ok')"],"equals":"ok"}]}
            (root/"profile.json").write_text(json.dumps(profile))
            (root/"profile-manifest.json").write_text(json.dumps({"files":{f:checksum(root/f) for f in files}}))
            dest = Path(tmp)/"installed"
            install(root,dest)
            (dest/"verify.py").unlink()
            controller = build(dest)
            assn = json.loads((dest/"assignments.json").read_text())[:1]
            state = controller.start("DEMO-1",assn,run="install")
            self.assertEqual(state["reason"],"preflight_failed")
            self.assertEqual(state["detail"][0]["reason"],"verifier_missing")
            self.assertFalse(any(c["kind"]=="worker" for c in controller.store.calls("install")))
            (dest/"verify.py").write_bytes(verifier.read_bytes())
            self.assertEqual(controller.resume("install")["status"],"done")

    def test_probe_categories_and_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=make_fixture(tmp)
            f=root/"profile.json"
            cfg=json.loads(f.read_text())
            fake=root/"docker-double"
            fake.write_text("#!/bin/sh\necho shared\n")
            fake.chmod(0o700)
            cfg["preflight"]={"docker":{"executable":str(fake),"context":"isolated","engine_id":"dedicated"},
                              "probes":[{"id":n,"argv":[sys.executable,"-c","print('wrong')"],"equals":"ok"}
                                        for n in ("feed","platform")]}
            gh=root/"gh-double"
            gh.write_text("#!/bin/sh\necho '{\"permissions\":{\"push\":true}}'\n")
            gh.chmod(0o700)
            cfg["delivery"]={"targets":{"web":{"repository":"fixture/web","git_remote":str(root/"web.git"),
                                "gh":str(gh),"pr_permission_probe":[sys.executable,"-c","print('denied')"]}}}
            f.write_text(json.dumps(cfg))
            ctrl=build(root)
            state=ctrl.start("DEMO-1",json.loads((root/"assignments.json").read_text())[:1])
            self.assertEqual({r["reason"] for r in state["detail"]},
                             {"docker_engine_mismatch","feed_failed","platform_failed","github_pr_permission_unavailable"})
            for raw,reason in [('{"loggedIn":false}',"claude_signed_out"),("broken","claude_status_unreadable")]:
                with patch("devfactory.preflight.probe",return_value=subprocess.CompletedProcess([],1,raw,"")):
                    self.assertEqual(auth_reason("claude",root),reason)
