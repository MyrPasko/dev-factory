"""Run independent driver and clean Claude Code solutions against one frozen acceptance oracle."""

import argparse
import hashlib
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack
from pathlib import Path

from .adapters import GitRepo, git
from .budget import BudgetStop, Ledger
from .cli import build
from .contracts import Delete, Edit, Identifier, Model, digest
from .fixture import ScriptedWorker, make_fixture
from .journal import COUNTERS, summarize_usage
from .measure import measure
from .preflight import install
from .prepared import PreparedStory, authorized_assignments
from .roles import RoleConfigs
from .workers import ClaudeWorker


class Solution(Model):
    changes: dict[Identifier, list[Edit | Delete]]


def read(path):
    return json.loads(Path(path).read_text())


def save(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as pending:
        json.dump(data, pending, indent=2)
        pending.write("\n")
    os.replace(pending.name, path)


def prepare_arm(root, spec, arm):
    source = Path(spec["profile"])
    profile = read(source / "profile.json")
    directory = root / "profile"
    if (source / "profile-manifest.json").exists():
        install(source, directory)
    else:
        directory.mkdir()
        shutil.copytree(source / profile["role_configs"], directory / "roles")
        profile["role_configs"] = "roles"
    targets = set(spec["targets"])
    if not targets or not targets <= profile["repos"].keys():
        raise ValueError("unknown benchmark assignments")
    profile["repos"] = {n:v for n,v in profile["repos"].items() if n in targets}
    sources = {**profile["repos"], **profile.get("read_only", {})}
    if sources.keys() != spec["revisions"].keys():
        raise ValueError("pin every writable and read-only source")
    for name, cfg in sources.items():
        sha = spec["revisions"][name]
        upstream = Path(cfg["source"])
        upstream = upstream if upstream.is_absolute() else source / upstream
        if git(upstream, "rev-parse", sha + "^{commit}") != sha:
            raise ValueError(f"expected the full pinned commit for {name}")
        bare = root / ("source-" + name + ".git")
        git(root, "init", "--bare", "--quiet", bare)
        git(bare, "fetch", "--no-tags", upstream, sha)
        git(bare, "update-ref", "refs/heads/" + cfg["base"], sha)
        git(bare, "symbolic-ref", "HEAD", "refs/heads/" + cfg["base"])
        cfg.update(source=str(bare), remote=str(bare), fetch_remote=str(bare))
    profile["delivery"] = {"kind":"local"}
    profile["worker"] = {"kind": spec["mode"], "executable": spec.get("executable", "claude")}
    save(directory / "profile.json", profile)
    roles = RoleConfigs(directory / profile["role_configs"])
    # Both arms have the same available tools. Per-role prompts and document ordering belong to the driver.
    permitted = sorted(spec["tools"])
    if set(permitted) != {tool for config in roles.configs.values() for tool in config["tools"]}:
        raise ValueError("the common allowance must match the union of configured tools")
    data = {}
    if spec["mode"] == "synthetic" and arm == "driver":
        data = read(source / "scripts.json")
    return directory, profile, roles, data


def oracle(root, spec, repos, heads, result, *, timeout=None):
    with ExitStack() as stack:
        trees = {name:str(stack.enter_context(repo.checkout(heads[name]))) for name,repo in repos.items()}
        env = dict(os.environ, DEV_FACTORY_TREES=json.dumps(trees))
        before = time.time()
        out = measure([sys.executable, str(root / "oracle.py")], root, env, spec["limits"]["wall_seconds"] if timeout is None else timeout)
        result["checks"].append({"name":"common_oracle", "start":before, "end":time.time(), **out})
        return out["exit"] == 0


def clean_solution(root, spec, profile, roles, result, worker):
    sources = {**profile["repos"], **profile.get("read_only", {})}
    repos = {n:GitRepo(root / ("clean-"+n+".git"), cfg["source"]) for n,cfg in sources.items()}
    heads = dict(spec["revisions"])
    cwd = root / "clean-session"
    cwd.mkdir()
    documents = {}
    for name, repo in repos.items():
        seen = {}
        for config in roles.configs.values():
            for path in config["documents"].get(name, []):
                if path not in seen:
                    seen.update(repo.baseline_text(heads[name], [path]))
                    if path not in seen:
                        raise ValueError(f"missing benchmark rule {name}/{path}")
        documents[name] = seen
        repo.start("comparison", heads[name])
    session = str(uuid.uuid4())
    seen_failures = set()
    feedback = None
    for attempt in range(1, spec["limits"]["calls"] + 1):
        for name, repo in repos.items():
            repo.session_checkout(cwd / name, heads[name])
        request = dict(schema=Solution.model_json_schema(), tools=spec["tools"], context=documents,
                       instruction="Solve the prepared story independently. Return complete edits by authorized repository. Use the common acceptance criteria and the supplied project documents.",
                       scope="clean", role="solve", issue=spec["story"], writable=spec["targets"], revisions=heads,
                       feedback=feedback, session={"id":session,"resume":attempt > 1})
        proposed = Solution.model_validate(worker.run("solve", request, cwd)).model_dump()["changes"]
        if not proposed.keys() <= set(spec["targets"]):
            raise ValueError("clean arm returned edits outside the common scope")
        previous = dict(heads)
        for name, edits in proposed.items():
            heads[name] = repos[name].apply("comparison", heads[name], edits, digest([session, attempt, edits])[:24])
        if oracle(root, spec, repos, heads, result):
            return "passed", heads
        feedback = result["checks"][-1]["diagnostic"]
        if previous == heads or feedback in seen_failures:
            return "failed", heads
        seen_failures.add(feedback)
    return "budget_stop", heads

def run_arm(root, spec, arm):
    result = {"checks": [], "status": "failed", "head": {}, "operator_interventions": 0}
    ledger = Ledger(root / "events.jsonl", spec["limits"], spec["mode"])
    controller = None
    try:
        directory, profile, roles, scripts = prepare_arm(root, spec, arm)
        if spec["mode"] == "claude":
            base_worker = ClaudeWorker(spec.get("executable", "claude"), model=spec["model"], effort=spec["effort"])
        elif arm == "driver":
            base_worker = ScriptedWorker(scripts)
        else:
            class ScriptedClean:
                def run(self, role, request, cwd):
                    return {"changes": spec["synthetic_clean_edits"]}
            base_worker = ScriptedClean()
        worker = ledger.wrap(base_worker)
        if arm == "clean":
            result["status"], result["head"] = clean_solution(root, spec, profile, roles, result, worker)
        else:
            controller = build(directory, worker)
            assignments = authorized_assignments(spec["story"], spec["targets"])
            state = controller.start(spec["story"]["key"], assignments, run="comparison",
                                     product=spec["route"] == "product", prepared=spec["story"])
            if state["status"] == "done":
                members = controller._members(state)
                heads = {**spec["revisions"], **{c["repo"]:c["sha"] for c in members}}
                repos = {n:GitRepo(controller.store.root/"git"/"comparison"/n, ".") for n in heads}
                result["status"] = "passed" if oracle(root, spec, repos, heads, result) else "failed"
                result["head"] = heads
            else:
                result.update(status="paused", reason=state.get("reason"))
    except BudgetStop as exc:
        result.update(status="budget_stop" if "budget" in str(exc) else "incomplete", reason=str(exc))
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
        result.update(status="failed", reason=str(exc))
    finally:
        if controller:
            for row in controller.store.calls("comparison"):
                if row["kind"] == "command" and "duration_ns" in row:
                    start = row["started_ns"]/1e9
                    result["checks"].append({"name":row["name"], "start":start, "end":start+row["duration_ns"]/1e9,
                                             "outcome":row["outcome"], "sha":row["sha"]})
        save(root / "result.json", result)


def elapsed(intervals):
    seconds = 0.0
    last = 0.0
    for start, end in sorted(intervals):
        seconds += max(0.0, end - max(start, last))
        last = max(last, end)
    return seconds


def metrics(root, measured, mode):
    events = [json.loads(line) for line in (root/"events.jsonl").read_text().splitlines()] if (root/"events.jsonl").exists() else []
    start = {r["call"]:r for r in events if r["event"] == "begin"}
    end = {r["call"]:r for r in events if r["event"] == "end"}
    usage = {k: sum(end[i]["usage"][k] for i in start) if all(i in end and k in end[i]["usage"] for i in start)
             else None for k in COUNTERS}
    result = read(root/"result.json") if (root/"result.json").is_file() else {"checks":[],"head":{},
                "status":"budget_stop" if measured.get("timed_out") else "failed", "operator_interventions":0,
                "reason":"wall time limit" if measured.get("timed_out") else measured["diagnostic"]}
    subtotals = {k: sum(r.get("reported_subtotals", r["usage"]).get(k, 0) for r in end.values()) for k in COUNTERS}
    if measured.get("timed_out"):
        result.update(status="budget_stop", reason="wall time limit")
    first_usage = end.get(min(start), {}).get("usage", {}) if start else {}
    first_cache = {k: first_usage.get(k) for k in ("cache_creation_input_tokens", "cache_read_input_tokens")}
    model_wait = elapsed([(r["time"], end[i]["time"]) for i,r in start.items() if i in end])
    check_seconds = elapsed([(r["start"],r["end"]) for r in result["checks"]])
    return {**result, "mode":mode, "tokens":usage, "reported_token_subtotals":subtotals, "worker_calls":len(start),
            "model_calls":0 if mode == "synthetic" else None, "first_call_cache_usage":first_cache,
            "wall_seconds":measured["duration_s"],
            "peak_rss_bytes":measured["peak_rss_bytes"], "check_seconds":check_seconds,
            "worker_wait_seconds":model_wait, "operator_wait_seconds":0, "unfinished_calls":sorted(start.keys()-end.keys()),
            "missing_metrics":[k for k,v in {**usage,"peak_rss_bytes":measured["peak_rss_bytes"]}.items() if v is None]}


def compare_results(arms, threshold):
    driver, clean = arms["driver"], arms["clean"]
    if any(a["status"] != "passed" or a["missing_metrics"] for a in arms.values()):
        return {"outcome":"inconclusive", "reason":"incomplete coverage, budget stop or unequal terminal outcomes"}
    comparisons = {}
    for key in ("wall_seconds", *COUNTERS):
        a = driver.get(key, driver["tokens"].get(key))
        b = clean.get(key, clean["tokens"].get(key))
        comparisons[key] = {"ratio":a/b if b else None, "difference":a-b}
    if driver["mode"] == "synthetic":
        outcome = "synthetic_only"
    elif threshold is None:
        outcome = "measured"
    else:
        outside = any(v["ratio"] is not None and v["ratio"] > threshold for v in comparisons.values())
        zero_difference = any(v["ratio"] is None and v["difference"] for v in comparisons.values())
        outcome = "defer" if outside or zero_difference or driver["operator_interventions"] else "within_threshold"
    return {"outcome":outcome, "comparisons":comparisons}


def profile_identity(spec):
    root = Path(spec["profile"])
    cfg = read(root/"profile.json")
    files = [root/"profile.json", *(root/cfg["role_configs"]).glob("*.toml")]
    if (root/"profile-manifest.json").exists():
        files += [root / name for name in read(root/"profile-manifest.json")["files"]]
    return digest({str(p.relative_to(root)):hashlib.sha256(p.read_bytes()).hexdigest() for p in files})


def provider_identity(executable):
    result = subprocess.run([executable, "auth", "status", "--json"], capture_output=True,
                            text=True, timeout=30)
    status = json.loads(result.stdout)
    if result.returncode or status.get("loggedIn") is not True:
        raise ValueError("live comparison requires an authenticated CLI")
    fields = ("authMethod", "apiProvider", "orgId", "email", "subscriptionType")
    return digest({key: status[key] for key in fields if key in status})


def run_pair(spec, output):
    PreparedStory.model_validate(spec["story"])
    limits = spec["limits"]
    if (spec["mode"] not in ("synthetic","claude") or spec["route"] not in ("product","repository")
            or (spec["route"] == "repository" and len(spec["targets"]) != 1)
            or not all(type(limits.get(k)) in (int,float) and limits[k] > 0 for k in (*COUNTERS,"calls","wall_seconds"))
            or not isinstance(limits["calls"], int) or not spec["model"] or not spec["effort"]):
        raise ValueError("supply explicit common inputs, mode, scope and positive budgets")
    if spec["mode"] == "claude" and "synthetic_clean_edits" in spec:
        raise ValueError("live comparisons require independent solutions")
    first_arm = spec.get("first_arm") or secrets.choice(("driver", "clean"))
    if first_arm not in ("driver", "clean"):
        raise ValueError("first_arm must be driver or clean")
    baseline_exit = spec.get("oracle_baseline_exit", 1)
    if type(baseline_exit) is not int or not 1 <= baseline_exit <= 123:
        raise ValueError("specify the expected failure exit of the unmodified baseline")
    order = [first_arm, "clean" if first_arm == "driver" else "driver"]
    frozen_profile = profile_identity(spec)
    frozen_oracle = Path(spec["oracle"]).read_bytes()
    identity = {k:spec[k] for k in ("mode","story","targets","route","revisions","model","effort","tools","limits")}
    identity.update(profile=frozen_profile, oracle=hashlib.sha256(frozen_oracle).hexdigest(), oracle_baseline_exit=baseline_exit,
                    platform=platform.platform(), python=platform.python_version())
    if spec["mode"] == "claude":
        executable = spec.get("executable", "claude")
        identity["cli"] = subprocess.check_output([executable, "--version"], text=True).strip()
        identity["provider_identity"] = provider_identity(executable)
    output = Path(output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    archive = Path(tempfile.mkdtemp(prefix=output.stem+"-evidence-", dir=output.parent))
    report = {"inputs":identity, "fingerprint":digest(identity), "evidence":archive.name, "arms":{}, "order":order,
              "provider_cache_state":"no provider" if spec["mode"] == "synthetic" else "unobservable before first call"}
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        config = directory/"spec.json"
        save(config, spec)
        baseline = directory / "baseline"
        baseline.mkdir()
        (baseline / "oracle.py").write_bytes(frozen_oracle)
        _, profile, _, _ = prepare_arm(baseline, spec, "baseline")
        configured = {**profile["repos"], **profile.get("read_only", {})}
        repos = {n:GitRepo(cfg["source"], cfg["source"]) for n,cfg in configured.items()}
        control = {"checks":[]}
        oracle(baseline, spec, repos, spec["revisions"], control, timeout=max(30, limits["wall_seconds"]))
        report["baseline_check"] = control["checks"][0]
        if report["baseline_check"]["exit"] != baseline_exit:
            report["comparison"] = {"outcome":"inconclusive", "reason":"oracle did not reproduce the expected baseline failure"}
            save(output, report)
            return report
        for arm in order:
            if spec["mode"] == "claude" and provider_identity(executable) != identity["provider_identity"]:
                raise ValueError("CLI identity changed between arms")
            if profile_identity(spec) != frozen_profile:
                raise ValueError("input profile changed between arms")
            root = directory/arm
            root.mkdir(mode=0o700)
            (root/"oracle.py").write_bytes(frozen_oracle)
            env = dict(os.environ, DEV_FACTORY_PAIR_DEADLINE=str(time.time()+limits["wall_seconds"]))
            measured = measure([sys.executable,"-m","devfactory.compare","_arm",str(root),str(config),arm],
                               root, env, limits["wall_seconds"])
            result = metrics(root, measured, spec["mode"])
            evidence = archive / arm
            evidence.mkdir(mode=0o700)
            if (root / "events.jsonl").is_file():
                shutil.copy2(root / "events.jsonl", evidence / "calls.jsonl")
            for n, sha in result["head"].items():
                base = spec["revisions"][n]
                if sha == base:
                    continue
                bare = (root / ("clean-" + n + ".git") if arm == "clean" else
                        root / "profile" / "state" / "git" / "comparison" / n)
                git(bare, "update-ref", "refs/heads/comparison-result", sha)
                git(bare, "bundle", "create", evidence / (n + ".bundle"), "refs/heads/comparison-result", "^" + base)
            report["arms"][arm] = result
            save(output, report)
    report["comparison"] = compare_results(report["arms"], spec.get("threshold"))
    save(output, report)
    return report

def compare_prepared_context(directory):
    """Measure two representations of one prepared story using the scripted product workflow."""
    directory = make_fixture(directory)
    profile_file = directory / "profile.json"
    save(profile_file, {**read(profile_file), "delivery": {"kind": "review"}})
    prepared = read(directory / "prepared" / "DEMO-1.json")
    background = "The synthetic list preserves the order returned by the service."
    prepared["description"] = "\n\n".join([prepared["description"], *([background] * 6)])
    issue = PreparedStory.model_validate(prepared).snapshot(prepared["key"])
    controller = build(directory)
    worker = controller.worker
    arms = {}

    class ContextArm:
        def __init__(self, compact):
            self.compact = compact
            self.roles = {}

        def run(self, role, request, checkout):
            if request["scope"] == "product" and role in ("planner", "plan_evaluator"):
                story = request["issue"]
                if self.compact:
                    sections = story["description"].split("\n\n")
                    story = {**story, "description": "\n\n".join(dict.fromkeys(sections))}
                self.roles[role] = {
                    "story_bytes": len(json.dumps(story).encode()),
                    "model": request["model"], "effort": request["effort"],
                    "story_fingerprint": story["fingerprint"],
                    "revisions": {name: source["sha"] for name, source in request["sources"].items()},
                }
                request = {**request, "issue": story}
            return worker.run(role, request, checkout)

    try:
        assignments = read(directory / "assignments.json")
        for variant in ("full", "compact"):
            controller.worker = arm = ContextArm(compact=variant == "compact")
            run = "context-" + variant
            state = controller.start(issue["key"], assignments, run=run, prepared=prepared, product=True)
            calls = controller.store.calls(run)
            plan_calls = [row for row in calls if row["attempt"] == run and row["name"] in arm.roles]
            arms[variant] = {"status": state["status"], "plan": (state.get("contract") or {}).get("revision"),
                             "roles": arm.roles, "telemetry": summarize_usage(plan_calls)}
    finally:
        controller.store.close_thread()

    full, compact = arms["full"], arms["compact"]
    roles = {"planner", "plan_evaluator"}
    bindings = ("model", "effort", "story_fingerprint", "revisions")
    comparable = (
        full["status"] == compact["status"] == "done" and full["plan"] == compact["plan"] is not None
        and set(full["roles"]) == set(compact["roles"]) == roles
        and all(full["roles"][role][key] == compact["roles"][role][key] for role in roles for key in bindings)
    )
    savings = {role: full["roles"][role]["story_bytes"] - compact["roles"][role]["story_bytes"]
               for role in sorted(roles)} if comparable else {}
    return {"mode": "synthetic", "story": issue["key"], "revision": issue["revision"],
            "comparable": comparable, "story_bytes_saved": savings, "arms": arms}


def demo(directory):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    fixture = make_fixture(directory / "source")
    verifier = directory/"oracle.py"
    verifier.write_text("import json,os,runpy\nfrom pathlib import Path\n"
                        "render=runpy.run_path(str(Path(json.loads(os.environ['DEV_FACTORY_TREES'])['web'])/'view.py'))['render']\n"
                        "for items in ([],['blue'],['first','last']):\n    if render({'items':items}) != items: raise SystemExit(3)\n")
    spec = {"mode":"synthetic", "profile":str(fixture),"oracle":str(verifier), "oracle_baseline_exit":3,
            "story":read(fixture/"prepared/DEMO-1.json"), "targets":["web"], "route":"repository",
            "revisions":{"web":git(fixture/"web","rev-parse","HEAD")}, "model":"scripted", "effort":"fixture",
            "tools":["Read","Grep","Glob","StructuredOutput"], "limits":{"wall_seconds":90, "calls":20,
                **{k:100 for k in COUNTERS}},
            "synthetic_clean_edits":{"web":[{"path":"view.py","content":"def render(payload):\n    return list(payload.get('items', ()))\n"}]}}
    save(directory/"spec.json", spec)
    return spec


def main():
    if len(sys.argv)>1 and sys.argv[1]=="_arm":
        run_arm(Path(sys.argv[2]), read(sys.argv[3]), sys.argv[4])
        return 0
    parser = argparse.ArgumentParser(description="Run two independent, bounded solutions and a common acceptance oracle")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--demo", type=Path)
    group.add_argument("--context-demo", type=Path, help="compare two prepared context representations offline")
    group.add_argument("--spec", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.context_demo:
        report = compare_prepared_context(args.context_demo)
        save(args.output, report)
        print(json.dumps({"comparable": report["comparable"], "story_bytes_saved": report["story_bytes_saved"]}))
        return 0 if report["comparable"] and all(value > 0 for value in report["story_bytes_saved"].values()) else 2
    spec = demo(args.demo) if args.demo else read(args.spec)
    if args.spec:
        for key in ("profile", "oracle"):
            spec[key] = str((args.spec.resolve().parent / spec[key]).resolve())
    report = run_pair(spec, args.output)
    print(json.dumps({a:r["status"] for a,r in report["arms"].items()}))
    return 0 if len(report["arms"]) == 2 and all(r["status"]=="passed" for r in report["arms"].values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
