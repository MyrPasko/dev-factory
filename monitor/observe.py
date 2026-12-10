"""Project one Dev Factory run into a read-only browser view."""

import fcntl
import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path


ROOT = Path(__file__).parent
TOPOLOGY = json.loads((ROOT / "topology.json").read_text())
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
CODE = re.compile(r"[A-Za-z][A-Za-z0-9_:.-]{0,79}")
OUTCOME = re.compile(r"(?:[A-Za-z][A-Za-z0-9_:.-]{0,79}|__end__)")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.: -]{0,95}")
DECISIONS = {
    "assignment_decision", "contract_revision", "developer_decision", "purifier_decision",
    "requirements_changed", "requirements_conflict", "scope_decision", "worker_clarification",
}
STATE_FIELDS = ("id", "parent", "repo", "kind", "status", "reason", "next", "retry", "key", "assignments")


def state_projection(path):
    fields = [f"'{field}',json_extract(body,'{path}.{field}')" for field in STATE_FIELDS]
    fields.append(f"'manifest',json_type(body,'{path}.manifest')='object'")
    return "json_object(" + ",".join(fields) + ")"


RUN_STATE = state_projection("$")
PREPARATION_STATE = state_projection("$.state")


def safe(value, pattern, fallback=None):
    return value if isinstance(value, str) and pattern.fullmatch(value) else fallback


def owned(directory, run):
    lock = hashlib.sha256(run.encode()).hexdigest() + ".lock"
    try:
        with (directory / lock).open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True


def dependencies(assignment):
    declared = assignment.get("inputs") or {}
    names = set(assignment.get("requires", []))
    for kind in ("artifacts", "verification"):
        names.update(declared.get(kind, {}))
    return sorted(name for name in names if safe(name, IDENTIFIER))


def operation(identity, row):
    kind = safe(row.get("kind"), CODE, "operation")
    entry = {
        "id": identity, "attempt": row.get("attempt") or row["run"],
        "kind": kind, "name": safe(row.get("name"), LABEL, kind),
        "outcome": safe(row.get("outcome"), OUTCOME, "unknown"),
    }
    for field in ("parent", "pid", "controller_pid", "exit"):
        if type(row.get(field)) is int:
            entry[field] = row[field]
    for field in ("duration", "started"):
        value = row.get(field + "_ns")
        if type(value) is int:
            entry[field + "_ms"] = value // 1_000_000
    coverage = safe(row.get("tool_coverage"), CODE)
    if coverage:
        entry["tool_coverage"] = coverage
    return entry


class Observation:
    def __init__(self, directory, run):
        self.directory = directory / "state"
        self.file = self.directory / "runs.sqlite"
        self.run = run
        self.launch_exit = None
        self.identity = None
        self.revision = 0
        self.reset = 0
        self.view = None
        self.call_cursor = 0
        self.event_cursor = 0
        self.calls = {}
        self.transitions = defaultdict(dict)
        self.last_steps = {}
        self.last_event = {}

    def _read(self):
        info = self.file.stat()
        identity = (info.st_dev, info.st_ino)
        replaced = identity != self.identity
        with closing(sqlite3.connect(self.file.as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
            db.execute("BEGIN")
            tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"runs", "calls", "events", "effects"} <= tables:
                return None
            prefix = self.run + "~repo~"
            states = [json.loads(body) for (body,) in db.execute(
                f"SELECT {RUN_STATE} FROM runs WHERE id=? OR (id>=? AND id<?)",
                (self.run, prefix, prefix + "\uffff"),
            )]
            row = db.execute(
                f"SELECT {PREPARATION_STATE},json_extract(body,'$.acknowledged_ns'),"
                "json_extract(body,'$.finished_ns') FROM effects WHERE kind='preparation' AND id=?",
                (self.run,),
            ).fetchone()
            preparation = (json.loads(row[0]), row[1], row[2]) if row else (None, None, None)
            if "call_revisions" in tables:
                calls = db.execute(
                    "SELECT seq,id,body FROM calls JOIN call_revisions ON call_id=id "
                    "WHERE run=? AND seq>? ORDER BY seq",
                    (self.run, 0 if replaced else self.call_cursor),
                ).fetchall()
            else:
                calls = db.execute("SELECT 0,id,body FROM calls WHERE run=? ORDER BY id", (self.run,)).fetchall()
            events = db.execute(
                "SELECT rowid,run,step,outcome,evidence FROM events WHERE rowid>? "
                "AND (run=? OR (run>=? AND run<?)) ORDER BY rowid",
                (0 if replaced else self.event_cursor, self.run, prefix, prefix + "\uffff"),
            ).fetchall()
        return identity, states, preparation, calls, events

    def _ingest(self, calls, events):
        updated = False
        for cursor, identity, raw in calls:
            self.call_cursor = max(self.call_cursor, cursor)
            row = operation(identity, json.loads(raw))
            if self.calls.get(identity, (None,))[0] != row:
                self.calls[identity] = (row, self.revision + 1)
                updated = True
        for cursor, run, step, outcome, evidence in events:
            self.event_cursor = cursor
            if not evidence.startswith("checkpoint/") or not safe(step, CODE) or not safe(outcome, OUTCOME):
                continue
            self.last_steps.setdefault(run, {})[step] = outcome
            self.last_event[run] = (step, outcome)
            edges = self.transitions[run]
            edge = (step, outcome)
            edges[edge] = edges.get(edge, 0) + 1
        return bool(updated or events)

    def _attempt(self, state, steps, *, locked, root_owned, child=False):
        run = state["id"]
        status = state.get("status", "waiting")
        kind = state.get("kind", "repository")
        current = next((row for row in reversed(steps) if row["outcome"] == "running"), None)
        reason = safe(state.get("reason"), CODE)
        active = None
        incoming = None
        if status == "running" and root_owned and current:
            active = current["name"]
            previous = next((row for row in reversed(steps)
                             if row["id"] < current["id"] and row.get("parent") == current.get("parent")), None)
            if previous and previous.get("parent") is not None and previous["outcome"] == active:
                incoming = [previous["name"], active]
            elif active == "preflight" and len(steps) == 1 and not child and state.get("manifest"):
                incoming = ["snapshot", "preflight"]
        elif status == "running":
            if not root_owned and (not child or current):
                status, reason = "interrupted", "controller_exited"
            elif not locked:
                status = "waiting"
            else:
                status = "starting"
        elif status == "preparing" and not locked:
            status, reason = "interrupted", "controller_exited"

        targets = TOPOLOGY[kind]["nodes"].keys() | {row["name"] for row in steps} | {"__end__"}
        used = [
            [step, "end" if target == "__end__" else target, count]
            for (step, target), count in self.transitions[run].items()
            if target in targets
        ]
        latest = dict(self.last_steps.get(run, {}))
        flags = {step: "done" for step, outcome in latest.items() if outcome in targets}
        if state.get("manifest") and not child:
            flags["snapshot"] = "done"
            if any(row["name"] == "preflight" for row in steps):
                used.insert(0, ["snapshot", "preflight", 1])
        if status in {"preparing", "preparation_failed", "launch_failed"}:
            flags["snapshot"] = "active" if status == "preparing" else "alarm"
            active = "snapshot"
        if status in {"done", "ready"}:
            flags["end"] = "done"
        if active and active != "snapshot":
            flags[active] = "active"
        if status in {"paused", "interrupted"}:
            last_step, last_outcome = self.last_event.get(run, (None, None))
            step = last_step if status == "paused" and last_outcome == reason else None
            step = step or (current or {}).get("name") or state.get("retry") or state.get("next")
            if not child and not state.get("manifest") and not steps:
                step = "snapshot"
            elif step == "__end__":
                step = None
            if step:
                flags[step] = "paused" if status == "paused" and reason in DECISIONS else "alarm"
            active = step
        timings = {}
        for row in steps:
            step = row["name"]
            if "duration_ms" in row:
                timings[step] = {"duration_ms": row["duration_ms"]}
            elif row is current and flags.get(step) == "active" and "started_ms" in row:
                timings[step] = {"started_ms": row["started_ms"]}
            else:
                timings.pop(step, None)
        attempt = {
            "id": run, "name": safe(state.get("repo"), IDENTIFIER), "kind": kind,
            "status": status, "reason": reason, "current": active,
            "next": safe(state.get("next"), CODE), "incoming": incoming,
            "nodes": flags, "edges": used, "timings": timings,
        }
        if child:
            # Only graph-step calls count. Their child processes are included in step wall time.
            finished = [row["duration_ms"] for row in steps if "duration_ms" in row]
            started = timings.get(active, {}).get("started_ms")
            work_time = {"duration_ms": sum(finished)}
            if started is not None:
                work_time["started_ms"] = started
            if len(finished) + (started is not None) < len(steps):
                work_time["incomplete"] = True
            if finished or started is not None:
                attempt["work_time"] = work_time
        return attempt

    def refresh(self):
        root_owned = owned(self.directory, self.run)
        try:
            result = self._read()
        except FileNotFoundError:
            result = None
        changed = False
        states, preparation = [], (None, None, None)
        if result is not None:
            identity, states, preparation, calls, events = result
            if identity != self.identity:
                self.identity = identity
                self.reset = self.revision + 1
                self.calls.clear()
                self.transitions.clear()
                self.last_steps.clear()
                self.last_event.clear()
                self.call_cursor = self.event_cursor = 0
                changed = True
            changed = self._ingest(calls, events) or changed
        preparation_state, acknowledged, finished = preparation
        root = next((state for state in states if state["id"] == self.run), None)
        root = root or preparation_state
        if root is None:
            status = "launch_failed" if self.launch_exit not in (0, None) else "waiting"
            root = {"id": self.run, "kind": "product", "status": status}
        steps = defaultdict(list)
        for row, _ in self.calls.values():
            if row["kind"] == "step":
                steps[row["attempt"]].append(row)
        for entries in steps.values():
            entries.sort(key=lambda row: row["id"])
        root_view = self._attempt(root, steps[self.run], locked=root_owned, root_owned=root_owned)
        if type(acknowledged) is int:
            if type(finished) is int and finished >= acknowledged:
                root_view["timings"]["snapshot"] = {"duration_ms": (finished - acknowledged) // 1_000_000}
            elif root_view["status"] == "preparing":
                root_view["timings"]["snapshot"] = {"started_ms": acknowledged // 1_000_000}
        children = {row["id"]: row for row in states if row.get("parent") == self.run}
        branches = []
        if root_view["kind"] == "product":
            for item in root.get("assignments") or []:
                repo = safe(item.get("repo"), IDENTIFIER)
                if not repo:
                    continue
                child_id = self.run + "~repo~" + repo
                state = children.get(child_id, {"id": child_id, "repo": repo})
                lock = owned(self.directory, child_id)
                branches.append({
                    **self._attempt(state, steps[child_id], locked=lock, root_owned=root_owned, child=True),
                    "requires": dependencies(item),
                })
        view = {"root": root_view, "branches": branches, "issue": safe(root.get("key"), IDENTIFIER)}
        if changed or view != self.view:
            self.view = view
            self.revision += 1

    def payload(self, since):
        self.refresh()
        if since == self.revision:
            return None
        reset = since < self.reset or since > self.revision
        rows = [row for row, revision in self.calls.values() if reset or revision > since]
        return {"revision": self.revision, "reset": reset, **self.view, "operations": rows}
