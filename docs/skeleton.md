# Stage 2 skeleton and verification

## Run and recover

The controller takes an issue key and authorized assignments. The fixture launcher reads assignments and repository settings from the directory created by `init`. Each invocation opens the same local SQLite store. The default launcher hands a per-run lock to a detached controller. Use `wait` for a terminal result and `attach --follow` for replayable events. A second monitor can join by run ID. `start --foreground` remains available.

```sh
single=$(mktemp -d)
python -m devfactory.cli "$single" init
python -m devfactory.cli "$single" start DEMO-1 --repo web --id single
python -m devfactory.cli "$single" wait single
python -m devfactory.cli "$single" status single
```

The CLI returns 0 for a completed run and 2 for a pause. After an external dependency is discovered, the operator can use `freeze` or `continue-product` with the same directory and run ID. Freeze records the task SHA, branch, unit outcome, completed work, remaining dependency and verified publication receipt where there are changes. A later product invocation can adopt that SHA. Resume after a PM clarification rereads the issue. A material question holds the whole product until the relevant evidence changes and passes reconciliation.

## Verified components

| Component | Implementation and evidence |
| --- | --- |
| Controller | [Repository and product graphs](../devfactory/controller.py). Product planning and independent evaluation establish a shared contract. Prepared assignments run concurrently as their artifact prerequisites become ready. Each repository has its own checkpoint and SQLite connection. Recovery reconciles assignment identities and preserves approvals whose inputs still match. Integration joins their exact candidate revisions. |
| Role instructions | [Schemas and instructions](../devfactory/contracts.py). Each worker receives an assignment, issue evidence, applicable local rules with source revisions, role schema and candidate context. Invalid responses have a three-attempt limit. Repository executors, code reviewers and test writers resume per-attempt conversations in stable, isolated checkouts until their gate passes. Requirements evaluations reuse a conversation for report corrections and specific gaps. Product planning has a checkpointed budget of two calls that time out at 900 seconds each. |
| Repair policy | Blocking finding IDs retain reproductions, plan revisions and repair SHAs. Two completed unsuccessful repairs trigger a revised plan and independent approval. Another reproduction after revised implementation pauses the run. Test or polish edits invalidate candidate evidence. |
| Input and publication | [Fixture ports and isolated Git operations](../devfactory/adapters.py). The fixture distinguishes active PM answers from superseded comments. Open non-draft PR receipts use simulated URLs. The source checkouts stay clean. |
| Service-facing adapters | [Jira v3 and GitHub adapters](../devfactory/services.py). Jira includes a site-bound HTTPS transport and accepts designated PM IDs, criteria field and assessment worker. It reads comment pages and reconciles structured comment writes. GitHub uses Git and the authenticated gh CLI to verify the pushed SHA, PR head, state and CI snapshot. Their protocol tests use doubles. |
| Runtime | [Claude CLI adapter](../devfactory/workers.py). Workers inspect detached checkouts and return validated text-file edits. The host applies edits and runs configured command arrays. The baseline worker profile enables read tools and schema output, disables hooks and uses safe mode. Target skills, managed policies and MCP compatibility require separate verification. |
| Checkpoints | [Local store](../devfactory/store.py). The graph checkpoints the next node and its inputs in SQLite. A file lock serializes writers. Accepted edits are persisted before Git mutation. A replay reconciles the operation against its commit and parent. Publication reconciles by branch and head. |
| Fixture configuration | [Synthetic product and scripted responses](../devfactory/fixture.py). Generated profiles include branch patterns by issue type, per-repository commands, editable role TOMLs, pinned document text and a product integration command. The checked-in consumer and service behavior are exercised together by the separate API test suite. |

Record the controller checkout with `git rev-parse HEAD`. Each saved run also contains a version fingerprint covering the controller source, role instructions and profile. Changing that fingerprint prevents resuming the previous graph. The generated fixture contains the actual issue records and worker script. The private SQLite checkpoints include issue and role data. The diagnostic events table keeps only identifiers, revisions, transitions and local evidence references.

## Transport and worker checks

Run the same commands from the [installed checkout](../README.md#run-the-skeleton).

```sh
python -m unittest discover -s tests -v
python -m unittest discover -s tests -p test_transport.py -v
python -m devfactory.smoke
```

The transport suite starts fresh controller and CLI-double processes with deliberately enabled parent tracing settings. A positive control verifies the socket monitor can detect an attempted connection. It then exercises repository success, product success, a failed unit check and process shutdown. A separate test uses an HTTP receiver on loopback and reports a skip if the OS denies binding. The worker smoke uses a real authenticated Claude session, a disposable checkout and a scoped file edit. It observes the configured loopback trace receiver while allowing the model request.

## Observed baseline and pilot boundary

The local verification used Python 3.12.14, LangGraph 1.2.11, Pydantic 2.13.5 and LangSmith 0.12.1. The suite exercised plan rejection, advisory and blocking reviews, two repairs and replanning, interruption recovery, role-specific context, material and minor questions, product continuation, exact-revision integration and partial publication. The socket monitor recorded zero Python connection attempts through worker shutdown. The separate HTTP receiver test encountered an OS permission denial when binding loopback.

Claude Code 2.1.326 was present. Its authentication status reported a signed-out runner, so the real-worker probe stopped before making a model request. No live issue, service checkout or hosted fixture PR was involved. The next pilot gate is an authenticated smoke with transport observation, followed by verification of the intended site's Jira mapping, branch rules, context, worker customizations and check commands. The interactive launcher and real knowledge sources remain separate work.

## Operation journal

`python -m devfactory.cli "$single" journal single` reads calls in allocation order. Each record includes its parent, attempt, candidate, versions and elapsed time. Interrupted calls retain their identity. Model usage fields are present only when reported by the CLI. The driver marks gaps in interactive session, nested agent and tool coverage.

## Role configuration

The fixture installs ten editable TOMLs in `roles/`. Set `role_configs` in the profile to the directory with your own files. Each scope/role specifies its system prompt, tools and an ordered document list for every participating repository. An empty list is valid. Missing documents pause with their path and revision. Set `worker.kind` to `claude` to run the CLI adapter. The adapter requests safe mode, disables skills and hooks, and uses strict MCP configuration. Effective managed policies require a compatibility check under the target identity.

## Prepared story input

Both CLI routes load `prepared/ISSUE.json`, or the file selected by `start --prepared FILE`. The file identifies the story and revision, requirements, criteria and approved decisions. A material question pauses the attempt and exposes its ID, criterion, source and blocked scope in status. Supply a revision with a relevant decision and the question ID in `resolves` using `resume RUN --prepared FILE`. The same revision can be delivered again. Legacy callers of the Python controller can still explicitly use the Jira port.

## Attempt snapshot

Preparation fetches upstream branches and tags atomically into a private bare repository for each authorized target and configured read-only dependency. `status` exposes each base SHA, captured refs and access mode. Local plans, role documents, session checkouts and retries use this manifest throughout the attempt. A checkpoint with an unrecognized snapshot policy needs its compatible driver or an explicit migration.

## Profile installation and preflight

`python -m devfactory.cli DEST install-profile SOURCE` installs the files listed by SHA-256 in `SOURCE/profile-manifest.json` under `files`. Use relative paths for role configurations and profile assets. Declare verifier and isolation scripts in `preflight.assets` with their paths and SHA-256. A Docker specification provides its context and expected engine ID. Named feed and platform probes take an argument array, an optional expected output, and optional repository scope. Mark a probe `at_integration` to repeat it before the joint gate. Claude authentication uses the worker environment. GitHub targets use a private test commit, a dry-run push and GitHub permissions, with an optional PR permission probe. Actual write compatibility requires a separately authorized control delivery. Fix a failed dependency and resume the existing attempt.

## Product planning

Prepared product stories use structured clauses for each criterion, observable outcomes, the producer, intermediaries, consumers, their dispositions and authorized assignments. Both planning roles receive their own detached views of the same pinned code and tests. The evaluator supplies independent source quotations, consumer consequences and corrections. Missing decisions, unauthorized edits and unsupported citations send the plan back before delegation.

On a new attempt, `start --reuse-from RUN` offers an earlier candidate to the repository code reviewer. Adoption requires compatible base, local assignment and contract inputs. An independent repository run can still pause for an operator scope decision.

## Atomic text edits

Each mutating role submits complete UTF-8 contents or an explicit deletion such as `{"op":"delete","path":"old/helper.py"}`. The controller validates the entire batch against the expected candidate, commits once and advances its private branch with a compare-and-swap. A rejected batch retains the candidate and names the offending path. Resume returns to the proposing role with pinned baseline text for repair. Its checkpoint records committed operations and exact deleted paths.

## Repository review and final polish

The requirements evaluator corrects malformed coverage in its own session on the same candidate. Implementation gaps return to the executor and local planning gaps to the planner. A pending gate check is recorded for the gate. The reviewer judges each polishing change. A mechanical change goes from approved review to the gate. A behavior or test change reopens coverage and test assessment. The final polish verdict remains bound to its output revision during gate retries.

## Repository gates

Each repository provides its unit command. A Web repository can select the complete-file gate through `repos.<name>.web_gate`. Its four argument arrays are `list` (e.g. `["pnpm","exec","vitest","list","--json={report}"]`), `vitest` (e.g. `["pnpm","exec","vitest","run","--reporter=json","--outputFile","{report}"]`), `typecheck` and check-only `lint`. Optional `prepare` installs dependencies in disposable trees. Discovery compares full case names and multiplicities against the pinned base across Git renames. New files and files with added cases run whole. TypeScript and lint run even with zero selected files. The report verifies per-file case results and records command diagnostics, elapsed time and OS-reported peak RSS in bytes.

A known environment failure pauses for a same-revision gate retry. Type errors and profile-classified code defects return to the executor. Profiles can identify an unrelated intermittent test with a command, diagnostic pattern and justification in `failures`. The checkpoint permits one automatic retry on that SHA. Unknown or recurring failures require an operator decision.

## Joint integration evidence

Prepared products require named scenarios under `integration.evidence.scenarios`. The trusted verifier receives paths in `DEV_FACTORY_TREES` and the pinned revisions, contract revision, snapshot refs and requested scenarios in the JSON file `DEV_FACTORY_INPUT`. It writes a receipt to `DEV_FACTORY_REPORT`. Each passing scenario supplies its name and observed facts. The fixture suite illustrates the protocol. The joint test exercises optional package, consumer, runtime image and unique-key checks. Artifact paths are relative to `DEV_FACTORY_ARTIFACTS`. The controller hashes the built and installed files and verifies the observed environment, runtime identity and exact candidate set. A verifier failure may identify an environment problem or the repository responsible for a defect. A local failure reopens only that child. Each joint attempt remains in `joint_history`.

## Product acceptance

After a passing prepared-product integration, Product Reviewer inspects the actual candidate trees, repository checks and joint receipt. Its report accounts for every observation in the approved criteria. Accepted claims cite matching facts in named scenarios. Missing observations identify a specific check. A pre-authorized name in `integration.evidence.optional_scenarios` returns to the joint verifier. Other evidence requests pause for the operator. Proven observations carry forward when their inputs and evidence still match. The product can publish after acceptance on the exact integration receipt.

## GitHub delivery and reconciliation

Select `delivery.kind = "github"` in the installed JSON profile and declare each repository's slug, base, Git transport and authenticated `gh` executable under `delivery.targets`. Its `pr_permission_probe` must affirm the operation for the target. The default fixture uses local receipts. The controlled GitHub protocol test uses the production adapter, four disposable bare remotes and a persistent GitHub CLI double.

Publication finds or creates one open, non-draft PR per changed repository and records its URL, base, head and external CI snapshot. After all PRs exist, the release step refreshes refs and compares current bases, head commits, uniqueness refs and resolved artifact identities. Profiles with packages or images provide a JSON-producing `delivery.observe_inputs` command. Changed inputs reopen affected checks and product acceptance. The original local evidence stays in `local_delivery`; `release_inputs` and `release_status` describe the PR set. Use `python -m devfactory.cli DIRECTORY reconcile RUN` to check an already delivered set again.
