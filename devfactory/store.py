import fcntl
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from pydantic import TypeAdapter

from .contracts import Identifier


def validate_journal_root(run):
    # A continuation is the only root containing the controller-reserved '~' separator.
    TypeAdapter(Identifier).validate_python(run.removesuffix("~product"))


def run_log_directory(state_directory, run):
    validate_journal_root(run)
    logs = state_directory / "logs"
    directory = logs / run
    for path in (logs, directory):
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink():
            raise ValueError("log directory must be local to the run")
    return directory


class Store:
    """State, accepted external effects and minimal diagnostics have separate tables."""

    def __init__(self, directory, *, read_only=False):
        self.root = Path(directory).resolve()
        self.file = self.root / "runs.sqlite"
        self.read_only = read_only
        self.connections = threading.local()
        if read_only:
            return
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.file.touch(mode=0o600, exist_ok=True)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS effects(kind TEXT, id TEXT, body TEXT, PRIMARY KEY(kind,id));
            CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY, run TEXT, body TEXT);
            CREATE INDEX IF NOT EXISTS calls_run ON calls(run,id);
            CREATE TABLE IF NOT EXISTS events(run TEXT, repo TEXT, sha TEXT, step TEXT,
                                              outcome TEXT, attempt INTEGER, version TEXT, evidence TEXT);
        """)

    @property
    def db(self):
        if not hasattr(self.connections, "db"):
            location = self.file.as_uri() + "?mode=ro" if self.read_only else self.file
            self.connections.db = sqlite3.connect(location, uri=self.read_only, isolation_level=None, timeout=30)
        return self.connections.db

    def close_thread(self):
        if hasattr(self.connections, "db"):
            self.connections.db.close()
            del self.connections.db

    def lock_path(self, run):
        return self.root / (hashlib.sha256(run.encode()).hexdigest() + ".lock")

    @contextmanager
    def exclusive(self, run):
        with self.lock_path(run).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield lock

    def active(self, run):
        try:
            with self.lock_path(run).open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return False
        except FileNotFoundError:
            return False
        except BlockingIOError:
            return True

    def _journal_roots(self, run):
        if "~" in run:
            return (run,)
        state = self.load(run)
        if not state or state.get("kind") != "repository" or state.get("parent"):
            return (run,)
        product_id = run + "~product"
        if state.get("continuation") == product_id:
            return (run, product_id)
        # Earlier v2 checkpoints recorded a frozen handoff but no explicit continuation ID.
        if state.get("reason") == "scope_decision" and state.get("status") == "frozen" and state.get("saved"):
            product = self.load(product_id)
            if product is None:
                if self.has_calls(product_id):  # The initial product snapshot was interrupted.
                    return (run, product_id)
            elif (product.get("kind") == "product" and product.get("key") == state.get("key")
                  and product.get("handoff") == state["saved"]):
                return (run, product_id)
        return (run,)

    @staticmethod
    def _members_sql(column, roots):
        # Only literal IDs and the reserved repository separator select a run's children.
        terms = []
        parameters = []
        for root in roots:
            prefix = root + "~repo~"
            terms.append(f"({column}=? OR substr({column},1,?)=?)")
            parameters.extend((root, len(prefix), prefix))
        return "(" + " OR ".join(terms) + ")", parameters

    def _events(self, roots, after=0):
        members, parameters = self._members_sql("run", roots)
        rows = self.db.execute(
            "SELECT rowid,run,repo,sha,step,outcome,attempt,version,evidence FROM events WHERE rowid>? "
            f"AND {members} ORDER BY rowid", [after, *parameters])
        return [dict(cursor=i, run=r, repo=repo, sha=sha, step=step, outcome=outcome,
                     turn=turn, version=version, evidence=evidence)
                for i, r, repo, sha, step, outcome, turn, version, evidence in rows]

    def stream(self, run, after):
        fields = ("cursor", "run", "step", "outcome", "sha")
        return [{key: event[key] for key in fields} for event in self._events(self._journal_roots(run), after)]

    def load(self, run):
        row = self.db.execute("SELECT body FROM runs WHERE id=?", (run,)).fetchone()
        return json.loads(row[0]) if row else None

    def save(self, state):
        self.db.execute(
            "INSERT OR REPLACE INTO runs VALUES(?,?)", (state["id"], json.dumps(state, sort_keys=True))
        )

    def effect(self, kind, identity, body, replace=False):
        sql = "REPLACE" if replace else "IGNORE"
        self.db.execute(
            f"INSERT OR {sql} INTO effects VALUES(?,?,?)", (kind, identity, json.dumps(body))
        )

    def get_effect(self, kind, identity):
        row = self.db.execute("SELECT body FROM effects WHERE kind=? AND id=?", (kind, identity)).fetchone()
        return json.loads(row[0]) if row else None

    def event(self, state, step, outcome, evidence=""):
        self.db.execute(
            "INSERT INTO events VALUES(?,?,?,?,?,?,?,?)",
            (
                state["id"],
                state.get("repo"),
                state.get("sha"),
                step,
                outcome,
                state["turn"],
                state["version"],
                evidence,
            ),
        )

    def calls(self, run, after=0):
        return self._calls(self._journal_roots(run), after)

    def _calls(self, roots, after=0):
        slots = ",".join("?" for _ in roots)
        rows = self.db.execute(f"SELECT id,body FROM calls WHERE run IN ({slots}) AND id>? ORDER BY id",
                               (*roots, after))
        return [{**json.loads(body), "id": identity} for identity, body in rows]

    def has_calls(self, run):
        return self.db.execute("SELECT 1 FROM calls WHERE run=? LIMIT 1", (run,)).fetchone() is not None

    def evidence(self, run):
        """Read the root, repository attempts, calls and workflow events at one SQLite snapshot."""
        validate_journal_root(run)
        db = self.db
        db.execute("SAVEPOINT evidence_snapshot")
        try:
            roots = self._journal_roots(run)
            calls = self._calls(roots)
            members, parameters = self._members_sql("id", roots)
            states = db.execute(f"SELECT body FROM runs WHERE {members} ORDER BY id", parameters)
            fields = ("id", "parent", "continuation", "continued_from", "kind", "key", "repo", "status", "reason", "next", "turn", "version",
                      "prepared_revision", "base", "sha", "initial_git", "release_status")
            attempts = []
            for (body,) in states:
                state = json.loads(body)
                attempts.append({key: state[key] for key in fields if key in state})
            events = self._events(roots)
            if not (attempts or calls or events):
                raise ValueError(f"unknown run {run}")
            return dict(schema=1, run=run, attempts=attempts, calls=calls, events=events)
        finally:
            db.execute("RELEASE evidence_snapshot")

    def save_evidence(self, run):
        """Serialize exports in the profile and atomically replace this run's JSON snapshot."""
        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            snapshot = self.evidence(run)
            directory = run_log_directory(self.root, run)
            target = directory / "evidence.json"
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False) as pending:
                try:
                    json.dump(snapshot, pending, ensure_ascii=False, indent=2)
                    pending.write("\n")
                    pending.flush()
                    os.fsync(pending.fileno())
                    os.replace(pending.name, target)
                finally:
                    Path(pending.name).unlink(missing_ok=True)
            return target
        finally:
            os.close(descriptor)
