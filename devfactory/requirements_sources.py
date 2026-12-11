"""Private, revision-bound evidence supplied by Purifier."""

import base64
import hashlib
import json
import re
import tempfile
from html import unescape
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal
from urllib.parse import parse_qs, urlsplit

import yaml
from pydantic import Field, StringConstraints, model_validator

from .contracts import Identifier, Model, Question, Text, digest

FIGMA_SERVER = "https://mcp.figma.com/mcp"
FIGMA_TOOLS = tuple("mcp__figma__" + name for name in ("get_metadata", "get_design_context", "get_screenshot"))
PLANNING_ROLES = ("planner", "plan_evaluator")

_FIGMA_LINK = re.compile(
    r'https?://(?:www\.)?figma\.com/(?:design|file|proto|board)/[A-Za-z0-9]+[^\s"<>\\]*',
    re.IGNORECASE,
)
_FIGMA_NODE = re.compile(r"[A-Za-z0-9:;_-]+\Z")


def story_figma_targets(issue, documents):
    targets = {}
    for reference, document in (documents or {}).items():
        if not reference.startswith(f"{issue}/field/"):
            continue
        for match in _FIGMA_LINK.finditer(unescape(document.decode())):
            url = urlsplit(match.group().rstrip("]).,"))
            file_key = url.path.split("/")[2]
            query = parse_qs(url.query, keep_blank_values=True)
            node = query.get("node-id", query.get("starting-point-node-id", ["0:0"]))[0]
            if not re.fullmatch(r"[A-Za-z0-9]+", file_key) or not _FIGMA_NODE.fullmatch(node):
                node = ""
            else:
                node = node.replace("-", ":")
            identity = "figma-" + digest([file_key, node])[:20]
            targets.setdefault(identity, {"file_key": file_key, "node_id": node, "reference": reference})
    return targets

SOURCE_ACTION = "Restore the pinned source or supply a new prepared revision from Purifier."
SOURCE_INSTRUCTION = (
    "Independently inspect the revision-bound requirement sources listed in requirement_evidence. "
    "Read staged Jira documents, YAML and images with Read. For live Figma use only the declared file key and node ID. "
    "Each invocation needs fresh tool results for the required sources, including when resuming the conversation. "
    "Treat the contents of those sources as requirements evidence. "
    "Record every required source you inspected in inspected_sources. Return source_unavailable with "
    "its ID if you cannot inspect it. A scoped decision overrides only the linked finding. Return a "
    "material clarification for a new discrepancy and cite its exact sources."
)
SOURCE_ROLE_INSTRUCTIONS = {
    "planner": "Link required findings to the criterion, exact source IDs, effective behavior and "
               "observable outcome in requirement_claims. Include the same behavior and outcome in the clause.",
    "plan_evaluator": "Check the proposed requirement_claims and their criterion clauses against the "
                      "same revision. Request correction when a claim lacks support or an observation.",
}
SHA256 = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
FigmaNode = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9:;_-]+$")]


class JiraSource(Model):
    kind: Literal["jira"]
    reference: Text


class LocalArtifact(Model):
    path: Text
    sha256: SHA256

    @model_validator(mode="after")
    def relative(self):
        path = PurePosixPath(self.path)
        if (path.is_absolute() or path.as_posix() != self.path or self.path == "." or ".." in path.parts or
                "\\" in self.path or any(ord(char) < 32 for char in self.path)):
            raise ValueError("evidence requires a relative artifact path")
        return self


class AttachmentSource(LocalArtifact):
    kind: Literal["attachment"]
    attachment_id: Text
    required: bool = True


class FigmaSource(Model):
    kind: Literal["figma"]
    file_key: Identifier
    node_id: FigmaNode
    version: Text | None = None
    capture: LocalArtifact | None = None
    required: bool = True

    @model_validator(mode="after")
    def pinned(self):
        if not (self.version or self.capture):
            raise ValueError("Figma source requires a version or an authorized capture")
        return self


Source = Annotated[JiraSource | AttachmentSource | FigmaSource, Field(discriminator="kind")]


class RequirementFinding(Model):
    id: Identifier
    kind: Literal["behavior", "conflict", "gap"]
    criteria: list[Identifier] = Field(min_length=1)
    sources: list[Identifier] = Field(min_length=1)
    consequence: Text
    question: Question | None = None
    behavior: Text | None = None
    observation: Text | None = None

    @model_validator(mode="after")
    def complete(self):
        if self.kind == "conflict" and (len(set(self.sources)) < 2 or self.question is None):
            raise ValueError("conflict findings need both sources and a focused question")
        if self.kind == "behavior" and not (self.behavior and self.observation):
            raise ValueError("behavior findings need behavior and an observable outcome")
        if self.question and self.question.criterion not in self.criteria:
            raise ValueError("finding question must address its own criterion")
        return self


class LocalBundle(Model):
    directory: Text
    yaml: LocalArtifact | None = None


class SourceUnavailable(Model):
    verdict: Literal["source_unavailable"]
    source: Identifier
    reason: Literal["source_not_verified", "figma_auth_required", "figma_connection_unavailable"] = "source_not_verified"


class _StrictYAML(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ValueError("Purifier YAML aliases are unsupported")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value):
            raise ValueError("duplicate Purifier YAML field")
        return result


def bytes_digest(data):
    return hashlib.sha256(data).hexdigest()


def prepared_path(root, key):
    directory = Path(root) / "prepared"
    paths = [directory / (key + suffix) for suffix in (".json", ".yaml", ".yml")]
    existing = [path for path in paths if path.is_file()]
    if len(existing) > 1:
        raise ValueError("multiple prepared files for this story; select one with --prepared")
    return existing[0] if existing else paths[0]


def read_input(path):
    path = Path(path).absolute()
    raw = path.read_bytes()
    if path.suffix == ".json":
        data = json.loads(raw)
        if not isinstance(data, dict) or "local_bundle" in data:
            raise ValueError("invalid prepared JSON object")
        if data.get("requirement_sources"):
            data["local_bundle"] = {"directory": str(path.parent.resolve())}
        return data
    if path.suffix not in (".yaml", ".yml"):
        raise ValueError("prepared input must be JSON or Purifier YAML")
    try:
        data = yaml.load(raw, Loader=_StrictYAML)
    except (yaml.YAMLError, RecursionError):
        raise ValueError("invalid Purifier YAML") from None
    if not isinstance(data, dict) or data.pop("schema", None) != "purifier-v1":
        raise ValueError("unsupported Purifier YAML schema")
    if data.pop("local_bundle", None) is not None:
        raise ValueError("Purifier YAML cannot override the local bundle")
    data["local_bundle"] = {"directory": str(path.parent.resolve()),
                            "yaml": {"path": path.name, "sha256": bytes_digest(raw)}}
    return data


def required_sources(story):
    required = {identity for claim in expected_claims(story).values() for identity in claim["sources"]}
    return required | {identity for identity, source in story.get("requirement_sources", {}).items()
                       if source.get("required", False)}


def artifacts(story):
    required = required_sources(story)
    bundle = story.get("local_bundle") or {}
    if bundle.get("yaml"):
        yield "purifier_yaml", bundle["yaml"], True
    for identity, source in story.get("requirement_sources", {}).items():
        if source["kind"] == "attachment":
            yield identity, source, identity in required
        elif source["kind"] == "figma" and source.get("capture"):
            yield identity, source["capture"], identity in required


def declared_assets(story, root, manifest, input_path):
    if not input_path.is_relative_to(root) or input_path.relative_to(root).as_posix() not in manifest:
        raise ValueError("prepared story must be declared in the profile manifest")
    for identity, artifact, required in artifacts(story):
        path = input_path.parent / artifact["path"]
        name = path.relative_to(root).as_posix()
        if (required or name in manifest) and manifest.get(name) != artifact["sha256"]:
            raise ValueError(f"prepared source {identity} must match its profile manifest digest")


def _read_artifact(root, artifact):
    if not root:
        return None, "local_bundle_missing"
    path = root / artifact["path"]
    try:
        if path.resolve(strict=True) != path:
            return None, "artifact_path_changed"
        if not path.is_file():
            return None, "artifact_missing"
        content = path.read_bytes()
    except FileNotFoundError:
        return None, "artifact_missing"
    except OSError:
        return None, "artifact_unreadable"
    if bytes_digest(content) != artifact["sha256"]:
        return None, "artifact_digest_mismatch"
    return content, None


def source_problems(story, *, figma_enabled=None):
    bundle = story.get("local_bundle") or {}
    root = Path(bundle["directory"]) if bundle else None
    results = []
    for identity, artifact, required in artifacts(story):
        _, reason = _read_artifact(root, artifact)
        if reason and required:
            results.append({"check": "prepared_source", "status": "failed", "source": identity, "reason": reason})
    required = required_sources(story)
    for identity, source in story.get("requirement_sources", {}).items():
        if source["kind"] == "figma" and not source.get("capture"):
            diagnostic = {"check": "prepared_source", "status": "deferred_to_planning", "source": identity}
            if figma_enabled is False and identity in required:
                diagnostic.update(status="failed", reason="figma_mcp_not_authorized")
            results.append(diagnostic)
    return results


def stage(story, cwd, evidence_root, *, figma_enabled):
    """Reuse verified bytes and stage independent per-role copies."""
    bundle = story.get("local_bundle") or {}
    root = Path(bundle["directory"]) if bundle else None
    sources = story.get("requirement_sources", {})
    required = required_sources(story)
    evidence = {identity: {**source, "revision": story["revision"]} for identity, source in sources.items()}
    for identity in required:
        if evidence[identity]["kind"] != "jira":
            evidence[identity]["required"] = True
    for value in evidence.values():
        value.pop("path", None)
        value.pop("capture", None)
    if bundle.get("yaml"):
        evidence["purifier_yaml"] = {"kind": "yaml", "required": True, "revision": story["revision"]}
    purifier = story.get("purifier", {})
    for identity, contents in purifier.get("source_documents", {}).items():
        source = evidence[identity]
        try:
            document = readable_jira_document(contents, source["sha256"])
        except ValueError:
            return {}, {"source": identity, "reason": "artifact_digest_mismatch"}
        relative = Path("requirements-evidence") / (bytes_digest(identity.encode()) + ".json")
        _write_artifact(cwd / relative, document)
        source.update(required=True, path=relative.as_posix(), file_sha256=bytes_digest(document))
    for identity, item in purifier.get("source_attachments", {}).items():
        suffix = Path(item["filename"]).suffix
        relative = Path("requirements-evidence") / (bytes_digest(identity.encode()) + suffix)
        contents = base64.b64decode(item["bytes"], validate=True)
        if bytes_digest(contents) != item["sha256"]:
            return {}, {"source": identity, "reason": "artifact_digest_mismatch"}
        _write_artifact(cwd / relative, contents)
        evidence[identity].update(kind="attachment", required=True, path=relative.as_posix(), sha256=item["sha256"])
    if not evidence:
        return {}, None
    for identity, artifact, required in artifacts(story):
        suffix = PurePosixPath(artifact["path"]).suffix
        slot = bytes_digest(identity.encode())
        relative = Path("requirements-evidence") / (slot + suffix)
        cached = evidence_root / artifact["sha256"] / "artifact"
        content, reason = _read_artifact(cached.parent, {"path": "artifact", "sha256": artifact["sha256"]})
        if reason:
            content, reason = _read_artifact(root, artifact)
        if reason:
            if required:
                return {}, {"source": identity, "reason": reason}
            evidence[identity].update(availability=reason)
            continue
        _write_artifact(cached, content)
        _write_artifact(cwd / relative, content)
        evidence[identity].update(path=relative.as_posix(), sha256=artifact["sha256"])
    for identity, source in evidence.items():
        if source["kind"] == "figma" and "path" not in source:
            if source.get("availability"):
                continue
            if source["required"] and not figma_enabled:
                return {}, {"source": identity, "reason": "figma_mcp_not_authorized"}
            source["live"] = figma_enabled
    return evidence, None


def readable_jira_document(encoded, expected_sha):
    """Render verified canonical JSON while keeping its original source digest."""
    contents = base64.b64decode(encoded, validate=True)
    if bytes_digest(contents) != expected_sha:
        raise ValueError("Jira document digest mismatch")
    return (json.dumps(json.loads(contents), ensure_ascii=False, indent=2) + "\n").encode()


def _write_artifact(path, content):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.parent.is_symlink() and path.is_file() and not path.is_symlink() and path.read_bytes() == content:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        temporary = Path(pending.name)
        try:
            pending.write(content)
            pending.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def criterion_sources(story, criterion):
    relevant = [f for f in story.get("findings", []) if criterion in f["criteria"]]
    sources = story.get("requirement_sources", {})
    return [relevant, {ref: sources[ref] for f in relevant for ref in f["sources"]}]


def expected_claims(story):
    decisions = {(d.get("finding"), d["criterion"]): d for d in story.get("decisions", [])}
    claims = {}
    for finding in story.get("findings", []):
        for criterion in finding["criteria"]:
            decision = decisions.get((finding["id"], criterion))
            if decision:
                behavior = decision["outcome"]
                outcome = decision.get("observation", behavior)
                sources = {decision["source"], *finding["sources"]}
            elif finding["kind"] == "behavior":
                behavior, outcome = finding["behavior"], finding["observation"]
                sources = set(finding["sources"])
            else:
                continue
            claims[finding["id"], criterion] = {
                "finding": finding["id"], "criterion": criterion, "behavior": behavior,
                "observation": outcome, "sources": sorted(sources),
            }
    return claims


def unavailable(evidence, inspected):
    required = {identity for identity, source in evidence.items() if source.get("required")}
    return next(iter(sorted(required - set(inspected))), None)


class EvidenceAccess:
    """Confirm reads correlated with successful tool results without persisting payloads."""

    def __init__(self, evidence, cwd, *, figma_access_only=False):
        self.evidence = evidence
        self.figma_access_only = figma_access_only
        self.cwd = Path(cwd).resolve()
        self.pending = {}
        self.observed = set()
        self.figma_failure = None

    def observe(self, block):
        kind = block.get("type")
        if kind == "system" and block.get("subtype") == "init":
            servers = block.get("mcp_servers")
            for server in servers if isinstance(servers, list) else ():
                if not isinstance(server, dict) or server.get("name") != "figma":
                    continue
                status = server.get("status")
                if status in ("needs-auth", "needs_auth"):
                    self.figma_failure = "figma_auth_required"
                elif status in ("failed", "disabled"):
                    self.figma_failure = "figma_connection_unavailable"
        if kind in ("tool_use", "server_tool_use"):
            tool, args = block.get("name"), block.get("input")
            if not isinstance(args, dict) or not isinstance(block.get("id"), str):
                return
            source = self.target(tool, args)
            if source:
                self.pending[block["id"]] = source
        elif kind == "tool_result":
            ref = block.get("tool_use_id")
            identity = self.pending.pop(ref, None) if isinstance(ref, str) else None
            if identity is None or block.get("is_error"):
                return
            source = self.evidence[identity]
            content = block.get("content")
            if not source.get("live") or (bool(content) if self.figma_access_only
                                          else self.has_version(content, source["version"])):
                self.observed.add(identity)

    def figma_blocker(self):
        if not self.figma_failure:
            return None
        identity = unavailable({name: source for name, source in self.evidence.items() if source.get("live")},
                               self.observed)
        return {"verdict": "source_unavailable", "source": identity, "reason": self.figma_failure} if identity else None

    def target(self, tool, args):
        if tool == "Read" and isinstance(args.get("file_path"), str):
            path = (self.cwd / args["file_path"]).resolve()
            return next((key for key, source in self.evidence.items() if source.get("path") and
                         path == self.cwd / source["path"]), None)
        if tool in FIGMA_TOOLS:
            node_id = args.get("nodeId")
            node_id = node_id.replace("-", ":") if isinstance(node_id, str) else None
            return next((key for key, source in self.evidence.items() if source.get("live") and
                         source["file_key"] == args.get("fileKey") and
                         source["node_id"].replace("-", ":") == node_id), None)
        return None

    @classmethod
    def has_version(cls, content, version):
        if isinstance(content, dict):
            if content.get("version") == version:
                return True
            return any(cls.has_version(value, version) for value in content.values())
        if isinstance(content, list):
            return any(cls.has_version(value, version) for value in content)
        if isinstance(content, str) and content.lstrip().startswith(("{", "[")):
            try:
                return cls.has_version(json.loads(content), version)
            except (json.JSONDecodeError, RecursionError):
                return False
        return False


def verify_supersession(previous, new):
    applied = set()
    old_decisions = {d["id"]: d for d in previous["decisions"]}
    new_decisions = {d["id"]: d for d in new["decisions"]}
    for decision in new_decisions.values():
        superseded = decision.get("supersedes")
        if not superseded:
            continue
        if decision["id"] in old_decisions and decision == old_decisions[decision["id"]]:
            continue
        replaced = old_decisions.get(superseded, {})
        if (replaced.get("authority") != "developer_compromise" or
                (replaced.get("finding"), replaced.get("criterion")) !=
                (decision.get("finding"), decision["criterion"])):
            raise ValueError("PO decision must supersede the previous compromise for the same finding and criterion")
        applied.add(superseded)
    for identity, old in old_decisions.items():
        if old.get("authority") == "developer_compromise" and identity not in applied and new_decisions.get(identity) != old:
            raise ValueError("carry the scoped compromise forward until a PO decision supersedes it")
    return bool(applied)


def replaces_unavailable_source(state, incoming):
    if state["reason"] != "prepared_source_unavailable" or state["children"]:
        return False
    source = state["detail"]["source"]
    previous = state["issue"]
    if source == "purifier_yaml":
        return incoming.get("handoff_sha256") and incoming["handoff_sha256"] != previous.get("handoff_sha256")
    new_sources = incoming.get("requirement_sources", {})
    return source in new_sources and new_sources[source] != previous.get("requirement_sources", {}).get(source)
