import json
from .journal import active, persist
from .worker_stream import invoke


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
            "stream-json",
            "--verbose",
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
            persist(call)
        payload = {k: v for k, v in request.items() if k not in ("instruction", "tools", "schema", "session", "model", "effort")}
        session = request.get("session") or {}
        timeout = request.get("timeout_seconds", self.timeout)
        tools = args[args.index("--tools") + 1].split(",")
        delta = {k: v for k, v in payload.items() if k not in ("context", "prior")}
        resume = session.get("resume", False)
        code, envelope, missing = invoke(args, delta if resume else payload, checkout, timeout, tools,
                                         "resume" if resume else "new")
        # A previous process may have died before the CLI persisted its first turn.
        if code and resume and missing:
            args[args.index("--resume")] = "--session-id"
            code, envelope, _ = invoke(args, payload, checkout, timeout, tools, "session_recovery")
        if code:
            raise RuntimeError(f"worker exited with status {code}")
        if envelope is None:
            raise json.JSONDecodeError("worker omitted its JSON result", "", 0)
        if envelope.get("is_error") or envelope.get("subtype") != "success":
            raise RuntimeError("unsuccessful CLI result")
        return envelope["structured_output"]["response"]
