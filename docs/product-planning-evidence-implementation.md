# Product planning evidence implementation plan

Extend the V2-05 Purifier handoff, V2-07 preflight and V2-08 product planning
slices. Include the end-to-end checks in V2-16. The
[workflow design](design.md#purifier-handoff) defines the requirements.

The [CLI](skeleton.md#prepared-story-input) accepts prepared JSON and Purifier
YAML. The upstream Purifier publishes the matching Jira comment and handoff.
DevFactory verifies local artifacts and their association with the supplied
story revision.

## 1. Prepare and resolve requirements in Purifier

- Read the description, acceptance criteria, linked Figma nodes and attached
  screenshots. Extract visible behavior from the design, including in-scope
  states and interactions omitted from the prose. Ask when a source leaves
  behavior or scope materially unclear.
- Give each finding a stable ID and record its affected requirements, both
  source references when they disagree, the impact and the adopted decision or
  open question. Include the scope of each Developer compromise and any
  superseding PO decision.
- Publish the matching Jira comment and YAML attachment for the same story
  revision. Mark the revision ready after material questions are resolved.
  An adopted Developer compromise resolves the question it covers.

## 2. Carry evidence into DevFactory intake

- Bind the Purifier YAML to the story key and prepared revision. Validate its
  structure and normalize findings and decisions into the prepared input.
  Keep the original references and the scope of each decision.
- Associate evidence with the prepared revision. For images and other
  attachments, record the Jira attachment ID and content digest. For Figma,
  record the file key, node ID and the version when available, or bind an
  authenticated capture by digest. Provide stable evidence for retries.
- Stage approved local artifacts in each planning role's workspace. Pass the
  available paths and references in the request so the role can inspect them.
  Surface a missing, inaccessible or mismatched required source with its
  reference and the action needed to resolve it. Preserve the existing
  prepared JSON route for stories whose evidence is fully covered there.

## 3. Give the planning roles read access

- For Figma Design links, resolve the relevant node and expose the official
  Figma MCP with read permissions for metadata, design context and screenshots.
  Load it through explicit MCP configuration for the planning roles that need
  it. Verify the effective tools in headless Claude using the intended
  identity, the scoped tool list and `--strict-mcp-config`. Use a launch mode
  compatible with the explicit server, such as `--restricted`.
- Use Claude Code `Read` for staged screenshots and YAML. Provide the Product
  Planner and Product Plan Evaluator the same source references and content
  identity.
- Require the product contract to link each design-derived behavior to its
  source and observable outcome. When Purifier records a Developer compromise,
  apply it over conflicting evidence for the point it resolves. Send new
  material questions back through Purifier before delegating any repository work.

## 4. Verify the complete path

| Case | Expected result |
| --- | --- |
| An in-scope empty state appears only in Figma | Purifier captures it with a node reference. Product Planner includes it in the product contract and the evaluator can inspect the same node evidence. |
| A screenshot specifies a visible error state absent from the description | Headless Claude reads the actual image in the planner workspace. The plan binds the error state to the attachment and describes what a test or review should observe. |
| The story and Figma specify different behavior | Purifier records both sources and asks a focused question. Repository execution waits until the material discrepancy is resolved. |
| The YAML contains an adopted Developer compromise that conflicts with the design | The effective plan uses that decision within its stated scope. Other unresolved material findings remain blockers. Awaiting PO confirmation on this compromise alone leaves the story ready. |
| A revised YAML records a superseding PO decision | The operator supplies the new prepared revision. Planning resumes on the same attempt and pinned Git bases, and the affected contract is reevaluated. |
| A required Figma node or attachment is unavailable | The status identifies the source and failure. Delegation stays blocked until the required evidence is available. |
| A story has a complete text-only prepared input | The existing product route reaches planning and delegation with its current inputs. |

Use synthetic fixtures to verify normalization, provenance, blocking and
resumption. Separately run an authorized headless compatibility check that reads
a real Figma node, a staged screenshot and Purifier YAML through the normal
Product Planner entry point. Record what the worker actually accessed and which
behavior appeared in its contract.

## Implemented handoff

The synthetic producer in [test_requirement_sources.py](../tests/test_requirement_sources.py)
writes a revision-bound YAML bundle. It uses `schema: purifier-v1` and the
prepared story fields `key`, `revision`, `type`, `description`, `requirements`
and `criteria`. The story key must match the requested issue. Quote version
strings in YAML. The driver fingerprints the normalized input and the original
YAML digest.

| Field | Contents |
| --- | --- |
| `requirement_sources` | Map from stable source ID to its record. A Jira record has `kind: jira` and a specific `reference`. An attachment has `kind: attachment`, `attachment_id`, relative `path` and lowercase `sha256`. A Figma record has `kind: figma`, `file_key`, `node_id` and a `version` or a `capture` with relative `path` and `sha256`. Attachments and Figma sources default to required. |
| `findings` | Stable `id`, `kind` of `behavior`, `conflict` or `gap`, affected `criteria`, `sources` and a `consequence`. A behavior finding supplies `behavior` and `observation`. A conflict supplies both sources and a focused `question`. |
| `decisions` | For a scoped resolution use `id`, `criterion`, `outcome`, `authority` of `developer_compromise` or `po`, `finding`, decision `source` and `scope`. A PO replacement names the prior decision in `supersedes`. A decision can specify an `observation`. |
| `questions`, `resolves` | Additional questions and IDs of controller questions addressed by a new revision. |

Place attachments and captures next to the YAML or in its subdirectories.
Declare them and the YAML in `profile-manifest.json` under `files` when
installing a private profile. Local evidence must match the declared content
digest. DevFactory caches verified bytes in the attempt and stages separate
copies for Product Planner and Product Plan Evaluator. Both roles use `Read`
for YAML and image paths, and identify the sources they inspected. In headless
Claude the tool stream supplies a correlated successful read receipt. A source
linked to a required behavior must be available before delegation.

For live Figma reads, an authorized profile sets
`"requirements_sources": {"figma_mcp": true}`. The worker connects to the
[official Figma MCP server](https://developers.figma.com/docs/figma-mcp-server/remote-server-installation/)
using Claude's existing authorization. It uses restricted mode, strict MCP
configuration and the three read operations `get_metadata`, `get_design_context`
and `get_screenshot`. DevFactory accepts a live source as pinned when a successful
read made for the specified file and node attests the specified version. Use a
digest-bound authorized capture when the server cannot attest that version.
Changes to the corporate design and production credentials are handled outside
the driver.

The controller verifies the prepared behavior, source IDs and observation on
the matching product criterion. A newly discovered discrepancy returns a
material question for Purifier. A required source that cannot be read pauses
the affected planning role and reports its source ID. This implementation was
exercised with scripted headless tool events. An authenticated check of the
actual Figma node, local screenshot and YAML requires a separately approved
Figma identity and sources.
