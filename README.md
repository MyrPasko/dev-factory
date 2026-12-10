# Dev Factory

Dev Factory runs the development stage of an issue through planning, implementation,
independent review, requirements evaluation, engineering checks and PR delivery.
The [canonical repository](https://github.com/MyrPasko/dev-factory) contains the controller.

## Project status

The v3 controller verifies a Purifier publication against current Jira inputs
before saving a run and capturing authorized Git refs. A valid package that
needs a human decision gets a paused run ID before capture. Manual resume can
adopt a compatible Jira revision under that ID. A personal Claude Code start
skill routes one launch operation to the versioned Local Dev driver.

The controller runs detached repository or product workflows with local SQLite checkpoints.
Ten role configurations cover product planning, evaluation and story review
plus seven repository roles. Each role sets its Claude model and effort. Product roles
resume independent conversations across retries. Independent assignments can run concurrently.
Repository and joint gates bind approvals to the tested revisions and artifacts.

The repeatable suite uses synthetic stories, scripted workers and disposable
Git repositories. It covers Jira intake through a controlled transport and
executes newly created checks and fixtures on exact local candidate revisions.
It exercises the GitHub adapter with real local pushes and controlled GitHub
responses. Installed profiles can select GitHub delivery.
An authenticated Claude smoke, a dedicated integration environment and a
separately authorized hosted PR run supply live compatibility evidence.

## Run the skeleton

Requires Python 3.11 or newer and Git. From the checkout root:

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
python -m unittest discover -s tests -v
```

Run a disposable product through both service repositories and the API test
repository. The final JSON lists the tested commits and simulated PRs.

```sh
demo=$(mktemp -d)
python -m devfactory.cli "$demo" init
python -m devfactory.cli "$demo" start DEMO-1 --product --id demo
python -m devfactory.cli "$demo" wait demo
python -m devfactory.cli "$demo" status demo
```

The [paired comparison](docs/skeleton.md#bounded-comparison) runs independent
solutions from identical inputs against one acceptance oracle. Its disposable
demo records synthetic timings and resource usage.

## Documentation

| Task | Start here |
| --- | --- |
| Supervise a live run, recover technical stops and reinstall the operator skill | [Dev Factory operator](docs/devfactory-operator.md) |
| Install a versioned driver in Local Dev, open a Claude Code session and inspect a single pilot | [Local Dev operator commands](docs/local-dev.md) |
| Follow a live product or repository run in the browser | [Browser monitor](docs/browser-monitor.md) |
| Understand the implemented graph, run checks or assess pilot readiness | [Skeleton and verification](docs/skeleton.md) |
| Set up a checkout, change files or deliver a PR | [Contributing](CONTRIBUTING.md) |
| Work as a coding agent | [Agent instructions](AGENTS.md) |
| Understand the broader intended workflow | [Workflow design](docs/design.md) |

## Public repository boundary

Use synthetic fixtures in public tests. Keep operator profiles, source
snapshots, issue records, candidate checkouts and local diagnostics outside
Git and synced folders. The [ignore rules](.gitignore) cover workspace scratch
directories. Review staged changes before publication.
