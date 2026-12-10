---
name: devfactory-operator
description: Supervise a Dev Factory run in Local Dev. Use for launch readiness, run status, progress reporting, technical stops, safe same-run recovery, budget-reset alarms, and the parallel retrospective. Use the repository's development workflow for ordinary feature implementation.
---

# Dev Factory operator

Own observability and recovery for the run the user authorized. Let Dev Factory's Product and Repository roles perform their assigned work. Use the full role names in reports, including Product Plan Evaluator and Repository Requirements Evaluator.

Find the installed driver and the exact issue and run ID. For v3, the usual path is `<local-dev>/local-devfactory/v3/driver`. Locate the Dev Factory checkout's `docs/devfactory-operator.md` for setup, command examples and handoff. Use the installed driver's behavior and current receipts for live claims.

## Observe the same run

- Outside a scheduled cooldown or user pause, use `status ISSUE RUN` first. Use `attach`, saved `evidence` and the run journal to verify the relevant transition, role, repository, call and result. Read the actual worker trace for a specific ambiguity. Share findings and evidence references with credentials and sensitive payloads removed.
- Check controller activity and last observed work independently of the initiating Claude session. An idle console or interrupted monitor can coexist with an active driver. After resume, verify the next live role or gate. An acknowledgement alone confirms dispatch.
- Distinguish readiness, planning, implementation, repository checks, joint integration, Product Review and delivery. A passing `doctor` establishes readiness. Check that the Product Planner and Product Plan Evaluator can read the prepared source files, and use observed reads when reporting that they inspected those sources. An isolated smoke confirms only the case it exercised. Confirm the final delivery mode and result from the run record.
- Start a run only on authorization. If a launch reply was lost, find the owned attempt and reuse its operation ID and original inputs when retrying that launch. For recovery, use `resume` on the same ID. A separate launch needs its own authorization.
- For ongoing supervision, report every five minutes while the run is active unless the user sets another cadence. Use the same chat and give the local check time, current role or repository, material change and any decision needed. Surface a new blocker or meaningful transition promptly. Consolidate unchanged pauses and recent duplicate updates. End the monitor when the run reaches a verified terminal state or the user requests it.

## External budget or rate limit

When further calls cannot progress before a known reset, pause recurring polls and any active follow process, then set one persistent, one-time alarm in the current chat. Treat monitoring and workflow control as separate operations. Use the user's exact time if supplied. Otherwise schedule just after the provider's reported reset in the user's time zone. Verify the alarm and monitor state. Retain the issue, run ID and resume condition in the alarm prompt.

Skip project status probes and worker retries during the cooldown. If the reset time is unavailable, look for it in the provider's message or configured usage source and report the blocker when the user can help. A worker deadline, command timeout or graph limit needs its own diagnosis.

At the alarm, check the exact run and verify that the budget is available before resuming the paused step. A single authorized resume can serve as the availability check when there is no separate signal. Restore the prior monitoring cadence if work continues, and retire the one-time alarm. If the provider reports another limit, schedule against the new reset. Respect a user pause or cancellation throughout.

## Recover a technical stop

- Diagnose the failed step and verify its cause at the owning layer. Separate provider budget, role deadline, runner or container resource limits, command failures, workflow budgets and evidence validation. On a sleeping host, distinguish elapsed calendar time from a monotonic worker timer.
- Fix recoverable stops autonomously within existing authorization. Reproduce uncertain fixes on isolated inputs, then verify the exact affected checkpoint, command or candidate. Stage input changes until the affected worker or gate has stopped at a verified checkpoint. Keep unrelated work moving where the approved dependency graph allows it and its pinned inputs are unchanged.
- Prefer the normal same-run resume after confirming that the checkpoint is recoverable and has no active controller owner. Preserve the accepted publication, contract, runner capability, profile, driver, Git baselines, candidate SHAs and role session as applicable. A newer Purifier publication must resolve a recorded blocker and pass the driver's compatibility checks. For a human-decision pause, obtain the authorized resolution and resume explicitly.
- A change to the pinned execution environment normally requires a separate attempt. For an explicitly approved same-run exception, wait for a quiescent checkpoint, make a private backup, prove the exact proposed change on a copy, and verify the resulting version, session and evidence after resume. Identify the specific decision, permission or access the user must supply when it blocks recovery.
- Separate a configured future timeout from the deadline of an already launched process. Use a supported override at the applicable checkpoint. Avoid interrupting a progressing role solely to apply a precautionary extension when a verified fallback can be staged.
- Respect the configured delivery and authorization for each repository, environment and external action. A Run Scope Replan governs what this run builds within its approved scope. It keeps its existing delivery mode, and unresolved blockers outside the replan remain in force.

## Preserve evidence and keep the retrospective current

- Reuse evidence only when the relevant contract, test and fixture inputs, runner and candidate SHAs still match. When a joint request changes, verify the new binding and the actual isolated stand before resuming. Use an explicit container context and verify the engine identity. Check the container's own resource limits when a runner fails even though the host has capacity.
- A passing command and a passing named case are different claims. Verify each citation against the corresponding receipt and candidate. Keep scratch diagnostics separate from accepted evidence. Route a verified implementation or evidence defect through the role and gate that own it.
- Log every observed stop, inconsistency or change that interrupts or redirects work, including those recovered without asking the user. Maintain the private timeline and retrospective agenda in parallel with the run. Record local time, run and step, impact, observed cause or uncertainty, safe evidence reference, repair or decision, and the verified result. Include the fallback or regression check needed to prevent recurrence. Review all entries at the retrospective and record outcomes and owners.
- Preserve the existing run's authorization boundary. Ask for the specific decision or access needed when safe recovery depends on it. Keep private profiles, credentials, transcripts, ticket material and run artifacts outside public commits.
