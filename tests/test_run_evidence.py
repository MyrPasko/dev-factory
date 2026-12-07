import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from devfactory.cli import build
from devfactory.fixture import make_fixture
from devfactory.prepared import PreparedStory, authorized_assignments
from devfactory.snapshot import capture
from devfactory.store import Store


def cli(profile, *args, check=True):
    return subprocess.run(
        [sys.executable, "-m", "devfactory.cli", str(profile), *args],
        check=check, text=True, capture_output=True,
    )


class RunEvidenceTests(unittest.TestCase):
    def test_same_run_id_in_two_profiles_keeps_calls_events_and_saved_files_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = make_fixture(Path(tmp) / "first")
            second = make_fixture(Path(tmp) / "second")
            for profile, key in ((first, "DEMO-1"), (second, "DEMO-2")):
                source = json.loads((profile / "prepared" / "DEMO-1.json").read_text())
                source.update(key=key, description=f"private-source-canary-{key}")
                (profile / "prepared" / (key + ".json")).write_text(json.dumps(source))
            run = "audit_1"
            cli(first, "start", "DEMO-1", "--product", "--foreground", "--id", run)
            path1 = Path(cli(first, "evidence", run, "--save").stdout.strip())
            data1 = path1.read_bytes()
            saved1 = json.loads(data1)
            members = {run, *(run + "~repo~" + n for n in ("web", "api", "api-tests"))}
            self.assertEqual({s["id"] for s in saved1["attempts"]}, members)
            self.assertEqual({s["key"] for s in saved1["attempts"]}, {"DEMO-1"})
            self.assertEqual({row["run"] for row in saved1["calls"]}, {run})
            self.assertEqual({row["attempt"] for row in saved1["calls"]}, members)
            self.assertEqual({e["run"] for e in saved1["events"]}, members)
            self.assertNotIn(b"private-source-canary", data1)
            self.assertEqual(path1, first / "state" / "logs" / run / "evidence.json")
            self.assertEqual(path1.stat().st_mode & 0o777, 0o600)
            # SQL LIKE would mistake "_" for a wildcard. Starts-with would match the second root.
            driver = build(first)
            for similar in ("auditX1", "audit_10"):
                state = dict(driver.status(run), id=similar)
                driver.store.save(state)
                driver.store.event(state, "foreign", "foreign")
                with driver._operation(state, "test", "foreign", "unrelated run"):
                    pass
            self.assertEqual(json.loads(cli(first, "evidence", run).stdout), saved1)

            # A real pause and a retry append to the second root's history, even with the same run ID.
            driver2 = build(second)
            source = json.loads((second / "prepared" / "DEMO-2.json").read_text())
            with patch.object(driver2.worker, "run", side_effect=subprocess.TimeoutExpired("synthetic", 1)):
                initial = driver2.start("DEMO-2", authorized_assignments(source, ["web"]),
                                        run=run, prepared=source)
            self.assertEqual(initial["status"], "paused")
            path2 = Path(cli(second, "evidence", run, "--save").stdout.strip())
            earlier = json.loads(path2.read_bytes())
            cli(second, "resume", run)
            self.assertEqual(json.loads(cli(second, "wait", run).stdout)["status"], "done")
            self.assertEqual(Path(cli(second, "evidence", run, "--save").stdout.strip()), path2)
            saved2 = json.loads(path2.read_bytes())
            self.assertLess(len(earlier["calls"]), len(saved2["calls"]))
            self.assertEqual([c["id"] for c in earlier["calls"]], [c["id"] for c in saved2["calls"][:len(earlier["calls"])]])
            self.assertEqual({s["key"] for s in saved2["attempts"]}, {"DEMO-2"})
            self.assertEqual({c["attempt"] for c in saved2["calls"]}, {run})
            self.assertEqual({e["run"] for e in saved2["events"]}, {run})
            self.assertEqual(path1.read_bytes(), data1)
            self.assertNotEqual(path1, path2)

    def test_scope_continuation_links_its_product_and_repository_history_to_the_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            run = "single_1"
            product_id = run + "~product"
            scripts = root / "scripts.json"
            initial = scripts.read_text()
            scripted = json.loads(initial)
            scripted["web"]["planner"] = [dict(verdict="external", repository="api",
                                                remaining="Service work.", evidence="Source.")]
            scripts.write_text(json.dumps(scripted))
            first = cli(root, "start", "DEMO-1", "--repo", "web", "--id", run, "--foreground", check=False)
            self.assertEqual(first.returncode, 2, first.stderr)
            paused = json.loads(first.stdout)
            self.assertEqual(paused["reason"], "scope_decision")
            before = json.loads(cli(root, "evidence", run).stdout)
            scripts.write_text(initial)
            driver = build(root)
            self.addCleanup(driver.store.close_thread)
            source = driver.status(run)
            assignments = authorized_assignments(source["issue"], driver.profile["repos"])
            drive = driver._drive

            def observe_owners(state):
                self.assertTrue(driver.store.active(run))
                self.assertTrue(driver.store.active(product_id))
                return drive(state)

            with patch.object(driver, "_drive", side_effect=observe_owners):
                product = driver.continue_product(run, assignments)
            self.assertEqual((product["id"], product["status"], product["continued_from"]), (product_id, "done", run))
            self.assertEqual(driver.status(run)["continuation"], product_id)

            # A separate, similarly named product also has rows in the same database.
            other = dict(product, id=run + "0~product", continued_from=run + "0")
            driver.store.save(other)
            driver.store.event(other, "foreign", "done")
            with driver._operation(other, "test", "foreign", "unrelated continuation"):
                pass
            path = Path(cli(root, "evidence", run, "--save").stdout.strip())
            materials = json.loads(path.read_bytes())
            child = set(product["children"].values())
            all_members = {run, product_id, *child}
            self.assertEqual({s["id"] for s in materials["attempts"]}, all_members)
            self.assertEqual({c["attempt"] for c in materials["calls"]}, all_members)
            self.assertEqual({e["run"] for e in materials["events"]}, all_members)
            self.assertEqual({c["run"] for c in materials["calls"]}, {run, product_id})
            last = before["calls"][-1]["id"]
            self.assertEqual(json.loads(cli(root, "journal", run, "--after", str(last)).stdout),
                             [c for c in materials["calls"] if c["id"] > last])
            events = [json.loads(line) for line in cli(root, "attach", run).stdout.splitlines()]
            self.assertEqual([e["cursor"] for e in events if "cursor" in e], [e["cursor"] for e in materials["events"]])

            part_path = Path(cli(root, "evidence", product_id, "--save").stdout.strip())
            part = json.loads(part_path.read_bytes())
            self.assertNotEqual(part_path, path)
            self.assertEqual({s["id"] for s in part["attempts"]}, {product_id, *child})
            self.assertEqual({c["run"] for c in part["calls"]}, {product_id})
            self.assertEqual(json.loads(cli(root, "continue-product", run).stdout)["id"], product_id)
            self.assertEqual(json.loads(cli(root, "evidence", run).stdout), materials)
            changed = [{**a, "task":"different authorized work"} for a in assignments]
            with self.assertRaisesRegex(ValueError, "other assignments"):
                driver.continue_product(run, changed)

            # Earlier post-planning checkpoints carried the frozen handoff without IDs or the original scope hash.
            old = driver.status(run)
            old.pop("continuation")
            old.pop("continuation_scope")
            product.pop("continued_from")
            driver.store.save(old)
            driver.store.save(product)
            self.assertEqual(driver.store.evidence(run)["calls"], materials["calls"])
            self.assertEqual(json.loads(cli(root, "continue-product", run).stdout)["id"], product_id)
            with self.assertRaisesRegex(ValueError, "other assignments"):
                driver.continue_product(run, changed)

            # A linked product can fail before it writes its first checkpoint.
            interrupted = "single_lost"
            driver.store.save(dict(old, id=interrupted))
            with patch("devfactory.snapshot.capture", side_effect=OSError("interrupted fetch")):
                with self.assertRaises(OSError):
                    driver.continue_product(interrupted, assignments)
            failed = driver.store.evidence(interrupted)
            self.assertEqual([s["id"] for s in failed["attempts"]], [interrupted])
            self.assertTrue(any(c["run"] == interrupted + "~product" and c["outcome"] == "OSError"
                                for c in failed["calls"]))

    def test_preparation_failure_exports_calls_and_recovers_under_the_same_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            controller = build(root)
            self.addCleanup(controller.store.close_thread)
            issue = json.loads((root / "prepared" / "DEMO-1.json").read_text())
            assignments = authorized_assignments(issue, controller.profile["repos"])
            names = [entry["repo"] for entry in assignments]

            def fail_second(directory, config):
                if directory.name == names[1]:
                    raise OSError("private fixture error")
                return capture(directory, config)

            with controller.store.exclusive("lost"), patch("devfactory.snapshot.capture", side_effect=fail_second):
                with self.assertRaises(OSError):
                    controller.prepare("lost", "DEMO-1", assignments, product=True, prepared=issue)
            self.assertIsNone(controller.store.load("lost"))
            evidence = json.loads(cli(root, "evidence", "lost").stdout)
            self.assertFalse(evidence["attempts"])
            self.assertEqual(evidence["schema"], 2)
            self.assertEqual(evidence["summary"]["status"], "preparation_failed")
            self.assertEqual(evidence["summary"]["repository"], names[1])
            first = evidence["preparations"]["lost"]["members"][names[0]]["sha"]
            self.assertTrue(any(c["name"] == "snapshot" and c["outcome"] == "OSError" for c in evidence["calls"]))
            self.assertNotIn("private fixture error", json.dumps(evidence))
            self.assertTrue(Path(cli(root, "evidence", "lost", "--save").stdout.strip()).is_file())
            self.assertEqual(cli(root, "wait", "lost", check=False).returncode, 1)

            with patch("devfactory.snapshot.capture", wraps=capture) as retry:
                final = controller.start("DEMO-1", assignments, product=True, run="lost", prepared=issue)
            self.assertEqual([call.args[0].name for call in retry.call_args_list], names[1:])
            self.assertEqual(final["status"], "done")
            self.assertEqual(final["initial_git"][names[0]], first)
            after = json.loads(cli(root, "evidence", "lost").stdout)
            self.assertEqual(after["calls"][:len(evidence["calls"])], evidence["calls"])
            self.assertEqual(after["preparations"]["lost"]["status"], "complete")
            self.assertEqual(after["summary"]["status"], "done")

    def test_legacy_journal_only_attempt_has_status_and_checks_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            controller = build(root)
            self.addCleanup(controller.store.close_thread)
            issue = json.loads((root / "prepared" / "DEMO-1.json").read_text())
            assignment = authorized_assignments(issue, ["web"])
            legacy = "legacy"
            git = controller.store.root / "git" / legacy / "web"
            pinned = capture(git, controller.profile["repos"]["web"])
            with controller._operation({"id": legacy, "repo": "web"}, "git", "snapshot", "pin fixture") as call:
                call["sha"] = pinned["sha"]
            status = json.loads(cli(root, "status", legacy).stdout)
            self.assertEqual((status["status"], status["reason"]), ("interrupted", "legacy_preparation_incomplete"))
            self.assertFalse(controller.store.evidence(legacy)["attempts"])
            with self.assertRaisesRegex(ValueError, "lacks launch provenance"):
                controller.start("DEMO-1", assignment, run=legacy, prepared=issue)
            fingerprint = PreparedStory.model_validate(issue).snapshot("DEMO-1")["fingerprint"]
            (root / "launch.json").write_text(json.dumps({"issue": "DEMO-1", "run": legacy, "fingerprint": fingerprint}))
            recovered = controller.start("DEMO-1", assignment, run=legacy, prepared=issue)
            self.assertEqual((recovered["status"], recovered["base"]), ("done", pinned["sha"]))

    def test_export_reads_a_consistent_sqlite_snapshot_during_a_concurrent_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            writer = Store(tmp)
            writer.db.execute("PRAGMA journal_mode=WAL")
            state = {"id":"job", "status":"running", "turn":1, "version":"v1"}
            writer.save(state)
            reader = Store(tmp, read_only=True)
            original = reader._events
            def finish_while_reading(run, after=0):
                writer.save({**state, "status":"done"})
                writer.event(state, "release", "done")
                return original(run, after)
            with patch.object(reader, "_events", side_effect=finish_while_reading):
                before = reader.evidence("job")
            after = reader.evidence("job")
            self.assertEqual((before["attempts"][0]["status"], before["events"]), ("running", []))
            self.assertEqual((after["attempts"][0]["status"], after["events"][0]["step"]), ("done", "release"))
            reader.close_thread()
            writer.close_thread()

    def test_missing_or_legacy_sources_are_read_without_creating_or_migrating_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            self.assertNotEqual(cli(profile, "evidence", "typo", "--save", check=False).returncode, 0)
            self.assertFalse((profile / "state").exists())
            db = profile / "state" / "runs.sqlite"
            db.parent.mkdir()
            with sqlite3.connect(db) as legacy:
                legacy.execute("CREATE TABLE runs(id TEXT PRIMARY KEY, body TEXT)")
                legacy.execute("INSERT INTO runs VALUES(?,?)", ("job", json.dumps({"id":"job", "status":"done"})))
            before = hashlib.sha256(db.read_bytes()).digest()
            self.assertEqual(json.loads(cli(profile, "status", "job").stdout)["status"], "done")
            for args in (("journal", "job"), ("evidence", "job", "--save")):
                self.assertNotEqual(cli(profile, *args, check=False).returncode, 0)
            self.assertEqual(before, hashlib.sha256(db.read_bytes()).digest())
            self.assertFalse((profile / "state" / "logs").exists())
            self.assertEqual(list(db.parent.iterdir()), [db])

    def test_saving_refuses_a_log_directory_linked_to_another_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "state")
            store.save({"id":"job", "status":"paused"})
            original = root / "archived"
            original.mkdir()
            canary = original / "evidence.json"
            canary.write_text("old pilot")
            logs = store.root / "logs"
            logs.symlink_to(original, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "local to the run"):
                store.save_evidence("job")
            logs.unlink()
            logs.mkdir()
            (logs / "job").symlink_to(original, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "local to the run"):
                store.save_evidence("job")
            self.assertEqual(list(original.iterdir()), [canary])
            self.assertEqual(canary.read_text(), "old pilot")
            store.close_thread()
