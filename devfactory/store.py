import fcntl
import json
import hashlib
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path


class Store:
    """State, accepted external effects and minimal diagnostics have separate tables."""

    def __init__(self, directory):
        self.root = Path(directory).resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        file = self.root / "runs.sqlite"
        file.touch(mode=0o600, exist_ok=True)
        self.file = file
        self.connections = threading.local()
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
            self.connections.db = sqlite3.connect(self.file, isolation_level=None, timeout=30)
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
            with self.exclusive(run):
                return False
        except BlockingIOError:
            return True

    def stream(self, run, after):
        prefix = run + "~repo~"
        rows = self.db.execute(
            "SELECT rowid,run,step,outcome,sha FROM events WHERE rowid>? "
            "AND (run=? OR substr(run,1,?)=?) ORDER BY rowid", (after, run, len(prefix), prefix))
        return [dict(cursor=i, run=r, step=n, outcome=o, sha=s) for i, r, n, o, s in rows]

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
        rows = self.db.execute("SELECT id,body FROM calls WHERE run=? AND id>? ORDER BY id", (run, after))
        return [{**json.loads(body), "id": identity} for identity, body in rows]
