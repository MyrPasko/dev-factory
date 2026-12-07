import tomllib
from functools import cache
from pathlib import Path, PurePosixPath

from .contracts import ROLES, digest
from .journal import run_process


class RoleConfigError(ValueError):
    pass


@cache
def packaged_models():
    models = {}
    for path in Path(__file__).with_name("role_configs").glob("*.toml"):
        config = tomllib.loads(path.read_text())
        models[config["scope"], config["role"]] = {"model": config["model"], "effort": config["effort"]}
    return models


class RoleConfigs:
    def __init__(self, directory):
        self.configs = {}
        self.blobs = {}
        for path in sorted(Path(directory).glob("*.toml")):
            config = tomllib.loads(path.read_text())
            key = (config["scope"], config["role"])
            if key not in packaged_models():
                raise RoleConfigError(f"unknown role in {path.name}")
            # Older installed profiles inherit any missing model settings from the packaged role.
            config = {**packaged_models()[key], **config}
            model = config["model"]
            if not isinstance(model, str) or not model or model.startswith("-") or any(c.isspace() for c in model):
                raise RoleConfigError(f"invalid model in {path.name}")
            if config["effort"] not in ("low", "medium", "high", "xhigh", "max"):
                raise RoleConfigError(f"invalid effort in {path.name}")
            if key in self.configs or not isinstance(config["system_prompt"], str) or not config["system_prompt"].strip():
                raise RoleConfigError(f"invalid or duplicate prompt in {path.name}")
            tools = config["tools"]
            if not isinstance(tools, list) or any(not isinstance(t, str) or not t.strip() for t in tools):
                raise RoleConfigError(f"invalid tools in {path.name}")
            for paths in config["documents"].values():
                if not isinstance(paths, list) or any(
                    not isinstance(p, str) or not p or str(PurePosixPath(p)) != p or
                    PurePosixPath(p).is_absolute() or ".." in PurePosixPath(p).parts for p in paths
                ):
                    raise RoleConfigError(f"invalid document paths in {path.name}")
            self.configs[key] = config
        expected = {("repository", role) for role in ROLES} | {
            ("product", role) for role in ("planner", "plan_evaluator", "reviewer")}
        if set(self.configs) != expected:
            raise RoleConfigError("profile requires three product and seven repository roles")
        self.version = digest([self.configs[k] for k in sorted(self.configs)])

    def context(self, scope, role, sources):
        config = self.configs[scope, role]
        context = {}
        for repo, (git_dir, revision) in sources.items():
            if repo not in config["documents"]:
                raise RoleConfigError(f"{scope}/{role} has no document list for {repo}")
            context[repo] = []
            for path in config["documents"][repo]:
                key = (str(git_dir), revision, path)
                if key not in self.blobs:
                    result = run_process("git", "role_document", ["git", "-C", str(git_dir), "cat-file", "blob",
                                                                  f"{revision}:{path}"], capture_output=True, timeout=30)
                    if result.returncode:
                        raise RoleConfigError(f"missing {repo}@{revision}:{path}")
                    self.blobs[key] = result.stdout.decode()
                context[repo].append(dict(source=path, revision=revision, text=self.blobs[key]))
        return dict(instruction=config["system_prompt"], tools=config["tools"], context=context,
                    model=config["model"], effort=config["effort"])
