# Comparisons over frozen experiment membership

`playground_evals.comparison.compare` produces immutable `playground.comparison/v1`
JSON and a Markdown rendering from explicitly selected Result, Assessment and
Submission references. It uses every member of the frozen matrix. Execution
failures, unsupported/blocked members, missing observations and unavailable usage
cannot disappear from the denominator.

The worked eight-member fixture produces A end-to-end `3/4`, B `2/4`, conditional
quality `3/3` versus `2/3`, three terminal pairs, two quality pairs, and two complete
comparable token pairs. B's known token total is 130 over `2/4` expected members;
it does not establish a cost saving. The conclusion is `inconclusive`.

## Explicit offline selection

```sh
playground-eval experiment compare --plan ./bundle/plan.json \
  --selection ./comparison-selection.json --environment ./local/environment.json
```

The selection is a local input document with exactly these fields:

```json
{
  "plan_sha256": "sha256:<exact frozen plan digest>",
  "result_refs": [{"resource": "records/results/<hash>.json", "sha256": "sha256:<hash>"}],
  "assessment_refs": [{"resource": "records/assessments/<hash>.json", "sha256": "sha256:<hash>"}],
  "submission_refs": [{"resource": "records/submissions/<hash>.json", "sha256": "sha256:<hash>"}]
}
```

All references resolve within the plan's private bundle. Empty lists are valid:
a comparison with no observations still reports the full expected matrix and
null conditional metrics. No glob, newest-file scan, labels or best-score rule
selects observations. Exact duplicate references are deduplicated, while distinct
selected records claiming one member are rejected with `member_conflict`.
Receipt history remains available for explicit adjudication. This first comparator
refuses unresolved conflicts; it does not manufacture an adjudication or publish
a partially trusted comparison as successful.

Comparison loads only local scorer/provider schemas. It does not resolve execution
connections, require API tokens, read current server metadata, submit work, invoke
scorers or contact targets. The local environment's builtin/custom metadata
registrations must match the plan, including scorer implementation pins. No
registered callbacks are run. JSON and Markdown are appended under
`records/comparisons/<digest>.json` and `.md`, protected by the bundle writer lock.
Identical selections reproduce identical records. Exit 0 means declared gates
passed, 1 means regressions/inconclusive, and 2 is an invalid selection/configuration.

## Membership, pairing and measures

The comparator checks the frozen plan, exact required-equal pins, suite/case/sample
membership, source/binding pins and Assessment-to-Result associations. Every
observed primary execution needs a matching accepted submission receipt. An Audit
parent receipt owns its adapter-observed child results; generic comparison does
not reproduce provider-specific membership/key algorithms. Different accepted
executions for one operation, a reused execution across members, mixed scorer pins
or an unassociated Result fail explicitly.

Counts are reported for each arm and suite. `submitted` means an accepted execution
receipt exists; `missing` is the complement in the expected matrix. A receipt with
no selected Result is submitted but not terminal, collected or scored. Execution
success and end-to-end pass use the expected denominator. Conditional quality uses
the explicitly stated fully scored denominator. Partial launch never creates new
samples. The comparator does not implement a secondary pass@N score.

Pairs use `(suite_id, case_id, sample)`. Differences are candidate minus baseline.
Terminal execution, fully scored quality and each usage dimension have separate
included/excluded counts and reasons. Per-check quality metrics remain separate
by suite/check/metric; missing, partial and N/A values are excluded explicitly,
including pairs where neither side produced a declared metric. There is no
universal weighted score or default significance claim.

Complete usage observations contribute once per selected member, including
measured failed executions. Cached input tokens remain a separate subset measure
and are never added to total tokens. Sums state covered/expected counts. Partial
values and their scopes remain in the private `playground:usage-coverage` extension,
separate from complete totals. Unknowns remain null. Quantiles use nearest rank
`ceil(p*n)` for p50/p90, and are null for an empty set.

Usage pairs require complete execution coverage and compatible interval semantics.
Opaque IDs and wall durations necessarily differ between arms; they are not used
as equality keys. A declared interval must cover the observed execution's full
start/end, with equivalent timestamp representations accepted. Missing interval
on only one side or an interval covering a different window excludes the pair.
The report pins the comparator/format implementation digest and arithmetic method.

The portable document bounds each pair-detail list to 1,024 pairs and each record
to 1 MiB. Larger comparisons fail with a bound error instead of truncating members.

## Declare gates before execution

Record the local comparator's gate policy in the **Experiment** before freezing:

```json
{
  "extensions": {
    "playground:comparison-gates": {
      "min_candidate_end_to_end_pass": 1.0,
      "max_quality_drop": 0.0,
      "max_total_tokens_ratio": 1.0
    }
  }
}
```

The first two fields are required; the token ratio gate is optional. Planning
validates this closed policy before dispatch, and the exact Experiment reference
pins it. Missing gates produce `inconclusive`. Missing terminal observations,
required collections or scored members also make the conclusion inconclusive.
A cost gate additionally needs full complete comparable token coverage; a zero
baseline token denominator makes that ratio N/A and the conclusion inconclusive.
Only then are declared quality/drop/cost thresholds evaluated as pass/regressions.
Without a cost gate, unknown usage cannot be described as a cost improvement.

Changing expected data or scorer implementations creates a new Assessment, but
that rescore cannot silently replace measurements in the old frozen comparison.
An explicit compatible selection and declared pins are required. Published
projections and other experiments are not a source of private evaluator authority.

## Offline verification

```sh
cd evals
uv run --extra dev pytest tests/test_comparison.py
```

The tests cover the worked arithmetic, complete and absent gates, cost thresholds,
missing/unobserved members, partial/unknown usage, scope mismatches, N/A metrics,
receipt conflicts, source/scorer pins, ordering, unsupported/blocked members and
CLI artifact generation. Inputs are retained/scripted fixtures; no model or live
benchmark evaluation is performed.
