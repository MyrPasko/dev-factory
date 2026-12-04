"""Reconcile open pull requests, current refs and consumer identities after local acceptance."""

import json
import os

from .adapters import git, ref
from .contracts import digest
from .journal import run_process
from .privacy import local_environment


def capture_refs(bare, remote):
    prefix = "refs/devfactory/release/"
    git(bare, "fetch", "--atomic", "--prune", "--no-tags", "--", remote,
        "+refs/heads/*:" + prefix + "heads/*", "+refs/tags/*:" + prefix + "tags/*")
    rows = git(bare, "for-each-ref", "--format=%(refname) %(objectname)", prefix)
    return {"refs/" + key.removeprefix(prefix): sha for key, sha in (row.split() for row in rows.splitlines())}


def prepare(controller, state, children):
    state.setdefault("local_delivery", {"checked": state["checked"], "revisions":
                     {c["repo"]: c["sha"] for c in children}, "story_review": state.get("story_review")})
    state["release_status"] = "preparing"
    controller.store.save(state)
    for child in children:
        name, branch, sha = child["repo"], child["branch"], child["sha"]
        if sha == child["base"] and name not in state["publications"]:
            continue
        previous = state["publications"].get(name)
        receipt = controller.delivery.inspect(name, branch)
        if previous and (receipt is None or previous["url"] != receipt["url"]):
            raise ValueError(f"previous pull request closed or replaced for {name}")
        authorized_update = (previous and receipt and previous["sha"] == receipt["sha"] and
                             receipt["sha"] != sha and child.get("release_work"))
        if receipt is None or authorized_update:
            receipt = controller.delivery.publish(name, branch, sha, controller._repo(child).path)
        state["publications"][name] = receipt
        controller.store.save(state)
    state["next"] = "release"


def observed_artifacts(controller, state, spec, heads):
    if state["kind"] == "repository" and not (spec.get("packages") or spec.get("images")):
        return {}
    command = controller.profile["delivery"].get("observe_inputs")
    if not command:
        if spec.get("packages") or spec.get("images"):
            raise ValueError("release needs an observation of resolved packages and running images")
        return {}
    env = local_environment(os.environ)
    env["DEV_FACTORY_RELEASE_HEADS"] = json.dumps(heads)
    result = run_process("artifact_observer", "release", command, cwd=controller.store.root.parent, env=env,
                         capture_output=True, text=True, timeout=90, check=True)
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or not data.keys() <= state["manifest"]["members"].keys():
        raise ValueError("invalid release artifact observation")
    return data


def artifact_inputs(evidence, spec):
    values = {}
    for name, pkg in evidence.get("packages", {}).items():
        for repo in [spec["packages"][name]["producer"], *pkg["consumers"]]:
            values.setdefault(repo, {}).setdefault("packages", {})[name] = {
                "version": pkg["version"], "digest": pkg["digest"]}
    for repo, image in evidence.get("images", {}).items():
        values.setdefault(repo, {})["image"] = image["running"]
    return values


def inspect(controller, state, members):
    start = state["manifest"]["members"]
    spec = controller.profile.get("integration", {}).get("evidence", {}) if state["kind"] == "product" else {}
    key_repos = {r["repo"] for r in spec.get("unique_keys", [])}
    live, initial, references = {}, {}, {}
    for name, pinned in start.items():
        bare = controller.store.root / "git" / state["id"] / name
        child = members.get(name)
        receipt = None
        if child:
            target = controller.delivery.targets[name]
            remote = target.get("git_remote") or f"https://github.com/{target['repository']}.git"
            branch = child["branch"]
            base = target["base"]
            if name in state["publications"]:
                receipt = controller.delivery.inspect(name, branch)
                if receipt is None or receipt["url"] != state["publications"][name]["url"]:
                    raise ValueError(f"open pull request missing or replaced for {name}")
                state["publications"][name] = receipt
        else:
            config = controller.profile.get("read_only", {}).get(name) or controller.profile["repos"][name]
            remote = config.get("fetch_remote") or config.get("remote") or config["source"]
            base, branch = pinned["base"], None
        refs = capture_refs(bare, remote)
        references[name] = refs
        base_sha = refs["refs/heads/" + base]
        head = receipt["sha"] if receipt else (child["sha"] if child else base_sha)
        if receipt and head != refs.get("refs/heads/" + branch):
            raise ValueError(f"Git and GitHub disagree on {name}'s pull request head")
        local = state["local_delivery"]["revisions"].get(name, pinned["sha"])
        def pertinent(r):
            return {k:v for k,v in r.items() if k != "refs/heads/" + (branch or "")} if name in key_repos else {}
        initial[name] = {"head": local, "base": pinned["sha"], "key_refs": pertinent(pinned["refs"])}
        live[name] = {"head": head, "base": base_sha, "key_refs": pertinent(refs)}
    observed = observed_artifacts(controller, state, spec, {n: v["head"] for n,v in live.items()})
    baseline = artifact_inputs(state["local_delivery"]["checked"].get("evidence", {}), spec)
    if observed.keys() != baseline.keys() and (spec.get("packages") or spec.get("images")):
        raise ValueError("release observation must cover every built and consumed artifact")
    for n in live:
        initial[n]["artifacts"] = baseline.get(n, {})
        live[n]["artifacts"] = observed.get(n, {})
    state["release_refs"] = references
    return initial, live


def reconcile(controller, state):
    children = controller._members(state) if state["kind"] == "product" else [state]
    members = {c["repo"]: c for c in children}
    plan = state.get("release_plan")
    if plan is None:
        initial, live = inspect(controller, state, members)
        previous = state.get("release_inputs", initial)
        changed = [n for n in live if live[n] != previous[n]]
        if not changed:
            for name, child in members.items():
                if child["sha"] != live[name]["head"] or not child["checked"].get("passed") or child["checked"]["sha"] != child["sha"]:
                    raise ValueError("release head lacks repository evidence")
            if state["kind"] == "product":
                checked = state["checked"]
                if (not checked["passed"] or checked["inputs"]["revisions"] != {n:v["head"] for n,v in live.items()}
                        or not state["story_review"]["accepted"] or state["story_review"]["binding"] != checked["binding"]):
                    raise ValueError("release set lacks joint evidence or story acceptance")
            state.update(release_inputs=live, release_status="verified", status="done", next="__end__")
            return
        plan = {"changed": changed, "inputs": live, "identity": digest(live)}
        state.update(release_plan=plan, release_status="pending", release_inputs=live)
        controller.store.save(state)
    affected = set(plan["changed"])
    if state["kind"] == "repository" and affected - members.keys():
        affected.add(state["repo"])
    state["release_dependencies"] = {n: v["head"] for n,v in plan["inputs"].items() if n not in members}
    for name in sorted(affected & members.keys()):
        child = members[name]
        if child.get("release_work") == plan["identity"]:
            continue
        item = plan["inputs"][name]
        bare = controller._repo(child).path
        head_changed = item["head"] != child["sha"]
        if ref(bare, child["branch"]) != item["head"]:
            git(bare, "update-ref", "refs/heads/"+child["branch"], item["head"], child["sha"])
        child.update(sha=item["head"], base=git(bare, "merge-base", item["head"], item["base"]),
                     status="running", reason=None, detail=None, checked={}, release_work=plan["identity"],
                     next="reviewer" if head_changed else "unit")
        if head_changed:
            child.pop("tests_at", None)
            child.pop("polished_at", None)
        if state["kind"] == "product":
            controller.store.save(child)
    state.pop("release_plan", None)
    if state["kind"] == "product":
        state["next"] = "delegate" if affected & members.keys() else "integrate"
