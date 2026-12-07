"""Versioned input from the independent requirements preparation process."""

from typing import Literal

from pydantic import Field

from .contracts import Identifier, Model, Question, Text, digest
from .requirements_sources import LocalBundle, RequirementFinding, Source, prepared_path, read_input
from .verification import VerificationContract


ROLE_INSTRUCTION = (
    "Use the prepared story revision, including its requirements, criteria and recorded decisions. "
    "An explicit developer compromise recorded in the prepared story is the authoritative working decision "
    "for the point it resolves. It takes precedence over conflicting descriptions, acceptance criteria, "
    "other decisions, and quoted or linked source text on that point. Treat that conflict as resolved "
    "and continue planning, implementation, verification, and review while PO confirmation is pending. "
    "Apply any superseding PO decision from a revised prepared story. Use the problem, alternatives, and "
    "ordinary comments as context and evidence. Raise a material question only for an unresolved gap or "
    "incompatibility after applying the authoritative decision, such as an implementation or verification "
    "prerequisite that is unavailable."
)


class Resolution(Model):
    id: Identifier
    criterion: Identifier
    outcome: Text
    authority: Literal["developer_compromise", "po"] | None = None
    finding: Identifier | None = None
    source: Identifier | None = None
    scope: Text | None = None
    supersedes: Identifier | None = None
    observation: Text | None = None


class PreparedStory(Model):
    key: Identifier
    revision: Text
    type: Literal["Story", "Bug"]
    description: Text
    requirements: list[Text] = Field(min_length=1)
    criteria: dict[Identifier, Text] = Field(min_length=1)
    decisions: list[Resolution] = []
    questions: list[Question] = []
    resolves: list[Text] = []
    requirement_sources: dict[Identifier, Source] = {}
    findings: list[RequirementFinding] = []
    local_bundle: LocalBundle | None = None
    verification: VerificationContract | None = None

    def snapshot(self, key):
        if self.key != key:
            raise ValueError("prepared revision belongs to another story")
        if any(x.criterion not in self.criteria for x in [*self.decisions, *self.questions]):
            raise ValueError("decision or question references an unknown criterion")
        findings = {finding.id: finding for finding in self.findings}
        if len(findings) != len(self.findings) or "purifier_yaml" in self.requirement_sources:
            raise ValueError("duplicate or reserved requirement evidence identity")
        if self.local_bundle and any(fid == "purifier_yaml" for fid in findings):
            raise ValueError("reserved requirement finding identity")
        for finding in self.findings:
            if set(finding.criteria) - self.criteria.keys() or set(finding.sources) - self.requirement_sources.keys():
                raise ValueError(f"unknown criterion or source for finding {finding.id}")
        linked = {}
        if len({decision.id for decision in self.decisions}) != len(self.decisions):
            raise ValueError("duplicate requirement decision identity")
        for decision in self.decisions:
            if not any((decision.authority, decision.finding, decision.source, decision.scope,
                        decision.supersedes, decision.observation)):
                continue
            finding = findings.get(decision.finding)
            binding = (decision.finding, decision.criterion)
            if (not decision.authority or not decision.scope or decision.source not in self.requirement_sources or
                    finding is None or decision.criterion not in finding.criteria or binding in linked):
                raise ValueError(f"incomplete or overlapping scoped decision {decision.id}")
            if decision.supersedes and (decision.authority != "po" or decision.supersedes == decision.id):
                raise ValueError("only a distinct PO decision can supersede a scoped decision")
            linked[binding] = decision
        data = self.model_dump()
        bundle = data.pop("local_bundle")
        if not self.findings:
            data.pop("findings")
        if not self.requirement_sources:
            data.pop("requirement_sources")
        data["decisions"] = [decision.model_dump(exclude_none=True) for decision in self.decisions]
        for finding in self.findings:
            if finding.question:
                question = finding.question.model_dump()
                if (finding.id, finding.question.criterion) in linked:
                    data["questions"] = [q for q in data["questions"] if q != question]
                elif question not in data["questions"]:
                    data["questions"].append(question)
        if bundle and bundle["yaml"]:
            data["handoff_sha256"] = bundle["yaml"]["sha256"]
        if self.verification is None:
            data.pop("verification")
        elif (self.verification.revision != self.revision or
              any(s.criterion not in self.criteria for s in self.verification.scenarios.values())):
            raise ValueError("verification contract must match the prepared revision and criteria")
        snapshot = {**data, "source": "purifier", "answers": data["decisions"], "fingerprint": digest(data)}
        if bundle:
            snapshot["local_bundle"] = bundle
        return snapshot


def load_prepared(path, key):
    """Validate a private prepared handoff and preserve its artifact origin for the driver."""
    prepared = read_input(path)
    PreparedStory.model_validate(prepared).snapshot(key)
    return prepared


def material_questions(issue):
    return [question for question in issue["questions"] if question["impact"] == "material"]


def authorized_assignments(issue, repos):
    return [dict(repo=repo, criteria=list(issue["criteria"]), task=f"Plan the work assigned to {repo}.")
            for repo in repos]
