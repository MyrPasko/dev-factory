# Revision-bound integration scenarios

An operator profile can require an HTTP observation to be proved from a known fixture. Dev Factory checks the fixture on the run's pinned Git base, along with the configured environment prerequisites, before the Product Planner starts. A failure identifies the scenario, criterion and next action in `status`. The Product Plan Evaluator also checks that the plan includes the exact observation. Existing profiles that use `evidence.scenarios` continue to collect named scenarios with their current format.

The operator declares governed scenarios in `integration.evidence.scenario_policies`. Each governed name also appears in `integration.evidence.scenarios`. A policy identifies its participating repositories, integration preflight probe IDs, and permitted fixture aliases. The fixture alias maps to a repository and a relative path to a tracked JSON file with a `state` object. The `verification_runner` in the same evidence configuration names an asset in `preflight.assets`. Its checksummed absolute path must appear in `integration.argv` after profile path resolution. The operator owns that verifier and its execution in the approved environment.

For example, the following is the `evidence` portion of a synthetic profile. The profile also declares an integration preflight probe named `stand` and a checksummed asset named `joint_verifier`.

```json
{
  "environment": "synthetic-python",
  "scenarios": ["display-items", "DEMO-RETAINED-01"],
  "verification_runner": "joint_verifier",
  "scenario_policies": {
    "DEMO-RETAINED-01": {
      "repositories": ["api", "api-tests"],
      "prerequisites": ["stand"],
      "fixtures": {"retained": {"repo": "api-tests", "path": "retained.json"}}
    }
  }
}
```

Purifier includes `verification` in the prepared story. Its revision matches the prepared story revision, and its scenarios match the governed profile names. This is the `verification` portion of the corresponding prepared revision.

```yaml
verification:
  schema_version: 1
  revision: '1'
  scenarios:
    DEMO-RETAINED-01:
      criterion: AC1
      observation: deleted participants are excluded while their responses remain
      evidence_type: http
      disposition: required
      fixture: retained
      required_state:
        participant_present: false
        response_retained: true
      control:
        method: GET
        path: /retained
        status: 200
        response:
          visible_count: 0
          response_retained: true
```

At the joint gate, the runner receives the verified fixture digest, its base and tested candidate SHA, the exact control, and `verification_binding` through `DEV_FACTORY_INPUT`. It uses the fixture to establish the required state, executes the HTTP request, and records the observed response. Its report echoes `verification_binding`. Each required scenario's `proof` contains `type`, `fixture`, `precondition`, `request` with `method` and `path`, and `response` with `status` and `body`. The `facts` object records the response body under the exact observation. The joint gate checks those fields and the existing revision, environment, package and image bindings. The product reviewer credits this observation only against its governed scenario.

For an unavailable stand prerequisite, restore it and resume the same ID. If pinned repositories lack the permitted fixture, select another authorized fixture in a new prepared revision, approve a scoped deferral, or start a new package with updated Git inputs. A changed scenario contract uses `revises` to name the current verification revision and records links to both `product_owner` and `verification_owner` approvals. A deferred scenario retains its criterion, observation and evidence type and supplies a `reason`, responsible `owner` and `follow_up` reference. This approval replaces the requirement to execute that scenario in the current run. Joint evidence and story acceptance both record the deferral, while other observations and requirements still need passing checks.

Use `resume --prepared` with the revised input when a run is paused on verification feasibility or evidence. Dev Factory preserves the pinned Git bases, replans on the new revision and rechecks the affected evidence. Changes to the governed names or observation identities require a new attempt and profile. Approval references come from the authorized prepared handoff. Dev Factory validates their recorded roles and scope and relies on Purifier and the operator to attest the referenced decisions.
