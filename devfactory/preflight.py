"""Install a checksummed profile and test dependencies using the driver's runtime."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .privacy import worker_environment
from .journal import run_process
from .roles import RoleConfigs


def asset(root, name):
    path = (root / name).resolve()
    if Path(name).is_absolute() or not path.is_relative_to(root.resolve()):
        raise ValueError("profile asset escapes its directory")
    return path


def checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def install(source, destination):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    files = json.loads((source / "profile-manifest.json").read_text())["files"]
    if "profile.json" not in files or destination.exists() and any(destination.iterdir()):
        raise ValueError("installation needs a declared profile and an empty destination")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        stage = Path(tmp) / "profile"
        stage.mkdir(mode=0o700)
        for name, expected in files.items():
            original, copy = asset(source, name), asset(stage, name)
            if checksum(original) != expected:
                raise ValueError(f"profile checksum mismatch: {name}")
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original, copy)
        cfg = json.loads((stage / "profile.json").read_text())
        RoleConfigs(asset(stage, cfg["role_configs"]))
        for name, spec in cfg.get("preflight", {}).get("assets", {}).items():
            if checksum(asset(stage, spec["path"])) != spec["sha256"]:
                raise ValueError(f"invalid installed {name}")
        shutil.copy2(source / "profile-manifest.json", stage)
        os.replace(stage, destination)


def probe(argv, cwd, purpose="configured_probe"):
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
        raise ValueError("probe requires an argument array")
    return run_process("probe", purpose, argv, cwd=cwd, env=worker_environment(os.environ), capture_output=True,
                       text=True, timeout=30, check=False)


def auth_reason(executable, cwd):
    result = probe([executable, "auth", "status", "--json"], cwd, "claude_auth_status")
    try:
        value = json.loads(result.stdout)["loggedIn"]
    except (ValueError, TypeError, KeyError):
        return "claude_status_unreadable"
    if value is False:
        return "claude_signed_out"
    return None if value is True and result.returncode == 0 else "claude_status_unreadable"


def github_access(controller, state, name, target):
    git_dir = controller.store.root / "git" / (state["parent"] or state["id"]) / name
    sha = state["initial_git"][name]
    cfg = controller.profile["repos"][name]
    branch = cfg["branches"][state["issue"]["type"]].format(issue=state["key"])
    sha = state["manifest"]["members"][name]["refs"].get("refs/heads/" + branch, sha)
    tree = probe(["git", "rev-parse", sha + "^{tree}"], git_dir, "git_rev_parse").stdout.strip()
    commit = probe(["git", "-c", "user.name=Dev Factory", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgSign=false", "commit-tree", tree, "-p", sha, "-m", "preflight"],
                   git_dir, "git_commit_tree")
    if commit.returncode:
        return "git_commit_unavailable"
    slug = target["repository"]
    remote = target.get("git_remote", f"https://github.com/{slug}.git")
    if probe(["git", "push", "--dry-run", "--", remote, commit.stdout.strip()+":refs/heads/"+branch],
             git_dir, "git_dry_run_push").returncode:
        return "git_push_unavailable"
    gh = target.get("gh", "gh")
    lookup = probe([gh, "api", "repos/" + slug], git_dir, "github_permissions")
    if lookup.returncode or not json.loads(lookup.stdout).get("permissions", {}).get("push"):
        return "github_write_unavailable"
    if not target.get("pr_permission_probe"):
        return "github_pr_permission_unconfirmed"
    check = probe(target["pr_permission_probe"], git_dir, "github_pr_permission_probe")
    if check.returncode or check.stdout.strip() != "allowed":
        return "github_pr_permission_unavailable"
    return None


def check(controller, state, *, integration=False):
    profile = controller.profile
    cfg = profile.get("preflight", {})
    directory = controller.store.root.parent
    names = {a["repo"] for a in state["assignments"]}
    results = []

    def observe(name, execute):
        with controller._operation(state, "command", name, "integration identity" if integration else "preflight") as call:
            try:
                reason = execute()
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                reason = name + "_unavailable:" + type(exc).__name__
            call["outcome"] = reason or "passed"
            results.append({"check": name, "passed": not reason, "reason": reason})

    if not integration:
        worker = profile.get("worker", {})
        if worker.get("kind") == "claude":
            observe("claude_auth", lambda: auth_reason(worker.get("executable", "claude"), directory))
        for label, spec in cfg.get("assets", {}).items():
            def verify_asset():
                path = asset(directory, spec["path"])
                if not path.is_file():
                    return label + "_missing"
                if checksum(path) != spec["sha256"]:
                    return label + "_checksum"
                return None
            observe(label, verify_asset)
        delivery = profile.get("delivery", {})
        if delivery.get("kind") == "github":
            for missing in sorted(names - delivery.get("targets", {}).keys()):
                observe("github_" + missing, lambda: "github_target_missing")
        for name, target in delivery.get("targets", {}).items():
            if name in names:
                observe("github_" + name, lambda: github_access(controller, state, name, target))
    docker = cfg.get("docker")
    if docker and (integration or not docker.get("integration_only")):
        def engine():
            result = probe([docker.get("executable", "docker"), "--context", docker["context"],
                            "info", "--format", "{{.ID}}"], directory, "docker_info")
            if result.returncode:
                return "docker_unavailable"
            actual = result.stdout.strip()
            if not actual or actual != docker["engine_id"] or actual == docker.get("shared_engine_id"):
                return "docker_engine_mismatch"
            return None
        observe("docker_engine", engine)
    for spec in cfg.get("probes", []):
        if spec.get("repository_only") and state.get("kind") == "product":
            continue
        if spec.get("repos") and not names.intersection(spec["repos"]):
            continue
        if spec.get("integration_only") and not integration:
            continue
        if integration and not (spec.get("at_integration") or spec.get("integration_only")):
            continue
        def execute():
            result = probe(spec["argv"], directory)
            if result.returncode or ("equals" in spec and result.stdout.strip() != spec["equals"]):
                return spec["id"] + "_failed"
            return None
        observe(spec["id"], execute)
    return results
