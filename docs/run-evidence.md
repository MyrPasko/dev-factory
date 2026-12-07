# Evidence for one driver run

A root run has an ID within an installed profile. Use a fresh profile directory for each pilot attempt to give it its own SQLite database, Git snapshots, role working directories and detached controller output. Resume an existing attempt with the same profile and run ID. Two profiles can use the same run ID independently.

The following commands exercise both export formats with a disposable product.

```sh
profile=$(mktemp -d)
python -m devfactory.cli "$profile" init
python -m devfactory.cli "$profile" start DEMO-1 --product --id first
python -m devfactory.cli "$profile" wait first
python -m devfactory.cli "$profile" evidence first --save
python -m devfactory.cli "$profile" evidence first
```

`evidence RUN --save` prints the absolute path of `state/logs/RUN/evidence.json`. Repeating it atomically refreshes the private file using one consistent SQLite snapshot, including while the driver is active. `evidence RUN` prints the same JSON to standard output. Both read the existing database in read-only mode. A failure during the initial Git snapshot can already have call records before the first checkpoint. Export that ID to inspect the failure and start the next attempt with a fresh ID.

| Source | Contents |
| --- | --- |
| `attempts` | Root and repository checkpoint metadata, including story key, prepared revision, status, available SHA values and any link to a product continuation. |
| `calls` | Operations grouped by the exact root run. Each row carries its actual attempt and, where applicable, its parent call, duration and reported usage. |
| `events` | Ordered workflow transitions for the root and its repository attempts, with their turn, SHA, version and evidence reference. |
| `state/logs/RUN/driver.log` | Detached controller lifecycle events, PID and recorded failure categories, including later resumptions. Foreground execution uses the invoking terminal. |

If a repository attempt reaches `scope_decision` and the operator selects `continue-product`, the original run's `evidence`, `journal` and `attach` include the linked product and all of its repository attempts. The original run records the link before the product takes its first Git snapshot. To export just the continuation, use the returned product ID, such as `evidence 'first~product' --save`. A fresh `start` with another ID has its own history, including when it reuses a previous candidate.

Call IDs and event cursors are local to one database. Gaps are expected when other runs use the same profile. Use `journal RUN --after CALL_ID` for incremental calls and `attach RUN --after EVENT_CURSOR` for incremental workflow events. An export taken after `wait` captures the terminal checkpoint. The retained database also contains the prepared story and detailed verification state, so it belongs in the private run directory.
