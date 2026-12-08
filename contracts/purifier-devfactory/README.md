# Purifier ↔ Dev Factory shared handoff

**Status: draft.** This directory is the repo-owned reference for the shared
handoff decisions agreed so far. [contract.json](contract.json) is the compact
machine-readable decision record. It is **not** a YAML wire schema, runtime
configuration, or evidence that either project implements the target handoff.
Keep the wire formats unset until both sides agree on them.
Read the [decision log](DECISIONS.md) for accepted, open, and superseded
decisions before changing either side of the handoff.

The contract stays at this path when Purifier moves from its temporary Claude
Code skill into an independent LangGraph project in this repository. Until then,
the external Purifier skill may read this directory and compare its output
without changing Dev Factory files.

## Responsibility and precedence

| Concern | Purifier | Dev Factory |
| --- | --- | --- |
| Full story analysis | Publishes requirement items, findings, sources, decisions, open questions, blockers, and requirements readiness. | Consumes the published analysis as prepared input. |
| Developer Compromise | Records a scoped working answer to a requirement discrepancy pending a PO decision. | Applies that answer only within its recorded scope. |
| Run Scope Replan | Publishes a second artifact only after an explicit human Developer decision to unblock development. Agent recommendations alone cannot adopt it. | Applies a valid published replan on a normal start without asking again. Uncovered blockers remain blockers. |
| Run evidence | Does not author run IDs, Git SHAs, runner commands, or test results in the handoff. | Pins exact input artifacts and Git SHAs, selects checks, and reports what ran. |

The first target YAML is a **full analysis**; the optional second YAML is the
adopted Run Scope Replan. A replan may address a contradiction, an open question,
or an implementation prerequisite. The full analysis preserves the original
finding and its readiness verdict; Dev Factory computes readiness for the
effective run scope. A damaged, stale, or ambiguous handoff is rejected before
Git snapshots with a specific diagnostic. A new independent failure is reported
separately.

## Current compatibility, observed 8 December 2026

The external Purifier skill currently publishes a `qa-decisions/1` attachment
containing decisions and clarifications, not the full target analysis.
Dev Factory's [prepared input](../../devfactory/requirements_sources.py)
accepts `purifier-v1` YAML or prepared JSON; its [operator](../../devfactory/operator.py)
does not fetch the Purifier attachment as the target handoff. The formats are
**not directly compatible**. Revalidate this dated observation against both
codebases before reporting current compatibility.

This public repository must not contain private Jira stories, QA Toolkit code,
credentials, operator profiles, or raw pilot artifacts. Use synthetic fixtures
when the wire formats and conformance tests are added. See the
[repository boundary](../../README.md#public-repository-boundary).

## Read-only comparison for the current Purifier skill

When asked to compare Purifier with Dev Factory, read this file,
[contract.json](contract.json), and [DECISIONS.md](DECISIONS.md), then inspect
the Purifier publisher and a synthetic or explicitly authorized output.
Report each agreed rule as `matches`, `contradicts`, or `not verifiable`, citing
the supporting file and field. Always report the wire formats as **not yet
agreed** while `wire_formats` contains `null`. Do not turn a draft rule into a claim of runtime
compatibility. Do not edit the other project as part of this comparison.

After the wire formats are agreed, add versioned schemas and synthetic fixtures
here. Purifier should validate its output before publication; Dev Factory
should validate the received artifacts at installation, `doctor`, and start.
Both projects should run the same fixtures in CI. Add consumer support before
Purifier starts publishing a new format.

## Authority and change procedure

- Tracked code and repeatable tests establish **implemented behavior**.
- [docs/design.md](../../docs/design.md) records intended workflow behavior.
- This directory records the **shared handoff draft**. The private v3 discussion
  notes provide rationale, not a second machine contract.
- [DECISIONS.md](DECISIONS.md) records the dated decision history and must be
  updated after a material agreement or correction.
- Change `contract.json` and this README together in one PR. Review changes
  from both the Purifier and Dev Factory perspectives. Do not mark a wire
  format agreed until schemas, examples, compatibility policy, and both
  validators are specified.
