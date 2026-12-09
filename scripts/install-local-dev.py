#!/usr/bin/env python3
"""Install a committed Dev Factory release and a checksummed private operator profile."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid
import venv
from pathlib import Path


def call(args, **kw):
    return subprocess.run(args, check=True, **kw)


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def replace_file(path, content, mode):
    temp = path.with_name("." + uuid.uuid4().hex)
    try:
        temp.write_bytes(content)
        temp.chmod(mode)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def build_release(repo, dest, sha, wheelhouse):
    receipt = dest / "installed.json"
    python = dest / "venv" / "bin" / "python"
    if receipt.exists():
        installed = json.loads(receipt.read_bytes())
        if installed["release"] != sha or not python.is_file():
            raise ValueError("inconsistent installed release")
        for name, expected in installed["files"].items():
            if digest(dest / name) != expected:
                raise ValueError(f"installed release file changed: {name}")
        return python
    # A failed initial install has no pointer or attempts referencing this release.
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker = dest / ".installing"
    if any(dest.iterdir()):
        if not marker.is_file() or marker.read_text() != sha:
            raise ValueError("unrecognized nonempty release directory")
        for name in ("source", "venv"):
            if (dest / name).exists():
                shutil.rmtree(dest / name)
    marker.write_text(sha)
    source = dest / "source"
    source.mkdir()
    with tempfile.TemporaryFile() as archive:
        call(["git", "-C", repo, "archive", "--format=tar", sha], stdout=archive)
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:") as tar:
            for member in tar.getmembers():
                if not (member.isdir() or member.isfile()) or not (source / member.name).resolve().is_relative_to(source):
                    raise ValueError("unsupported release archive entry")
            tar.extractall(source, filter="data")
    venv.EnvBuilder(with_pip=True).create(dest / "venv")
    pip = [python, "-I", "-m", "pip", "--disable-pip-version-check"]
    options = ["--no-index", "--find-links", str(wheelhouse)] if wheelhouse else []
    # Install the package from the archived source, even when an older wheel matches its version.
    call([*pip, "install", "--no-cache-dir", *options, source])
    call([*pip, "check"])
    probe = call([python, "-I", "-c",
                  "import importlib.metadata as m, pathlib, devfactory; "
                  "print(m.version('dev-factory')); print(pathlib.Path(devfactory.__file__).parent)"],
                 text=True, capture_output=True).stdout.splitlines()
    installed = Path(probe[1]).resolve()
    if not installed.is_relative_to((dest / "venv").resolve()) or probe[0] != "2.0.0":
        raise ValueError("wrong installed distribution")
    files = {}
    for name in sorted((source / "devfactory").rglob("*")):
        if name.is_file() and name.suffix in (".py", ".toml"):
            packaged = installed / name.relative_to(source / "devfactory")
            if digest(packaged) != digest(name):
                raise ValueError("installed package differs from release: " + name.name)
            files[str(packaged.relative_to(dest))] = digest(packaged)
    launcher = source / "scripts" / "local-dev-driver"
    files[str(launcher.relative_to(dest))] = digest(launcher)
    replace_file(receipt, json.dumps(dict(release=sha, version=probe[0], files=files)).encode(), 0o600)
    marker.unlink()
    return python


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-dev", required=True, type=Path)
    parser.add_argument("--driver-version", choices=("v2", "v3"), default="v2")
    parser.add_argument("--session-directory", type=Path, help="Local Dev working directory when storing the runtime separately")
    parser.add_argument("--profile-source", required=True, type=Path)
    parser.add_argument("--issue", required=True)
    parser.add_argument("--wheelhouse", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if sys.version_info < (3, 11) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", args.issue):
        raise ValueError("Python 3.11+ and a valid issue identifier are required")
    repo = Path(__file__).resolve().parents[1]
    sha = call(["git", "-C", repo, "rev-parse", "--verify", "HEAD^{commit}"], text=True, capture_output=True).stdout.strip()
    call(["git", "-C", repo, "diff", "--quiet", "HEAD", "--", "devfactory", "scripts", "pyproject.toml"])
    local = args.local_dev.resolve(strict=True)
    if not local.is_dir():
        raise ValueError("Local Dev directory is missing")
    session_directory = (args.session_directory or local).resolve(strict=True)
    if not session_directory.is_dir():
        raise ValueError("operator session directory is missing")
    if args.driver_version == "v3" and not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", args.issue):
        raise ValueError("v3 requires a Jira issue key")
    root = local / "local-devfactory" / args.driver_version
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    source = args.profile_source.resolve(strict=True)
    manifest_sha = digest(source / "profile-manifest.json")
    profile = root / "profiles" / manifest_sha
    release = root / "releases" / sha
    with (root / ".install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        python = build_release(repo, release, sha, args.wheelhouse.resolve(strict=True) if args.wheelhouse else None)
        if not profile.exists():
            call([python, "-I", "-m", "devfactory.cli", profile, "install-profile", source])
        # Reinstallations validate every existing asset before moving a deployment pointer.
        verify = """import json, sys
from pathlib import Path
from devfactory.preflight import asset, checksum
from devfactory.prepared import PreparedStory, load_prepared, prepared_path
from devfactory.requirements_sources import declared_assets
from devfactory.profile import read_profile
from devfactory.roles import RoleConfigs
root, issue, expected, version = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
manifest = root / 'profile-manifest.json'
if checksum(manifest) != expected:
    raise ValueError('installed profile manifest changed')
assets = json.loads(manifest.read_bytes())['files']
for name, sha in assets.items():
    if checksum(asset(root, name)) != sha:
        raise ValueError('installed profile asset changed: ' + name)
profile = read_profile(root)
RoleConfigs(profile['role_configs'])
if version == 'v3':
    from devfactory.purifier import JiraHandoff
    from devfactory.services import JiraTransport
    config = profile['jira_handoff']
    JiraHandoff(JiraTransport(config['origin'], ''), config.get('trusted_publishers'))
else:
    path = prepared_path(root, issue)
    snapshot = PreparedStory.model_validate(load_prepared(path, issue)).snapshot(issue)
    declared_assets(snapshot, root, assets, path)
    print(snapshot['fingerprint'])
"""
        result = call([python, "-I", "-c", verify, profile, args.issue, manifest_sha, args.driver_version], text=True, stdout=subprocess.PIPE)
        deployment = dict(issue=args.issue, release=sha, profile=manifest_sha,
                          session_directory=str(session_directory))
        if args.driver_version == "v3":
            deployment["driver_version"] = "v3"
        else:
            deployment["fingerprint"] = result.stdout.strip()
        deployments = root / "deployments"
        deployments.mkdir(exist_ok=True)
        replace_file(root / "driver", (release / "source" / "scripts" / "local-dev-driver").read_bytes(), 0o700)
        replace_file(deployments / (args.issue + ".json"), json.dumps(deployment, indent=2).encode() + b"\n", 0o600)
    print(json.dumps({**deployment, "driver": str(root / "driver")}, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.SubprocessError, KeyError) as exc:
        sys.exit(f"install-local-dev: {exc}")
