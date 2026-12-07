"""Run a Web repository's selected complete test files, typecheck and check-only lint."""

import json
import os
import re
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from .adapters import git
from .measure import measure

TEST_PATH = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")


def changed_tests(tree, base):
    fields = iter(git(tree, "diff", "-z", "--name-status", "--find-renames", base, "HEAD", "--").rstrip("\0").split("\0"))
    changed = {}
    for status in fields:
        if not status:
            continue
        previous = next(fields)
        current = next(fields) if status.startswith("R") else previous
        if status != "D" and TEST_PATH.search(current):
            changed[current] = previous if status != "A" and TEST_PATH.search(previous) else None
    return changed


def inventory(report, root, files):
    found = defaultdict(Counter)
    for case in json.loads(report.read_text()):
        name = Path(case["file"]).resolve().relative_to(root).as_posix()
        if name in files:
            found[name][case["name"].replace(" > ", " ")] += 1
    return found


def completed_cases(report, root):
    completed = {}
    for suite in json.loads(report.read_text())["testResults"]:
        path = Path(suite["name"]).resolve().relative_to(root).as_posix()
        completed[path] = Counter(
            a["fullName"].replace(" > ", " ") for a in suite["assertionResults"] if a["status"] == "passed"
        )
    return completed


def classification(name, result, config):
    if result["exit"] == 0:
        return "passed"
    if result.get("unavailable") or result.get("timed_out") or re.search(r"heap out of memory|ENOMEM|NU1301", result["diagnostic"], re.I):
        return "environment"
    for rule in config.get("failures", []):
        if (rule["command"] == name and rule["kind"] in ("environment", "code", "unrelated_flaky")
                and (rule["kind"] != "unrelated_flaky" or name == "vitest")
                and rule.get("reason") and re.search(rule["pattern"], result["diagnostic"])):
            result["basis"] = rule["reason"]
            return rule["kind"]
    if name == "typecheck" and re.search(r"\bTS\d{4}\b", result["diagnostic"]):
        return "code"
    return "unknown"


def run_gate(controller, state, repo, cfg):
    sha = state["sha"]
    commands = []
    selected = []
    env = dict(os.environ, **cfg.get("env", {}))

    def execute(name, argv, tree):
        with controller._operation(state, "command", name, "repository gate", sha=sha) as call:
            measured = measure(argv, tree, env, cfg.get("timeout", 300))
            measured.update(name=name, argv=argv)
            measured["outcome"] = classification(name, measured, cfg)
            commands.append(measured)
            call.update(exit=measured["exit"], outcome=measured["outcome"], peak_rss_bytes=measured["peak_rss_bytes"])
            return measured

    with repo.checkout(sha) as tree, tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        def collect(root, paths, name):
            if not paths:
                return {}
            report = directory / (name + ".json")
            argv = [a.replace("{report}", str(report)) for a in cfg["list"]]
            result = execute(name, argv + sorted(paths), root)
            if result["exit"]:
                raise ValueError("test discovery failed")
            return inventory(report, root, paths)

        try:
            if cfg.get("prepare") and execute("prepare", cfg["prepare"], tree)["exit"]:
                raise ValueError("candidate setup failed")
            changes = changed_tests(tree, state["base"])
            current = collect(tree, changes, "list_candidate")
            old_paths = {p for p in changes.values() if p}
            old = {}
            if old_paths:
                with repo.checkout(state["base"]) as baseline:
                    if cfg.get("prepare") and execute("prepare_base", cfg["prepare"], baseline)["exit"]:
                        raise ValueError("baseline setup failed")
                    old = collect(baseline, old_paths, "list_base")
            selected = sorted(name for name, old_name in changes.items()
                              if old_name is None or current.get(name, Counter()) - old.get(old_name, Counter()))
            if selected:
                report = directory / "vitest.json"
                argv = [a.replace("{report}", str(report)) for a in cfg["vitest"]]
                result = execute("vitest", argv + selected, tree)
                if result["exit"] == 0:
                    observed = completed_cases(report, tree)
                    if set(observed) != set(selected) or any(observed[n] != current.get(n, {}) for n in selected):
                        raise ValueError("test report did not confirm every case in each selected file")
                    result["cases"] = {n: dict(observed[n]) for n in selected}
        except (OSError, ValueError, TypeError, KeyError) as exc:
            if not any(row["exit"] for row in commands):
                commands.append({"name": "selection", "exit": 1, "outcome": "unknown", "diagnostic": str(exc)})
        execute("typecheck", cfg["typecheck"], tree)
        if any(arg in ("--fix", "--fix-dry-run", "--write") or arg.startswith("--fix=") for arg in cfg["lint"]):
            commands.append({"name": "lint", "exit": 1, "outcome": "unknown", "diagnostic": "lint must run in check mode"})
        else:
            execute("lint", cfg["lint"], tree)
        if git(tree, "rev-parse", "HEAD") != sha or git(tree, "status", "--porcelain"):
            commands.append({"name": "clean_tree", "exit": 1, "outcome": "unknown", "diagnostic": "gate changed the checkout"})
    failures = {r["outcome"] for r in commands if r["exit"]}
    outcome = next((k for k in ("unknown", "environment", "code", "unrelated_flaky") if k in failures), "passed")
    return dict(name="repository", sha=sha, passed=not failures, selected=selected,
                selected_count=len(selected), commands=commands, outcome=outcome)
