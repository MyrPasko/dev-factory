#!/usr/bin/env python3
"""Explicitly install the reviewed personal Claude Code start skill."""

import argparse
import json
import os
import tempfile
from pathlib import Path


def replace(path, contents):
    if path.is_file() and path.read_bytes() == contents:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        temporary = Path(pending.name)
        try:
            pending.write(contents)
            pending.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--driver", type=Path, help="Register an already installed v3 driver")
    target.add_argument("--local-dev", type=Path, help="Register a Local Dev root for a future v3 deployment")
    parser.add_argument("--claude-config", type=Path, default=Path(os.environ.get(
        "CLAUDE_CONFIG_DIR") or Path.home() / ".claude"))
    args = parser.parse_args()
    if args.local_dev:
        local_dev = args.local_dev.resolve(strict=True)
        if not local_dev.is_dir():
            parser.error("select an existing Local Dev directory")
        driver = local_dev / "local-devfactory" / "v3" / "driver"
    else:
        driver = args.driver.resolve(strict=True)
    if args.driver and (driver.name != "driver" or driver.parent.name != "v3" or driver.parent.parent.name != "local-devfactory"
            or not driver.is_file() or not os.access(driver, os.X_OK)
            or not any((driver.parent / "deployments").glob("*.json"))):
        parser.error("select an installed Local Dev v3 driver with a registered deployment")
    source = Path(__file__).resolve().parents[1] / "integrations" / "claude" / "SKILL.md"
    dest = args.claude_config.expanduser().resolve() / "skills" / "dev-factory-start"
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    replace(dest / "driver.json", (json.dumps({"driver": str(driver)}) + "\n").encode())
    replace(dest / "SKILL.md", source.read_bytes())
    print(dest / "SKILL.md")


if __name__ == "__main__":
    main()
