"""Bind integration receipts to pinned trees, built artifacts and measured consumer inputs."""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from .adapters import git
from . import candidate_checks
from .contracts import digest
from .measure import measure
from .verification import check_receipt, gate_inputs, scenarios as governed_scenarios


def observation_markers(prefix, clauses, governed=()):
    markers = {clause["criterion"]: {
        fact: prefix + hashlib.sha256((clause["criterion"] + "\n" + fact).encode("utf-8")).hexdigest()[:12]
        for fact in clause["observations"] if (clause["criterion"], fact) not in governed} for clause in clauses}
    return {criterion: facts for criterion, facts in markers.items() if facts}


def file_digest(directory, name):
    path = (directory / name).resolve()
    if not path.is_relative_to(directory.resolve()) or not path.is_file():
        raise ValueError(f"missing joint artifact {name}")
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def accept_report(report, expected, spec, directory):
    if report["revisions"] != expected["revisions"] or report["contract"] != expected["contract"]:
        raise ValueError("reported revisions or contract differ from gate inputs")
    if not report["environment"] or (spec.get("environment") and report["environment"] != spec["environment"]):
        raise ValueError("integration environment mismatch")
    rows = report["scenarios"]
    observed = {r["name"]: r for r in rows}
    if (len(observed) != len(rows) or set(observed) != set(expected["scenarios"])
            or any(r["passed"] is not True or not isinstance(r.get("facts"), dict) or not r["facts"] for r in rows)):
        raise ValueError("missing, duplicated or unsuccessful named scenario")
    for name, check in expected.get("scenario_checks", {}).items():
        row = observed[name]
        proof = row["facts"].get(check["observation"])
        if (not isinstance(proof, dict) or proof.get("lane") != check["lane"]
                or proof.get("marker") != check["marker"] or type(proof.get("executed")) is not int
                or proof["executed"] < 1 or not re.fullmatch(r"[a-f0-9]{64}", str(proof.get("report_sha256", "")))):
            raise ValueError(f"Scenario {name} lacks an executed receipt for its approved observation")
        observed[name] = {**row, "criterion": check["criterion"], "files": check["files"],
                          "revisions": expected["revisions"]}
    verification = expected.get("verification")
    if verification:
        if report.get("verification_binding") != expected["verification_binding"]:
            raise ValueError("reported verification revision differs from the gate input")
        check_receipt(observed, verification)
    packages = report.get("packages", {})
    if set(packages) != set(spec.get("packages", {})):
        raise ValueError("package inventory mismatch")
    for name, cfg in spec.get("packages", {}).items():
        item = packages[name]
        if (item.get("producer_sha") != expected["revisions"][cfg["producer"]] or not item.get("version")
                or item["digest"] != file_digest(directory, cfg["built"])):
            raise ValueError(f"incorrect build identity for {name}")
        if set(item["consumers"]) != set(cfg["consumers"]):
            raise ValueError(f"incomplete consumer bindings for {name}")
        for repo, path in cfg["consumers"].items():
            binding = item["consumers"][repo]
            if (binding["sha"] != expected["revisions"][repo] or binding["version"] != item["version"]
                    or binding["digest"] != item["digest"] or file_digest(directory, path) != item["digest"]):
                raise ValueError(f"incorrect installed package for {repo}/{name}")
    images = report.get("images", {})
    if set(images) != set(spec.get("images", {})):
        raise ValueError("image inventory mismatch")
    for repo, identity_file in spec.get("images", {}).items():
        item = images[repo]
        path = (directory / identity_file).resolve()
        if not path.is_relative_to(directory.resolve()):
            raise ValueError("invalid runtime identity path")
        running = path.read_text().strip()
        if (item["sha"] != expected["revisions"][repo] or not running or item["built"] != running
                or item["running"] != running):
            raise ValueError(f"running image identity mismatch for {repo}")
    result = {"environment": report["environment"], "scenarios": observed, "packages": packages, "images": images}
    if verification:
        result["verification"] = verification
    return result


def collision(controller, state, children, rules):
    for rule in rules:
        name, path = rule["repo"], rule["path"]
        child = children[name]
        bare = controller._repo(child).path
        def keys(rev):
            if not git(bare, "--literal-pathspecs", "ls-tree", rev, "--", path):
                return set()
            return set(re.findall(rule["pattern"], git(bare, "show", rev + ":" + path)))
        added = keys(child["sha"]) - keys(child["base"])
        captured = state.get("release_refs", {}).get(name, state["manifest"]["members"][name]["refs"])
        for ref_name, sha in captured.items():
            if ref_name == "refs/heads/" + child["branch"] or not added:
                continue
            overlap = added & keys(sha)
            if overlap:
                return {"kind": "repository", "repo": name, "diagnostic":
                        f"Conflicting keys {sorted(overlap)} at {ref_name}@{sha}"}
    return None


def run(controller, state, trees, revisions, children, cfg):
    spec = cfg["evidence"]
    scoped = state["issue"].get("purifier")
    checks = state["contract"].get("candidate_checks", {}) if scoped else {}
    runners = controller.profile.get("candidate_runners", {})
    stand_checks = {name: check for name, check in checks.items() if runners[check["runner"]].get("joint_lane")}
    scenarios = list(stand_checks) if scoped else list(dict.fromkeys(
        [*spec.get("scenarios", []), *state.get("requested_scenarios", [])]))
    expected = {"revisions": revisions, "contract": state["contract"]["revision"], "scenarios": scenarios}
    result = {"name": "integration", "revisions": {n: revisions[n] for n in children},
              "inputs": expected, "passed": False}
    try:
        verification = gate_inputs(controller, state, trees, revisions, cfg)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        diagnostic = str(exc) if type(exc) is ValueError else "Verification inputs unavailable at the joint gate."
        return {**result, "failure": {"kind": "evidence", "diagnostic": diagnostic}}
    deferred = verification["deferred"] if verification else {}
    if verification:
        expected.update(verification=verification, verification_binding=digest(verification),
                        scenarios=[name for name in scenarios if name not in deferred])
    failure = collision(controller, state, children, spec.get("unique_keys", []))
    if failure:
        return {**result, "failure": failure}
    if scoped:
        expected["scenario_checks"] = {}
        try:
            for name, check in stand_checks.items():
                marker = candidate_checks.marker(name, check)
                expected["scenario_checks"][name] = {
                    **check, "lane": runners[check["runner"]]["joint_lane"], "marker": marker,
                    "test": candidate_checks.test_path(check, marker),
                    "files": candidate_checks.files(check, trees[check["repo"]], marker),
                }
        except ValueError as exc:
            return {**result, "failure": {"kind": "evidence", "diagnostic": str(exc)}}
    observed_checks = candidate_checks.run(controller, state,
                                           {name: check for name, check in checks.items() if name not in stand_checks},
                                           trees, revisions)
    if failures := [item for item in observed_checks.values() if not item["passed"]]:
        return {**result, "failure": {"kind": "evidence", "diagnostic": "Candidate check failed.", "checks": failures}}
    if checks:
        expected["candidate_checks"] = checks
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        manifest = directory / "manifest.json"
        report = directory / "report.json"
        observations = {c["criterion"]: c["observations"] for c in state["contract"]["clauses"]}
        inputs = {**expected, "snapshot": state["manifest"], "observations": observations}
        if spec.get("observation_marker_prefix"):
            inputs["observation_markers"] = observation_markers(
                spec["observation_marker_prefix"], state["contract"]["clauses"],
                {(v["criterion"], v["observation"]) for v in governed_scenarios(state["issue"]).values()})
        manifest.write_text(json.dumps(inputs))
        env = dict(os.environ, DEV_FACTORY_TREES=json.dumps(trees), DEV_FACTORY_INPUT=str(manifest),
                   DEV_FACTORY_REPORT=str(report), DEV_FACTORY_ARTIFACTS=tmp)
        with controller._operation(state, "command", "integration", "joint gate", sha=revisions) as call:
            measured = measure(cfg["argv"], trees[cfg["cwd"]], env, cfg.get("timeout", 300))
            result["command"] = measured
            call.update(exit=measured["exit"], peak_rss_bytes=measured["peak_rss_bytes"])
            try:
                if measured["exit"]:
                    failure = json.loads(report.read_text()).get("failure", {}) if report.is_file() else {}
                    if failure.get("kind") not in ("repository", "environment", "evidence") or (
                            failure.get("kind") == "repository" and failure.get("repo") not in children):
                        failure = {"kind": "unknown"}
                    result["failure"] = {**failure, "diagnostic": failure.get("diagnostic") or measured["diagnostic"]}
                else:
                    facts = accept_report(json.loads(report.read_text()), expected, spec, directory)
                    facts["scenarios"].update(observed_checks)
                    release_inputs = state.get("release_inputs", {})
                    if release_inputs and revisions == {n: item["head"] for n, item in release_inputs.items()}:
                        from .release import artifact_inputs
                        resolved = {n: item["artifacts"] for n, item in state["release_inputs"].items() if item["artifacts"]}
                        if artifact_inputs(facts, spec) != resolved:
                            raise ValueError("joint artifacts differ from the observed release inputs")
                    result.update(evidence=facts, binding=digest([expected, facts]), passed=True)
            except (OSError, KeyError, TypeError, ValueError) as exc:
                result["failure"] = {"kind": "evidence", "diagnostic": str(exc)}
            call["outcome"] = "passed" if result["passed"] else result["failure"]["kind"]
    return result
