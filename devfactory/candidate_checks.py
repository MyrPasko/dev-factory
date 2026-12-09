"""Check capabilities before implementation and execute approved candidate tests."""

import errno
import json
import os
import re
import shutil
from pathlib import Path, PurePosixPath

from .adapters import git
from .contracts import digest
from .jira_snapshot import sha256
from .measure import measure
from .privacy import worker_environment
from .requirements_sources import expected_claims


def relative_path(name):
    path = PurePosixPath(name)
    return (path.as_posix() == name and not path.is_absolute() and ".." not in path.parts
            and not any(part == ".git" for part in path.parts) and path.parts
            and not name.startswith("-") and "\\" not in name and " :: " not in name
            and not any(ord(ch) < 32 or 0xD800 <= ord(ch) <= 0xDFFF for ch in name)
            and all(len(part.encode("utf-8")) <= 255 for part in path.parts))


def capability_errors(profile):
    errors = []
    integration = profile.get("integration", {})
    repositories = profile["repos"].keys() | profile.get("read_only", {}).keys()
    for name, cfg in profile.get("candidate_runners", {}).items():
        lane = cfg.get("joint_lane")
        argv = cfg.get("argv") if lane is None else integration.get("argv")
        prefixes = cfg.get("paths")
        repos = cfg.get("repos")
        if (not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv)
                or not shutil.which(argv[0])
                or (lane is None and (argv.count("{test}") != 1 or argv[0] == "{test}"))
                or (lane is not None and (not isinstance(lane, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", lane)
                                         or "argv" in cfg or integration.get("cwd") not in repositories))
                or not isinstance(prefixes, list) or not prefixes or not all(relative_path(p) for p in prefixes)
                or not isinstance(repos, list) or not repos or not all(isinstance(repo, str) for repo in repos)
                or not set(repos) <= profile["repos"].keys()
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
                         for fact in clause["observations"]
                         if set(clause.get("proof_types", {}).get(fact, [])) == {"scenario"}}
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
        if (binding not in required or binding[0] not in assignments.get(repo, {}).get("criteria", [])
                or (runner.get("joint_lane") and state["kind"] != "product")
                or repo not in runner.get("repos", []) or len(set(paths)) != len(paths)):
            errors.append(f"Candidate check {name} has an invalid observation, runner or repository.")
            continue
        if not all(relative_path(path) for path in paths):
            errors.append(f"Candidate check {name} must list only exact repository-relative test and fixture paths.")
            continue
        if not all(any(PurePosixPath(path).is_relative_to(root) for root in runner["paths"]) for path in paths):
            errors.append(f"Candidate check {name} must use paths authorized for its runner.")
            continue
        bare, sha = tree(repo) if tree else (None, None)
        if bare and not runner.get("create") and any(not git(
                bare, "--literal-pathspecs", "ls-tree", sha, "--", path) for path in paths):
            errors.append(f"Candidate check {name} needs a test or fixture on the base SHA or permission to create it.")
        supplied.add(binding)
    for criterion, observation in sorted(scenario_only - supplied):
        errors.append(f"Select an authorized candidate check for {criterion}, observation {observation}.")
    return errors


def marker(name, check):
    return "DFCHK" + digest([name, check["criterion"], check["observation"]])[:20]


def test_path(check, case_marker=None):
    # Older saved stand plans put a marked test description in the path field.
    path, separator, description = check["test"].partition(" :: ")
    if separator and case_marker and case_marker in description:
        return path
    return check["test"]


def files(check, tree, case_marker=None):
    root = Path(tree).resolve()
    test = test_path(check, case_marker)
    digests = {}
    for path in [test, *check.get("fixtures", [])]:
        path_error = f"{check['repo']}: use an exact repository-relative test or fixture path"
        if not relative_path(path):
            raise ValueError(path_error)
        candidate = root / path
        try:
            if (not candidate.is_file() or candidate.resolve() != candidate
                    or not git(root, "--literal-pathspecs", "ls-files", "--", path)):
                raise ValueError(f"Missing pinned test or fixture: {check['repo']}/{path}")
            contents = candidate.read_bytes()
        except OSError as exc:
            if exc.errno != errno.ENAMETOOLONG:
                raise
            raise ValueError(path_error) from exc
        if path == test and case_marker and case_marker.encode() not in contents:
            raise ValueError(f"{check['repo']}/{path} is missing the approved case marker {case_marker}")
        digests[path] = sha256(contents)
    return digests


def run(controller, state, checks, trees, revisions):
    receipts = {}
    for name, check in checks.items():
        repo = check["repo"]
        root = Path(trees[repo])
        runner = controller.profile["candidate_runners"][check["runner"]]
        receipt = {"name": name, "criterion": check["criterion"], "passed": False, "revisions": revisions,
                   "runner": check["runner"], "test": check["test"], "facts": {}, "files": {}}
        receipts[name] = receipt
        try:
            receipt["files"] = files(check, root)
        except ValueError as exc:
            receipt["diagnostic"] = str(exc)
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
