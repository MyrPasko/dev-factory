"""Append-only local call identities; carry correlation through nested driver operations."""

import json
import subprocess
import time
from contextlib import contextmanager
from contextvars import ContextVar

active = ContextVar("devfactory_call", default=None)
usage_listener = ContextVar("devfactory_usage_listener", default=None)
COUNTERS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def record_usage(envelope):
    call = active.get()
    usage = envelope.get("usage") or {}
    counters = {name: usage[name] for name in COUNTERS if type(usage.get(name)) is int and usage[name] >= 0}
    listener = usage_listener.get()
    if listener is not None:
        listener(counters)
    if call is None:
        return
    if isinstance(envelope.get("modelUsage"), dict):
        call["reported_models"] = sorted(envelope["modelUsage"])
    call["usage"] = counters
    call["coverage"] = "reported" if len(call["usage"]) == len(COUNTERS) else "partial_or_missing"


@contextmanager
def operation(store, state, kind, name, reason, versions, *, sha=None):
    parent = active.get()
    data = dict(run=state.get("parent") or state["id"], attempt=state["id"],
                repo=state.get("repo"), sha=sha or state.get("sha"), kind=kind, name=name,
                reason=reason, versions=versions, usage={}, parent=parent["id"] if parent else None,
                coverage="not_reported" if kind == "worker" else "not_applicable",
                started_ns=time.time_ns(), outcome="running")
    call_id = store.db.execute("INSERT INTO calls(run, body) VALUES(?,?)",
                               (data["run"], json.dumps(data))).lastrowid
    data["id"] = call_id
    token = active.set(data)
    start = time.monotonic_ns()
    try:
        yield data
        if data["outcome"] == "running":
            data["outcome"] = "completed"
    except BaseException as exc:
        data["outcome"] = type(exc).__name__
        if kind == "worker" and isinstance(exc, subprocess.TimeoutExpired) and not data["usage"]:
            data["coverage"] = "timeout_before_usage"
        raise
    finally:
        active.reset(token)
        data["duration_ns"] = time.monotonic_ns() - start
        store.db.execute("UPDATE calls SET body=? WHERE id=?", (json.dumps(data), call_id))
