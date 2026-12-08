# Purifier ↔ Dev Factory decision log

**Status: working record.** This log captures decisions from the 8 December
2026 Developer discussion. It records rationale and superseded proposals for
the external Purifier skill and the future in-repo Purifier project. The
[shared handoff](README.md) routes agents; [contract.json](contract.json) is the
compact record of agreed invariants. Neither file is a finalized YAML schema
or evidence that Dev Factory implements the target handoff.

Read **Accepted** before changing the Purifier publisher or Dev Factory intake.
Treat **Open** as design questions, and do not implement a **Superseded** proposal
as if it were the active plan. When asked to compare the projects, report each
material difference with file and line evidence; a producer change does not
silently become a consumer-approved contract.

## Accepted decisions

| ID | Decision | Consequence for the handoff |
| --- | --- | --- |
| D-001 | Keep Developer Compromise and Run Scope Replan separate. Developer Compromise is scoped to a requirement discrepancy pending a PO decision. Run Scope Replan changes the work to perform when normal development is blocked. | Purifier must not encode a replan as a new Developer Compromise. Dev Factory must retain both identities and their scopes. |
| D-002 | The human Developer must explicitly adopt every Run Scope Replan during story preparation. Agents may analyze and recommend; publication confirmation alone does not adopt a scope change. | Purifier records the choice before publishing the second YAML. No adopted choice means no replan file. |
| D-003 | Purifier is the producer of two target YAML artifacts: a required full story analysis, including any Developer Compromises, and an optional list of adopted Run Scope Replans. | The current decisions-only YAML is insufficient as the target full analysis. The second artifact appears only after manual intervention. |
| D-004 | A valid published replan is an instruction to Dev Factory during normal start. Dev Factory does not ask the Developer to approve the same choice again. | `doctor`, planning, assignments, checks, review, and recovery use one pinned effective scope. |
| D-005 | A replan covers only the requirements and blockers it names. The original analysis and PO sources remain traceable; an uncovered blocker or new independent failure remains visible. | Dev Factory derives effective run readiness instead of erasing the original analysis verdict. |
| D-006 | Purifier handoff artifacts describe requirements, chosen behavior, evidence, and scope. Run IDs, Git SHAs, runner commands, executed scenarios, and test results belong to Dev Factory. | The published second YAML is an input to development, not a failed-run report. |
| D-007 | The current Purifier implementation stays an external Claude Code skill temporarily. The intended destination is an independent LangGraph Purifier project beside Dev Factory in one repository, with shared contracts at a stable path. | The skill may read this contract directory and report mismatches now. Later relocation must preserve the handoff path and independent project boundaries. |
| D-008 | Active and newly maintained Dev Factory documentation is written in English. Older review records remain historical sources. | Update this log and the shared contract in English after each decision; do not translate history merely to imply that its evidence is current. |
| D-009 | The selected protocol name is Run Scope Replan. | Use this name in the shared contract and future implementation; do not retain the earlier Apollo 13 working name. |
| D-010 | Requirements can be `READY` while an implementation prerequisite still blocks development. | Preserve requirements readiness in the full analysis and assess the effective run scope separately when a human-approved replan addresses that prerequisite. |

## Open decisions

| ID | Question | Why it remains open |
| --- | --- | --- |
| O-001 | Exact format, filename, and publication identity of the full-analysis YAML. | The current external producer publishes `qa-decisions/1`; the current consumer reads `purifier-v1`. They are not directly compatible. |
| O-002 | Final field names, action set, and compatibility policy for the Run Scope Replan YAML. | A producer-side `run-scope-replan/1` implementation has been observed, but Dev Factory has not accepted or consumed that wire format. |
| O-003 | How to detect a Jira story change after Purifier publication and bind the two current attachments without ambiguity. | A hash of published bytes binds a pair, but does not by itself prove that upstream story content stayed unchanged. |
| O-004 | Statuses for original verification scenarios and authority for PR publication and release after a replan. | A replan must not be mislabeled as the existing owner-approved scenario deferral. |
| O-005 | Applying a new Purifier publication to a paused run, including affected-check invalidation and pinned profile compatibility. | The existing driver pins inputs and Git SHAs; automatic replacement would change their meaning. |
| O-006 | The precise boundary when an unresolved discrepancy could lead to either Developer Compromise or Run Scope Replan. | The protocols have different effects; one choice must not be encoded twice without an explicit rule. |
| O-007 | The final one-request Claude Code launcher and independent-work behavior after later blockers. | Both are v3 discussion topics, not implemented by this contract record. |

## Superseded proposals

| ID | Earlier idea | Why it was rejected or replaced |
| --- | --- | --- |
| S-001 | Expand Developer Compromise into a general override of PO decisions and verification gates. | It would erase the protocol boundary. D-001 establishes a separate Run Scope Replan. |
| S-002 | Have Dev Factory discuss, generate, or ask for approval of Run Scope Replan at start. | Story preparation and the human choice happen in Purifier. Dev Factory consumes the published decision automatically under D-004. |
| S-003 | Put run IDs, selected test names, `not_run_in_this_attempt`, or other execution results in Purifier's second YAML. | Those are Dev Factory outputs under D-006. |
| S-004 | Keep the current `qa-decisions/1` file as the complete first YAML. | It contains decisions and clarifications, not the full analysis required by D-003. |
| S-005 | Let an agent council adopt a deviation without a human decision in v3. | Human adoption is mandatory under D-002. A future council may improve analysis and recommendations. |

## Dated implementation observation

On 8 December 2026, read-only inspection found an **uncommitted** external
Purifier implementation that can render a `run-scope-replan/1` attachment. Its
renderer binds the replan to the current decisions attachment by SHA-256 and
includes an adopted Developer decision plus named blockers and requirements.
This is producer-side evidence only: the decisions attachment is not the target
full analysis, Dev Factory still lacks replan intake, and the joint wire format
is not approved. Reinspect both codebases before using this as a current status
claim. Do not copy external source code, private issue content, or local pilot
artifacts into this public repository.

## Keeping this record current

After a new Developer discussion, record each material choice here with a
stable ID and one of **Accepted**, **Open**, or **Superseded**. Update
[contract.json](contract.json) when an accepted invariant changes. Keep dated
implementation observations separate from decisions. The Purifier skill should
read this log alongside the contract before reporting compatibility; it must
not treat an open wire format as a passing conformance check.
