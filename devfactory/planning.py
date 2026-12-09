"""Shared contracts bind planned behavior, participants and observations to pinned evidence."""

from pathlib import Path
from typing import Literal

from pydantic import Field, TypeAdapter

from .requirements_sources import SourceUnavailable, expected_claims
from .delegation import dependency_errors

from .contracts import Assignment, Clarification, Dependency, Identifier, Model, Plan, Stop, Text
from .verification import plan_errors as verification_plan_errors


class Source(Model):
    repo: Identifier
    sha: Text
    path: Text
    quote: Text
    kind: Literal["code", "test"]


class Clause(Model):
    criterion: Identifier
    behavior: Text
    existing: bool
    producer: Identifier
    intermediaries: list[Identifier]
    consumers: list[Identifier]
    actions: dict[Identifier, Literal["change", "verify", "read", "undecided"]]
    observations: list[Text] = Field(min_length=1)
    proof_types: dict[Text, list[Literal["scenario", "source", "repository_gate"]]] = {}
    sources: list[Source]


class RequirementClaim(Model):
    finding: Identifier
    criterion: Identifier
    behavior: Text
    observation: Text
    sources: list[Identifier] = Field(min_length=1)


class SharedPlan(Plan):
    contract: Text
    clauses: list[Clause] = Field(min_length=1)
    assignments: list[Assignment] = Field(min_length=1)
    affected: list[Identifier]
    inspected_sources: list[Identifier] = []
    requirement_claims: list[RequirementClaim] = []


class Evaluation(Model):
    verdict: Literal["accept", "revise"]
    reason: Text
    sources: list[Source] = Field(min_length=1)
    consequences: Text
    corrections: list[Text]
    inspected_sources: list[Identifier] = []


PROPOSAL = TypeAdapter(SharedPlan | Clarification | Dependency | Stop | SourceUnavailable)
EVALUATION = TypeAdapter(Evaluation | Clarification | Stop | SourceUnavailable)


def source_errors(refs, sources, directory):
    errors = []
    for ref in refs:
        repo, path = ref["repo"], ref["path"]
        member = sources.get(repo)
        if not member or member["sha"] != ref["sha"]:
            errors.append(f"Unpinned source {repo}:{path}")
            continue
        root = (Path(directory) / repo).resolve()
        file = (root / path).resolve()
        if not file.is_relative_to(root) or not file.is_file() or ref["quote"] not in file.read_text():
            errors.append(f"Unsupported citation {repo}@{ref['sha']}:{path}")
    return errors


def contract_errors(plan, issue, sources, directory, previous=None):
    errors = []
    clauses = plan["clauses"]
    if {c["criterion"] for c in clauses} != set(issue["criteria"]):
        errors.append("Cover each prepared criterion.")
    expected = expected_claims(issue)
    claims = plan.get("requirement_claims", [])
    claimed = {(claim["finding"], claim["criterion"]): claim for claim in claims}
    if len(claimed) != len(claims) or claimed.keys() - expected.keys():
        errors.append("Use distinct prepared finding and criterion bindings.")
    for key, claim in expected.items():
        supplied = claimed.get(key)
        if (not supplied or (supplied["behavior"], supplied["observation"]) !=
                (claim["behavior"], claim["observation"]) or sorted(supplied["sources"]) != claim["sources"] or
                not any(c["criterion"] == claim["criterion"] and claim["behavior"] in c["behavior"] and
                        claim["observation"] in c["observations"] for c in clauses)):
            errors.append(f"Bind the prepared behavior, exact sources and observation for {key[0]}/{key[1]}.")
    assigned = {a["repo"]: a for a in plan["assignments"]}
    if len(assigned) != len(plan["assignments"]) or not assigned.keys() <= sources.keys():
        errors.append("Assign each authorized repository once.")
    errors.extend(dependency_errors(assigned))
    for name, a in assigned.items():
        if issue.get("purifier") and a.get("inputs") is None:
            errors.append(f"Declare artifact and verification dependencies for {name}, or explicitly declare empty inputs.")
        if sources.get(name, {}).get("access") != "write" or not set(a["criteria"]) <= issue["criteria"].keys():
            errors.append(f"Invalid authorization or criteria for {name}.")
    for c in clauses:
        if c.get("proof_types", {}).keys() - set(c["observations"]) or any(not types for types in c.get("proof_types", {}).values()):
            errors.append(f"Bind evidence types to named observations for {c['criterion']}.")
        parties = {c["producer"], *c["intermediaries"], *c["consumers"]}
        if not parties <= c["actions"].keys() or not c["actions"].keys() <= sources.keys():
            errors.append(f"Resolve every party for {c['criterion']}.")
        for repo, action in c["actions"].items():
            if action == "undecided" or (action == "change" and c["criterion"] not in assigned.get(repo, {}).get("criteria", [])):
                errors.append(f"Resolve {repo}'s assignment for {c['criterion']}.")
        if c["existing"] and {r["kind"] for r in c["sources"]} != {"code", "test"}:
            errors.append(f"Cite code and tests for existing {c['criterion']}.")
        errors.extend(source_errors(c["sources"], sources, directory))
    if previous:
        changed = [c for c in clauses if c not in previous.get("clauses", [])]
        for c in changed:
            if not {c["producer"], *c["intermediaries"], *c["consumers"]} <= set(plan["affected"]):
                errors.append(f"Trace affected participants for {c['criterion']}.")
    return [*errors, *verification_plan_errors(plan, issue)]
