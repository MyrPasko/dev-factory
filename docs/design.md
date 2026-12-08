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
contradiction pauses repository work when the current prepared revision leaves
it unresolved.

Planned workflow delivery produces a pushed task branch and an open, non-draft PR
for each changed repository. Its default handoff leaves the PRs for human review.
QA transitions, PR follow-up and merging require their own task authorization.
Changes to Dev Factory itself follow [the contributor procedure](../CONTRIBUTING.md).

## Purifier handoff

Purifier reads the Jira description and acceptance criteria alongside the linked
Figma design and attachments identified as requirements evidence.
An in-scope behavior shown only in one of those visual sources is a requirement.
Purifier records it in the prepared revision with a reference to the exact
Figma node or attachment and the observable behavior it establishes. If a
visual source leaves an interaction or business rule ambiguous, Purifier asks
for clarification.

Before handing off a story as ready for development, Purifier compares the
sources and records any material discrepancy with both references, its impact
and a specific question. Resolve material discrepancies before implementation
begins. A Developer compromise already adopted for the discrepancy counts as
its resolution, including while PO confirmation is pending.

For each prepared revision, Purifier publishes a human-readable Jira comment and
attaches a YAML file to the same Jira story. Both outputs describe the same
revision. The YAML is the structured handoff for development agents. It records
the story key, the prepared revision and the full set of Purifier findings,
decisions and open questions.

Each finding identifies the affected requirement or acceptance criterion,
the problem and the source evidence. Each resolved finding links to its adopted
decision and describes how to address the problem. Record every accepted decision,
including each Developer compromise, with its scope and source.
Distinguish a working Developer compromise with PO confirmation pending from an
open question that still needs a decision.

DevFactory intake uses the YAML to prepare the versioned story input for its
workers, preserving links between findings, decisions and their sources. A
Developer compromise explicitly recorded in that input takes precedence over
contradictory story text, designs, screenshots and other evidence on the point it
resolves until a new prepared revision records a superseding PO decision.

The [draft shared handoff contract](../contracts/purifier-devfactory/README.md)
records the proposed full-analysis artifact and optional human-approved Run
Scope Replan. It does not change the implemented prepared-input format or
establish direct compatibility with the current external Purifier skill.

## Product Planner evidence

The Product Planner reads the Purifier YAML, opens linked Figma nodes for
design context and screenshots, and inspects story screenshots as images.
DevFactory gives both planning roles access to the evidence for the same
prepared revision. The product contract ties each affected behavior and its
expected outcome to the criterion, finding, decision or visual source that
supports it. These references also let the Product Plan Evaluator verify the
plan independently.

If either planning role discovers a new material discrepancy or cannot read a
required source, DevFactory blocks delegation and returns a specific question
or access issue to the operator and Purifier. The operator can supply the next
prepared revision for the same attempt, keeping its pinned Git baselines.
The [implementation plan](product-planning-evidence-implementation.md)
defines the delivery steps and acceptance checks.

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
