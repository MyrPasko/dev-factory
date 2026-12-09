import json
import tempfile
import unittest
from unittest.mock import patch

from devfactory.adapters import GitCommandError, GitRepo, git, ref
from devfactory.cli import build
from devfactory.contracts import Changes
from devfactory.edits import InvalidBatch
from devfactory.fixture import make_fixture
from devfactory.smoke import _verify_worker_edit


class EditTests(unittest.TestCase):
    def test_move_nine_files_reject_entire_batch_then_reconcile_lost_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            seed = root / "web"
            (seed / "old").mkdir()
            helpers = {f"helper_{n}.py": f"value = {n}\n" for n in range(9)}
            for name, content in helpers.items():
                (seed / "old" / name).write_text(content)
            git(seed, "add", "old")
            git(seed, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                "commit", "-qm", "Original helpers")
            git(seed, "push", root / "web.git", "HEAD:main")
            base = git(seed, "rev-parse", "HEAD")
            changes = [{"path": "view.py", "content": "from shared.helper_0 import value\n"
                        "def render(payload):\n    return payload['items'][value:]\n"}]
            for name, content in helpers.items():
                changes.extend([{"path": "shared/" + name, "content": content},
                                {"op": "delete", "path": "old/" + name}])
            controller = build(root)
            original = controller.worker.run
            proposals = [changes + [{"op": "delete", "path": "old/*.py"}],
                         changes + [{"path": "check.py", "content": "__SEE_BELOW__"}], changes]
            def worker(role, request, cwd):
                if role == "executor":
                    if request.get("feedback", {}) and "check.py" in request.get("baseline_files", {}):
                        self.assertEqual(request["baseline_files"]["check.py"], (seed / "check.py").read_text())
                    return {"verdict": "complete", "edits": proposals.pop(0), "evidence": ["Move helpers"]}
                return original(role, request, cwd)
            controller.worker.run = worker
            assignment = json.loads((root / "assignments.json").read_text())[:1]
            story = json.loads((root / "prepared/DEMO-1.json").read_text())
            state = controller.start("DEMO-1", assignment, run="move", prepared=story)
            repo = controller._repo(state)
            for path in ("old/*.py", "check.py"):
                self.assertEqual((state["reason"], state["rejected_path"]), ("invalid_edit_batch", path))
                self.assertEqual(ref(repo.path, state["branch"]), base)
                self.assertEqual(git(repo.path, "ls-tree", "-r", base), git(seed, "ls-tree", "-r", "HEAD"))
                if path != "check.py":
                    state = controller.resume("move")
            apply = GitRepo.apply
            def interrupt(*args):
                apply(*args)
                raise KeyboardInterrupt()
            with patch.object(GitRepo, "apply", interrupt), self.assertRaises(KeyboardInterrupt):
                controller.resume("move")
            tip = ref(repo.path, state["branch"])
            self.assertNotEqual(base, tip)
            result = build(root).resume("move")
            self.assertEqual((result["status"], result["sha"]), ("done", tip))
            self.assertEqual(git(repo.path, "rev-list", "--count", base + ".." + tip), "1")
            with repo.checkout(tip) as tree:
                self.assertFalse((tree / "old").exists())
                self.assertEqual(sorted(p.name for p in (tree / "shared").iterdir()), sorted(helpers))
                self.assertIn("from shared.helper_0", (tree / "view.py").read_text())
            for invalid in ("", "__PATCH_REQUIRED__", "__UNCHANGED_PLACEHOLDER__", "devfactory:delete-tracked-file"):
                with self.subTest(invalid=invalid), self.assertRaises(InvalidBatch):
                    repo.apply(state["branch"], tip, [{"path": "view.py", "content": invalid}], "invalid")
            self.assertEqual(ref(repo.path, state["branch"]), tip)

    def test_updates_tracked_files_below_ignored_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            seed = root / "web"
            existing = "specs/browser.test.ts"
            new = "specs/new.test.ts"
            (seed / "specs").mkdir()
            (seed / existing).write_text("export const expected = 1;\n")
            (seed / ".gitignore").write_text("/specs/\n")
            git(seed, "add", ".gitignore")
            git(seed, "add", "--force", "--", existing)
            git(seed, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                "commit", "-qm", "Track approved browser scenario")
            repo = GitRepo(root / "probe.git", seed)
            base = repo.start("probe", git(seed, "rev-parse", "HEAD"))
            edit = {"path": existing, "content": "export const expected = 2;\n"}
            tip = repo.apply("probe", base, [edit], "update-browser-scenario")
            self.assertEqual(repo.baseline_text(tip, [existing]), {existing: edit["content"]})
            with self.assertRaises(GitCommandError):
                repo.apply("probe", tip, [
                    {"path": existing, "content": "export const expected = 3;\n"},
                    {"path": new, "content": "export const expected = 4;\n"},
                ], "add-ignored-scenario")
            self.assertEqual(ref(repo.path, "probe"), tip)

    def test_locale_keys_preserve_existing_members_and_reject_duplicates_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            seed = root / "web"
            locale = "public/locales/en-US.json"
            file = seed / locale
            file.parent.mkdir(parents=True)
            original = b'{\r\n  "beta": "keep \\u006d",\r\n  "gamma": "keep n"\r\n}\r\n'
            file.write_bytes(original)
            (seed / ".gitattributes").write_text(f"{locale} -text\n")
            git(seed, "add", locale, ".gitattributes")
            git(seed, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                "commit", "-qm", "add locale fixture")
            repo = GitRepo(root / "probe.git", seed)
            base = repo.start("probe", git(seed, "rev-parse", "HEAD"))
            locale_edit = {"op": "add_locale_keys", "path": locale, "entries": [
                {"key": "zulu", "value": "last"},
                {"key": "delta", "value": "between"},
                {"key": "alpha", "value": "first"},
            ]}
            # Delta sorts before gamma and the old escape and CRLF bytes are preserved.
            response = Changes.model_validate({"verdict": "complete", "edits": [locale_edit], "evidence": ["fixture"]})
            tip = repo.apply("probe", base, [response.edits[0].model_dump()], "localize")
            with repo.checkout(tip) as tree:
                self.assertEqual((tree / locale).read_bytes(), (
                    b'{\r\n  "alpha": "first",\r\n  "beta": "keep \\u006d",\r\n'
                    b'  "delta": "between",\r\n  "gamma": "keep n",\r\n  "zulu": "last"\r\n}\r\n'
                ))
            for invalid in (
                [{"key": "alpha", "value": "replacement"}],
                [{"key": "repeat", "value": "a"}, {"key": "repeat", "value": "b"}],
            ):
                with self.subTest(invalid=invalid), self.assertRaises(InvalidBatch):
                    repo.apply("probe", tip, [
                        {"path": "another.txt", "content": "would be a new file"},
                        {**locale_edit, "entries": invalid},
                    ], "invalid-locale")
                self.assertEqual(ref(repo.path, "probe"), tip)

    def test_smoke_applies_a_typed_write_and_rejects_other_edits_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_fixture(tmp)
            repo = GitRepo(root / "probe.git", root / "web")
            base = repo.start("probe", git(root / "web", "rev-parse", "HEAD"))
            def response(edit):
                return Changes.model_validate({"verdict": "complete", "edits": [edit], "evidence": ["fixture"]})
            for edit in ({"path": "another.txt", "content": "verified\n"},
                         {"path": "sample.txt", "content": "verified"}, {"op": "delete", "path": "sample.txt"}):
                with self.subTest(edit=edit), self.assertRaisesRegex(RuntimeError, "scoped context"):
                    _verify_worker_edit(repo, base, response(edit))
                self.assertEqual(ref(repo.path, "probe"), base)
            _verify_worker_edit(repo, base, response({"op": "write", "path": "sample.txt", "content": "verified\n"}))
            self.assertEqual(repo.baseline_text(ref(repo.path, "probe"), ["sample.txt"]), {"sample.txt": "verified\n"})
