"""Self-contained synthetic issue, repositories, check programs and scripted workers."""

import json
import sys
import shutil
from pathlib import Path

from .adapters import git


class ScriptedWorker:
    def __init__(self, scripts):
        self.scripts = scripts

    def run(self, role, request, checkout):
        scope = "product" if request["scope"] == "product" else request["assignments"][0]["repo"]
        values = self.scripts.get(scope, {}).get(role)
        if values:
            attempt = request["role_attempt"] - 1
            return values[min(attempt, len(values) - 1)]
        if scope == "product" and request["issue"].get("source") == "purifier" and role in ("planner", "plan_evaluator"):
            refs = []
            for name, source in request["sources"].items():
                for kind, file in (("code", next(iter(BASE.get(name, {"check.py": ""})))), ("test", "check.py")):
                    path = checkout / name / file
                    if path.is_file():
                        refs.append(dict(repo=name, sha=source["sha"], path=file,
                                         quote=path.read_text().splitlines()[0], kind=kind))
            if role == "plan_evaluator":
                errors = request.get("plan_diagnostics", [])
                return dict(verdict="revise" if errors else "accept", reason=" ".join(errors) or "Pinned sources support the plan.",
                            sources=refs, consequences="The consumer must receive the same items.",
                            corrections=errors)
            names = [name for name, info in request["sources"].items() if info["access"] == "write"]
            assignments = [dict(repo=name, criteria=list(request["issue"]["criteria"]), task=f"Implement the {name} part.")
                           for name in names]
            producer = "api" if "api" in names else names[0]
            clauses = [dict(criterion=key, behavior=value, existing=False, producer=producer, intermediaries=[],
                            consumers=[n for n in names if n != producer], actions={n:"change" for n in names},
                            observations=[key + "-outcome"], sources=refs)
                       for key, value in request["issue"]["criteria"].items()]
            return dict(verdict="propose", contract="The API returns an items array.", steps=["Implement and observe the item list."],
                        evidence=["Pinned source and tests"], assignments=assignments, clauses=clauses, affected=names)
        if scope == "product" and role == "reviewer":
            checks = request["joint"]["evidence"]["scenarios"]
            claims = []
            for criterion, fact in request["outstanding"]:
                matching = [name for name, row in checks.items() if fact in row["facts"]]
                claims.append(dict(criterion=criterion, fact=fact, scenarios=matching,
                                   decision="proven" if matching else "missing",
                                   reason="Observed in the named scenario." if matching else "The observation is missing.",
                                   check=None if matching else fact))
            return {"verdict": "assess", "claims": claims}
        if role == "planner":
            contract = (
                {"contract": "The API returns an object with an items array of strings."}
                if scope == "product"
                else {}
            )
            step = "Expose and consume the items field. Run the assigned checks."
            if request["repairs"]:
                step = "Reproduce the reported case first. Correct the input mapping and rerun the original reproduction."
            return {
                **contract,
                "verdict": "propose",
                "steps": [step],
                "evidence": ["AC1", "contract: items is a list"],
            }
        if role == "plan_evaluator":
            return {"verdict": "accept", "reason": "The steps cover AC1 and the shared contract."}
        if role == "reviewer" and request.get("reuse_offer"):
            return {"verdict":"adopt" if request["compatible"] else "implement", "reason":"Compared base, assignment and contract."}
        if role == "reviewer":
            return {"verdict": "pass", "findings": []}
        if role == "requirements":
            return {"verdict": "covered", "evidence": {c: "candidate source and assigned check"
                                                    for c in request["assignments"][0]["criteria"]}}
        return {"verdict": "complete", "edits": [], "evidence": ["Reviewed assigned files."]}


BASE = {
    "web": {
        "view.py": "def render(payload):\n    return []\n",
        "check.py": "from view import render\nassert render({'items': ['one']}) == ['one']\n",
    },
    "api": {
        "service.py": "def response():\n    return {}\n",
        "check.py": "from service import response\nassert response() == {'items': ['one']}\n",
    },
    "api-tests": {
        "suite.py": "raise SystemExit(1)\n",
        "check.py": "import ast\nfrom pathlib import Path\nast.parse(Path('suite.py').read_text())\n",
    },
}
EDITS = {
    "web": ("view.py", "def render(payload):\n    return payload['items']\n"),
    "api": ("service.py", "def response():\n    return {'items': ['one']}\n"),
    "api-tests": (
        "suite.py",
        """import json
import os
import runpy
from pathlib import Path

trees = {k: Path(v) for k, v in json.loads(os.environ["DEV_FACTORY_TREES"]).items()}
response = runpy.run_path(str(trees["api"] / "service.py"))["response"]
render = runpy.run_path(str(trees["web"] / "view.py"))["render"]
assert render(response()) == ["one"]
if "DEV_FACTORY_INPUT" in os.environ:
    expected = json.loads(Path(os.environ["DEV_FACTORY_INPUT"]).read_text())
    receipt = {"environment": "synthetic-python", "revisions": expected["revisions"],
               "contract": expected["contract"], "scenarios": [
                   {"name": "display-items", "passed": True, "facts": {"AC1-outcome": render(response())}}]}
    Path(os.environ["DEV_FACTORY_REPORT"]).write_text(json.dumps(receipt))
""",
    ),
}


def make_fixture(directory):
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("fixture destination must be empty")
    profile = {
        "repos": {},
        "context": [],
        "integration": {"cwd": "api-tests", "argv": [sys.executable, "-B", "suite.py"],
                        "evidence": {"environment": "synthetic-python", "scenarios": ["display-items"]}},
    }
    role_dir = root / "roles"
    shutil.copytree(Path(__file__).with_name("role_configs"), role_dir)
    profile["role_configs"] = "roles"
    scripts, assignments = {}, []
    for name, files in BASE.items():
        seed, remote = root / name, root / (name + ".git")
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        (seed / name).mkdir()
        (seed / name / "conventions").write_text(f"Use the {name} conventions.\n")
        (seed / name / "regression").write_text("Check the empty list.\n")
        for path, contents in files.items():
            (seed / path).write_text(contents)
        git(seed, "add", ".")
        git(
            seed,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgSign=false",
            "commit",
            "-qm",
            "synthetic baseline",
        )
        git(root, "clone", "--bare", "--no-local", seed, remote)
        profile["repos"][name] = {
            "source": str(seed),
            "remote": str(remote),
            "base": "main",
            "branches": {"Story": "feature/{issue}", "Bug": "bugfix/{issue}"},
            "unit": [sys.executable, "-B", "check.py"],
        }
        profile["context"].extend(
            [
                {"repo": name, "source": f"{name}/conventions", "text": f"Use the {name} conventions."},
                {
                    "repo": name,
                    "roles": ["reviewer"],
                    "source": f"{name}/regression",
                    "text": "Check the empty list.",
                },
            ]
        )
        path, content = EDITS[name]
        role = "test_writer" if name == "api-tests" else "executor"
        scripts[name] = {
            role: [
                {
                    "verdict": "complete",
                    "edits": [{"path": path, "content": content}],
                    "evidence": [path],
                }
            ]
        }
        assignments.append(
            {"repo": name, "criteria": ["AC1"], "task": f"Implement the {name} part of AC1."}
        )
    issue = {
        "type": "Story",
        "revision": "1",
        "description": "Show the service items in the list.",
        "criteria": {"AC1": "Display each item."},
        "pm_ids": ["owner"],
        "comments": [],
    }
    (root / "prepared").mkdir()
    prepared = {k: issue[k] for k in ("type", "revision", "description", "criteria")}
    prepared.update(key="DEMO-1", requirements=[issue["description"]])
    (root / "prepared" / "DEMO-1.json").write_text(json.dumps(prepared, indent=2))
    for name, obj in {
        "profile": profile,
        "scripts": scripts,
        "issues": {"DEMO-1": issue},
        "assignments": assignments,
    }.items():
        (root / (name + ".json")).write_text(json.dumps(obj, indent=2) + "\n")
    return root
