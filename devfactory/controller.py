"""Checkpointed LangGraph entry points for repository and product runs."""

# The tracing policy must be active before LangGraph and LangSmith are imported.
# ruff: noqa: E402
from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from contextlib import ExitStack, nullcontext
from pathlib import Path

from .privacy import disable_exports, repository_test_environment
from .store import Store
from .journal import interrupted_calls, operation, persist, run_process
from .snapshot import SnapshotError, bare_path, manifest, saved_snapshot
from .services import GitHubDelivery
from .preflight import check as check_environment
from .prepared import PreparedStory, ROLE_INSTRUCTION, authorized_assignments, material_questions
from .edits import InvalidBatch
from . import planning, delegation, repository_gate, joint, acceptance, release, verification, candidate_checks
from .roles import RoleConfigs, RoleConfigError, packaged_models
from . import requirements_sources as evidence

disable_exports()

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import TypeAdapter, ValidationError

from .adapters import Delivery, GitRepo, Jira, git, ref
from .contracts import (
    PRODUCT_PLAN,
    RESPONSES,
    ReuseDecision,
    ReportError,
    ROLES,
    Assignment,
    ContextSource,
    Identifier,
    LocalContext,
    Worker,
    digest,
)

REPO_NODES = ["preflight", *ROLES, "apply", "unit", "publish", "release"]
PRODUCT_NODES = ["preflight", "planner", "plan_evaluator", "delegate", "integrate", "reviewer", "publish", "release"]
MUTATORS = {"executor", "test_writer", "polisher"}
WORKFLOW = digest({p.name: p.read_text() for p in sorted(Path(__file__).parent.glob("*.py"))})


def move(s, step):
    s["next"] = step


def pause(s, reason, retry, detail=None):
    s.update(status="paused", reason=reason, retry=retry, detail=detail, next=END)


class Controller:
    def __init__(
        self,
        profile: dict,
        store: Store,
        jira: Jira,
        delivery: Delivery | None,
        worker: Worker,
        context: ContextSource | None = None,
    ):
        disable_exports()
        self.profile, self.store = profile, store
        self.jira, self.delivery, self.worker = jira, delivery, worker
        self.context = context or LocalContext(profile.get("context", []))
        self.role_configs = RoleConfigs(profile["role_configs"]) if profile.get("role_configs") else None
        roles_version = self.role_configs.version if self.role_configs else digest([ROLES, sorted(packaged_models().items())])
        self.version = digest([WORKFLOW, profile, roles_version])
        self.versions = dict(controller=WORKFLOW, profile=digest(profile), roles=roles_version,
                             verifier=digest([profile.get("preflight", {}).get("assets"), profile.get("integration"), {k: v.get("unit") for k, v in profile["repos"].items()}]))
        self.graphs = {
            kind: self._graph(kind, nodes)
            for kind, nodes in (("repository", REPO_NODES), ("product", PRODUCT_NODES))
        }

    def _operation(self, state, kind, name, reason, **kwargs):
        return operation(self.store, state, kind, name, reason, self.versions, **kwargs)

    def _graph(self, kind, nodes):
        graph = StateGraph(dict)

        def route(state):
            return state["next"]

        paths = {node: node for node in [*nodes, END]}
        graph.add_conditional_edges(START, route, paths)
        for name in nodes:

            def advance(state, node=name):
                with self._operation(state, "step", node, "graph transition") as call:
                    self._step(state, node)
                    call["outcome"] = state.get("reason") or state["next"]
                self.store.save(state)
                return state

            graph.add_node(name, advance)
            graph.add_conditional_edges(name, route, paths)
        return graph.compile(name=f"devfactory_{kind}")

    def _repo(self, s):
        return GitRepo(
            bare_path(self.store.root, s["parent"] or s["id"], s["repo"]), self.profile["repos"][s["repo"]]["source"]
        )

    def _initial(self, run, kind, issue, assignments, *, parent=None, handoff=None, continued_from=None):
        empty_blocked_scope = issue.get("purifier_blockers") and not issue["criteria"]
        assignments = [
            Assignment.model_validate(a if not empty_blocked_scope else {**a, "criteria": ["pending"]})
            .model_dump(exclude_defaults=True) for a in assignments
        ]
        if empty_blocked_scope:
            for assignment in assignments:
                assignment["criteria"] = []
        names = [a["repo"] for a in assignments]
        if (
            not names
            or len(set(names)) != len(names)
            or (kind == "repository" and len(names) != 1)
            or not set(names).issubset(self.profile["repos"])
        ):
            raise ValueError("invalid repository scope")
        for a in assignments:
            if not set(a["criteria"]).issubset(issue["criteria"]):
                raise ValueError("unknown assigned criterion")
        if kind == "product" and set(issue["criteria"]) != {
            c for a in assignments for c in a["criteria"]
        }:
            raise ValueError("product assignments must cover every current criterion")
        s = dict(
            id=run,
            kind=kind,
            key=issue["key"],
            issue=issue,
            assignments=assignments,
            authorized=names,
            parent=parent,
            handoff=handoff,
            status="running",
            next="planner",
            turn=0,
            version=self.version,
            history=[],
            repairs={},
            targets=[],
            revised=[],
            checked={},
            publications={},
            questions=[],
            children={},
            assignment_index=0,
        )
        if continued_from:
            s["continued_from"] = continued_from
        if issue.get("source") == "purifier":
            s["prepared_revision"] = issue["revision"]
            s["revision_history"] = {issue["revision"]: issue["fingerprint"]}
        if kind == "repository":
            s["repo"] = names[0]
        return s

    def _initialize(self, s, snapshot):
        issue, handoff = s["issue"], s["handoff"]
        s["manifest"] = snapshot
        s["initial_git"] = {k: v["sha"] for k, v in snapshot["members"].items()}
        if s["kind"] == "repository":
            cfg = self.profile["repos"][s["repo"]]
            branch = cfg["branches"][issue["type"]].format(issue=issue["key"])
            if branch == cfg["base"]:
                raise ValueError("task branch must differ from base")
            repo = self._repo(s)
            member = s["manifest"]["members"][s["repo"]]
            base = member["sha"]
            start = base
            if handoff and handoff["sha"] != handoff["base"]:
                if handoff["repo"] != s["repo"] or handoff["branch"] != branch:
                    raise ValueError("saved assignment identity mismatch")
                if self.delivery is None and handoff.get("source_run"):
                    saved = self.status(handoff["source_run"])
                    if (saved["status"] != "frozen" or saved["key"] != s["key"] or saved["repo"] != s["repo"]
                            or saved["sha"] != handoff["sha"] or saved["base"] != base):
                        raise ValueError("saved local candidate does not match the pinned assignment")
                    git(repo.path, "fetch", "--no-tags", "--", self._repo(saved).path, saved["sha"])
                else:
                    remote_head = member["refs"]["refs/heads/" + branch]
                    git(repo.path, "merge-base", "--is-ancestor", handoff["sha"], remote_head)
                start, base = handoff["sha"], handoff["base"]
                git(repo.path, "merge-base", "--is-ancestor", base, start)
            s.update(branch=branch, base=base, sha=repo.start(branch, start))

    def _new(self, run, kind, issue, assignments, *, parent, handoff=None):
        if self.store.load(run):
            raise ValueError("run already exists")
        state = self._initial(run, kind, issue, assignments, parent=parent, handoff=handoff)
        self._initialize(state, manifest(self, state, state["authorized"]))
        self.store.save(state)
        return state

    def _bound_launch(self, state):
        path = self.store.root.parent / "launch.json"
        try:
            launch = json.loads(path.read_bytes())
        except (OSError, ValueError):
            return {}
        expected = {"run": state["id"], "issue": state["key"], "fingerprint": state["issue"]["fingerprint"]}
        return launch if isinstance(launch, dict) and all(launch.get(k) == v for k, v in expected.items()) else {}

    def _legacy_snapshots(self, state, launch):
        """Authorize reuse of journal-only data by binding it to an installed input."""
        run = state["id"]
        calls = self.store.calls(run)
        if not calls:
            return {}
        if not state.get("continued_from") and not launch:
            raise ValueError("legacy journal lacks launch provenance for these inputs; use a new ID")
        read_only = self.profile.get("read_only", {})
        roots = set(state["authorized"]) | read_only.keys()
        compatible = ("profile", "roles", "verifier")
        for call in calls:
            if call["name"] not in ("snapshot", "git") or any(
                call["versions"].get(name) != self.versions[name] for name in compatible
            ):
                raise ValueError("legacy preparation is incompatible with this profile; use a new ID")
            if call.get("repo") and call["repo"] not in roots:
                raise ValueError("legacy preparation includes another repository; use a new ID")
        members = {}
        for call in calls:
            if call["name"] == "snapshot" and call["outcome"] == "completed" and call.get("repo"):
                name = call["repo"]
                config = read_only.get(name) or self.profile["repos"][name]
                member = saved_snapshot(self.store.root, run, name, config["base"])
                if member["sha"] != call.get("sha"):
                    raise SnapshotError("snapshot_integrity_failed", "legacy snapshot differs from its journal")
                members[name] = {**member, "access": "read" if name in read_only else "write"}
        return members

    @staticmethod
    def _start_binding(state):
        return digest([state["key"], state["issue"]["fingerprint"], state["kind"], state["assignments"],
                       state.get("reuse_from"), state.get("handoff")])

    def _existing_start(self, state):
        run = state["id"]
        preparation = self.store.preparation(run)
        if preparation:
            if preparation["binding"] != self._start_binding(state):
                raise ValueError("run ID is already bound to different start inputs")
            return self.store.load(run) or preparation["state"]
        previous = self.store.load(run)
        if previous is not None:
            # Old completed/paused runs only recorded the authorized scope and the initial revision.
            issue = state["issue"]
            fingerprint = previous.get("revision_history", {}).get(issue.get("revision"),
                                                                    previous["issue"]["fingerprint"])
            if (previous["key"] != state["key"] or previous["kind"] != state["kind"]
                    or previous["authorized"] != state["authorized"] or fingerprint != issue["fingerprint"]):
                raise ValueError("run ID is already bound to different start inputs")
        return previous

    def begin(self, state, *, requested_ns=None):
        """Bind the attempt and its exact input while the caller owns the root lock."""
        previous = self._existing_start(state)
        if previous is not None:
            return previous
        launch = self._bound_launch(state)
        members = self._legacy_snapshots(state, launch)
        acknowledged = time.time_ns()
        state.update(status="preparing", next="snapshot", reason=None)
        if state.get("prepared_revision") and (material_questions(state["issue"]) or state["issue"].get("purifier_blockers")):
            self._intake(state, state["issue"])
        preparation = dict(schema=1, state=state, binding=self._start_binding(state),
                           requested_ns=requested_ns or acknowledged, acknowledged_ns=acknowledged,
                           updated_ns=acknowledged, repo=None,
                           repositories=[*state["authorized"], *self.profile.get("read_only", {})],
                           members=members, versions=self.versions)
        for name, length in (("release", 40), ("profile", 64)):
            value = launch.get(name)
            if isinstance(value, str) and len(value) == length and all(c in "0123456789abcdef" for c in value):
                preparation["launch_" + name] = value
        with self.store.transaction():
            self.store.save_preparation(preparation)
            if state["issue"].get("purifier"):
                self.store.save_purifier_package(state["id"], state["issue"])
        return state

    def start_input(self, run, key, assignments, *, product, prepared=None, reuse_from=None, verified_issue=None):
        TypeAdapter(Identifier).validate_python(run)
        if reuse_from == run:
            raise ValueError("reuse requires a previous attempt")
        if "jira_handoff" in self.profile and verified_issue is None:
            raise ValueError("use the Jira-backed start command with this profile")
        issue = verified_issue or (PreparedStory.model_validate(prepared).snapshot(key)
                                   if prepared is not None else self.jira.read(key))
        state = self._initial(run, "product" if product else "repository", issue, assignments)
        if reuse_from:
            state["reuse_from"] = reuse_from
        return state

    def _complete_preparation(self, run):
        preparation = self.store.preparation(run)
        state = preparation["state"]
        if preparation.get("schema") != 1 or self.version != state["version"]:
            self.store.fail_preparation(preparation, "preparation_version_changed", "ValueError")
            raise ValueError("workflow or profile changed since preparation checkpoint")
        state.update(status="preparing", reason=None)
        preparation.pop("failure", None)
        self.store.save_preparation(preparation)

        def before_member(name):
            preparation["repo"] = name
            self.store.save_preparation(preparation)

        def on_member(name, member):
            preparation["members"][name] = member
            self.store.save_preparation(preparation)

        try:
            snapshot = manifest(self, state, state["authorized"], members=preparation["members"],
                                before_member=before_member, on_member=on_member)
            preparation["repo"] = None
            state = {**state, "status": "running", "next": "planner"}
            self._initialize(state, snapshot)
            if state["kind"] == "repository" and state.get("reuse_from"):
                self.offer_reuse(state, state["reuse_from"])
                state.pop("reuse_from")
            self._intake(state, state["issue"])
        except Exception as exc:
            reason = getattr(exc, "diagnostic_code", None) or "preparation_failed"
            process_exit = exc.returncode if isinstance(exc, subprocess.CalledProcessError) else getattr(exc, "process_exit", None)
            self.store.fail_preparation(preparation, reason, type(exc).__name__, process_exit=process_exit)
            raise
        preparation["finished_ns"] = time.time_ns()
        self.store.promote_preparation(preparation, state)
        return state

    def start(self, key, assignments, *, product=False, run=None, prepared=None, reuse_from=None):
        run = run or uuid.uuid4().hex
        with self.store.exclusive(run):
            state = self.prepare(run, key, assignments, product=product, prepared=prepared, reuse_from=reuse_from)
            if state["status"] == "running":
                return self._drive(state)
            return state

    def prepare(self, run, key, assignments, *, product, prepared=None, reuse_from=None):
        """Synchronous preparation for an in-process caller that holds the run lock."""
        state = self.begin(self.start_input(run, key, assignments, product=product,
                                            prepared=prepared, reuse_from=reuse_from))
        if state["status"] in ("preparing", "preparation_failed"):
            interrupted_calls(self.store, run)
            return self._complete_preparation(run)
        return state

    def offer_reuse(self, state, previous_run):
        previous = self.status(previous_run)
        if previous["key"] != state["key"] or previous["status"] not in ("done", "ready", "frozen"):
            raise ValueError("reuse requires a completed candidate for the same issue")
        if previous["kind"] == "product":
            child_id = previous["children"].get(state["repo"])
            if not child_id:
                return
            previous = self.status(child_id)
        if previous["repo"] != state["repo"]:
            return
        git(self._repo(state).path, "fetch", "--quiet", "--no-tags", self._repo(previous).path, previous["sha"])
        state["reuse_offer"] = {key: previous.get(key) for key in
                               ("id", "sha", "base", "assignments", "contract", "checked")}
        state["reuse_offer"]["inputs"] = delegation.inputs(
            previous.get("contract"), previous["assignments"][0], previous["issue"]
        )

    def status(self, run):
        s = self.store.load(run)
        if s is None:
            preparation = self.store.preparation(run)
            if preparation is None:
                raise KeyError(run)
            return preparation["state"]
        return s

    def _drive(self, s):
        if self.version != s["version"]:
            raise ValueError("workflow or profile changed since checkpoint")
        if s["status"] == "running" and not s.get("environment_ready"):
            if s["next"] != "preflight":
                s["after_preflight"] = s["next"]
            move(s, "preflight")
        self.store.save(s)
        with self._operation(s, "controller", "drive", s["next"]) as call, tracing_context(enabled=False):
            call["unobserved"] = ["interactive_session", "provider_internal_requests", "command_descendants"]
            persist(call)
            return self.graphs[s["kind"]].invoke(s, {"recursion_limit": 500, "callbacks": []})

    def _question(self, s, question):
        identity = digest([s["issue"]["fingerprint"], question])
        if s.get("prepared_revision"):
            if question["impact"] == "material":
                s["blocked"] = dict(id=identity, revision=s["prepared_revision"], question=question,
                                    source=question["evidence"], scope=s.get("repo") or "product")
                if s["parent"]:
                    self.store.effect("blocked_product", s["parent"] + "/" + s["issue"]["fingerprint"], s["blocked"])
        else:
            self.jira.clarify(s["key"], identity, question)
        if question not in s["questions"]:
            s["questions"].append(question)

    def _intake(self, s, issue):
        if blockers := issue.get("purifier_blockers"):
            s["blocked"] = {"id": next(iter(blockers)), "revision": issue["revision"], "purifier": blockers}
            pause(s, "purifier_decision", "planner", blockers)
            return False
        for question in issue["questions"]:
            self._question(s, question)
        material = material_questions(issue)
        if material:
            pause(s, "requirements_conflict", "planner", material)
            return False
        if s["kind"] == "repository" and not s["parent"] and issue.get("requirement_sources") and not issue.get("purifier"):
            pause(s, "scope_decision", "planner", "Product planning must verify the prepared sources.")
            return False
        return True

    @staticmethod
    def _criterion_evidence(issue, criterion):
        answers = [c for c in issue["answers"] if c["criterion"] == criterion]
        return digest([issue["criteria"].get(criterion), answers, evidence.criterion_sources(issue, criterion)])

    def _fresh(self, s):
        if s.get("prepared_revision"):
            if s["parent"]:
                blocked = self.store.get_effect("blocked_product", s["parent"] + "/" + s["issue"]["fingerprint"])
                if blocked:
                    s["blocked"] = blocked
                    pause(s, "worker_clarification", s["next"], blocked)
                    return False
            return True
        issue = self.jira.read(s["key"])
        if not self._intake(s, issue):
            return False
        if issue["fingerprint"] != s["issue"]["fingerprint"]:
            pause(s, "requirements_changed", "planner")
            return False
        return True

    def supply(self, state, prepared):
        issue = PreparedStory.model_validate(prepared).snapshot(state["key"])
        if issue["fingerprint"] == state["issue"]["fingerprint"]:
            return False
        if state["status"] != "paused" or issue["revision"] in state["revision_history"]:
            raise ValueError("expected a new prepared revision for a paused run")
        revised_verification = verification.validate_update(state["issue"], issue)
        superseded = evidence.verify_supersession(state["issue"], issue)
        blocked = state.get("blocked")
        if blocked:
            criterion = blocked["question"]["criterion"]
            if blocked["id"] not in issue["resolves"]:
                raise ValueError("revision does not resolve this run's open question")
            unchanged = self._criterion_evidence(issue, criterion) == self._criterion_evidence(state["issue"], criterion)
            if criterion not in issue["criteria"] or (unchanged and not verification.affects(state["issue"], issue, criterion)):
                raise ValueError("expected a new revision with relevant criterion evidence or approval")
        elif not (
            (revised_verification and state["reason"] in ("verification_feasibility", "integration_evidence"))
            or evidence.replaces_unavailable_source(state, issue)
            or (superseded and state["kind"] == "product" and not state["children"])
        ):
            raise ValueError("revision must resolve the blocked requirement, source or verification contract")
        state["revision_history"][issue["revision"]] = issue["fingerprint"]
        state.pop("blocked", None)
        state.pop("blocked_criterion", None)
        state.pop("verification", None)
        state.pop("verification_checked_plan", None)
        state.pop("requested_scenarios", None)
        state.update(issue=issue, prepared_revision=issue["revision"], reason=None, detail=None,
                     status="running", next="planner", checked={}, publications={}, assignment_index=0)
        if state["kind"] == "repository":
            state["assignments"][0]["criteria"] = list(issue["criteria"])
        ready = self._intake(state, issue)
        if "manifest" in state:
            self.store.save(state)
        else:
            preparation = self.store.preparation(state["id"])
            if ready:
                state.update(status="preparing", next="snapshot")
            preparation["state"] = state
            self.store.save_preparation(preparation)
        return ready

    def resume(self, run):
        if "jira_handoff" in self.profile:
            raise ValueError("use the Jira-backed resume command with this profile")
        with self.store.exclusive(run):
            s = self.status(run)
            if s["parent"]:
                raise ValueError("resume through the product run")
            return self._resume(s)

    def _resume(self, s):
        if not s["parent"]:
            interrupted_calls(self.store, s["id"])
        if s["status"] in ("preparing", "preparation_failed"):
            s = self._complete_preparation(s["id"])
            return self._drive(s) if s["status"] == "running" else s
        if s["status"] == "paused" and "manifest" not in s and s.get("blocked"):
            return s
        if s.get("manifest", {}).get("policy") != "pinned-v1":
            raise ValueError("unrecognized snapshot policy; restore the original driver or migrate the checkpoint")
        if self.version != s["version"]:
            raise ValueError("workflow or profile changed since checkpoint")
        if s["status"] in ("done", "ready", "frozen") or s.get("reason") in ("scope_decision", "product_planner_timeout"):
            return s
        if s.get("prepared_revision") and s.get("blocked"):
            return s
        issue = s["issue"] if s.get("prepared_revision") else self.jira.read(s["key"])
        if not self._intake(s, issue):
            self.store.save(s)
            return s
        if s.get("reason") == "worker_clarification" and s.get("blocked_criterion"):
            criterion, previous = s["blocked_criterion"]
            if self._criterion_evidence(issue, criterion) == previous:
                return s
            del s["blocked_criterion"]
        changed = issue["fingerprint"] != s["issue"]["fingerprint"]
        if changed:
            covered = {c for a in s["assignments"] for c in a["criteria"]}
            if not covered.issubset(issue["criteria"]) or (
                s["kind"] == "product" and covered != set(issue["criteria"])
            ):
                pause(
                    s, "assignment_decision", "planner", "Updated criteria require revised assignments."
                )
                self.store.save(s)
                return s
            # Preserve commits and invalidate all approvals and joined evidence.
            s.update(
                issue=issue,
                next="planner",
                assignment_index=0,
                checked={},
                repairs={},
                revised=[],
                targets=[],
                publications={},
            )
            s.pop("tests_at", None)
            s.pop("polished_at", None)
        elif s.get("reason") == "worker_clarification":
            return s
        elif s["status"] == "paused":
            move(s, s["retry"])
        s.update(status="running", reason=None, detail=None)
        return self._drive(s)

    def _handoff(self, s):
        checks = self._check_repo(s)
        result = dict(
            repo=s["repo"],
            branch=s["branch"],
            sha=s["sha"],
            base=s["base"],
            issue=s["issue"]["fingerprint"],
            assignment=s["assignments"][0],
            remaining=s["detail"],
            checks=checks,
            completed=s["history"],
            completed_executor=s.get("executed_at") == s["sha"],
        )
        if s["sha"] != s["base"]:
            if self.delivery is None:
                result["source_run"] = s["id"]
            else:
                result.update(self.delivery.push(s["repo"], s["branch"], s["sha"], self._repo(s).path))
        return result

    def freeze(self, run):
        with self.store.exclusive(run):
            s = self.status(run)
            if self.version != s["version"]:
                raise ValueError("workflow or profile changed since checkpoint")
            if s["status"] == "frozen":
                return s
            if s["parent"] or s.get("reason") != "scope_decision":
                raise ValueError("freeze requires a standalone scope decision")
            if not self._fresh(s):
                self.store.save(s)
                return s
            s["saved"] = self._handoff(s)
            s["status"] = "frozen"
            self.store.save(s)
            return s

    def continue_product(self, run, assignments):
        product_id = run + "~product"
        with self.store.exclusive(run), self.store.exclusive(product_id):
            s = self.status(run)
            if s["kind"] != "repository" or s["parent"] or s.get("reason") != "scope_decision":
                raise ValueError("product continuation requires a standalone scope decision")
            if self.version != s["version"]:
                raise ValueError("workflow or profile changed since checkpoint")
            names = {a["repo"] for a in assignments}
            if not {s["repo"], s["detail"]["repository"]}.issubset(names):
                raise ValueError("continuation must cover the saved assignment and dependency")
            existing = self.store.load(product_id)
            if existing is None and (preparation := self.store.preparation(product_id)):
                existing = preparation["state"]
            scope = digest(assignments)
            if existing:
                bound = s.get("continuation_scope")
                if bound is None:
                    previous = existing["assignments"]
                    # Older prepared runs replaced the initial CLI scope with the accepted plan.
                    if (previous != assignments and existing.get("prepared_revision")
                            and previous == (existing.get("plan") or {}).get("assignments")):
                        previous = authorized_assignments(s["issue"], existing["authorized"])
                    bound = digest(previous)
                if bound != scope:
                    raise ValueError("continuation is already bound to other assignments")
                return self._resume(existing)
            issue = s["issue"] if s.get("prepared_revision") else self.jira.read(s["key"])
            if any(q["impact"] == "material" for q in issue["questions"]):
                # Keep the original scope decision available once the PM resolves it.
                for q in issue["questions"]:
                    self._question(s, q)
                self.store.save(s)
                raise ValueError("product continuation blocked by inconsistent issue evidence")
            saved = s.get("saved") or self._handoff(s)
            s.update(saved=saved, status="frozen", continuation=product_id, continuation_scope=scope)
            self.store.save(s)
            product = self.begin(self._initial(product_id, "product", issue, assignments,
                                               handoff=saved, continued_from=run))
            return self._resume(product)

    def _step(self, s, node):
        s["turn"] += 1
        if s["turn"] > 240:
            pause(s, "step_budget", node)
            return
        try:
            if node == "preflight":
                results = check_environment(self, s)
                failures = [r for r in results if not r["passed"]]
                s["preflight"] = results
                if failures:
                    pause(s, "preflight_failed", node, failures)
                else:
                    s["environment_ready"] = True
                    move(s, s.pop("after_preflight", "planner"))
            elif node in ROLES:
                self._role(s, node)
            elif node == "apply":
                self._apply(s)
            elif node == "unit" and self._ensure_planned_test_files(s):
                check = self._check_repo(s)
                if check["passed"] and s["issue"].get("purifier") and not s["parent"]:
                    repo = s["repo"]
                    with self._repo(s).checkout(s["sha"]) as tree:
                        candidate = candidate_checks.run(self, s, s["plan"]["candidate_checks"],
                                                         {repo: tree}, {repo: s["sha"]})
                    check["candidate_checks"] = candidate
                    if any(not receipt["passed"] for receipt in candidate.values()):
                        check.update(passed=False, outcome="environment")
                s["checked"] = check
                s.setdefault("gate_history", []).append(check)
                if not check["passed"]:
                    s["feedback"] = {"failed_check": check}
                    outcome = check.get("outcome")
                    if outcome == "environment":
                        pause(s, "gate_environment", "unit", check)
                    elif outcome == "code":
                        s["gate_repair"] = True
                        move(s, "executor")
                    elif outcome == "unrelated_flaky" and s["sha"] not in s.get("flaky_retries", []):
                        s.setdefault("flaky_retries", []).append(s["sha"])
                        move(s, "unit")
                    elif outcome:
                        pause(s, "gate_operator", "unit", check)
                    else:
                        pause(s, "unit_failed", "executor", check)
                else:
                    for session in s.get("sessions", {}).values():
                        session["closed"] = True
                    if s["parent"]:
                        s.update(status="ready", next=END)
                    else:
                        move(s, "publish")
            elif node == "delegate":
                self._delegate(s)
            elif node == "integrate":
                self._integrate(s)
            elif node == "publish":
                self._publish(s)
            elif node == "release":
                try:
                    release.reconcile(self, s)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, KeyError) as exc:
                    pause(s, "delivery_reconciliation", "release", str(exc))
        except RoleConfigError as exc:
            pause(s, "role_config", node, str(exc))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, KeyError) as exc:
            # Do not leak external response bodies or worker prompts into diagnostics.
            pause(s, "operation_failed", node, type(exc).__name__)
        if s["kind"] == "product" and s["status"] == "done":
            for session in s.get("sessions", {}).values():
                session["closed"] = True
        self.store.event(s, node, s.get("reason") or s["next"], f"checkpoint/{s['id']}/{node}")

    def _ensure_planned_test_files(self, state):
        if not state["issue"].get("purifier"):
            return True
        contract = state["contract"] if state["parent"] else state["plan"]
        checks = {name: check for name, check in (contract or {}).get("candidate_checks", {}).items()
                  if check["repo"] == state["repo"]}
        if not checks:
            return True
        failures = {}
        with self._repo(state).checkout(state["sha"]) as tree:
            for name, check in checks.items():
                runner = self.profile["candidate_runners"][check["runner"]]
                marker = candidate_checks.marker(name, check) if runner.get("joint_lane") else None
                try:
                    candidate_checks.files(check, tree, marker)
                except ValueError as exc:
                    failures[name] = str(exc)
        if not failures:
            state.pop("planned_test_repair", None)
            return True
        state["feedback"] = {"planned_test_failures": failures}
        repair = digest([contract["revision"], failures])
        if state.get("planned_test_repair") == repair:
            pause(state, "candidate_evidence", "test_writer", state["feedback"])
        else:
            state["planned_test_repair"] = repair
            move(state, "test_writer")
        return False

    def _request(self, s, role, schema):
        context = {a["repo"]: self.context.select(role, a["repo"], a) for a in s["assignments"]}
        configured = dict(instruction=ROLES[role], context=context, **packaged_models()[s["kind"], role])
        if self.role_configs:
            sources = {}
            names = list(s["manifest"]["members"]) if s["kind"] == "product" and s.get("prepared_revision") else [a["repo"] for a in s["assignments"]]
            for name in names:
                tree = bare_path(self.store.root, s["parent"] or s["id"], name)
                sha = s["initial_git"][name]
                sources[name] = (tree, sha)
            configured = self.role_configs.context(s["kind"], role, sources)
        if s["kind"] == "repository" and s["repo"] == "accelerate-webapp" and role in MUTATORS:
            configured["instruction"] += (
                "\nFor new English translation keys, submit one add_locale_keys edit for public/locales/en-US.json "
                "with entries containing key and value. The driver inserts the new keys in alphabetical order."
            )
        if s.get("prepared_revision"):
            if s["issue"].get("purifier"):
                configured["instruction"] += (
                    "\n\nUse the effective requirement criteria and findings as the approved behavior. "
                    "Historical PO decisions and compromises overridden by the adopted replan remain audit evidence. "
                    "Apply only decisions marked effective. Prove each effective observation on the candidate."
                )
            else:
                configured["instruction"] += "\n\n" + ROLE_INSTRUCTION
            checks = self.profile.get("integration", {}).get("evidence", {})
            if s["issue"].get("purifier"):
                runners = self.profile.get("candidate_runners", {})
                planned = (s.get("contract") or s.get("plan") or {}).get("candidate_checks", {})
                configured["verification"] = {
                    "candidate_runners": {name: {key: runner[key] for key in ("repos", "paths", "create", "joint_lane")
                                                  if key in runner} for name, runner in runners.items()},
                    "case_markers": {name: candidate_checks.marker(name, check) for name, check in planned.items()
                                     if runners.get(check["runner"], {}).get("joint_lane")},
                }
                if "runner_instructions" in checks:
                    configured["verification"]["runner_instructions"] = checks["runner_instructions"]
                if "browser_fixture" in checks and (
                    s["kind"] == "product" or s["repo"] == "accelerate-webapp"
                ):
                    configured["verification"]["browser_fixture"] = checks["browser_fixture"]
                    configured["instruction"] += (
                        "\nImplement browser fixtures against verification.browser_fixture. "
                        "The isolated stand supplies the manifest and credentials when the tests execute."
                    )
                configured["instruction"] += (
                    "\nDeclare complete assignment inputs, including empty artifact/verification dependencies where independent. "
                    "Plan evidence for each effective observation. Select candidate_checks for executable scenario proof. "
                    "Use exact repository-relative file paths for candidate_checks.test and fixtures. "
                    "Put test names and scenario descriptions in plan steps or evidence. "
                    "Use a runner with a joint_lane for behavior that requires the isolated integration stand. "
                    "Reuse a suitable test or implement the approved test and fixtures within the runner's authorized paths. "
                    "For every stand check, put the generated case_markers value in the executing test's display name or title."
                )
            else:
                configured["verification"] = {k: checks[k] for k in ("scenarios", "optional_scenarios", "instructions")
                                              if k in checks}
                governed = verification.scenarios(s["issue"])
                if governed:
                    configured["verification"]["scenarios"] = [name for name in checks.get("scenarios", [])
                                                                 if governed.get(name, {}).get("disposition") != "deferred"]
                    configured["verification"]["contract"] = s["issue"]["verification"]
                clauses = (s.get("contract") or s.get("plan") or {}).get("clauses", [])
                if checks.get("observation_marker_prefix") and clauses:
                    configured["verification"]["observation_markers"] = joint.observation_markers(
                        checks["observation_marker_prefix"], clauses,
                        {(v["criterion"], v["observation"]) for v in governed.values()})
        return dict(
            role=role,
            **configured,
            scope=s["kind"],
            issue={k: v for k, v in s["issue"].items() if k not in ("local_bundle", "purifier")},
            assignments=s["assignments"],
            candidate=s.get("sha"),
            plan=s.get("plan"),
            contract=s.get("contract"),
            feedback=s.get("feedback"),
            repairs=s["repairs"],
            baseline=s.get("base"),
            prior=s["history"][-8:],
            role_attempt=1 + sum(h["role"] == role for h in s["history"]),
            questions=s["questions"],
            handoff=s.get("handoff"),
            schema=schema.json_schema(),
        )

    def _session(self, s, role, review_identity=None):
        product = s["kind"] == "product"
        if product and not s.get("prepared_revision"):
            return None
        if not product and role not in {"executor", "reviewer", "test_writer", "requirements"}:
            return None
        sessions = s.setdefault("sessions", {})
        current = sessions.get(role, {})
        fresh = not current or current.get("closed", False)
        if product:
            binding = digest([s["issue"]["fingerprint"], s["initial_git"], review_identity])
            fresh = fresh or current.get("binding") != binding
        elif role == "requirements" and current.get("sha") != s["sha"]:
            fresh = fresh or current.get("verdict") != "gap"
        if fresh:
            current = sessions[role] = {"id": str(uuid.uuid4()), "sent": False, "sha": s.get("sha")}
            if product:
                current["binding"] = binding
            self.store.save(s)
        return current

    def _role(self, s, role):
        if not self._fresh(s):
            return
        schema = PRODUCT_PLAN if role == "planner" and s["kind"] == "product" else RESPONSES[role]
        shared = s["kind"] == "product" and s.get("prepared_revision")
        if (role == "planner" and s["issue"].get("purifier")
                and (failures := candidate_checks.capability_errors(self.profile))):
            pause(s, "verification_feasibility", role, {"failures": failures})
            return
        if (role == "planner" and s["issue"].get("purifier") and s["kind"] == "repository" and not s["parent"]
                and not any(s["repo"] in config["repos"] and not config.get("joint_lane")
                            for config in self.profile.get("candidate_runners", {}).values())):
            pause(s, "verification_feasibility", role, {"failures": ["Configure an authorized candidate runner for this repository."]})
            return
        if shared and role == "planner" and not self._verify_feasibility(s):
            return
        if shared and role in ("planner", "plan_evaluator"):
            schema = planning.PROPOSAL if role == "planner" else planning.EVALUATION
        product_review = shared and role == "reviewer"
        if product_review:
            schema = acceptance.SCHEMA
        choosing = role == "reviewer" and s.get("choose_reuse")
        if choosing:
            schema = TypeAdapter(ReuseDecision)
        request = self._request(s, role, schema)
        if choosing:
            offered = s["reuse_offer"]
            request["reuse_offer"] = offered
            binding = delegation.inputs(s.get("contract"), s["assignments"][0], s["issue"])
            request["compatible"] = offered["base"] == s["base"] and offered.get("inputs") == binding
            request["candidate"] = offered["sha"]
        review_identity = None
        if product_review:
            cached, review_identity = acceptance.current(s)
            pending = sorted(acceptance.expected(s) - cached.keys())
            if not pending:
                self._finish_review(s, [])
                return
            request.update(outstanding=pending, joint=s["checked"], verified_claims=list(cached.values()))
        if role == "reviewer" and s["kind"] == "repository":
            cfg = self.profile["repos"][s["repo"]]
            request["scheduled_checks"] = ["vitest", "typecheck", "lint"] if "web_gate" in cfg else ["unit"]
            request["polish_change"] = s.get("polish_change")
        session = self._session(s, role, review_identity)
        product_planner = s["kind"] == "product" and role == "planner"
        repository_timeout = None
        if s["kind"] == "product" and role in evidence.PLANNING_ROLES:
            request["timeout_seconds"] = 3600
        elif product_review:
            request["timeout_seconds"] = 1800
        elif s["kind"] == "repository":
            repository_timeout = 3600 if role in {"plan_evaluator", "requirements", "executor"} else 1800
        staged_evidence = {}
        with ExitStack() as stack:
            if s["kind"] == "repository":
                repo = self._repo(s)
                if session:
                    cwd = repo.session_checkout(self.store.root / "sessions" / session["id"], request["candidate"])
                    request["diff"] = git(cwd, "diff", session["sha"], request["candidate"])
                else:
                    cwd = stack.enter_context(repo.checkout(s["sha"]))
                request["changed_paths"] = git(
                    cwd, "diff", "--name-only", "-z", s["base"], request["candidate"]
                ).rstrip("\0").split("\0") if request["candidate"] != s["base"] else []
                if role in MUTATORS and (s["targets"] or s.get("rejected_path")):
                    paths = set(filter(None, [*request["changed_paths"], s.get("rejected_path")]))
                    if s["repo"] == "accelerate-webapp":
                        paths.discard("public/locales/en-US.json")
                    request["baseline_files"] = repo.baseline_text(s["base"], sorted(paths))
            else:
                import tempfile

                if session:
                    cwd = self.store.root / "sessions" / session["id"]
                    cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
                else:
                    cwd = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                if shared and role in evidence.PLANNING_ROLES:
                    figma_enabled = self.profile.get("requirements_sources", {}).get("figma_mcp") is True
                    staged_evidence, problem = evidence.stage(
                        s["issue"], cwd, self.store.root / "requirements" / s["id"], figma_enabled=figma_enabled
                    )
                    if problem:
                        pause(s, "prepared_source_unavailable", role, {**problem, "action": evidence.SOURCE_ACTION})
                        return
                    if staged_evidence:
                        request["requirement_evidence"] = staged_evidence
                        request["instruction"] += ("\n\n" + evidence.SOURCE_INSTRUCTION + " "
                                                   + evidence.SOURCE_ROLE_INSTRUCTIONS[role])
                if shared:
                    sources = s["manifest"]["members"]
                    if product_review:
                        current_revisions = s["checked"]["inputs"]["revisions"]
                        sources = {n: {**m, "sha": current_revisions[n]} for n, m in sources.items()}
                        (cwd / "joint-evidence.json").write_text(json.dumps(s["checked"]))
                        (cwd / "repository-gates.json").write_text(json.dumps(
                            {c["repo"]: c["checked"] for c in self._members(s)}))
                    request["sources"] = {n: {"sha": m["sha"], "access": m["access"]} for n, m in sources.items()}
                    for name, member in sources.items():
                        bare = bare_path(self.store.root, s["id"], name)
                        GitRepo(bare, bare).session_checkout(cwd / name, member["sha"])
                    if role == "plan_evaluator":
                        request["plan_diagnostics"] = planning.contract_errors(
                            s["plan"], s["issue"], sources, cwd, s.get("contract"))
                        runner_errors = candidate_checks.plan_errors(
                            self, s, s["plan"], tree=lambda repo: (cwd / repo, sources[repo]["sha"]))
                        if runner_errors and s["issue"].get("purifier") and not self.profile.get("candidate_runners"):
                            pause(s, "verification_feasibility", role, {"failures": runner_errors})
                            return
                        request["plan_diagnostics"] += runner_errors
            call_reason = s["next"]
            for attempt in range(3):
                try:
                    with self._operation(s, "worker", role, call_reason) as call:
                        timeout_override = None
                        if repository_timeout is not None:
                            timeout_override = s.get("next_role_timeout_seconds", {}).pop(role, None)
                            request["timeout_seconds"] = repository_timeout if timeout_override is None else timeout_override
                        if "timeout_seconds" in request:
                            call["timeout_seconds"] = request["timeout_seconds"]
                        call.update(configured_model=request["model"], configured_effort=request["effort"])
                        if session:
                            request["session"] = {"id": session["id"], "resume": session["sent"]}
                            call["session"] = session["id"]
                            call["resumed"] = session["sent"]
                            session["sent"] = True
                        with self.store.transaction() if timeout_override is not None else nullcontext():
                            if session or timeout_override is not None:
                                self.store.save(s)
                            persist(call)
                        out = schema.validate_python(self.worker.run(role, request, cwd)).model_dump()
                        if shared and role in evidence.PLANNING_ROLES:
                            if out["verdict"] in ("propose", "accept"):
                                missing = evidence.unavailable(staged_evidence, out.get("inspected_sources", []))
                                if missing:
                                    out = {"verdict": "source_unavailable", "source": missing}
                            if out["verdict"] == "source_unavailable" and out["source"] not in staged_evidence:
                                raise ReportError("Report a source ID from requirement_evidence.")
                            missing_read = call.get("unobserved_requirement_source")
                            if attempt == 0 and call.get("resumed") and staged_evidence.get(missing_read, {}).get("path"):
                                request["source_read_retry"] = (
                                    f"This invocation received no successful Read result for {missing_read}. Use Read to "
                                    "inspect every required local source at its staged path before returning a verdict."
                                )
                                self.store.event(s, role, "source_read_retry", f"source/{missing_read}")
                                call_reason = "source_read_retry"
                                continue
                        if (s["kind"] == "repository" and not s["parent"] and role == "planner"
                                and out["verdict"] == "propose"):
                            errors = candidate_checks.plan_errors(
                                self, s, out, tree=lambda repo: (self._repo(s).path, s["base"]))
                            if errors:
                                raise ReportError(" ".join(errors))
                        if product_review:
                            acceptance.validate(self, s, out, cwd, sources)
                        if role == "requirements" and "evidence" in out and isinstance(out["evidence"], dict):
                            expected = set(s["assignments"][0]["criteria"])
                            supplied = set(out["evidence"])
                            if not supplied or supplied - expected or (out["verdict"] == "covered" and supplied != expected):
                                raise ReportError(f"Use exactly the assigned criterion IDs for coverage: {sorted(expected)}")
                        if role == "polisher" and out.get("purpose") == "refactor":
                            criterion = out.get("criterion")
                            if (criterion not in s["assignments"][0]["criteria"] or
                                    criterion not in s["plan"].get("refactor_criteria", [])):
                                raise ReportError("Refactoring requires a specific assigned criterion in the approved plan.")
                    if shared and role == "plan_evaluator" and out["verdict"] in ("accept", "revise"):
                        errors = [*request["plan_diagnostics"], *planning.source_errors(out["sources"], sources, cwd)]
                        if errors:
                            out.update(verdict="revise", reason=" ".join(errors), corrections=errors)
                    if session:
                        session.update(sha=request["candidate"], verdict=out["verdict"])
                    break
                except subprocess.TimeoutExpired:
                    if not product_planner:
                        raise
                    s["planner_timeouts"] = s.get("planner_timeouts", 0) + 1
                    if s["planner_timeouts"] >= 2:
                        pause(s, "product_planner_timeout", role, "Two planner calls timed out; operator decision required.")
                    else:
                        move(s, role)
                    self.store.save(s)
                    return
                except (ValidationError, json.JSONDecodeError, KeyError, ReportError) as exc:
                    self.store.event(s, role, "invalid_result", f"schema/{role}/{attempt + 1}")
                    call_reason = "schema_retry"
                    request.pop("source_read_retry", None)
                    request["validation_feedback"] = (
                        str(exc) if isinstance(exc, ReportError) else "The previous result did not match the supplied role schema."
                    )
            else:
                pause(s, "invalid_result", role)
                return
        verdict = out["verdict"]
        if product_review:
            self._finish_review(s, out["claims"])
        elif choosing:
            if verdict == "adopt" and request["compatible"]:
                offered = s["reuse_offer"]["sha"]
                repository = self._repo(s).path
                if ref(repository, s["branch"]) != offered:
                    git(repository, "update-ref", "refs/heads/" + s["branch"], offered, s["sha"])
                s.update(sha=offered, executed_at=offered)
                move(s, "reviewer")
            else:
                move(s, "executor")
            s.pop("choose_reuse")
        elif verdict == "source_unavailable":
            pause(s, "prepared_source_unavailable", role,
                  {"source": out["source"], "reason": out.get("reason", "source_not_verified"),
                   "action": evidence.SOURCE_ACTION})
        elif verdict == "contract_gap":
            pause(s, "contract_revision" if s["parent"] else "scope_decision", role,
                  {**out, "repository": s["repo"]})
        elif verdict == "needs_human":
            pause(s, "developer_decision", role, out["reason"])
        elif verdict == "clarify":
            q = out["question"]
            if q["criterion"] not in s["issue"]["criteria"]:
                raise ValueError("unknown question criterion")
            if q in s["questions"] and q["impact"] == "minor":
                pause(s, "repeated_question", role, q)
                return
            self._question(s, q)
            if q["impact"] == "material":
                s["blocked_criterion"] = [
                    q["criterion"],
                    self._criterion_evidence(s["issue"], q["criterion"]),
                ]
                pause(s, "worker_clarification", role, q)
        elif verdict == "external":
            pause(
                s,
                "scope_decision"
                if not s["parent"] and s["kind"] == "repository"
                else "assignment_decision",
                role,
                out,
            )
        elif role == "planner":
            if s["revised"] and s.get("failed_plan") == digest(out):
                s["feedback"] = "The reproduced defect requires a different implementation plan."
                pause(s, "unchanged_repair_plan", "planner", s["revised"])
                return
            s["plan"] = {**out, "revision": digest(out)}
            move(s, "plan_evaluator")
        elif role == "plan_evaluator":
            s["feedback"] = out if shared else out["reason"]
            if verdict == "revise":
                move(s, "planner")
            elif s["kind"] == "product":
                s["contract"] = s["plan"]
                if shared:
                    s["assignments"] = s["plan"]["assignments"]
                move(s, "delegate")
            else:
                saved = s.get("handoff") or {}
                reusable = (
                    saved.get("completed_executor")
                    and saved.get("sha") == s["sha"]
                    and saved.get("issue") == s["issue"]["fingerprint"]
                    and saved.get("checks", {}).get("passed")
                    and saved.get("assignment") == s["assignments"][0]
                    and not s.get("adopted")
                )
                if s.get("reuse_offer") and not s.get("adopted"):
                    s["choose_reuse"] = True
                    reusable = True
                s["adopted"] = True
                move(s, "reviewer" if reusable else "executor")
        elif role in MUTATORS:
            # Save the exact validated edits before touching a Git ref.
            s["pending"] = dict(
                role=role,
                edits=out["edits"],
                base=s["sha"],
                evidence=out["evidence"],
                op=digest([s["id"], s["turn"], s["sha"], out])[:24],
            )
            move(s, "apply")
        elif role == "reviewer":
            self._review(s, out)
        elif role == "requirements":
            if verdict == "plan_gap":
                s["feedback"] = out
                move(s, "planner")
            elif verdict == "gap":
                s["feedback"] = out
                move(s, "executor")
            elif s.get("tests_at") != s["sha"]:
                move(s, "test_writer")
            elif s.get("polished_at") != s["sha"]:
                move(s, "polisher")
            else:
                move(s, "unit")
        s["history"].append(
            {
                "role": role,
                "verdict": verdict,
                "sha": s.get("sha"),
                "result": {k: v for k, v in out.items() if k != "edits"},
            }
        )

    def _apply(self, s):
        p = s["pending"]
        before = s["sha"]
        if p.get("base", before) != before:
            raise ValueError("pending edit base differs from candidate")
        try:
            s["sha"] = self._repo(s).apply(s["branch"], before, p["edits"], p["op"])
        except InvalidBatch as exc:
            s["rejected_path"] = exc.path
            s["feedback"] = {"invalid_batch": str(exc), "candidate": before}
            del s["pending"]
            pause(s, exc.reason, p["role"], s["feedback"])
            return
        s.pop("rejected_path", None)
        s.setdefault("applied", {})[p["op"]] = {
            "parent": before, "sha": s["sha"],
            "deleted": [edit["path"] for edit in p["edits"] if edit.get("op") == "delete"],
        }
        if p["role"] == "executor":
            fixing_gate = s.pop("gate_repair", False)
            if (s["targets"] or fixing_gate) and s["sha"] == before:
                pause(s, "repair_no_change", "executor", s["targets"])
                del s["pending"]
                return
            for finding in s["targets"]:
                s["repairs"][finding]["attempts"].append(
                    {"from": before, "to": s["sha"], "plan": s["plan"]["revision"]}
                )
            s.update(targets=[], executed_at=s["sha"])
            move(s, "reviewer")
        elif p["role"] == "test_writer":
            s["tests_at"] = s["sha"]
            if before != s["sha"]:
                move(s, "reviewer")
            else:
                move(s, "unit" if s.get("polished_at") == s["sha"] else "polisher")
        else:
            s["polished_at"] = s["sha"]
            if before != s["sha"]:
                s["polish_change"] = {"from": before, "to": s["sha"]}
            move(s, "reviewer" if before != s["sha"] else "unit")
        del s["pending"]

    def _review(self, s, result):
        polish = s.pop("polish_change", None)
        blocking = [f for f in result["findings"] if f["severity"] == "blocking" and f["kind"] != "pending_gate"]
        if not blocking:
            s.update(targets=[], revised=[], repairs={})
            if polish and polish["to"] == s["sha"] and result.get("polish_impact") == "mechanical":
                move(s, "unit")
            else:
                move(s, "requirements")
            return
        ids = [f["id"] for f in blocking]
        s["repairs"] = {i: record for i, record in s["repairs"].items() if i in ids}
        for f in blocking:
            record = s["repairs"].setdefault(f["id"], {"attempts": [], "observations": []})
            record["observations"].append({"sha": s["sha"], **f})
        persistent = set(ids).intersection(s["revised"])
        if persistent:
            pause(s, "persistent_finding", "planner", sorted(persistent))
            return
        repeated = [i for i in ids if len(s["repairs"][i]["attempts"]) >= 2]
        if repeated:
            s["failed_plan"] = s["plan"]["revision"]
        s.update(targets=ids, feedback=blocking, revised=repeated)
        move(s, "planner" if repeated else "executor")

    def _delegate(self, s):
        if not self._fresh(s):
            return
        if s.get("prepared_revision"):
            if not self._verify_feasibility(s, delegation=True):
                return
            route, detail = delegation.wave(self, s)
            if route == "contract_revision":
                if s.get("failed_contract") == s["contract"]["revision"]:
                    pause(s, "unchanged_contract", "planner", detail)
                else:
                    s.update(feedback=detail, failed_contract=s["contract"]["revision"])
                    move(s, "planner")
            elif route in ("delegate", "integrate"):
                move(s, route)
            else:
                pause(s, route, "delegate", detail)
            return
        idx = s["assignment_index"]
        if idx == len(s["assignments"]):
            move(s, "integrate")
            return
        a = s["assignments"][idx]
        child_id = s["id"] + "~repo~" + a["repo"]
        child = self.store.load(child_id)
        if child is None:
            saved = s.get("handoff") or {}
            child = self._new(
                child_id,
                "repository",
                s["issue"],
                [a],
                parent=s["id"],
                handoff=saved if saved.get("repo") == a["repo"] else None,
            )
            child["contract"] = s["contract"]
            self.store.save(child)
        if child.get("blocked_criterion"):
            criterion, previous = child["blocked_criterion"]
            if previous == self._criterion_evidence(s["issue"], criterion):
                pause(s, "worker_clarification", "delegate", child["id"])
                return
            del child["blocked_criterion"]
            child.pop("blocked", None)
        if (
            child["issue"]["fingerprint"] != s["issue"]["fingerprint"]
            or child.get("contract") != s["contract"]
        ):
            child.update(
                status="running",
                reason=None,
                next="planner",
                issue=s["issue"],
                contract=s["contract"],
                checked={},
                targets=[],
                repairs={},
                revised=[],
            )
            child.pop("tests_at", None)
            child.pop("polished_at", None)
        child = self._resume(child)
        s["children"][a["repo"]] = child_id
        if child["status"] != "ready":
            if child.get("blocked"):
                s["blocked"] = child["blocked"]
            pause(s, child.get("reason") or "child_paused", "delegate", child["id"])
            return
        s["assignment_index"] += 1

    def _verify_feasibility(self, state, *, delegation=False):
        if state["issue"].get("purifier"):
            return True
        policies = self.profile.get("integration", {}).get("evidence", {}).get("scenario_policies")
        if not policies and not state["issue"].get("verification"):
            return True
        current = (state.get("verification") or {}).get("revision") == state["prepared_revision"]
        checked_plan = state.get("verification_checked_plan")
        plan = (state.get("contract") or {}).get("revision")
        if current and (not delegation or checked_plan == plan):
            return True
        stage = "before repository delegation" if delegation else "before product planning"
        with self._operation(state, "command", "verification_feasibility", stage) as call:
            bound, failures = verification.evaluate(self, state)
            call["outcome"] = "blocked" if failures else "passed"
        if failures:
            state.pop("verification", None)
            state.pop("verification_checked_plan", None)
            pause(state, "verification_feasibility", "planner", {"failures": failures})
            return False
        state["verification"] = bound
        if delegation:
            state["verification_checked_plan"] = plan
        return True

    @staticmethod
    def _command(argv, cwd, env):
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise ValueError("check profile requires a command argument array")
        try:
            result = run_process(
                "gate",
                "integration",
                argv,
                cwd=cwd,
                env=env,
                timeout=120,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return result.returncode
        except subprocess.TimeoutExpired:
            return 124

    def _check_repo(self, s):
        repo = self._repo(s)
        cfg = self.profile["repos"][s["repo"]]
        if "web_gate" in cfg:
            check = repository_gate.run_gate(self, s, repo, cfg["web_gate"])
            self.store.event(s, "unit", "passed" if check["passed"] else "failed", "check/repository")
            return check
        with repo.checkout(s["sha"]) as path:
            sha = git(path, "rev-parse", "HEAD")
            with self._operation(s, "command", "unit", "repository gate", sha=sha) as call:
                env = repository_test_environment(os.environ)
                measured = repository_gate.measure(cfg["unit"], path, env, cfg.get("timeout", 120))
                code = measured["exit"]
                outcome = repository_gate.classification("unit", measured, cfg.get("unit_gate", {}))
                call["peak_rss_bytes"] = measured["peak_rss_bytes"]
                call["exit"] = code
                call["outcome"] = outcome
            clean = not git(path, "status", "--porcelain", "--untracked-files=no")
            passed = code == 0 and clean and sha == git(path, "rev-parse", "HEAD")
            self.store.event(s, "unit", "passed" if passed else "failed", "check/unit")
            return dict(
                name="unit",
                sha=sha,
                exit=code,
                passed=passed,
                **({"outcome": outcome} if code and (outcome != "unknown" or "unit_gate" in cfg) else {}),
                dependency=cfg.get("unit_dependency", "isolated"),
                commands=[{**measured, "name": "unit", "argv": cfg["unit"]}],
            )

    def _members(self, s):
        if s["kind"] == "repository":
            return [s]
        return [self.status(s["children"][a["repo"]]) for a in s["assignments"]]

    def _integrate(self, s):
        if not self._fresh(s):
            return
        failures = [r for r in check_environment(self, s, integration=True) if not r["passed"]]
        if failures:
            pause(s, "integration_environment", "integrate", failures)
            return
        cfg = self.profile["integration"]
        with ExitStack() as stack:
            trees, revisions = {}, {}
            for child in self._members(s):
                name = child["repo"]
                repo = self._repo(child)
                if (
                    not child["checked"]["passed"]
                    or child["checked"]["sha"] != child["sha"]
                    or ref(repo.path, child["branch"]) != child["sha"]
                ):
                    raise ValueError("stale repository verdict")
                path = stack.enter_context(repo.checkout(child["sha"]))
                trees[name], revisions[name] = str(path), git(path, "rev-parse", "HEAD")
            if s.get("prepared_revision"):
                children = {child["repo"]: child for child in self._members(s)}
                for name, member in s["manifest"]["members"].items():
                    if name in trees:
                        continue
                    path = bare_path(self.store.root, s["id"], name)
                    sha = s.get("release_dependencies", {}).get(name, member["sha"])
                    tree = stack.enter_context(GitRepo(path, path).checkout(sha))
                    trees[name], revisions[name] = str(tree), git(tree, "rev-parse", "HEAD")
                if not cfg.get("evidence", {}).get("scenarios") and not s["issue"].get("purifier"):
                    pause(s, "integration_evidence", "integrate", "Configure named integration scenarios.")
                    return
                check = joint.run(self, s, trees, revisions, children, cfg)
                if any(git(path, "status", "--porcelain", "--untracked-files=no") or
                       git(path, "rev-parse", "HEAD") != revisions[name] for name, path in trees.items()):
                    check.update(passed=False, failure={"kind":"evidence", "diagnostic":"Verifier modified an input tree."})
                s["checked"] = check
                s.setdefault("joint_history", []).append(check)
                self.store.event(s, "integration", "passed" if check["passed"] else "failed", "check/integration")
                if check["passed"]:
                    move(s, "reviewer")
                elif check["failure"]["kind"] == "repository":
                    self._repair_child(s, children[check["failure"]["repo"]], check["failure"])
                else:
                    pause(s, "integration_" + check["failure"]["kind"], "integrate", check["failure"])
                return
            env = dict(os.environ, DEV_FACTORY_TREES=json.dumps(trees))
            with self._operation(s, "command", "integration", "joint gate", sha=revisions) as call:
                code = self._command(cfg["argv"], trees[cfg["cwd"]], env)
                call["exit"] = code
                call["outcome"] = "passed" if code == 0 else "failed"
            clean = all(
                not git(path, "status", "--porcelain", "--untracked-files=no")
                and git(path, "rev-parse", "HEAD") == revisions[name]
                for name, path in trees.items()
            )
            passed = code == 0 and clean
            s["checked"] = dict(name="integration", revisions=revisions, exit=code, passed=passed)
            self.store.event(s, "integration", "passed" if passed else "failed", "check/integration")
            if passed:
                move(s, "publish")
            else:
                pause(s, "integration_failed", "integrate", s["checked"])

    def _finish_review(self, state, claims):
        route, detail = acceptance.conclude(self, state, claims)
        if route in ("publish", "integrate"):
            move(state, route)
        elif route == "code_defect":
            self._repair_child(state, self.status(state["children"][detail["repo"]]), detail)
        elif route == "contract_defect":
            state.update(feedback=detail)
            move(state, "planner")
        else:
            pause(state, route, "reviewer", detail)

    def _repair_child(self, state, child, feedback):
        child.update(status="running", next="executor", reason=None, detail=None, checked={},
                     gate_repair=True, feedback=feedback)
        self.store.save(child)
        move(state, "delegate")

    def reconcile(self, run):
        with self.store.exclusive(run):
            state = self.status(run)
            if (not isinstance(self.delivery, GitHubDelivery) or state["parent"] or
                    state["status"] != "done" or not state.get("local_delivery")):
                raise ValueError("reconcile requires a delivered GitHub run")
            state.update(status="running", next="release", release_status="checking")
            return self._drive(state)

    def _publish(self, s):
        if not self._fresh(s):
            return
        members = self._members(s)
        revisions = {c["repo"]: c["sha"] for c in members}
        if s["kind"] == "product" and (
            not s["checked"].get("passed") or s["checked"].get("revisions") != revisions
        ):
            raise ValueError("missing integration evidence for candidate set")
        if s["kind"] == "product" and s.get("prepared_revision"):
            cached, _ = acceptance.current(s)
            if (not s.get("story_review", {}).get("accepted") or
                    s["story_review"]["binding"] != s["checked"]["binding"] or cached.keys() != acceptance.expected(s)):
                raise ValueError("story approval is missing for the tested candidate set")
        for c in members:
            repo = self._repo(c)
            if (
                c["checked"].get("sha") != c["sha"]
                or not c["checked"].get("passed")
                or ref(repo.path, c["branch"]) != c["sha"]
            ):
                raise ValueError("missing exact-head evidence")
        if s["issue"].get("replan_dispositions"):
            s["replan_report"] = acceptance.replan_report(s)
        if isinstance(self.delivery, GitHubDelivery):
            release.prepare(self, s, members)
            return
        if self.delivery is None:
            s["local_delivery"] = {
                "revisions": revisions,
                "candidates": {c["repo"]: {"git_dir": str(self._repo(c).path), "branch": c["branch"],
                                           "base": c["base"], "sha": c["sha"]} for c in members},
            }
            s.update(status="done", release_status="local_review", next=END)
            return
        for c in members:
            if c["sha"] == c["base"]:
                continue
            result = self.delivery.publish(c["repo"], c["branch"], c["sha"], self._repo(c).path)
            if (
                result["state"] != "open"
                or result["draft"] is not False
                or result["sha"] != c["sha"]
                or result["branch"] != c["branch"]
                or not result["url"]
            ):
                raise ValueError("publication does not match verified candidate")
            s["publications"][c["repo"]] = result
            self.store.save(s)
        s.update(status="done", next=END)
