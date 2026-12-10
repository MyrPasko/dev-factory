# Dev Factory operator

Use this role to supervise a Dev Factory run from launch readiness through Product Review and delivery. The [operator skill](../integrations/codex/devfactory-operator/SKILL.md) owns the operating rules. This page explains how to set up the role on a new machine and find the records it needs.

## Install the role on an operating machine

Check out a reviewed revision of this repository. From its root, install the same skill into the Codex skill directory on that machine.

```sh
operator_skill_root="${CODEX_HOME:-$HOME/.codex}/skills/devfactory-operator"
install -d "$operator_skill_root"
install -m 0644 integrations/codex/devfactory-operator/SKILL.md "$operator_skill_root/SKILL.md"
```

Ask Codex to use `$devfactory-operator`. In an agent that loads skills by path, provide the repository's `integrations/codex/devfactory-operator/SKILL.md`.

Install the approved driver release and the checksummed private profile for the target issue using [Local Dev setup](local-dev.md#jira-backed-v3). Obtain the profile, Jira credentials, repository access and runner configuration through the team's existing private channels. On a machine with multiple GitHub accounts or Docker engines, verify the configured identity and context for the target. The operator skill supervises the workflow and the Claude Code launch skill remains the entry point when the user wants a launch from Claude.

For an existing run, reconnect to the machine and runtime directory that own it. The skill and this guide are portable. An attempt also needs its private checkpoint, pinned release and profile, Git snapshots, role-session state and evidence. Use the existing runtime or an authorized recovery that restores and verifies those inputs.

## Attach to a v3 run

Set `LOCAL_DEV`, `ISSUE` and `RUN` to the authorized checkout, issue key and existing root run ID. These commands inspect the existing attempt.

```sh
driver="$LOCAL_DEV/local-devfactory/v3/driver"
"$driver" status "$ISSUE" "$RUN"
"$driver" attach "$ISSUE" "$RUN" --calls --follow
"$driver" evidence "$ISSUE" "$RUN" --save
```

Use `status --detail` when you need the exact captured refs or publication history. Stop following locally when the user pauses monitoring or a provider reset is pending. A monitor exit and a driver exit are separate events. The saved evidence is private and can contain story and run material. [Status and evidence commands](run-evidence.md) · [Observability coverage](observability.md)

Run `doctor ISSUE RUN` for targeted readiness diagnostics when appropriate. For an authorized launch, follow the driver and operation-ID guidance in [Local Dev commands](local-dev.md#jira-backed-v3). After repair or an authorized resolution, use `"$driver" resume "$ISSUE" "$RUN"` and verify the live result using status or call evidence. Jira-backed v3 resumes read the current authorized publication. Prepared-story v2 uses its own commands and inputs. [Prepared-story v2](local-dev.md#prepared-story-v2)

## Match the question to the evidence

| Question | Inspect |
| --- | --- |
| Who owns the run and which inputs are pinned? | The attempt's `launch.json`, `operator.jsonl`, detailed status and publication history. |
| Which role or command is actually working? | The live driver lock, last activity and the matching worker, process or tool events. For a timeout, distinguish the requested role budget from provider quota and from elapsed calendar time. |
| Did a candidate pass? | The repository gate and its exact SHA. A named case needs an actual per-case receipt. If a wrapper saved only aggregate output, use other accepted evidence or collect the missing receipt through the approved gate. |
| Is the integration stand current? | The joint request, binding, candidate SHAs, scenario markers and file digests, actual isolated runner identity, and recorded lane results. Use the stand registration procedure supplied by its private profile. |
| Was the product delivered? | Product Review verdict and the terminal driver result. A review delivery records local candidate branches and SHAs. A hosted delivery needs the configured and authorized publication and its receipts. |

During a provider cooldown, use the host's scheduling tool to pause the recurring check and arrange one check at the reported reset. Keep the existing monitor's configuration so it can be restored. For a known reset time reported only to the minute, a one-minute margin is a useful default when the user has not selected an exact time. Confirm the stored schedule and the intended chat. The alarm is an opportunity to verify availability and continue the existing run.

## Handoff and retrospective

Tell the next operator the issue and run ID, owning machine, release and profile, current phase, last verified candidate or gate, current blocker and next action. Include any pending alarm and its time zone. Refer to private evidence and keep credentials and raw transcripts out of the handoff.

Keep the private retrospective open during the run. A useful timeline entry records the local time, role or step, impact, confirmed evidence, recovery action, verified outcome and follow-up. For example, record separately that a gate passed, that the next role timed out, and that resume reused the same evidence. At the retrospective, review the entries and assign follow-up ownership. Store the working timeline and unresolved findings in the private project record.

Generalized fixes and shared procedures can go through the repository's [contributor workflow](../CONTRIBUTING.md). Use synthetic examples in public PRs. Keep pilot artifacts and private decision history with the run.
