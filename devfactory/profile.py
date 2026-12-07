"""Resolve locations in an installed operator profile without shell expansion."""

import json
from pathlib import Path


def read_profile(directory):
    root = Path(directory).resolve()

    def resolve(value):
        if isinstance(value, dict):
            return {key: resolve(item) for key, item in value.items()}
        if isinstance(value, list):
            return [resolve(item) for item in value]
        if isinstance(value, str):
            return value.replace("{profile}", str(root))
        return value

    profile = resolve(json.loads((root / "profile.json").read_text()))
    if profile.get("role_configs"):
        profile["role_configs"] = str((root / profile["role_configs"]).resolve())
    return profile
