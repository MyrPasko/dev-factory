import json
from contextlib import nullcontext
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from devfactory.cli import build
from devfactory.fixture import make_fixture
from devfactory.preflight import auth_reason, check, checksum, install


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


    def test_dedicated_engine_failure_defers_image_probe_and_safe_diagnostics_distinguish_missing_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine = {"context": "isolated", "engine_id": "dedicated", "integration_only": True}
            inspect = ["docker", "--context", "isolated", "image", "inspect", "synthetic-image"]
            config = {"docker": engine, "probes": [{"id": "tool_image", "at_integration": True, "argv": inspect}]}
            controller = SimpleNamespace(profile={"preflight": config}, store=SimpleNamespace(root=root / "state"),
                                         _operation=lambda *args: nullcontext({}))
            state = {"kind": "product", "assignments": []}
            for stderr, reason in [
                ("permission denied: private-socket-details", "docker_access_denied"),
                ("context isolated: context not found", "docker_context_missing"),
                ("connect /test/docker.sock: No such file or directory", "docker_socket_missing"),
                ("connection refused", "docker_engine_unreachable"),
            ]:
                with self.subTest(reason=reason):
                    denied = subprocess.CompletedProcess([], 1, "", stderr)
                    with patch("devfactory.preflight.probe", return_value=denied) as probe:
                        report = check(controller, state, integration=True)
                    self.assertEqual([(p["status"], p["reason"]) for p in report],
                                     [("failed", reason), ("deferred", "docker_engine_prerequisite_failed")])
                    self.assertEqual(probe.call_count, 1)
                    self.assertNotIn(stderr, json.dumps(report))
            connected = subprocess.CompletedProcess([], 0, "dedicated\n", "")
            absent = subprocess.CompletedProcess([], 1, "", "Error: No such image: synthetic-image")
            with patch("devfactory.preflight.probe", side_effect=[connected, absent]) as probe:
                report = check(controller, state, integration=True, only={"tool_image"})
            self.assertEqual([(p["status"], p["reason"]) for p in report],
                             [("passed", None), ("failed", "docker_image_missing")])
            self.assertEqual(probe.call_args.args[0], inspect)

    def test_wrapped_docker_diagnostic_can_name_a_controlled_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = {"probes": [{"id": "shared_probe", "diagnostic": "docker_image", "argv": ["synthetic-probe"]}]}
            controller = SimpleNamespace(profile={"preflight": config}, store=SimpleNamespace(root=Path(tmp) / "state"),
                                         _operation=lambda *args: nullcontext({}))
            state = {"kind": "product", "assignments": []}
            result = subprocess.CompletedProcess([], 2, "", "DEVFACTORY_PROBE_REASON=docker_access_denied\nprivate")
            with patch("devfactory.preflight.probe", return_value=result):
                report = check(controller, state)
            self.assertEqual(report, [{"check": "shared_probe", "passed": False, "reason": "docker_access_denied",
                                       "status": "failed"}])
