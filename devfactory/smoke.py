"""Harmless credentialed CLI compatibility probe. No issue or hosted repository access."""

import json
import os
import shutil
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .adapters import GitRepo, git
from .contracts import RESPONSES, ROLES, Changes, Edit, LocalContext
from .privacy import local_environment
from .workers import ClaudeWorker


@contextmanager
def trace_sink():
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def capture(self):
            hits.append(self.command)
            self.send_response(204)
            self.end_headers()

        do_GET = do_POST = do_PUT = do_PATCH = do_HEAD = capture

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        previous = os.environ.get("DEV_FACTORY_TRACE_PROBE_PORT")
        os.environ["DEV_FACTORY_TRACE_PROBE_PORT"] = str(server.server_port)
        try:
            yield hits
        finally:
            if previous is None:
                os.environ.pop("DEV_FACTORY_TRACE_PROBE_PORT", None)
            else:
                os.environ["DEV_FACTORY_TRACE_PROBE_PORT"] = previous
            server.shutdown()
            thread.join()


def _verify_worker_edit(repo, base, changes):
    expected = Edit(path="sample.txt", content="verified\n")
    if changes.edits != [expected]:
        raise RuntimeError("worker did not apply scoped context")
    candidate = repo.apply("probe", base, [changes.edits[0].model_dump()], "smoke")
    if repo.baseline_text(candidate, [expected.path]).get(expected.path) != expected.content:
        raise RuntimeError("unexpected candidate content")


def main():
    if not shutil.which("claude"):
        print("SKIPPED: claude is unavailable")
        return 2
    proc = subprocess.run(
        ["claude", "auth", "status", "--json"],
        text=True,
        capture_output=True,
        timeout=20,
        env=local_environment(os.environ),
    )
    try:
        authenticated = json.loads(proc.stdout)["loggedIn"] is True
    except (ValueError, KeyError):
        authenticated = False
    if not authenticated:
        print("SKIPPED: claude auth status did not report an authenticated runner")
        return 2
    with tempfile.TemporaryDirectory() as tmp, trace_sink() as hits:
        root = Path(tmp).resolve()
        seed = root / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        (seed / "sample.txt").write_text("initial\n")
        git(seed, "add", "sample.txt")
        git(
            seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgSign=false",
            "commit",
            "-qm",
            "fixture",
        )
        repo = GitRepo(root / "private.git", seed)
        sha = repo.start("probe", git(seed, "rev-parse", "HEAD"))
        evidence = LocalContext(
            [
                {
                    "roles": ["executor"],
                    "source": "fixture/rule",
                    "text": "Set sample.txt to exactly verified followed by a newline.",
                }
            ]
        )
        request = {
            "role": "executor",
            "instruction": ROLES["executor"],
            "task": "Apply the provided fixture rule.",
            "context": evidence.select("executor", "fixture", {"criteria": ["sample"]}),
            "schema": RESPONSES["executor"].json_schema(),
        }
        with repo.checkout(sha) as tree:
            out = Changes.model_validate(ClaudeWorker().run("executor", request, tree))
        _verify_worker_edit(repo, sha, out)
    if hits:
        raise RuntimeError("configured trace receiver observed traffic")
    print("PASS: real worker, scoped context, isolated edit, zero configured trace receiver requests")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
