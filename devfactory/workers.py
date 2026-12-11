import json
import subprocess
import tempfile
from pathlib import Path

from .journal import active, persist
from .requirements_sources import EvidenceAccess, FIGMA_SERVER, FIGMA_TOOLS, PLANNING_ROLES, unavailable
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

    def probe_figma(self, targets):
        """Check tool results for the linked nodes without accepting a design version."""
        evidence = {identity: {**source, "kind": "figma", "live": True, "required": True}
                    for identity, source in targets.items()}
        request = {
            "scope": "product",
            "requirement_evidence": evidence,
            "instruction": (
                "Run a read-only Figma access check. Call mcp__figma__get_metadata once for each "
                "listed file_key and node_id, using fileKey and nodeId parameters. "
                "Use only those nodes. Return a JSON object with verdict checked. "
                "The driver verifies successful tool results independently."
            ),
            "tools": ["StructuredOutput"],
            "schema": {"type": "object", "properties": {"verdict": {"const": "checked"}},
                       "required": ["verdict"], "additionalProperties": False},
            "timeout_seconds": 90,
        }
        with tempfile.TemporaryDirectory(prefix="devfactory-figma-preflight-") as directory:
            checkout = Path(directory)
            access = EvidenceAccess(evidence, checkout, figma_access_only=True)
            try:
                self.run("planner", request, checkout, access=access)
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
                reason = "figma_probe_unavailable"
            else:
                reason = "figma_source_not_verified"
        return {identity: access.figma_failure or reason for identity in targets if identity not in access.observed}

    def run(self, role, request, checkout, *, access=None):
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
        evidence = request.get("requirement_evidence", {}) if request.get("scope") == "product" and role in PLANNING_ROLES else {}
        figma = any(source.get("live") for source in evidence.values())
        figma_tools = FIGMA_TOOLS[:1] if access and access.figma_access_only else FIGMA_TOOLS
        builtins = request.get("tools", ["Read", "Glob", "Grep", "StructuredOutput"])
        if figma:
            builtins = [name for name in builtins if name in {"Read", "Glob", "Grep", "StructuredOutput"}]
        args = [
            self.executable,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--json-schema",
            json.dumps(schema),
            *self._session_args(request.get("session")),
            "--restricted" if figma else "--safe-mode",
            "--strict-mcp-config",
            "--system-prompt", request["instruction"],
            "--disable-slash-commands",
            "--tools", ",".join(builtins),
            "--permission-mode",
            "dontAsk",
            "--settings",
            json.dumps({"disableAllHooks": True}),
        ]
        if figma:
            config = {"mcpServers": {"figma": {"type": "http", "url": FIGMA_SERVER}}}
            args.extend(["--mcp-config", json.dumps(config), "--allowedTools", ",".join(figma_tools)])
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
            if figma:
                call.update(mcp_mode="restricted", allowed_figma_tools=list(figma_tools))
            persist(call)
        payload = {k: v for k, v in request.items() if k not in ("instruction", "tools", "schema", "session", "model", "effort")}
        session = request.get("session") or {}
        timeout = request.get("timeout_seconds", self.timeout)
        tools = [*builtins, *(figma_tools if figma else ())]
        access = access or (EvidenceAccess(evidence, checkout) if evidence else None)
        observation = {"observer": access.observe} if access else {}
        delta = {k: v for k, v in payload.items() if k not in ("context", "prior")}
        resume = session.get("resume", False)
        code, envelope, missing = invoke(args, delta if resume else payload, checkout, timeout, tools,
                                         "resume" if resume else "new", **observation)
        # A previous process may have died before the CLI persisted its first turn.
        if code and resume and missing:
            args[args.index("--resume")] = "--session-id"
            code, envelope, _ = invoke(args, payload, checkout, timeout, tools, "session_recovery", **observation)
        if code:
            blocker = access.figma_blocker() if access else None
            if blocker:
                return blocker
            raise RuntimeError(f"worker exited with status {code}")
        if envelope is None:
            raise json.JSONDecodeError("worker omitted its JSON result", "", 0)
        if envelope.get("is_error") or envelope.get("subtype") != "success":
            raise RuntimeError("unsuccessful CLI result")
        response = envelope["structured_output"]["response"]
        if access and call is not None:
            call["observed_requirement_sources"] = sorted(access.observed)
            persist(call)
        if access and isinstance(response, dict) and response.get("verdict") in ("propose", "accept"):
            blocker = access.figma_blocker()
            if blocker:
                return blocker
            missing = unavailable(evidence, access.observed)
            if missing:
                if call is not None:
                    call["unobserved_requirement_source"] = missing
                    persist(call)
                return {"verdict": "source_unavailable", "source": missing}
        return response
