# Start a product run from Local Dev

Install from a committed Dev Factory checkout using Python 3.11+ and a private checksummed profile. The installer copies the selected release into `local-devfactory/v2`, installs the package in its own virtual environment and records the release, profile hash and prepared-story fingerprint. An offline wheelhouse can supply the dependencies with `--wheelhouse`. Existing attempts keep their original version when a newer deployment is installed.

The following example uses the synthetic issue `DEMO-1`. Set the two paths to the Local Dev checkout and profile source used by your deployment.

```sh
python3.12 scripts/install-local-dev.py --local-dev "$LOCAL_DEV" --profile-source "$PROFILE_SOURCE" --issue DEMO-1
cd "$LOCAL_DEV"
./local-devfactory/v2/driver session DEMO-1
```

`session ISSUE [RUN]` reports an open material question or a local startup failure before Git capture. Otherwise it opens Claude Code in Local Dev with a prompt to run the driver's `start` command and report its result. Omit `RUN` to generate an ID. The driver locks that ID to the installed release and profile. Dependencies that require captured refs or candidate code are checked during the run.

Run `doctor ISSUE` for detailed diagnostics. It verifies installed profile assets, required local sources, role documents and configured dependencies from the installed driver environment. It reports start, repository assignment and joint-gate checks separately. A remote Git capture and live Figma reading may be deferred. Locally checked refs include their source and exact SHA. A local ref check can pass before the remote is contacted.

Use an explicit Docker context and its dedicated engine ID in the private profile. An image probe using that context waits for the engine identity check. The report distinguishes denied access, an absent context or socket, an unreachable or wrong engine, and a missing image. A deferred image check and a probe that could not verify the image have their own results. Private wrapper probes can declare a `diagnostic` of `docker_engine` or `docker_image` and emit an allowlisted `DEVFACTORY_PROBE_REASON=...` line on stderr. Existing wrappers that omit the Docker failure details may still return a generic failure. Raw probe output stays out of the evidence.

When the runtime lives elsewhere, pass the actual Local Dev checkout to the installer with `--session-directory`. The `session` command runs Claude Code there and binds its UUID to the attempt. The initial prompt supplies that UUID to `start`. Other invocations can pass it with `--operator-session` or through `CLAUDE_CODE_SESSION_ID`. If the caller knows the background job identifier, pass it as `--background-id`.

Use `start ISSUE RUN` for a headless launch from Local Dev. The following example also monitors the run and exports its evidence.

```sh
(
  driver="$PWD/local-devfactory/v2/driver"
  "$driver" start DEMO-1 pilot-02 || exit "$?"
  "$driver" status DEMO-1 pilot-02 || exit "$?"
  wait_status=0
  "$driver" wait DEMO-1 pilot-02 || wait_status=$?
  export_status=0
  "$driver" evidence DEMO-1 pilot-02 --save || export_status=$?
  if [ "$wait_status" -ne 0 ]; then
    exit "$wait_status"
  fi
  exit "$export_status"
)
```

`start` returns the run ID as soon as the driver owns preparation. A known material question pauses a direct `start` before capture and can be resolved with a revised input for the same ID. `status` shows the current phase, last activity, cause and next action as JSON. Use `status --detail` for the pinned manifest. `wait` returns 0 for completion, 2 for a workflow pause and 1 for an interrupted driver or failed preparation. The operator section can show an interrupted or lost monitor while the driver still owns the attempt. Another terminal can run `status`, `wait`, or `attach --follow --calls` for the same ID. Run `doctor DEMO-1 pilot-02` to save a fresh preflight report next to that attempt.

After correcting a recoverable failure, use `resume` for the same ID. If an older attempt has only journal rows and no preparation checkpoint, use `start` with that ID and its original inputs. The driver validates the evidence and keeps compatible saved snapshots. Supply a revised prepared story with `resume --prepared FILE` after a requirements pause. Use a new ID for a fresh experiment. To reopen the operator conversation, run:

```sh
"$PWD/local-devfactory/v2/driver" reopen DEMO-1 pilot-02
```

The dedicated integration engine has its own lifecycle. Before stopping it, confirm the configured Colima profile and that it has no active attempt. If the private profile uses the dedicated `devfactory` context, inspect it with `colima status --profile devfactory` and stop it explicitly with `colima stop --profile devfactory`.

| Location under `local-devfactory/v2/attempts/DEMO-1/pilot-02/` | What it identifies |
| --- | --- |
| `launch.json` | Release SHA, profile hash, initial prepared revision and fingerprint, and the interactive session UUID when started with `session`. |
| `operator.jsonl` | Requested, returned, rejected or interrupted operator actions. Dispatch rejections before an attempt exists appear under deployment diagnostics. |
| `diagnostics/` | Preflight observations saved by `doctor DEMO-1 pilot-02`. Without the attempt argument, the launcher records these under deployment diagnostics. |
| `state/runs.sqlite` | Run checkpoints, controller calls and repository events. The database contains private inputs. |
| `state/logs/pilot-02/driver.log` | Lifecycle of the detached driver process and its resumptions. |
| `state/logs/pilot-02/evidence.json` | Snapshot of the attempt and its children generated by `evidence --save`. |

With `delivery.kind` set to `review`, a passing run records the local bare repository, private branch, base and candidate SHA for each assignment. All repository checks, joint integration and product acceptance still apply. Source checkouts and hosted branches require separate delivery operations. See [run evidence](run-evidence.md) for the export format and [observability](observability.md) for its coverage.

Each worker receives the same precedence rule with the versioned story. An explicit developer compromise in the prepared story overrides conflicting requirements text and other decisions for the point it resolves. Work proceeds on that decision while PO confirmation is pending. A revised prepared story can carry a superseding PO decision. Unresolved implementation and verification prerequisites can still require clarification.
