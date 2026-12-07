"""Reconcile authorized assignments before scheduling independent repository graphs."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context

from .contracts import digest


def inputs(contract, assignment, issue):
    name = assignment["repo"]
    clauses = [c for c in (contract or {}).get("clauses", []) if name in c["actions"]]
    requirements = {c: [issue["criteria"][c], [a for a in issue["answers"] if a["criterion"] == c]]
                    for c in assignment["criteria"]}
    bundle = [{**assignment, "requires": sorted(assignment.get("requires", []))}, clauses, requirements]
    claims = [claim for claim in (contract or {}).get("requirement_claims", [])
              if claim["criterion"] in requirements]
    if claims:
        sources = issue.get("requirement_sources", {})
        bundle.append([claims, {key: sources[key] for claim in claims for key in claim["sources"]}])
    return digest(bundle)


def synchronize(controller, state):
    children = {}
    for assignment in state["assignments"]:
        name = assignment["repo"]
        identity = state["id"] + "~repo~" + name
        child = controller.store.load(identity)
        binding = inputs(state["contract"], assignment, state["issue"])
        if child is None:
            saved = state.get("handoff") or {}
            handoff = saved if saved.get("source_run") and saved["repo"] == name else None
            child = controller._new(identity, "repository", state["issue"], [assignment],
                                    parent=state["id"], handoff=handoff)
        if state.get("reuse_from") and "work_inputs" not in child:
            controller.offer_reuse(child, state["reuse_from"])
        previous = child.get("work_inputs")
        if previous and previous != binding:
            changed_task = child["assignments"] != [assignment]
            child.update(status="running", reason=None, detail=None, checked={}, targets=[], repairs={}, revised=[],
                         next="planner" if changed_task or not child.get("executed_at") else "reviewer")
            for key in ("blocked", "blocked_criterion", "tests_at", "polished_at"):
                child.pop(key, None)
        child.update(work_inputs=binding, contract=state["contract"], issue=state["issue"],
                     prepared_revision=state["prepared_revision"], assignments=[assignment])
        controller.store.save(child)
        children[name] = child
    state["children"] = {name: child["id"] for name, child in children.items()}
    controller.store.save(state)
    return children


def wave(controller, state):
    children = synchronize(controller, state)
    ready = {name for name,c in children.items() if c["status"] == "ready"}
    if len(ready) == len(children):
        return "integrate", None
    tasks = [c for name,c in children.items() if name not in ready and
             set(c["assignments"][0].get("requires", [])) <= ready]
    if not tasks:
        return "assignment_dependencies", sorted(children.keys() - ready)

    def execute(child):
        try:
            with controller.store.exclusive(child["id"]):
                return controller._resume(child)
        finally:
            controller.store.close_thread()

    stopped = []
    with ThreadPoolExecutor(max_workers=min(len(tasks), controller.profile.get("parallelism", 4))) as pool:
        jobs = [pool.submit(copy_context().run, execute, child) for child in tasks]
        for job in as_completed(jobs):
            child = job.result()
            if child["status"] != "ready":
                stopped.append(child)
    if stopped:
        child = next((c for c in stopped if c.get("blocked")), stopped[0])
        if child.get("blocked"):
            state["blocked"] = child["blocked"]
        return child.get("reason") or "child_paused", {"child":child["id"], "detail":child.get("detail")}
    return "delegate", None
