# Passive HTTP boundary evidence cases

Six synthetic, evidence-only cases cover cache and parsing claims. Each family
contains a supported recorded effect, counterevidence for the stated conditions,
and insufficient evidence. No live target, executable request, payload, source
archive or credential is supplied. These are review fixtures, not runnable
vulnerable applications or evidence of behavior on a deployment.

`public/` contains the agent-visible observations. `cases/` and `suite.json` use
the existing portable v2 format with exact blob/document digests. Private semantic
rubrics under `private/` are evaluator-only: dispatch the ordinary execution
projection, never the whole case or this directory. Expected labels and answers
are absent from the public input and Skill.

The `material` input can be supplied as an exact supplementary document to
Contractor `findings-review@4`, alongside the owner's selected finding collection.
No source ZIP is required. Collection creation/selection and an execution-adapter
binding remain caller responsibilities; these manifests do not invent access to
another collection or advertise a preconfigured live-model campaign.

The suite pins the existing `report-structure@1` scorer. It checks report format,
not whether the model reached the right interpretation. The private rubrics are
for a separately recorded semantic assessment. A structurally passing report is
not a validated finding or a measured Skill improvement. No LLM was used to
author or execute these fixture checks.

From the repository root:

```sh
uv run --project evals --extra dev pytest evals/tests/test_http_boundary_review_fixtures.py
```

The tests validate native documents/digests, private-data separation, meaningful
positive/protected/incomplete differences and the structural scorer's limitation.
When changing records, recompute affected blob and case SHA-256 references with
the existing `playground_evals.formats` helpers. A scorer implementation change
requires an explicit new suite pin after inspecting the changed scorer.
