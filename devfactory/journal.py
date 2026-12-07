"""Append-only local call identities; carry correlation through nested driver operations."""

import json
import os
import re
import subprocess
import time
from contextlib import contextmanager
from contextvars import ContextVar

active = ContextVar("devfactory_call", default=None)
_store = ContextVar("devfactory_call_store", default=None)
usage_listener = ContextVar("devfactory_usage_listener", default=None)
COUNTERS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
CLAUDE_MODEL = re.compile(r"(?:(?:us|eu|apac|global)\.)?(?:anthropic\.)?claude-[A-Za-z0-9_.:-]{1,95}(?:\[[0-9]+[km]\])?")


def record_usage(envelope, *, call=None, notify=True):
    call = active.get() if call is None else call
    usage = envelope.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    counters = {name: usage[name] for name in COUNTERS if type(usage.get(name)) is int and usage[name] >= 0}
    listener = usage_listener.get()
    if listener is not None and notify:
        listener(counters)
    if call is None:
        return
    for key in ("reported_models", "unrecognized_model_count", "num_turns", "duration_api_ms", "total_cost_usd"):
        call.pop(key, None)
    if isinstance(envelope.get("modelUsage"), dict):
        models = envelope["modelUsage"]
        configured = {call.get("configured_model"), call.get("requested_model")}
        call["reported_models"] = sorted(key for key in models
                                         if isinstance(key, str) and (key in configured or CLAUDE_MODEL.fullmatch(key)))
        if len(call["reported_models"]) < len(models):
            call["unrecognized_model_count"] = len(models) - len(call["reported_models"])
    for key in ("num_turns", "duration_api_ms", "total_cost_usd"):
        value = envelope.get(key)
        if type(value) in (int, float) and 0 <= value < float("inf"):
            call[key] = value
    call["usage"] = counters
    call["coverage"] = "reported" if len(call["usage"]) == len(COUNTERS) else "partial_or_missing"
    persist(call)


def insert(store, data):
    data["id"] = store.db.execute("INSERT INTO calls(run, body) VALUES(?,?)",
                                  (data["run"], json.dumps(data))).lastrowid
    return data


def persist(call):
    store = _store.get()
    if store is not None and call and "id" in call:
        store.db.execute("UPDATE calls SET body=? WHERE id=?", (json.dumps(call), call["id"]))


def child_record(kind, name, reason, *, parent_call=None, **fields):
    parent = active.get()
    store = _store.get()
    if parent is None or store is None:
        return {}
    data = {k: parent[k] for k in ("run", "attempt", "repo", "sha", "versions")}
    return insert(store, dict(data, kind=kind, name=name, reason=reason, parent=parent_call or parent["id"],
                              controller_pid=os.getpid(), started_ns=time.time_ns(), usage={},
                              coverage="not_applicable", outcome="running", **fields))


@contextmanager
def child_process(name, reason, **fields):
    row = child_record("process", name, reason, **fields)
    if row:
        with tracking(row):
            yield row
    else:
        yield row


def run_process(name, reason, argv, *, capture_output=False, check=False, timeout=None, **options):
    if capture_output:
        options.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with child_process(name, reason) as row:
        with subprocess.Popen(argv, **options) as process:
            try:
                row["pid"] = process.pid
                persist(row)
                stdout, stderr = process.communicate(timeout=timeout)
            except BaseException as exc:
                process.kill()
                row["exit"] = process.wait()
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise subprocess.TimeoutExpired(name, timeout) from None
                raise
        result = subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
        row.update(exit=result.returncode, outcome="exited")
        if check and result.returncode:
            raise subprocess.CalledProcessError(result.returncode, name)
        return result


def interrupted_calls(store, run):
    """The caller holds the root attempt lock; an earlier owner's end was never observed."""
    pending = store.db.execute(
        "SELECT id, body FROM calls WHERE run=? AND json_extract(body,'$.outcome')='running'", (run,)
    ).fetchall()
    for identity, body in pending:
        row = json.loads(body)
        row.update(outcome="observation_lost", recovered_ns=time.time_ns())
        if row["kind"] == "worker" and not row.get("usage"):
            row["coverage"] = "interrupted_before_usage"
        store.db.execute("UPDATE calls SET body=? WHERE id=?", (json.dumps(row), identity))


@contextmanager
def operation(store, state, kind, name, reason, versions, *, sha=None):
    parent = active.get()
    data = dict(run=state.get("parent") or state["id"], attempt=state["id"],
                repo=state.get("repo"), sha=sha or state.get("sha"), kind=kind, name=name,
                reason=reason, versions=versions, usage={}, parent=parent["id"] if parent else None,
                coverage="not_reported" if kind == "worker" else "not_applicable",
                started_ns=time.time_ns(), controller_pid=os.getpid(), outcome="running")
    store_token = _store.set(store)
    try:
        with tracking(insert(store, data)):
            yield data
    finally:
        _store.reset(store_token)


@contextmanager
def tracking(data):
    token = active.set(data)
    start = time.monotonic_ns()
    try:
        yield data
        if data["outcome"] == "running":
            data["outcome"] = "completed"
    except BaseException as exc:
        data["outcome"] = type(exc).__name__
        if isinstance(exc, subprocess.CalledProcessError):
            data["exit"] = exc.returncode
        if data["kind"] == "worker" and isinstance(exc, subprocess.TimeoutExpired) and not data["usage"]:
            data["coverage"] = "timeout_before_usage"
        raise
    finally:
        active.reset(token)
        data["duration_ns"] = time.monotonic_ns() - start
        persist(data)
