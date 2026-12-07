"""Bind named integration scenarios to an approved prepared revision and pinned fixtures."""

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, JsonValue, field_validator, model_validator

from .adapters import git
from .contracts import Identifier, Model, Text, digest
from .journal import run_process
from .preflight import asset, check, checksum
from .snapshot import bare_path


class Approval(Model):
    authority: Literal["product_owner", "verification_owner"]
    reference: Text


class HttpAssertion(Model):
    method: Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    path: Annotated[str, Field(pattern=r"^/[^\s#]*$")]
    status: Annotated[int, Field(ge=100, le=599)]
    response: JsonValue

    @field_validator("path")
    @classmethod
    def origin_form(cls, path):
        if path.startswith("//"):
            raise ValueError("HTTP path must use origin form")
        return path


class Scenario(Model):
    criterion: Identifier
    observation: Text
    evidence_type: Literal["http"]


class RequiredScenario(Scenario):
    disposition: Literal["required"]
    fixture: Identifier
    required_state: dict[Identifier, JsonValue] = Field(min_length=1)
    control: HttpAssertion


class DeferredScenario(Scenario):
    disposition: Literal["deferred"]
    reason: Text
    owner: Text
    follow_up: Text


class VerificationContract(Model):
    schema_version: Literal[1]
    revision: Text
    revises: Text | None = None
    scenarios: dict[Identifier, Annotated[RequiredScenario | DeferredScenario, Field(discriminator="disposition")]] = Field(min_length=1)
    approvals: list[Approval] = []

    @model_validator(mode="after")
    def consistent(self):
        observations = {(item.criterion, item.observation) for item in self.scenarios.values()}
        if len(observations) != len(self.scenarios):
            raise ValueError("a governed observation belongs to exactly one scenario")
        if len({a.authority for a in self.approvals}) != len(self.approvals):
            raise ValueError("duplicate verification approval authority")
        if self.revises == self.revision:
            raise ValueError("verification revision cannot revise itself")
        if any(isinstance(item, DeferredScenario) for item in self.scenarios.values()) and not approved(self.model_dump()):
            raise ValueError("deferral requires product owner and verification owner approval")
        return self


def approved(contract):
    return {a["authority"] for a in contract["approvals"]} == {"product_owner", "verification_owner"}


def scenarios(issue):
    return issue.get("verification", {}).get("scenarios", {})


def affects(previous, incoming, criterion):
    def relevant(issue):
        return {name: item for name, item in scenarios(issue).items() if item["criterion"] == criterion}

    return relevant(previous) != relevant(incoming)


def validate_update(previous, incoming):
    old, new = previous.get("verification"), incoming.get("verification")
    if not old:
        if new and new["revises"] is not None:
            raise ValueError("this run has no earlier verification revision to replace")
        return bool(new)
    if not new:
        raise ValueError("a replacement revision must preserve the governed verification scenarios")
    if new["revises"] not in (None, old["revision"]):
        raise ValueError("verification revision must name the current predecessor")
    if new["scenarios"] == old["scenarios"]:
        return False
    if new["revises"] != old["revision"] or not approved(new):
        raise ValueError("a changed verification contract requires its predecessor and both owner approvals")
    def scope(issue):
        return {name: (item["criterion"], item["observation"], item["evidence_type"])
                for name, item in scenarios(issue).items()}

    if scope(incoming) != scope(previous):
        raise ValueError("changing the scope of governed observations requires a new attempt and profile")
    return True


def plan_errors(plan, issue):
    clauses = {(c["criterion"], fact): c for c in plan["clauses"] for fact in c["observations"]}
    errors = []
    for name, item in scenarios(issue).items():
        identity = (item["criterion"], item["observation"])
        clause = clauses.get(identity)
        proof = clause.get("proof_types", {}).get(item["observation"]) if clause else None
        if not clause or (item["disposition"] == "required" and proof not in (None, ["scenario"])):
            errors.append(f"Bind {name} to the exact criterion and observation in the verification contract.")
    return errors


def runner_identity(controller, cfg):
    label = cfg["evidence"].get("verification_runner")
    spec = controller.profile.get("preflight", {}).get("assets", {}).get(label)
    if spec is None:
        raise ValueError("the profile must declare a checksummed verification_runner asset")
    path = asset(controller.store.root.parent, spec["path"])
    if str(path) not in cfg["argv"] or not path.is_file() or checksum(path) != spec["sha256"]:
        raise ValueError("the integration command must invoke the pinned verification_runner asset")
    return spec["sha256"]


def fixture_binding(controller, state, item, policy):
    cfg = policy.get("fixtures", {}).get(item["fixture"])
    if cfg is None:
        raise ValueError("fixture_not_authorized")
    repo, path = cfg["repo"], cfg["path"]
    if (repo not in state["initial_git"] or set(policy.get("repositories", [])) - state["initial_git"].keys()):
        raise ValueError("repository_not_pinned")
    if not path or "\\" in path or any(part in ("", ".", "..") for part in path.split("/")):
        raise ValueError("fixture_path_invalid")
    sha = state["initial_git"][repo]
    bare = bare_path(controller.store.root, state["id"], repo)
    row = git(bare, "--literal-pathspecs", "ls-tree", sha, "--", path)
    if not row.startswith(("100644 blob ", "100755 blob ")):
        raise ValueError("fixture_missing_at_pinned_revision")
    proc = run_process("git", "verification_fixture", ["git", "-C", str(bare), "cat-file", "blob", f"{sha}:{path}"],
                       capture_output=True, timeout=30)
    if proc.returncode:
        raise ValueError("fixture_unreadable_at_pinned_revision")
    parsed = json.loads(proc.stdout)
    if not isinstance(parsed, dict) or digest(parsed.get("state")) != digest(item["required_state"]):
        raise ValueError("fixture_state_mismatch")
    return {"id": item["fixture"], "repo": repo, "path": path, "base_sha": sha,
            "sha256": hashlib.sha256(proc.stdout).hexdigest()}


def evaluate(controller, state):
    cfg = controller.profile.get("integration", {})
    spec = cfg.get("evidence", {})
    policies = spec.get("scenario_policies", {})
    contract = state["issue"].get("verification")
    if not policies and not contract:
        return None, []
    if not contract or policies.keys() != contract["scenarios"].keys() or set(policies) - set(spec.get("scenarios", [])):
        return None, [{"code": "verification_profile_mismatch", "next_action": "Supply a prepared contract matching the pinned profile, or use a new profile and attempt.",
                       "profile_scenarios": sorted(policies), "revision": state["prepared_revision"]}]
    try:
        runner_sha = runner_identity(controller, cfg)
    except (OSError, KeyError, ValueError):
        return None, [{"code": "verification_runner_unavailable", "next_action": "Restore the pinned runner or install a new checksummed profile."}]
    bound = {"schema_version": 1, "revision": contract["revision"], "digest": digest(contract),
             "runner_sha256": runner_sha, "required": {}, "deferred": {}, "approvals": contract["approvals"]}
    failures, probes = [], {}
    for name, item in contract["scenarios"].items():
        if item["disposition"] == "deferred":
            bound["deferred"][name] = item
            continue
        policy = policies[name]
        try:
            fixture = fixture_binding(controller, state, item, policy)
        except (OSError, RuntimeError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as exc:
            code = str(exc) if type(exc) is ValueError else "fixture_unavailable"
            failures.append({"code": code, "scenario": name, "criterion": item["criterion"], "fixture": item["fixture"],
                             "revision": contract["revision"], "pinned_revisions": state["initial_git"],
                             "next_action": "Select an authorized fixture on the pinned base, approve a scoped deferral, or start a new package."})
            continue
        bound["required"][name] = {**item, "fixture": fixture}
        probes[name] = policy.get("prerequisites", [])
    labels = {label for names in probes.values() for label in names}
    if labels:
        results = {r["check"]: r for r in check(controller, state, integration=True, only=labels)}
        for name, needed in probes.items():
            for label in needed:
                result = results.get(label, {"passed": False, "reason": "verification_probe_unconfigured"})
                if not result["passed"]:
                    failures.append({"code": result["reason"], "scenario": name, "criterion": contract["scenarios"][name]["criterion"],
                                     "prerequisite": label, "revision": contract["revision"],
                                     "next_action": "Restore the required stand prerequisite and resume this run."})
    return bound, failures


def gate_inputs(controller, state, trees, revisions, cfg):
    bound = state.get("verification")
    if bound is None:
        return None
    if bound["runner_sha256"] != runner_identity(controller, cfg):
        raise ValueError("the verification runner changed since feasibility preflight")
    expected = {**bound, "required": {}}
    for name, item in bound["required"].items():
        fixture = item["fixture"]
        root = Path(trees[fixture["repo"]]).resolve()
        path = root / fixture["path"]
        if (path.resolve() != path or not path.is_file() or checksum(path) != fixture["sha256"]):
            raise ValueError(f"authorized fixture changed at the tested revision for {name}")
        expected["required"][name] = {**item, "fixture": {**fixture, "sha": revisions[fixture["repo"]]}}
    return expected


def check_receipt(observed, expected):
    if expected is None:
        return
    for name, item in expected["required"].items():
        row, control = observed[name], item["control"]
        proof = {"type": item["evidence_type"], "fixture": item["fixture"], "precondition": item["required_state"],
                 "request": {k: control[k] for k in ("method", "path")},
                 "response": {"status": control["status"], "body": control["response"]}}
        fact = row["facts"].get(item["observation"], object())
        if item["observation"] not in row["facts"] or digest(fact) != digest(control["response"]) or digest(row.get("proof")) != digest(proof):
            raise ValueError(f"scenario {name} lacks the revision-bound {item['evidence_type']} proof")
