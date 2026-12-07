"""Consume Claude's JSON lines in memory and persist only correlated tool metadata."""

import hashlib
import json
import os
import re
import selectors
import signal
import subprocess
import time
import uuid

from .journal import active, child_process, child_record, persist, record_usage, usage_listener
from .privacy import worker_environment


def reference(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Events:
    def __init__(self, process, worker, tools, observer=None):
        self.process = process
        self.worker = worker
        self.observer = observer
        self.tools = set(tools) | {"Agent", "Task", "StructuredOutput"}
        self.rows = {}
        self.envelope = None
        self.missing_session = False
        self.initialized = False
        self.unmatched = 0
        self.last_heartbeat = 0

    def read(self, raw):
        try:
            event = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.missing_session |= b"no conversation found" in raw.lower()
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        now = time.monotonic()
        if kind in ("system", "assistant", "user", "stream_event", "result") and now - self.last_heartbeat >= 1:
            persist(self.process)
            self.last_heartbeat = now
        if kind == "result" or (kind is None and "structured_output" in event):
            if self.envelope is not None or event.get("parent_tool_use_id"):
                return
            self.envelope = event
            if self.process:
                self.process["result_observed"] = True
                subtype = event.get("subtype")
                if subtype in ("success", "error_max_turns", "error_during_execution", "error_max_budget_usd",
                               "error_max_structured_output_retries"):
                    self.process["result_subtype"] = subtype
                if isinstance(event.get("permission_denials"), list):
                    self.process["permission_denials"] = len(event["permission_denials"])
            record_usage(event, call=self.process)
            # Keep the role receipt for existing consumers. Only the CLI result reaches the budget.
            record_usage(event, call=self.worker, notify=False)
            if event.get("is_error"):
                self.missing_session |= "no conversation found" in str(event.get("result", "")).lower()
            return
        if kind == "system" and event.get("subtype") == "init":
            self.initialized = True
            if self.observer:
                self.observer(event)
                exposed = event.get("tools")
                if isinstance(exposed, list):
                    self.process["reported_allowed_tools"] = sorted(
                        {name for name in exposed if isinstance(name, str)} & self.tools)
            version = event.get("claude_code_version")
            if isinstance(version, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
                self.process["cli_version"] = version
            session = event.get("session_id")
            if isinstance(session, str):
                try:
                    self.process["reported_session"] = str(uuid.UUID(session))
                except ValueError:
                    pass
            persist(self.process)
            return
        if kind not in ("assistant", "user"):
            return
        message = event.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        if not isinstance(blocks, list):
            return
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if self.observer and not event.get("parent_tool_use_id"):
                self.observer(block)
            if block.get("type") in ("tool_use", "server_tool_use"):
                self.start(block, event.get("parent_tool_use_id"))
            elif block.get("type") == "tool_result":
                self.finish(block, event.get("parent_tool_use_id"))

    def start(self, block, parent_id):
        tool_id = block.get("id")
        if not isinstance(tool_id, str) or not tool_id or tool_id in self.rows:
            return
        name = block.get("name")
        name = name if isinstance(name, str) and name in self.tools else "unlisted_tool"
        fields = {"tool_ref": reference(tool_id)}
        if isinstance(parent_id, str) and parent_id:
            fields["parent_tool_ref"] = reference(parent_id)
            if parent_id in self.rows:
                fields["parent_call"] = self.rows[parent_id][0]["id"]
        entry = child_record("tool", name, "cli_tool_use", **fields)
        if not entry:
            return
        self.rows[tool_id] = (entry, time.monotonic_ns())

    def finish(self, block, parent_id):
        tool_id = block.get("tool_use_id")
        if not isinstance(tool_id, str) or not tool_id:
            return
        if tool_id not in self.rows:
            self.unmatched += 1
            fields = {"tool_ref": reference(tool_id)}
            if isinstance(parent_id, str) and parent_id:
                fields["parent_tool_ref"] = reference(parent_id)
                if parent_id in self.rows:
                    fields["parent_call"] = self.rows[parent_id][0]["id"]
            entry = child_record("tool", "unreported_tool", "cli_result_without_start", **fields)
        else:
            entry, start_ns = self.rows[tool_id]
            if entry["outcome"] != "running":
                return
            entry["duration_ns"] = time.monotonic_ns() - start_ns
        if entry:
            entry["outcome"] = "error" if block.get("is_error") else "returned"
            persist(entry)

    def close(self):
        if self.envelope is None:
            listener = usage_listener.get()
            if listener is not None:
                listener({})
            self.process["coverage"] = "not_reported"
        for entry, _ in self.rows.values():
            if entry["outcome"] == "running":
                entry["outcome"] = "result_unobserved"
                persist(entry)
        self.process["tool_coverage"] = "cli_stream" if self.initialized or self.rows or self.unmatched else "unreported"
        self.process["tool_results_without_start"] = self.unmatched


def invoke(command, data, cwd, timeout, tools, mode, *, observer=None):
    worker = active.get()
    with child_process("claude", mode) as row:
        row.update(coverage="not_reported", tool_coverage="unreported")
        persist(row)
        events = Events(row, worker, tools, observer)
        # The bounded comparison owns its process group. Ordinary calls own a separate group.
        own_group = "DEV_FACTORY_PAIR_DEADLINE" not in os.environ
        with subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=worker_environment(os.environ),
                              start_new_session=own_group, bufsize=0) as child:
            row["pid"] = child.pid
            persist(row)
            try:
                consume(child, data, events, timeout)
                row.update(exit=child.returncode, outcome="exited")
            except BaseException:
                if own_group:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    child.kill()
                row["exit"] = child.wait()
                raise
            finally:
                events.close()
        return child.returncode, events.envelope, events.missing_session


def consume(child, data, events, timeout):
    pending = memoryview(json.dumps(data).encode())
    buffer = bytearray()
    stderr_tail = b""
    phrase = b"no conversation found"
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as pipes:
        for pipe in (child.stdout, child.stderr, child.stdin):
            os.set_blocking(pipe.fileno(), False)
            pipes.register(pipe, selectors.EVENT_WRITE if pipe is child.stdin else selectors.EVENT_READ)
        while pipes.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired("claude", timeout)
            for key, _ in pipes.select(remaining):
                pipe = key.fileobj
                if pipe is child.stdin:
                    try:
                        pending = pending[os.write(key.fd, pending[:65536]):]
                    except BrokenPipeError:
                        pending = b""
                    if not pending:
                        pipes.unregister(pipe)
                        pipe.close()
                    continue
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    pipes.unregister(pipe)
                    if pipe is child.stdout and buffer:
                        events.read(buffer)
                    continue
                if pipe is child.stderr:
                    tail = stderr_tail + chunk.lower()
                    events.missing_session |= phrase in tail
                    stderr_tail = tail[-len(phrase):]
                else:
                    lines = chunk.split(b"\n")
                    buffer.extend(lines[0])
                    if len(lines) > 1:
                        events.read(buffer)
                        for line in lines[1:-1]:
                            events.read(line)
                        buffer = bytearray(lines[-1])
    try:
        child.wait(timeout=max(0, deadline-time.monotonic()))
    except subprocess.TimeoutExpired:
        raise subprocess.TimeoutExpired("claude", timeout) from None
