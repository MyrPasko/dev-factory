import json
import os
import subprocess

from .journal import record_usage
from .privacy import local_environment


class ClaudeWorker:
    """One stateless, read-only CLI session per role. The host applies validated edits."""

    def __init__(self, executable="claude", timeout=180):
        self.executable = executable
        self.timeout = timeout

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
            "--no-session-persistence",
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
        proc = subprocess.run(
            args,
            input=json.dumps({k: v for k, v in request.items() if k not in ("instruction", "tools")}),
            cwd=checkout,
            text=True,
            capture_output=True,
            timeout=self.timeout,
            env=local_environment(os.environ),
        )
        if proc.returncode:
            raise RuntimeError(f"worker exited with status {proc.returncode}")
        envelope = json.loads(proc.stdout)
        record_usage(envelope)
        if envelope.get("is_error") or envelope.get("subtype") != "success":
            raise RuntimeError("unsuccessful CLI result")
        return envelope["structured_output"]["response"]
