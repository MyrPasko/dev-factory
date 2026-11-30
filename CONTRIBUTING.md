# Contributing

## Prepare a checkout

```sh
git clone https://github.com/MyrPasko/dev-factory.git
cd dev-factory
git remote -v
git status --short --branch
```

For an existing checkout, verify that `origin` points to the canonical repository.
The local directory name can differ from `dev-factory`; repository identity comes
from the remote.

Use an account authorized to contribute to this personal repository. On machines
with multiple GitHub identities, verify both Git authentication and the identity
used for PR operations. A repository's Git credential configuration does not
select the GitHub CLI's active account. Keep credentials outside Git and avoid
including them in diagnostic output.

## Make changes on a branch

Start with a clean working tree and update `main` before creating a task branch:

```sh
git switch main
git pull --ff-only origin main
git switch -c docs/improve-readme
```

Use a descriptive branch for each task, for example `docs/improve-readme` or
`feat/workflow-skeleton`. Preserve unrelated local changes. If the tree is not
clean, isolate the task or resolve ownership before switching branches.

Stage explicit paths and review the exact content being committed:

```sh
git diff --check
git add README.md
git diff --cached --check
git diff --cached
git commit -m "docs: clarify the project overview"
git push --set-upstream origin docs/improve-readme
```

Adapt the file list, branch and message to the task. Check new files as well as
edits. Do not commit company code, internal specifications, credentials, customer
data, raw traces or private planning notes. The local artifact directories listed
in [.gitignore](.gitignore) must stay untracked.

## Verify and deliver

For documentation changes, check whitespace, relative links, commands, repository
names and claims about implemented behavior. There is no application test command
yet; [the README](README.md#project-status) records implementation status. When
runtime code is introduced, add its repeatable build and test commands alongside
the implementation.

Open a pull request from the pushed task branch to `main`. Describe the resulting
behavior or documentation, the checks performed and any remaining limitations.
Check the current PR head, required checks and review state before merging.

All changes to `main` go through pull requests. Its policy prohibits direct
pushes, force pushes and deletion. Agents may publish or
merge only within the authorization for their task; never bypass repository rules.

After a PR has been merged, synchronize the local checkout:

```sh
git switch main
git pull --ff-only origin main
git status --short --branch
```

Read active requirements on [GitHub's main branch rules page](https://github.com/MyrPasko/dev-factory/rules)
rather than assuming that an earlier settings snapshot still applies.
