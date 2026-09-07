# Immutable portable assessments

`playground_evals.assessments.assess` scores one exact Result and returns a new
`playground.assessment/v1` plus retained resources. It does not modify execution
state, select a best sample, launch a model, or overwrite an earlier score.
`persist_assessment` appends the record under the experiment journal's exclusive
writer lock; comparison selection is a separate explicit operation.

The call requires exact `result_ref`, `execution_plan_ref`, `suite_ref`, `case_ref`
and `original_case_ref`, retained `resources`, a local `scorers` registry and
`created_at`. It verifies Result membership against the frozen plan and original
Case. The default assessment ID hashes the complete judgment inputs. A scorer
receives normalized output bytes, expected data, parameters and source bytes in
separate fields. It has no remote execution API or provider status to use as a
correctness criterion.

A new expected-data or scorer revision uses a new Suite/Case reference and creates
another Assessment against the same exact Result. Execution-visible task, input
bytes, required capabilities and output contracts must stay equal to the original
Case. Both assessments remain readable. Frozen experiment comparison validation
still requires that experiment's declared scorer/expected pins: a later rescore
cannot silently replace its original measurement. Reviewing a new assessment and
admitting it into a planned comparison are distinct operations.

## Decisions and incomplete evidence

Required checks use `error > fail > incomplete > pass`. Missing/not-scored checks
and disallowed N/A produce `incomplete`; optional errors are retained without
changing the required decision. An explicitly allowed N/A does not create a
positive detection or a numeric recall value.

Missing outputs are `not_scored`. Malformed normalized output is a quality
failure. Invalid expected data, unavailable implementations, pin drift, malformed
scorer judgments and evaluator exceptions are errors. Exception payloads are not
copied into assessments. The raw Result remains authoritative in every case.
Default registrations reject incomplete collections. A registration must explicitly
pin `accepts_partial=true` to score partial evidence; resulting non-null metrics
are marked partial. A failed execution with complete required output can still
receive a quality assessment.

Every metric declares its unit and, for ratios, numerator and denominator.
Zero denominators produce null/unavailable values. Clean findings fixtures still
require zero false positives. Empty OpenAPI operation fixtures still reject
invented operations and retain applicable schema checks. Empty trace/annotation
expectations return N/A, not perfect recall. There is no scalar combining unrelated
scorers. Existing legacy scoring functions and legacy result writers retain their
original behavior.

## Local registrations

`scorers.portable.builtins()` supplies explicit versioned registrations. Their
implementation digests cover wrapper/base/domain source hashes, expected schemas,
parameters, output contracts, metric definitions and installed parser/validator
library versions. Source bytes and manifests are retained with the assessment.
The registry does not import document-provided module names.

| Scorer | Required output roles | Meaning |
| --- | --- | --- |
| `openapi-coverage@2` | `openapi` | Existing operation/schema/security/provenance coverage, with explicit empty denominators |
| `findings@2` | `findings` | Existing one-to-one detection matching; clean fixtures reject false positives |
| `likec4-assertions@1` | `likec4` | Existing structural assertions, separate from CLI syntax validation |
| `trace-file-coverage@2` | `diff`, `report` | Existing trace file/sink coverage; does not prove data flow |
| `taint-diff@2` | `diff`, `report` | Existing annotation matching with N/A for an empty expected set |
| `audit-coverage@2` | `coverage` | Stable subject/ordinal matching, missing rows, completion, gaps and unsafe clean verdicts |
| `report-structure@1` | `report` | Existing report structure and evidence-marker checks |
| `evidence-support@1` | `claims` | Authored support predicates over exact retained source ranges |

Expected roles can refer to either `evaluation.ground_truth` or
`evaluation.assertions`. Names cannot collide between these private maps. The
original domain schemas for findings, LikeC4 assertions and Audit truth are
retained beside the registry. Structured scorer payloads use the bounded portable
parser (1 MiB, duplicate keys/aliases/non-finite values rejected).

For planning through the CLI, select builtins in the local execution environment:

```json
{
  "schema_version": "playground.execution-environment/v1",
  "connections": {},
  "scorers": {},
  "builtin_scorers": ["findings@2", "openapi-coverage@2"]
}
```

Add explicit connections as described in [the experiment guide](portable-experiments.md).
Custom metadata registrations remain available for local planning but do not
become executable callbacks. Execution callbacks are supplied only by trusted local
Python code. The generic `Scorer` API also supports separately pinned domain
services; no implicit LLM judge or text-match fallback is installed.

## Evidence and provider normalization

The support scorer consumes `claims: [{id, source_role, start_line, end_line,
quote}]`. Private expected claims declare the same identity/source role, an allowed
range and nonempty `contains_all` support predicates. It verifies the quoted bytes
against the source and requires the authored predicates within the cited range.
A real line containing unrelated logging does not support a sink claim. Duplicate,
extra and unsupported claims stay visible. These deterministic assertions test
fixture-specific support; they do not infer unrestricted semantic correctness or
prove exploitability from text alone.

The Contractor binding can opt into `{"kind":"audit_coverage_normalized"}` for a
coverage output role. The adapter joins every observed item page, retains the raw
coverage projection and emits neutral `rows` with subject/ordinal, status,
completed checks, gaps, rationale and final disposition. Conflicting item snapshots
and duplicate identities fail normalization. Existing `audit_coverage` mappings
retain their raw behavior. The normalization source is included in the adapter
build digest. Generic assessment code never constructs canonical operation keys.

## Validators and oracle receipts

`scorers.services.validator_scorer("openapi" | "likec4")` wraps the existing local
Vacuum/LikeC4 validators. Its pin includes the executable-file digest and wrapper
source. The executable is checked again before validation. An unavailable tool,
execution failure, invalid validator response or executable drift is an evaluator
error; a valid validator response reporting a bad document is a quality failure.
Legacy validator callers keep their previous diagnostic behavior. CLI planning
can select `openapi-validation@1` and `likec4-validation@1` explicitly. Executable
hashes cover the local entrypoint; a live release must additionally pin any external
runtime/package dependencies needed by that entrypoint.

`cage_scorer` reuses the existing CAGE verdict interpreter. It requires a retained
`OracleReceipt` selected by the evaluator's target service, tied to exact Result,
submission bytes, target session and oracle implementation digest. It preserves
the upstream numeric score, objective counts and judge-configuration failures.
Agent-authored claims of success cannot substitute for this receipt. Receipt and
submission references remain private evidence. Different receipts do not change
the scorer implementation pin; changed oracle code does. This API reads existing
verdicts and never invokes CAGE or a judge model by itself. Real upstream oracle
collection remains owned by the target/harness service.

## Offline verification

```sh
cd evals
uv run --extra dev pytest tests/test_assessments.py tests/test_scorers.py tests/test_audit.py tests/test_webexploit.py
```

Fixtures exercise wrong successful outputs, failed partial outputs, safe/unsafe
cases, missing outputs, N/A, precedence, immutable rescoring, exact membership,
assertion roles, source support, normalized Audit identity conflicts and retained
oracle provenance. Validator tests use mocked executables/responses. Legacy
Audit/WebExploit harness tests verify compatibility; no live evaluation campaign,
target deployment, provider request or paid judge is part of this gate.
