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
from .snapshot import bare_path


def figma_checks(profile, issue, worker=None):
    """Report whether the Figma links in the verified Jira story are readable."""
    targets = issue.get("figma_preflight_targets", {})
    if not targets:
        return []
    actions = {
        "figma_link_invalid": "Replace the malformed link in Jira with a Figma frame link and refresh the Purifier publication.",
        "figma_mcp_not_authorized": "Enable Figma MCP in the approved Local Dev profile, then run doctor.",
        "figma_auth_required": "Run claude mcp login figma on the driver host, authorize the account, then run doctor.",
        "figma_connection_unavailable": "Restore connectivity to the official Figma MCP endpoint, then run doctor.",
        "figma_probe_unavailable": (
            "Run claude auth status on the driver host and restore Claude Code access if needed, then run doctor."
        ),
        "figma_source_not_verified": "Verify that the authorized Figma account can open the linked frame, then run doctor.",
    }
    failures = {identity: "figma_link_invalid" for identity, target in targets.items() if not target["node_id"]}
    valid = {identity: target for identity, target in targets.items() if identity not in failures}
    if valid:
        if profile.get("requirements_sources", {}).get("figma_mcp") is not True:
            failures.update(dict.fromkeys(valid, "figma_mcp_not_authorized"))
        else:
            config = profile.get("worker", {})
            if worker is None and config.get("kind") == "claude":
                from .workers import ClaudeWorker
                worker = ClaudeWorker(config.get("executable", "claude"))
            probe = getattr(worker, "probe_figma", None)
            failures.update(probe(valid) if probe else dict.fromkeys(valid, "figma_probe_unavailable"))
    rows = []
    for identity, target in targets.items():
        row = {"check": "figma_access", "source": target["reference"], "node_id": target["node_id"]}
        if reason := failures.get(identity):
            row.update(status="failed", reason=reason, next_action=actions[reason])
        else:
            row.update(status="passed")
        rows.append(row)
    return rows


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
    git_dir = bare_path(controller.store.root, state["parent"] or state["id"], name)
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


DOCKER_REASONS = frozenset({
    "docker_access_denied", "docker_context_missing", "docker_socket_missing", "docker_engine_unreachable",
    "docker_engine_mismatch", "docker_image_missing", "docker_engine_unavailable", "docker_image_unverified",
})


def docker_failure(result, kind):
    # Read a local diagnostic, but only persist controlled categories.
    lines = (result.stderr or "").strip().splitlines()
    for line in lines:
        label, separator, reason = line.partition("=")
        if separator and label == "DEVFACTORY_PROBE_REASON" and reason in DOCKER_REASONS:
            return reason
    message = "\n".join(lines).lower()
    if any(fragment in message for fragment in ("permission denied", "operation not permitted", "access is denied")):
        return "docker_access_denied"
    if "context" in message and any(fragment in message for fragment in ("context not found", "does not exist",
                                                                          "unable to resolve docker endpoint")):
        return "docker_context_missing"
    if "context" in message and any(fragment in message for fragment in ("must point to", "same engine")):
        return "docker_engine_mismatch"
    if "socket is unavailable" in message or ("no such file or directory" in message and ".sock" in message):
        return "docker_socket_missing"
    if any(fragment in message for fragment in ("cannot connect to the docker daemon", "connection refused",
                                                  "error during connect", "daemon is not running")):
        return "docker_engine_unreachable"
    if kind == "docker_image" and any(fragment in message for fragment in ("no such image", "no such object",
                                                                            "image not found")):
        return "docker_image_missing"
    return kind + ("_unavailable" if kind == "docker_engine" else "_unverified")


def docker_image_probe(argv, docker):
    if not docker or not isinstance(argv, list) or not argv or argv[0] != docker.get("executable", "docker"):
        return False
    context = docker["context"]
    return (argv[1:5] == ["--context", context, "image", "inspect"] or
            argv[1:4] == ["--context=" + context, "image", "inspect"])


def check(controller, state, *, integration=False, only=None, before_snapshot=False):
    profile = controller.profile
    cfg = profile.get("preflight", {})
    directory = controller.store.root.parent
    names = {a["repo"] for a in state["assignments"]}
    results = []

    def observe(name, execute, *, force=False, deferred=None, docker_kind=None):
        if only is not None and name not in only and not force:
            return None
        with controller._operation(state, "command", name, "integration identity" if integration else "preflight") as call:
            try:
                reason = deferred or execute()
            except FileNotFoundError:
                reason = "docker_executable_missing" if docker_kind else name + "_unavailable:FileNotFoundError"
            except PermissionError:
                reason = "docker_executable_denied" if docker_kind else name + "_unavailable:PermissionError"
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                reason = name + "_unavailable:" + type(exc).__name__
            call["outcome"] = reason or "passed"
            status = "deferred" if deferred else "failed" if reason else "passed"
            results.append({"check": name, "passed": not reason, "reason": reason, "status": status})
            return reason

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
        if not before_snapshot:
            for name, target in delivery.get("targets", {}).items():
                if name in names:
                    observe("github_" + name, lambda: github_access(controller, state, name, target))
    docker = cfg.get("docker")
    selected = [spec for spec in cfg.get("probes", [])
                if (only is None or spec["id"] in only)
                and not (spec.get("repository_only") and state.get("kind") == "product")
                and (not spec.get("repos") or names.intersection(spec["repos"]))
                and (integration or not spec.get("integration_only"))
                and (not integration or spec.get("at_integration") or spec.get("integration_only"))]
    required_engine = any(docker_image_probe(spec["argv"], docker) for spec in selected)
    engine_checked = docker and (required_engine or integration or not docker.get("integration_only"))
    engine_reason = None
    if engine_checked:
        def engine():
            result = probe([docker.get("executable", "docker"), "--context", docker["context"],
                            "info", "--format", "{{.ID}}"], directory, "docker_info")
            if result.returncode:
                return docker_failure(result, "docker_engine")
            actual = result.stdout.strip()
            if not actual or actual != docker["engine_id"] or actual == docker.get("shared_engine_id"):
                return "docker_engine_mismatch"
            return None
        engine_reason = observe("docker_engine", engine, force=required_engine, docker_kind="docker_engine")
    for spec in selected:
        direct_image = docker_image_probe(spec["argv"], docker)
        kind = "docker_image" if direct_image else spec.get("diagnostic")
        if kind is not None and kind not in ("docker_engine", "docker_image"):
            raise ValueError("unsupported probe diagnostic")

        def execute():
            result = probe(spec["argv"], directory)
            if result.returncode:
                return docker_failure(result, kind) if kind else spec["id"] + "_failed"
            if "equals" in spec and result.stdout.strip() != spec["equals"]:
                return spec["id"] + "_failed"
            return None

        deferred = "docker_engine_prerequisite_failed" if direct_image and engine_reason else None
        observe(spec["id"], execute, deferred=deferred, docker_kind=kind)
    return results
