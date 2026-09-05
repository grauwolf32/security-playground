# Project data model

Each project is an independently reviewable bundle whose `project.yaml` is the
only entry point.

```text
<id>/
  project.yaml
  source/                         local SUT input, when small
  ground-truth/findings.yaml      hidden canonical findings
  ground-truth/openapi.yaml       hidden API truth, when available
  cases/*.yaml                    prompts, trace paths, and verdict cases
  inputs/*.yaml                   explicit seeded inputs for applicable tracks
  assertions/*.yaml               semantic output predicates
```

`source.kind` is either `directory` or `corpus-archive`. A corpus archive names
the exact locked corpus, file path, archive format, and strip count. It is
materialized below `.cache/`, never mixed with evaluator truth, and then passed
through the same safe deterministic ZIP builder as local sources.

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
