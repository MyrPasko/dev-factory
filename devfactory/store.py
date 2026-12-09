import fcntl
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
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
            CREATE TABLE IF NOT EXISTS call_revisions(seq INTEGER PRIMARY KEY AUTOINCREMENT, call_id INTEGER UNIQUE);
            CREATE TRIGGER IF NOT EXISTS call_insert AFTER INSERT ON calls BEGIN
                INSERT INTO call_revisions(call_id) VALUES(new.id);
            END;
            CREATE TRIGGER IF NOT EXISTS call_update AFTER UPDATE OF body ON calls BEGIN
                INSERT OR REPLACE INTO call_revisions(call_id) VALUES(new.id);
            END;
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

    def _has_table(self, table):
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None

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

    def revised_calls(self, run, after):
        if not self._has_table("call_revisions"):
            return []
        roots = self._journal_roots(run)
        slots = ",".join("?" for _ in roots)
        rows = self.db.execute(
            f"SELECT seq,id,body FROM call_revisions JOIN calls ON calls.id=call_id "
            f"WHERE seq>? AND run IN ({slots}) ORDER BY seq", (after, *roots))
        return [{"call_cursor": seq, "call": {**json.loads(body), "id": identity}}
                for seq, identity, body in rows]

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

    def save_purifier_package(self, run, issue):
        self.effect("purifier_package", run + "/" + issue["revision"], issue["purifier"])

    def preparation(self, run):
        return self.get_effect("preparation", run) if self._has_table("effects") else None

    def save_preparation(self, preparation):
        preparation["updated_ns"] = time.time_ns()
        self.effect("preparation", preparation["state"]["id"], preparation, replace=True)

    def fail_preparation(self, preparation, reason, kind, *, process_exit=None):
        preparation["state"].update(status="preparation_failed", reason=reason)
        preparation["failure"] = {"kind": kind}
        if process_exit is not None:
            preparation["failure"]["process_exit"] = process_exit
        self.save_preparation(preparation)

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")

    def promote_preparation(self, preparation, state):
        with self.transaction():
            self.save_preparation(preparation)
            self.save(state)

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

    def provenance(self, run):
        root, separator, repo = run.partition("~repo~")
        validate_journal_root(root)
        if separator:
            TypeAdapter(Identifier).validate_python(repo)
        attempt = self.root.parent
        logs = self.root / "logs" / root
        locations = {"launch": attempt / "launch.json", "doctor": attempt / "diagnostics",
                     "operator": attempt / "operator.jsonl", "driver": logs / "driver.log"}
        return {"database": str(self.file.relative_to(attempt)),
                "export": str((logs / "evidence.json").relative_to(attempt)),
                **{name: str(path.relative_to(attempt)) for name, path in locations.items()
                   if path.exists() and not path.is_symlink()}}

    @staticmethod
    def preparation_summary(preparation):
        if preparation is None:
            return None
        state = preparation["state"]
        fields = ("schema", "requested_ns", "acknowledged_ns", "updated_ns", "finished_ns", "repo", "repositories",
                  "failure", "versions", "launch_release", "launch_profile")
        return {**{key: preparation[key] for key in fields if key in preparation},
                "status": "complete" if preparation.get("finished_ns") else state["status"],
                "key": state["key"], "version": state["version"],
                "revision": state.get("prepared_revision"), "fingerprint": state["issue"]["fingerprint"],
                "members": {name: {key: member[key] for key in ("sha", "access", "captured_ns") if key in member}
                            for name, member in preparation["members"].items()}}

    def progress(self, run, *, owned, calls=None, state=None, preparation=None):
        if preparation is None:
            preparation = self.preparation(run)
        if calls is None:
            calls = self.calls(run) if self._has_table("calls") else []
        if state is None:
            state = self.load(run)
        no_workflow = state is None
        if no_workflow:
            if preparation:
                state = preparation["state"]
            elif calls:
                state = dict(id=run, status="interrupted", reason="legacy_preparation_incomplete")
            else:
                raise ValueError(f"unknown run {run}")
        from .journal import latest_activity
        activity = latest_activity(calls)
        status, reason = state["status"], state.get("reason")
        phase = "preparation" if no_workflow else "workflow"
        terminal = status in ("done", "ready", "frozen")
        if terminal:
            phase = "terminal"
        if not owned and status in ("running", "preparing"):
            status, reason = "interrupted", "controller_exited"
        if terminal:
            next_action, exit_code = "inspect_evidence", 0
        elif status == "paused":
            next_action, exit_code = ("supply_prepared" if state.get("blocked") and
                                      not state.get("issue", {}).get("purifier") else "resume"), 2
        elif status in ("interrupted", "preparation_failed"):
            recovery = {"legacy_preparation_incomplete": "start", "reftable_unreadable": "use_compatible_git",
                        "snapshot_integrity_failed": "restore_snapshot",
                        "preparation_version_changed": "restore_original_release_or_profile"}
            next_action, exit_code = recovery.get(reason, "resume"), 1
        else:
            next_action, exit_code = "wait", None
        progress = dict(schema=1, id=run, stage=phase, active=owned, status=status, reason=reason,
                        scope=state.get("kind"), next_step=state.get("next"), next_action=next_action,
                        exit_code=exit_code, blocker=(state.get("blocked") or {}).get("id"),
                        repository=((preparation or {}).get("repo") if no_workflow else None)
                        or (activity or {}).get("repo") or state.get("repo"),
                        role=(activity or {}).get("role"),
                        last_activity=activity, provenance=self.provenance(run))
        summary = self.preparation_summary(preparation)
        if summary:
            progress["preparation"] = summary
        return {**state, "status": status, "reason": reason, "progress": progress}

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
                entry = {key: state[key] for key in fields if key in state}
                if verification := state.get("verification"):
                    entry.update(verification_revision=verification["revision"],
                                 deferred_scenarios=sorted(verification["deferred"]))
                for field in ("replan_report", "publication_history"):
                    if field in state:
                        entry[field] = state[field]
                attempts.append(entry)
            events = self._events(roots)
            preparations = {root: summary for root in roots
                            if (summary := self.preparation_summary(self.preparation(root))) is not None}
            if not (attempts or calls or events or preparations):
                raise ValueError(f"unknown run {run}")
            from .journal import summarize_usage
            observation = self.progress(run, owned=self.active(run), calls=calls)["progress"]
            return dict(schema=2, run=run, attempts=attempts, calls=calls, events=events,
                        preparations=preparations, summary=observation,
                        usage=summarize_usage(calls, preparation=preparations.get(run)))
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
