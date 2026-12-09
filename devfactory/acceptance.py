"""Check per-criterion conclusions against the current joint evidence."""

from typing import Literal
from pydantic import Field, TypeAdapter

from .contracts import Identifier, Model, ReportError, Text, digest
from .planning import Source, source_errors


class GateReference(Model):
    repo: Identifier
    sha: Text
    command: Text
    path: str | None = None
    case: str | None = None


class Claim(Model):
    criterion: Identifier
    fact: Text
    decision: Literal["proven", "missing", "code_defect", "contract_defect"]
    reason: Text
    scenarios: list[Text] = []
    sources: list[Source] = []
    gates: list[GateReference] = []
    check: str | None = None
    repo: Identifier | None = None


class StoryReview(Model):
    verdict: Literal["assess"]
    claims: list[Claim] = Field(min_length=1)


SCHEMA = TypeAdapter(StoryReview)


def expected(state):
    deferred = (state.get("verification") or {}).get("deferred", {})
    return ({(clause["criterion"], fact) for clause in state["contract"]["clauses"] for fact in clause["observations"]}
            - {(item["criterion"], item["observation"]) for item in deferred.values()})


def supported(claim, state):
    scenarios = state["checked"]["evidence"]["scenarios"]
    revisions = state["checked"]["inputs"]["revisions"]
    refs = claim["scenarios"]
    required = (state.get("verification") or {}).get("required", {})
    relevant = {name for name, item in required.items()
                if (item["criterion"], item["observation"]) == (claim["criterion"], claim["fact"])}
    kinds = set()
    if refs and all(ref in scenarios and scenarios[ref]["passed"] and
                    scenarios[ref].get("criterion", claim["criterion"]) == claim["criterion"] for ref in refs):
        if any(claim["fact"] in scenarios[ref]["facts"] for ref in refs
               if ref in relevant or not relevant and ref not in required):
            kinds.add("scenario")
    if relevant:
        return "scenario" in kinds
    for field, kind in (("sources", "source"), ("gates", "repository_gate")):
        citations = claim.get(field, [])
        if citations and all(c["sha"] == revisions.get(c["repo"]) for c in citations):
            kinds.add(kind)
    allowed = {"source", "repository_gate", "scenario"}
    for clause in state["contract"]["clauses"]:
        if clause["criterion"] == claim["criterion"] and claim["fact"] in clause.get("proof_types", {}):
            allowed &= set(clause["proof_types"][claim["fact"]])
    return bool(kinds & allowed)


def current(state):
    checked = state["checked"]
    if (not checked["passed"] or checked["binding"] != digest([checked["inputs"], checked["evidence"]])
            or checked["inputs"]["contract"] != state["contract"]["revision"]):
        raise ValueError("joint evidence does not match the approved contract")
    identity = digest([checked["inputs"]["revisions"], checked["inputs"]["contract"], checked["evidence"]["packages"],
                       checked["evidence"]["images"], checked["evidence"]["environment"]])
    if state.get("verification"):
        verification = checked["inputs"].get("verification", {})
        if (verification.get("digest") != state["verification"]["digest"]
                or checked["evidence"].get("verification") != verification):
            raise ValueError("joint evidence does not match the approved verification revision")
        identity = digest([identity, checked["inputs"]["verification_binding"]])
    old = state.get("story_review", {})
    return { (c["criterion"], c["fact"]): c for c in old.get("claims", [])
             if old.get("identity") == identity and c["decision"] == "proven" and
             supported(c, state) }, identity


def validate(controller, state, result, directory, sources):
    cached, _ = current(state)
    required = expected(state) - cached.keys()
    claims = result["claims"]
    received = {(c["criterion"], c["fact"]) for c in claims}
    if received != required or len(claims) != len(received):
        raise ReportError("Assess each outstanding criterion observation exactly once.")
    for c in claims:
        errors = source_errors(c["sources"], sources, directory)
        if errors:
            raise ReportError(" ".join(errors))
        for ref in c["gates"]:
            child_id = state["children"].get(ref["repo"])
            gate = controller.status(child_id)["checked"] if child_id else {}
            rows = [r for r in gate.get("commands", []) if r["name"] == ref["command"] and r["exit"] == 0]
            if not gate.get("passed") or gate.get("sha") != ref["sha"] or not rows:
                raise ReportError("Repository check citation must identify a passing command on the current candidate.")
            if ref.get("case") and not any(ref["case"] in r.get("cases", {}).get(ref.get("path"), {}) for r in rows):
                raise ReportError("The cited case is absent from the command receipt.")
        if c["decision"] == "proven" and not supported(c, state):
            raise ReportError("Proven observations require relevant, revision-bound evidence of an accepted type.")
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
    if state.get("verification"):
        report["verification_revision"] = state["verification"]["revision"]
        report["deferred"] = state["verification"]["deferred"]
    state["story_review"] = report
    if accepted:
        return "publish", None
    for decision in ("contract_defect", "code_defect"):
        defect = next((c for c in combined if c["decision"] == decision), None)
        if defect:
            return decision, defect
    missing = [c for c in combined if c["decision"] == "missing"]
    if state.get("issue", {}).get("purifier"):
        repair = digest([state["contract"]["revision"], sorted((c["criterion"], c["fact"]) for c in missing)])
        if missing and repair != state.get("planned_evidence_repair"):
            state["planned_evidence_repair"] = repair
            return "contract_defect", {"missing_verification": missing}
        return "product_evidence_needed", missing
    optional = controller.profile["integration"]["evidence"].get("optional_scenarios", [])
    requested = state.setdefault("requested_scenarios", [])
    followups = [c["check"] for c in missing if c["check"] in optional and c["check"] not in requested]
    if followups:
        requested.extend(dict.fromkeys(followups))
        return "integrate", None
    return "product_evidence_needed", missing


def replan_report(state):
    rows = []
    claims = state.get("story_review", {}).get("claims", [])
    local = state.get("checked", {}).get("candidate_checks", {})
    for requirement, item in state["issue"]["replan_dispositions"].items():
        evidence = [claim for claim in claims if claim["criterion"] == requirement and claim["decision"] == "proven"]
        evidence += [receipt for receipt in local.values() if receipt["criterion"] == requirement and receipt["passed"]]
        rows.append({**item, "evidence": evidence})
    return rows
