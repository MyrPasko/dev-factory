# Dev Factory

Dev Factory runs the development stage of an issue through planning, implementation,
independent review, requirements evaluation, engineering checks and PR delivery.
The [canonical repository](https://github.com/MyrPasko/dev-factory) contains the controller.

## Project status

The first skeleton implements repository and product LangGraph workflows with
a local SQLite call journal and checkpoints, seven worker roles and revision-bound delivery.
The product workflow gives each assignment to the same repository graph used
for standalone work. Its integration gate runs against detached checkouts of
the exact candidate commits.

The repeatable baseline uses synthetic Jira records, scripted workers, real
disposable Git repositories and simulated PRs. The Claude Code adapter and
service-facing Jira and GitHub adapters are included. An authenticated worker
smoke and target-specific service verification remain pilot prerequisites.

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

## Documentation

| Task | Start here |
| --- | --- |
| Understand the implemented graph, run checks or assess pilot readiness | [Skeleton and verification](docs/skeleton.md) |
| Set up a checkout, change files or deliver a PR | [Contributing](CONTRIBUTING.md) |
| Work as a coding agent | [Agent instructions](AGENTS.md) |
| Understand the broader intended workflow | [Workflow design](docs/design.md) |

## Public repository boundary

Use synthetic fixtures in public tests. Keep operator profiles, source
snapshots, issue records, candidate checkouts and local diagnostics outside
Git and synced folders. The [ignore rules](.gitignore) cover workspace scratch
directories. Review staged changes before publication.
