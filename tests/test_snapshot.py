import json
import tempfile
import unittest
from unittest.mock import patch

from devfactory.adapters import git
from devfactory.cli import build
from devfactory.fixture import make_fixture


class SnapshotTests(unittest.TestCase):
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
