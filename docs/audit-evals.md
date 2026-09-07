# Audit evaluations

Audit evaluations measure the semantic result and coverage of a complete
Contractor Audit. They are separate from process conformance tests in
Contractor: restart, idempotency, retention, and controller races belong to the
Contractor release gate, while this repository owns model-facing benchmark
inputs and hidden expected outcomes.

## Suite contract

An Audit suite uses `adapter: contractor-v2-audit`, pins one profile name and
version, and maps logical profile inputs to either `project.source` or an
explicit `project.inputs.*` file. Source is packaged as the same deterministic,
truth-free ZIP used by Workflow suites. Every uploaded binding is resolved to
an ArtifactRef containing a revision before the Audit is created.
Evaluator-owned Project artifacts must not use an `audit-` namespace prefix;
Contractor reserves that prefix for Audit-managed receipts and projections.

```yaml
schema_version: playground.suite/v1
id: audit-checklist-smoke
adapter: contractor-v2-audit
profile: {name: source-checklist, version: "1"}
audit:
  inputs:
    checklist:
      from: project.inputs.audit_checklist
      namespace: eval-inputs
      media_type: application/yaml
    source:
      from: project.source
      namespace: sources
      media_type: application/zip
  scope:
    objective: Verify the checklist against the supplied source evidence.
    target: widget-service
scoring:
  scorer: audit-coverage@1
  expected: project.ground_truth.audit_checklist
```

Ground truth never enters ProjectScope. It identifies every expected item by
checklist `subject_key` or OpenAPI inventory `ordinal` and declares the allowed
status plus evidence facets that must be complete. It can also require exact
item or global gaps, such as an unsupported OpenAPI webhook.

## Score

The scalar score is composed from item-set F1 (25%), verdict accuracy (45%),
required evidence recall (20%), and expected-gap recall (10%). Each metric also
has an independent threshold. The checked-in smoke suites require 100% on all
five thresholded metrics.

The scorer always fails when a clean status contradicts ground truth, when an
invalid/failed collection is presented as clean, or when a required N/A or
exclusion rationale is empty. `inconclusive` and `not-tested` remain explicit
statuses and never count as satisfied. A missing row remains in item recall and
verdict denominators. Additional rows reduce item precision.

## Public HTTP boundary

The client follows the implemented Contractor public API:

- exact Audit profile read;
- ordinary Project creation and exact Project Artifact metadata;
- Audit draft creation and CAS start;
- terminal Audit polling;
- paginated item and coverage reads;
- CAS/idempotent cancellation when the evaluator deadline expires.

The draft request has the authoritative narrow shape below. Scope uses only the
three public fields `objective`, `target`, and `authorizationScope`. Audit
start and cancellation requests have empty bodies and carry both `If-Match`
and `Idempotency-Key` headers.

```json
{
  "profile": {"name": "source-checklist", "version": "1"},
  "inputs": {"checklist": {"namespace": "eval-inputs", "name": "...", "revision": "1"}},
  "scope": {
    "objective": "Verify the checklist against the supplied source evidence.",
    "target": "widget-service"
  },
  "runtimeLabels": []
}
```

The coverage endpoint is fully paginated. Global inventory gaps, which live in
the pinned Audit baseline rather than an individual coverage row, are merged
into the evaluator projection before scoring.

While polling, the CLI writes progress to stderr every time the Audit counters
change and at least every 15 seconds otherwise. It includes the exact Audit ID,
dispatch/hold state, submitted and outstanding counts, and the active Stage of
each in-flight child Run. This makes queue waits and long `preparing` stages
inspectable before the evaluator timeout.

Results record the Contractor Project and Audit IDs, child Run IDs exposed by
the item attempt projection, exact input hashes and ArtifactRefs, exact profile
digest, and safe workflow/Skill/runtime/model identities when the Audit
projection provides them. Raw credentials and configuration bodies are not
retained.
