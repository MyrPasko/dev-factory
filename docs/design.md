# Workflow design

This document records the intended workflow for Dev Factory. It is design input;
[the README](../README.md#project-status) records implementation status.

## Scope

The planned development stage accepts a Jira Story or Bug, gathers its approved
requirements and coordinates implementation, engineering checks and PR delivery.
Requirements preparation and subsequent QA validation remain separate stages.

Two entry points use the same repository workflow:

- A repository run handles a contained change in one authorized checkout.
- A product run coordinates authorized repository assignments and verifies their
  actual candidate revisions together where integration is required.

If a repository run discovers required edits elsewhere, it preserves progress and
asks the developer to choose product-level continuation or a freeze. That discovery
does not grant permission to change the other repository.

## Proposed architecture

A LangGraph controller owns transitions, checkpoints, pause/resume and validation
of structured worker results. A common worker interface separates orchestration
from the initial headless Claude Code adapter and from repository-specific tools.
The interactive launcher remains a separate component.

The role sequence is:

1. A Planner proposes an evidence-backed approach; an independent Plan Evaluator
   accepts it, requests revision or identifies a decision for the developer.
2. An Executor implements the approved plan within its assignment.
3. A Reviewer reports blocking findings and advisory suggestions. Repairs return
   through the Executor. Stable finding identifiers distinguish repeated defects
   from new findings and interrupted attempts.
4. A Requirements Evaluator checks coverage; a Test Writer adds meaningful checks;
   a Polisher applies repository conventions. Changes reopen affected evidence.
5. The delivery gate binds the final candidate commits to their checks and PRs.

The design calls for replanning when the same blocking defect reproduces after
two completed repairs. If it persists after implementation of the revised,
approved plan, the run pauses for the developer.

Jira, Git, GitHub, workers, context sources and check execution sit behind explicit
interfaces. Role-specific context includes provenance and, when available, source
revisions. A restart reconciles external effects against their recorded identities
before retrying them.

## Requirements and delivery boundaries

The requirements owner edits requirements and acceptance criteria. Agents record
clarification requests and supporting evidence within the authorized issue scope.
Minor questions may allow work to continue with a stated assumption. A material
contradiction pauses the issue's repository work until the requirements evidence
is consistent.

Planned workflow delivery produces a pushed task branch and an open, non-draft PR
for each changed repository. Its default handoff leaves the PRs for human review.
QA transitions, PR follow-up and merging require their own task authorization.
Changes to Dev Factory itself follow [the contributor procedure](../CONTRIBUTING.md).

## Data and diagnostics

Diagnostic events must stay on the operator's machine. External tracing must
remain disabled for the controller and workers, including metadata-only exports.
This requirement needs an observed transport check before live use. The privacy
boundary covers diagnostic exports; model requests require their own configured
provider and task authorization.

Keep diagnostic records minimal: workflow version, local run ID, candidate
revision, role, attempt, finding or check identity, outcome and local evidence
reference. Private source, issue bodies, diffs and full transcripts do not belong
in default diagnostic logs or public fixtures.

## Implementation order and evidence

1. Choose the controller language, package manager and persistence implementation.
   Build the common contracts, reusable repository workflow and product entry
   point with a small local context source.
2. Verify routing, rejected plans, review repair limits, scope decisions,
   freeze/resume, effect reconciliation and local diagnostics using synthetic
   issues, scripted workers and disposable repositories. Simulate publication.
3. Run a harmless real worker compatibility check under the intended identity and
   verify its effective context and diagnostic settings. Record simulated and
   live integration results separately.
4. Record the tested graph, role instructions, configuration and exact revisions
   before an explicitly authorized first real issue run. Preserve failures as
   regression cases.
5. Connect real knowledge sources and evaluate their effect against representative
   tasks with known expected outcomes.

The interactive entry mechanism, durable run lifetime, check profiles, evidence
retention, resource limits and shared test-environment coordination still need
concrete design decisions and verification. No live integration or runtime
readiness is established by this document.
