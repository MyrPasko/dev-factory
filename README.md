# Dev Factory

Dev Factory is a personal project for coordinating agent-assisted software
development across one or more repositories. The intended workflow connects issue
intake, planning, implementation, independent review, testing and pull request
delivery.

The canonical repository is [MyrPasko/dev-factory](https://github.com/MyrPasko/dev-factory).

## Project status

As of 30 November 2026, this repository contains documentation and collaboration
rules. Implementation has not started: there is no controller, launcher, worker
adapter, package manifest, application test suite or CI workflow.

The next implementation milestone is a workflow skeleton verified with synthetic
issues, scripted worker responses and disposable repositories. Live integrations
and a real issue run need their own verification after that baseline exists.

## Documentation

| Task | Start here |
| --- | --- |
| Set up a checkout, change files or deliver a PR | [Contributing](CONTRIBUTING.md) |
| Work as a coding agent | [Agent instructions](AGENTS.md) |
| Design or implement the workflow skeleton | [Workflow design](docs/design.md) |

The design describes intended behavior. Executable code and verified checks will
establish implemented capabilities as they are added.

## Public repository boundary

Review every proposed commit for secrets, customer data and company-confidential
material. Local planning, diagnostics and scratch files belong outside the public
source tree. The repository's [ignore rules](.gitignore) exclude the local artifact
directories used by this workspace; staged changes still require inspection.
