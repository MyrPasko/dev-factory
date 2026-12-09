"""Validated worker boundary. Roles can propose file contents, never host commands."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Annotated, Literal, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")]
Role = Literal[
    "planner", "plan_evaluator", "executor", "reviewer", "requirements", "test_writer", "polisher"
]
ROLES = {
    "planner": "Propose concrete steps tied to criteria, repository rules and evidence. Incorporate prior feedback and repair history.",
    "plan_evaluator": "Independently evaluate the proposed plan and shared contract against the current criteria and evidence. Explain required revisions.",
    "executor": "Implement the approved plan or assigned repairs only. Supply complete text for changed files relative to this repository.",
    "reviewer": "Review the actual candidate. Reproduce prior findings with their original identifiers. Separate blocking defects from advisory suggestions.",
    "requirements": "Verify each assigned criterion against this candidate and report gaps. Include evidence for every covered criterion.",
    "test_writer": "Add meaningful regression tests for the assigned criteria. Unit tests belong with the service. API suite changes belong in the test repository.",
    "polisher": "Apply necessary repository conventions. Preserve the approved behavior. Return an empty edit list when the candidate already conforms.",
}


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class AssignmentInputs(Model):
    artifacts: dict[Identifier, list[Text]]
    verification: list[Identifier]


class Assignment(Model):
    repo: Identifier
    criteria: Annotated[list[Identifier], Field(min_length=1)]
    task: Text
    requires: list[Identifier] = []
    inputs: AssignmentInputs | None = None


class CandidateCheck(Model):
    criterion: Identifier
    observation: Text
    repo: Identifier
    runner: Identifier
    test: Text
    fixtures: list[Text] = []


class Plan(Model):
    verdict: Literal["propose"]
    steps: Annotated[list[Text], Field(min_length=1)]
    refactor_criteria: list[Identifier] = []
    candidate_checks: dict[Identifier, CandidateCheck] = {}
    evidence: Annotated[list[Text], Field(min_length=1)]


class ProductPlan(Plan):
    contract: Text


class Decision(Model):
    verdict: Literal["accept", "revise", "needs_human"]
    reason: Text


class Edit(Model):
    path: str
    content: str
    op: Literal["write"] = "write"


class Delete(Model):
    path: str
    op: Literal["delete"]


class LocaleEntry(Model):
    key: Annotated[str, StringConstraints(min_length=1)]
    value: str


class AddLocaleKeys(Model):
    path: Literal["public/locales/en-US.json"]
    entries: Annotated[list[LocaleEntry], Field(min_length=1)]
    op: Literal["add_locale_keys"]


class Changes(Model):
    verdict: Literal["complete"]
    edits: list[Edit | Delete | AddLocaleKeys]
    evidence: Annotated[list[Text], Field(min_length=1)]


class PolishChanges(Changes):
    purpose: Literal["conventions", "refactor"] = "conventions"
    criterion: Identifier | None = None


class ReportError(ValueError):
    """A role can correct its report without changing the candidate."""


class Finding(Model):
    id: Identifier
    severity: Literal["blocking", "advisory"]
    kind: Literal["code", "pending_gate"] = "code"
    expected: Text
    observed: Text
    reproduction: Text


class Review(Model):
    verdict: Literal["pass", "repair"]
    findings: list[Finding]
    polish_impact: Literal["mechanical", "behavior", "tests"] | None = None

    @model_validator(mode="after")
    def consistent(self):
        if (self.verdict == "repair") != any(f.severity == "blocking" for f in self.findings):
            raise ValueError("review verdict must match blocking findings")
        if len({f.id for f in self.findings}) != len(self.findings):
            raise ValueError("duplicate finding identity")
        return self


class ContractGap(Model):
    verdict: Literal["contract_gap"]
    reason: Text


class ReuseDecision(Model):
    verdict: Literal["adopt", "implement"]
    reason: Text


class Coverage(Model):
    verdict: Literal["covered", "gap", "plan_gap"]
    evidence: dict[Identifier, Text]


class Question(Model):
    criterion: Identifier
    evidence: Text
    request: Text
    impact: Literal["minor", "material"]
    assumption: Text


class Clarification(Model):
    verdict: Literal["clarify"]
    question: Question


class Dependency(Model):
    verdict: Literal["external"]
    repository: Identifier
    remaining: Text
    evidence: Text


class Stop(Model):
    verdict: Literal["needs_human"]
    reason: Text


PRODUCT_PLAN = TypeAdapter(ProductPlan | Clarification | Dependency | Stop)

RESPONSES = {
    role: TypeAdapter(result | Clarification | Dependency | Stop | ContractGap)
    for role, result in {
        "planner": Plan,
        "plan_evaluator": Decision,
        "executor": Changes,
        "reviewer": Review,
        "requirements": Coverage,
        "test_writer": Changes,
        "polisher": PolishChanges,
    }.items()
}


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Worker(Protocol):
    def run(self, role: str, request: dict, checkout: Path) -> dict: ...


class ContextSource(Protocol):
    def select(self, role: str, repo: str, assignment: dict) -> list[dict]: ...


class LocalContext:
    """Version scoped project material independently for every role request."""

    def __init__(self, entries: list[dict]):
        self.entries = entries

    def select(self, role, repo, assignment):
        return [
            {"source": item["source"], "text": item["text"], "revision": digest(item["text"])}
            for item in self.entries
            if item.get("repo", repo) == repo
            and role in item.get("roles", ROLES)
            and set(item.get("criteria", ())).issubset(assignment["criteria"])
        ]
