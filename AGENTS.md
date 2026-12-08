# Agent instructions

Read [README.md](README.md) for the project and implementation status, then
[CONTRIBUTING.md](CONTRIBUTING.md) for the change and delivery procedure. For
workflow or skeleton tasks, also read [docs/design.md](docs/design.md).

## Authority and routing

| Question | Authority |
| --- | --- |
| What is implemented? | Tracked code, configuration and repeatable checks; the README summarizes status |
| What workflow is intended? | `docs/design.md`; proposed behavior requires implementation and verification |
| How are changes delivered? | `CONTRIBUTING.md`, the current task's authorization and active GitHub rules |
| What does an integration need? | The authorized target's own instructions, current configuration and evidence |
| What is agreed for the future Purifier handoff? | [Shared contract reference](contracts/purifier-devfactory/README.md); its wire formats remain draft, while code and tests establish current behavior |

Local notes and earlier observations can supply context. Revalidate them before
using them as claims about the current repository or a live system.

## Working boundaries

- Make changes on a task branch and deliver through a PR. Follow the delivery
  procedure in `CONTRIBUTING.md` and report the actual commit, PR and merge state.
- Work in this repository's scope. Changes here do not authorize mutations in
  another repository, issue tracker, runtime or external service.
- Inspect the complete staged diff before publishing. Keep private context,
  credentials and the ignored local artifact directories out of public commits,
  PR descriptions and logs.
- Treat workflow proposals and saved implementation prompts as design input.
  They do not authorize live issue runs or external side effects by themselves.
- Validate changed documentation links and commands. For code changes, run the
  checks established by the actual toolchain and report what was exercised.
- Keep implementation claims in the README aligned with executable evidence.
  Distinguish a simulated integration from a live compatibility check.
- After a material Purifier–Dev Factory handoff discussion, update
  [the shared decision log](contracts/purifier-devfactory/DECISIONS.md) in English.
  Record accepted, open and superseded decisions separately; update
  `contract.json` when an accepted invariant changes.
