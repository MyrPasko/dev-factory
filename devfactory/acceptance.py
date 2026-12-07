"""Check per-criterion conclusions against the current joint evidence."""

from typing import Literal
from pydantic import Field, TypeAdapter

from .contracts import Identifier, Model, ReportError, Text, digest


class Claim(Model):
    criterion: Identifier
    fact: Text
    decision: Literal["proven", "missing", "code_defect", "contract_defect"]
    reason: Text
    scenarios: list[Text] = []
    check: str | None = None
    repo: Identifier | None = None


class StoryReview(Model):
    verdict: Literal["assess"]
    claims: list[Claim] = Field(min_length=1)


SCHEMA = TypeAdapter(StoryReview)


def expected(state):
    return {(clause["criterion"], fact) for clause in state["contract"]["clauses"] for fact in clause["observations"]}


def supported(claim, scenarios):
    refs = claim["scenarios"]
    return (bool(refs) and all(ref in scenarios and scenarios[ref]["passed"] for ref in refs)
            and any(claim["fact"] in scenarios[ref]["facts"] for ref in refs))


def current(state):
    checked = state["checked"]
    if (not checked["passed"] or checked["binding"] != digest([checked["inputs"], checked["evidence"]])
            or checked["inputs"]["contract"] != state["contract"]["revision"]):
        raise ValueError("joint evidence does not match the approved contract")
    identity = digest([checked["inputs"]["revisions"], checked["inputs"]["contract"], checked["evidence"]["packages"],
                       checked["evidence"]["images"], checked["evidence"]["environment"]])
    old = state.get("story_review", {})
    return { (c["criterion"], c["fact"]): c for c in old.get("claims", [])
             if old.get("identity") == identity and c["decision"] == "proven" and
             supported(c, checked["evidence"]["scenarios"]) }, identity


def validate(state, result):
    cached, _ = current(state)
    required = expected(state) - cached.keys()
    claims = result["claims"]
    received = {(c["criterion"], c["fact"]) for c in claims}
    if received != required or len(claims) != len(received):
        raise ReportError("Assess each outstanding criterion observation exactly once.")
    for c in claims:
        if c["decision"] == "proven" and not supported(c, state["checked"]["evidence"]["scenarios"]):
            raise ReportError("Proven observations require matching facts on the tested candidate set.")
        if c["decision"] == "missing" and not c.get("check"):
            raise ReportError("Name the missing fact and the simplest sufficient check.")
        if c["decision"] == "code_defect" and (c.get("repo") not in state["children"] or
                not c["scenarios"] or any(n not in state["checked"]["evidence"]["scenarios"] for n in c["scenarios"])):
            raise ReportError("A code defect needs an assigned repository and evidence.")


def conclude(controller, state, claims):
    cached, identity = current(state)
    combined = [*cached.values(), *claims]
    accepted = all(c["decision"] == "proven" for c in combined) and {
        (c["criterion"], c["fact"]) for c in combined} == expected(state)
    report = {"identity": identity, "binding": state["checked"]["binding"], "claims": combined, "accepted": accepted}
    state["story_review"] = report
    if accepted:
        return "publish", None
    for decision in ("contract_defect", "code_defect"):
        defect = next((c for c in combined if c["decision"] == decision), None)
        if defect:
            return decision, defect
    missing = [c for c in combined if c["decision"] == "missing"]
    optional = controller.profile["integration"]["evidence"].get("optional_scenarios", [])
    requested = state.setdefault("requested_scenarios", [])
    followups = [c["check"] for c in missing if c["check"] in optional and c["check"] not in requested]
    if followups:
        requested.extend(dict.fromkeys(followups))
        return "integrate", None
    return "product_evidence_needed", missing
