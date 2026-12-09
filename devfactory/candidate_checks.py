"""Check capabilities before implementation and execute approved candidate tests."""

import json
import os
import shutil
from pathlib import Path, PurePosixPath

from .adapters import git
from .jira_snapshot import sha256
from .measure import measure
from .privacy import worker_environment
from .requirements_sources import expected_claims


def relative_path(name):
    path = PurePosixPath(name)
    return (path.as_posix() == name and not path.is_absolute() and ".." not in path.parts
            and not any(part == ".git" for part in path.parts) and path.parts
            and not name.startswith("-") and "\\" not in name and not any(ord(ch) < 32 for ch in name))


def capability_errors(profile):
    errors = []
    for name, cfg in profile.get("candidate_runners", {}).items():
        argv = cfg.get("argv")
        prefixes = cfg.get("paths")
        if (not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv)
                or argv.count("{test}") != 1 or argv[0] == "{test}" or not shutil.which(argv[0])
                or not isinstance(prefixes, list) or not prefixes or not all(relative_path(p) for p in prefixes)
                or not cfg.get("repos") or not set(cfg["repos"]) <= profile["repos"].keys()
                or type(cfg.get("create", False)) is not bool):
            errors.append(f"Candidate runner {name} has no usable command, authorized repositories or paths.")
    return errors


def plan_errors(controller, state, plan, *, tree=None):
    if not state["issue"].get("purifier"):
        return []
    checks = plan.get("candidate_checks", {})
    profile = controller.profile
    runners = profile.get("candidate_runners", {})
    errors = []
    assignments = {a["repo"]: a for a in plan.get("assignments", state["assignments"])}
    required = {(claim["criterion"], claim["observation"]) for claim in expected_claims(state["issue"]).values()}
    supplied = set()
    if state["kind"] == "product":
        scenario_only = {(clause["criterion"], fact) for clause in plan.get("clauses", [])
                         for fact in clause["observations"] if clause.get("proof_types", {}).get(fact) == ["scenario"]}
        for clause in plan.get("clauses", []):
            if set(clause["observations"]) - clause.get("proof_types", {}).keys():
                errors.append(f"Specify sufficient proof for every observation of {clause['criterion']}.")
        required = {(clause["criterion"], fact) for clause in plan.get("clauses", []) for fact in clause["observations"]}
    else:
        scenario_only = required
    for name, check in checks.items():
        repo = check["repo"]
        binding = (check["criterion"], check["observation"])
        runner = runners.get(check["runner"], {})
        paths = [check["test"], *check.get("fixtures", [])]
        if (name in profile.get("integration", {}).get("evidence", {}).get("scenarios", [])
                or name in profile.get("integration", {}).get("evidence", {}).get("optional_scenarios", [])
                or binding not in required or binding[0] not in assignments.get(repo, {}).get("criteria", [])
                or repo not in runner.get("repos", []) or len(set(paths)) != len(paths)):
            errors.append(f"Candidate check {name} has invalid observation, name, runner or repository.")
            continue
        if not all(relative_path(p) and any(PurePosixPath(p).is_relative_to(root) for root in runner["paths"])
                   for p in paths):
            errors.append(f"Candidate check {name} must use paths authorized for its runner.")
            continue
        bare, sha = tree(repo) if tree else (None, None)
        if bare and not runner.get("create") and any(not git(
                bare, "--literal-pathspecs", "ls-tree", sha, "--", path) for path in paths):
            errors.append(f"Candidate check {name} needs a test or fixture on the base SHA or permission to create it.")
        supplied.add(binding)
    configured_scenarios = profile.get("integration", {}).get("evidence", {}).get("scenarios")
    if state["kind"] == "product" and configured_scenarios:
        # The existing joint runner can observe these requirements. Product Review
        # still requires the exact fact in a passing named receipt.
        scenario_only.clear()
    for criterion, observation in sorted(scenario_only - supplied):
        errors.append(f"Select an authorized candidate check for {criterion}, observation {observation}.")
    return errors


def run(controller, state, checks, trees, revisions):
    receipts = {}
    for name, check in checks.items():
        repo = check["repo"]
        root = Path(trees[repo])
        runner = controller.profile["candidate_runners"][check["runner"]]
        paths = [check["test"], *check.get("fixtures", [])]
        receipt = {"name": name, "criterion": check["criterion"], "passed": False, "revisions": revisions,
                   "runner": check["runner"], "test": check["test"], "facts": {}, "files": {}}
        receipts[name] = receipt
        for path in paths:
            candidate = root / path
            if (not candidate.is_file() or candidate.resolve() != candidate or not git(
                    root, "--literal-pathspecs", "ls-files", "--", path)):
                receipt["diagnostic"] = f"Missing pinned test or fixture: {repo}/{path}"
                break
            receipt["files"][path] = sha256(candidate.read_bytes())
        else:
            argv = ["./" + check["test"] if arg == "{test}" else arg for arg in runner["argv"]]
            env = worker_environment(dict(os.environ, DEV_FACTORY_TREES=json.dumps({n: str(v) for n, v in trees.items()}),
                                          DEV_FACTORY_CANDIDATE_SHAS=json.dumps(revisions),
                                          DEV_FACTORY_CHECK_FIXTURES=json.dumps(check.get("fixtures", []))))
            with controller._operation(state, "command", "candidate_check", name, sha=revisions) as call:
                call["test_inputs"] = receipt["files"]
                result = measure(argv, root, env, runner.get("timeout", 120))
                call.update(exit=result["exit"], outcome="passed" if result["exit"] == 0 else "failed")
            receipt["exit"] = result["exit"]
            intact = all(git(path, "rev-parse", "HEAD") == revisions[member] and
                         not git(path, "status", "--porcelain", "--untracked-files=no")
                         for member, path in trees.items())
            receipt["passed"] = result["exit"] == 0 and intact
            if receipt["passed"]:
                receipt["facts"] = {check["observation"]: True}
            else:
                receipt["diagnostic"] = ("Candidate check changed its pinned inputs" if not intact else
                                         "Authorized candidate check failed or could not run")
    return receipts
