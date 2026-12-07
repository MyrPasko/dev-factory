import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from devfactory.adapters import git
from devfactory.cli import build
from devfactory.fixture import make_fixture
from devfactory.snapshot import bare_path, capture


class SnapshotTests(unittest.TestCase):
    def test_reads_legacy_pins_without_refetching(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            legacy = root / "old.git"
            git(root, "init", "--bare", legacy)
            sha = git(root / "web.git", "rev-parse", "refs/heads/main")
            git(legacy, "fetch", "--atomic", "--no-tags", root / "web.git",
                "+refs/heads/*:refs/devfactory/start/heads/*")
            self.assertEqual(capture(legacy, {"base": "main", "source": "missing"}),
                             {"base": "main", "sha": sha, "refs": {"refs/heads/main": sha}})

    def test_incomplete_legacy_snapshot_recovery_never_reuses_its_old_fetch_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            driver = build(root)
            run, repo = "legacy", "web"
            legacy = bare_path(driver.store.root, run, repo)
            legacy.mkdir(parents=True)
            git(legacy, "init", "--bare")
            config = driver.profile["repos"][repo]
            pinned = capture(legacy, config)
            recovered = bare_path(driver.store.root, run, repo)
            self.assertNotEqual(recovered, legacy)
            self.assertEqual(git(recovered, "cat-file", "-t", pinned["sha"]), "commit")
            self.assertEqual(git(legacy, "for-each-ref"), "")
            git(legacy, "fetch", "--no-tags", config["remote"],
                "+refs/heads/main:refs/devfactory/start/heads/main")
            self.assertEqual(capture(legacy, config), pinned)
            self.assertEqual(driver._repo({"parent": None, "id": run, "repo": repo}).path, recovered)

    def test_moving_ref_during_capture_cannot_be_promoted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            upstream, snapshot = root / "web.git", root / "snapshot.git"
            base = git(upstream, "rev-parse", "refs/heads/main")
            tree = git(upstream, "rev-parse", f"{base}^{{tree}}")
            moved = git(upstream, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "-c", "commit.gpgSign=false", "commit-tree", tree, "-p", base, "-m", "Moved branch")

            def change_after_advertisement(path, *args, **kwargs):
                if args[0] == "fetch":
                    git(upstream, "update-ref", "refs/heads/main", moved, base)
                return git(path, *args, **kwargs)

            config = {"base": "main", "source": upstream}
            with patch("devfactory.snapshot.git", side_effect=change_after_advertisement):
                with self.assertRaisesRegex(ValueError, "upstream references changed"):
                    capture(snapshot, config)
            self.assertFalse(snapshot.exists())
            self.assertEqual(capture(snapshot, config)["sha"], moved)

    def test_abandoned_fetch_can_write_only_to_its_old_staging_repository(self):
        script = """
import sys, time
from pathlib import Path
from devfactory import snapshot

def halt_before_fetch(stage, remote, purpose):
    Path(sys.argv[3]).write_text(str(stage))
    time.sleep(60)

snapshot.fetch_refs = halt_before_fetch
snapshot.capture(sys.argv[1], {"base": "main", "source": sys.argv[2]})
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            target, remote, location = root / "snapshot.git", root / "web.git", root / "staging"
            owner = subprocess.Popen([sys.executable, "-c", script, str(target), str(remote), str(location)])
            try:
                limit = time.monotonic() + 10
                while (not location.exists() or not location.stat().st_size) and time.monotonic() < limit:
                    time.sleep(0.01)
                orphan = Path(location.read_text())
                self.assertFalse(target.exists())
            finally:
                owner.kill()
                owner.wait()
            config = {"base": "main", "source": remote}
            pinned = capture(target, config)
            git(orphan, "fetch", "--no-tags", remote, "+refs/heads/main:refs/heads/abandoned")
            self.assertEqual(capture(target, config), pinned)
            self.assertEqual(git(target, "for-each-ref", "refs/heads/abandoned"), "")

    def test_resume_keeps_authoritative_heads_and_uniqueness_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            cfg = json.loads((root/"profile.json").read_text())
            cfg["read_only"] = {"gateway": dict(cfg["repos"]["api"])}
            (root/"profile.json").write_text(json.dumps(cfg))
            assignments = json.loads((root/"assignments.json").read_text())
            driver = build(root)
            with patch.object(driver.worker, "run", return_value={"verdict":"needs_human","reason":"stop here"}):
                initial = driver.start("DEMO-1", assignments, product=True, run="frozen-base")
            snapshot = initial["manifest"]
            web = root/"web"
            baseline = snapshot["members"]["web"]["sha"]
            git(web, "switch", "-c", "unrelated")
            (web/"different").write_text("external work")
            git(web, "add", "different")
            git(web, "-c", "user.name=Fixture", "-c", "user.email=f@example.invalid",
                "-c","commit.gpgSign=false","commit","-qm","external movement")
            git(web,"push",str(root/"web.git"),"HEAD:main","HEAD:refs/heads/key-check")
            restarted = build(root)
            result = restarted.resume("frozen-base")
            self.assertEqual(result["status"],"done")
            self.assertEqual(result["manifest"],snapshot)
            self.assertEqual(restarted.status(result["children"]["web"])["base"],baseline)
            self.assertNotIn("refs/heads/key-check",snapshot["members"]["web"]["refs"])
            self.assertEqual(snapshot["members"]["gateway"]["access"],"read")
            self.assertEqual(git(web,"branch","--show-current"),"unrelated")
            records = [c for c in restarted.store.calls("frozen-base") if c["name"]=="snapshot"]
            self.assertEqual(len(records),4)
            self.assertNotEqual(git(root/"web.git","rev-parse","main"), baseline)
