# Watch a Dev Factory run in the browser

Run the monitor from a Dev Factory checkout with Python 3.11 or newer. It is
an independent process that reads an attempt's existing evidence in SQLite.
It can watch a detached run created by a previously installed driver.

## Open a monitor

For an existing attempt, pass its profile directory and run ID. For a Local
Dev run, the profile directory is the attempt directory that contains
`launch.json` and `state/`.

```sh
python3 monitor/run_monitor.py watch /path/to/profile run-id
```

To open the monitor and start a new authorized run through the installed
Local Dev driver, supply the driver, issue and an explicit run ID. The
optional `--operation` is forwarded to the driver for v3 launches.

```sh
python3 monitor/run_monitor.py start --driver "$driver" DEMO-42 run-id
```

Use the existing driver to inspect a launch response or invoke `resume`.
The monitor follows updates under the same run ID. To follow the product part
of a repository continuation, pass its `run-id~product` to `watch`.
Both monitor commands accept `--no-browser` to print the private local URL.
Press Ctrl+C in the monitor terminal to close the viewer. The driver owns the
run independently.

## Read the graph

- Each assignment under **Delegate** has its own branch and current step. Click
  a repository to expand its workflow and inspect its processes. Click
  **Delegate** to expand or collapse all repository workflows.
- Active nodes and processes show elapsed time since the recorded start. After
  a step ends, its node shows the recorded duration of its last visit. A
  retried step uses its new start, and an unobserved finish has no timer.
  The repository card adds all measured step visits, including retries, and
  the elapsed time of its current step. This total excludes time spent waiting
  between visits and counts nested processes only through their containing step.
  The `≥` marker identifies a subtotal when some visits have no measured end.
- Active edges between steps require an observed handoff within the same
  controller invocation. Dashed amber return edges show routes such as plan
  revisions and repairs. Click an edge for its recorded transition count.
  At a repository checkpoint, **Waiting** can mean prerequisites or scheduler
  capacity have yet to become available. **Starting** means the controller
  owns the attempt and a step start has yet to appear.
- Use **Left → right** or **Top ↓ bottom** to change direction. Pan with the
  scrollbars, the mouse wheel, or by dragging the background. Shift + scroll
  pans horizontally. Ctrl + scroll zooms around the cursor. **Fit** frames
  the graph. **Focus active** frames the active and failed nodes on demand.
- Theme and accent are independent. The accent changes active marks and
  muted completed-node borders. Completion labels stay green, return paths
  stay amber and failures stay red.
- **All processes** shows the recorded operations across the selected run.
  Tool activity and outcomes reflect the coverage of the original journal.
  [Observability coverage](observability.md)

The viewer binds to loopback and serves one selected run. The browser receives
graph snapshots and incremental operation updates. The SQLite connection is
read-only, and the browser receives only graph and operation metadata. The
workflow and its workers retain their normal launch, checkpoint and recovery
paths. The viewer makes no model calls and opens no worker sessions.

The topology describes the workflow in this checkout and supplements it with
observed transitions from the selected run. Older journals may contain less
process or routing evidence. A disconnected viewer shows its last graph with
a connection warning.
