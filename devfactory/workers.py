import json
import os
import subprocess

from .journal import active, record_usage
from .privacy import local_environment


class ClaudeWorker:
    """Run scoped Claude sessions. The host applies validated edits."""

    def __init__(self, executable="claude", timeout=180, *, model=None, effort=None):
        self.executable = executable
        self.timeout = timeout
        self.model, self.effort = model, effort

    @staticmethod
    def _session_args(session):
        if not session:
            return ["--no-session-persistence"]
        return ["--resume" if session["resume"] else "--session-id", session["id"]]

    def run(self, role, request, checkout):
        # StructuredOutput is the CLI's schema submission tool.
        response = dict(request["schema"])
        definitions = response.pop("$defs", {})
        schema = {
            "$defs": definitions,
            "type": "object",
            "properties": {"response": response},
            "required": ["response"],
            "additionalProperties": False,
        }
        args = [
            self.executable,
            "-p",
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(schema),
            *self._session_args(request.get("session")),
            "--safe-mode",
            "--strict-mcp-config",
            "--system-prompt", request["instruction"],
            "--disable-slash-commands",
            "--tools", ",".join(request.get("tools", ["Read", "Glob", "Grep", "StructuredOutput"])),
            "--permission-mode",
            "dontAsk",
            "--settings",
            json.dumps({"disableAllHooks": True}),
        ]
        # A controlled comparison pins both arms to the same model and effort.
        model = self.model or request.get("model")
        effort = self.effort or request.get("effort")
        if model:
            args.extend(["--model", model])
        if effort:
            args.extend(["--effort", effort])
        call = active.get()
        if call is not None:
            call.update(requested_model=model, requested_effort=effort)
        payload = {k: v for k, v in request.items() if k not in ("instruction", "tools", "schema", "session", "model", "effort")}
        session = request.get("session") or {}
        def invoke(command, data):
            return subprocess.run(command, input=json.dumps(data), cwd=checkout, text=True,
                                  capture_output=True, timeout=request.get("timeout_seconds", self.timeout),
                                  env=local_environment(os.environ))
        delta = {k: v for k, v in payload.items() if k not in ("context", "prior")}
        proc = invoke(args, delta if session.get("resume") else payload)
        # A previous process may have died before the CLI persisted its first turn.
        if proc.returncode and session.get("resume") and "no conversation found" in (proc.stderr + proc.stdout).lower():
            args[args.index("--resume")] = "--session-id"
            proc = invoke(args, payload)
        if proc.returncode:
            raise RuntimeError(f"worker exited with status {proc.returncode}")
        envelope = json.loads(proc.stdout)
        record_usage(envelope)
        if envelope.get("is_error") or envelope.get("subtype") != "success":
            raise RuntimeError("unsuccessful CLI result")
        return envelope["structured_output"]["response"]
