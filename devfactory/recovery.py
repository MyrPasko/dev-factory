"""Converge manual Jira-backed recovery to one compatible workflow checkpoint."""

from .purifier import PublicationError, index


def explicitly_resolved(old_issue, incoming, identity):
    package = incoming["purifier"]
    analysis = package["analysis"]
    old_analysis = old_issue["purifier"]["analysis"]
    blockers = index(analysis["blockers"], "blockers")
    questions = index(analysis["questions"], "questions")
    prerequisites = index(analysis["prerequisites"], "prerequisites")
    previous = index(old_analysis["blockers"], "blockers").get(identity, {})
    if identity in blockers:
        blocker = blockers[identity]
        if blocker["status"] == "resolved":
            return bool(blocker.get("resolved_by") or (
                prerequisites.get(blocker.get("prerequisite_id"), {}).get("status") == "available"))
        changes = (package.get("replan") or {}).get("changes", [])
        covered = {item for change in changes if identity in change["blocker_ids"] for item in change["requirement_ids"]}
        scope = previous.get("affected_requirements", [])
        return bool(scope and set(scope) <= covered)
    if identity in questions:
        question = questions[identity]
        return question["status"] == "answered" and bool(question.get("answered_by"))
    if identity in prerequisites:
        return prerequisites[identity]["status"] == "available"
    if previous.get("prerequisite_id"):
        return prerequisites.get(previous["prerequisite_id"], {}).get("status") == "available"
    if previous.get("question_id"):
        question = questions.get(previous["question_id"], {})
        if question.get("status") == "answered" and question.get("answered_by"):
            answer = index(analysis["clarifications"], "clarifications")[question["answered_by"]]
            old_answer = index(old_analysis["clarifications"], "clarifications").get(question["answered_by"])
            return answer != old_answer and set(previous["affected_requirements"]) <= set(answer["affected_requirements"])
    return identity == "requirements-readiness" and analysis["requirements_readiness"]["verdict"] == "READY"


def dynamic_resolution(blocked, previous, incoming):
    criterion = blocked["question"]["criterion"]
    stable_id = blocked["source"]
    analysis = incoming["purifier"]["analysis"]
    old_analysis = previous["purifier"]["analysis"]
    old_clarifications = index(old_analysis["clarifications"], "clarifications")
    return any(old_clarifications.get(choice["id"]) != choice and criterion in choice["affected_requirements"] and (
        stable_id in (choice["id"], choice.get("question_id"))
        or any(ref["source"] == stable_id for ref in choice["sources"])
        or any(question["id"] == choice.get("question_id") and
               question["question"] == blocked["question"]["request"] for question in analysis["questions"])
    ) for choice in analysis["clarifications"])


def adopt(controller, state, issue):
    """Return whether the caller should dispatch, with every mutation committed first."""
    if state["version"] != controller.version:
        raise PublicationError("incompatible_resume", "The pinned execution profile or driver changed. Use a new attempt.")
    before = state["issue"]
    if issue["revision"] == before["revision"]:
        return (not state.get("blocked") and state["status"] in
                ("preparing", "preparation_failed", "running", "paused"))
    blocked = state.get("blocked") or {}
    pending = dict(blocked.get("purifier", {}))
    if not pending and not blocked:
        raise PublicationError("incompatible_resume", "A different publication requires a recorded human-decision blocker.")
    addressed = {identity for identity in pending if explicitly_resolved(before, issue, identity)}
    # Partial coverage of a known blocker may resolve some of its recorded requirements.
    for identity, item in pending.items():
        current = issue["purifier_blockers"].get(identity)
        if current and set(current["requirements"]) < set(item["requirements"]):
            changes = (issue["purifier"].get("replan") or {}).get("changes", [])
            covered = {rid for change in changes if identity in change["blocker_ids"] for rid in change["requirement_ids"]}
            if set(item["requirements"]) - set(current["requirements"]) <= covered:
                addressed.add(identity)
    dynamic = blocked.get("workers", [blocked] if "question" in blocked else [])
    resolved_workers = [row for row in dynamic if dynamic_resolution(row, before, issue)]
    if not addressed and not resolved_workers:
        raise PublicationError("resume_blocker_unresolved", "The current publication does not resolve a recorded blocker.")
    remaining = {identity: item for identity, item in pending.items()
                 if identity not in addressed and identity not in issue["purifier_blockers"]}
    unresolved_workers = [row for row in dynamic if row not in resolved_workers]
    issue["purifier_blockers"].update(remaining)

    changed = {item for item in before["criteria"].keys() | issue["criteria"].keys()
               if controller._criterion_evidence(before, item) != controller._criterion_evidence(issue, item)}
    state.setdefault("publication_history", []).append({
        "previous": before["purifier"]["record"], "adopted": issue["purifier"]["record"],
        "resolved_blockers": sorted(addressed), "resolved_worker_blockers": [b["id"] for b in resolved_workers],
        "affected_requirements": sorted(changed),
    })
    state["revision_history"][issue["revision"]] = issue["fingerprint"]
    state.update(issue=issue, prepared_revision=issue["revision"], reason=None, detail=None, status="running",
                 next="planner", checked={}, assignment_index=0)
    for field in ("blocked", "blocked_criterion", "story_review", "release_inputs", "requested_scenarios",
                  "verification", "verification_checked_plan", "plan", "sessions", "feedback", "failed_contract"):
        state.pop(field, None)
    if state["kind"] == "repository" or not state.get("manifest"):
        for assignment in state["assignments"]:
            assignment["criteria"] = list(issue["criteria"])
    if state["kind"] == "repository" and changed:
        invalidate(state)
    ready = controller._intake(state, issue)
    if unresolved_workers:
        worker_block = unresolved_workers[0]
        state["blocked"] = {**worker_block, "workers": unresolved_workers, "purifier": issue["purifier_blockers"]}
        state.update(status="paused", reason="worker_clarification", retry="planner",
                     detail=[row["question"] for row in unresolved_workers])
        ready = False

    children = [controller.store.load(run) for run in state.get("children", {}).values()]
    with controller.store.transaction():
        controller.store.save_purifier_package(state["id"], issue)
        if "manifest" not in state:
            if ready:
                state.update(status="preparing", next="snapshot")
            preparation = controller.store.preparation(state["id"])
            preparation["state"] = state
            controller.store.save_preparation(preparation)
        else:
            for child in children:
                criteria = set(child["assignments"][0]["criteria"])
                if changed & criteria:
                    invalidate(child)
                elif child.get("blocked"):
                    child.update(status="running", next=child.get("retry", "planner"), reason=None, detail=None)
                child.pop("blocked", None)
                child.pop("blocked_criterion", None)
                controller.store.save(child)
            controller.store.save(state)
    return ready


def invalidate(state):
    state.update(status="running", next="planner", reason=None, detail=None, checked={},
                 targets=[], revised=[], repairs={})
    for field in ("tests_at", "polished_at", "verification_checked_plan", "sessions"):
        state.pop(field, None)
