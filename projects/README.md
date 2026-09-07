# Project data model

Each project is an independently reviewable bundle whose `project.yaml` is the
only entry point.

```text
<id>/
  project.yaml
  source/                         local SUT input, when small
  ground-truth/findings.yaml      hidden canonical findings
  ground-truth/openapi.yaml       hidden API truth, when available
  ground-truth/audit-*.yaml       hidden expected Audit coverage/verdicts
  cases/*.yaml                    prompts, trace paths, and verdict cases
  inputs/*.yaml                   explicit seeded inputs for applicable tracks
  assertions/*.yaml               semantic output predicates
```

`source.kind` is `directory`, `corpus-archive`, or `git-repository`. A corpus
archive names the exact locked corpus, file path, archive format, and strip
count. A Git source names an HTTPS repository, full 40-character revision, and
optional immutable sparse path projection. Both are materialized below
`.cache/`, stripped of Git metadata, never mixed with evaluator truth, and then
passed through the same safe deterministic ZIP builder as local sources.

VulnGym uses one project per advisory (`report_id`) and one case per verified
entry point (`entry_id`). Complete expected traces, critical operations,
descriptions, vulnerability IDs, and upstream report provenance live in
`cases/trace.yaml`; only the entry point and source projection are exposed to
the workflow. The checked-in bundles are reproducible with
`evals/scripts/import_vulngym.py` at the locked dataset revision.

`ground-truth/findings.yaml` unifies the two legacy expectation shapes:

- source findings use `locations`, CWE alternatives, and explicit
  `vulnerable`/`safe` expectations;
- HTTP findings use method/path/parameter `endpoints`;
- every item has a stable ID, severity, evidence description, and migration
  provenance.

Legacy discovery/planner/task/exploitability case values are retained for data
continuity, but are named as legacy tracks when Contractor v2 has no equivalent
public Workflow. Suite manifests under `evals/suites/contractor-v2` are the
authority for what can actually be launched today.

Audit inputs are declared under `inputs/` and may contain source-independent
checklists or OpenAPI documents. Audit suite selectors are deliberately limited
to `project.source` and `project.inputs.*`; they cannot expose `ground_truth`,
`cases`, or `assertions`. An `audit_*` ground-truth document records one row per
expected item, accepted semantic statuses, required completed evidence facets,
expected gaps, and any required N/A/exclusion rationale. Checklist truth uses
stable subject keys. Operation-tracing truth uses canonical inventory ordinals.
