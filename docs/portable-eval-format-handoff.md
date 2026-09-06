# Portable eval format: V41-001 handoff

Implemented: the offline format layer only. No model experiment, target startup,
provider execution, publication or existing CLI migration is enabled here.

## Canonical input

The owning specification remains Contractor's
`docs/spec/26-portable-evaluation-format.md`. The retained
[contract snapshot](contracts/contractor-portable-eval-format-26.md) is an exact-byte
handoff, not a separately maintained specification:

- SHA-256: `df496ffa4ef7d7eea9260c59505c49b4976dbb1e16d9613585fc73d026311f7a`.
- Task: Contractor `V41-001`.
- Snapshot date: 2026-09-07.

Future contract changes must update the canonical document first and deliberately
refresh the snapshot, schemas, tests and dependent consumers together. Reading the
snapshot does not require the Contractor checkout at runtime. Relative links within
the verbatim snapshot retain their original Contractor meaning.

## API and authority

`playground_evals.formats` exports TypedDict records for all nine document identities,
immutable exact-byte `FrozenRecord`s, strict parsing, JSON freezing, logical-resource
resolution, local registration contracts and semantic validation:

| Entry point | Guarantee |
| --- | --- |
| `load_document(raw)` | Authoring JSON/YAML, closed shape, bounded JSON-compatible values and local invariants; preserves original bytes. |
| `freeze_record(document)` | Validated UTF-8 JSON bytes; a fresh serialization has its own digest. |
| `validate_bundle(plan_ref, resources, registrations, ...)` | Exact references, complete expected matrix, pinned cases/bindings/scorers, explicit selected results/assessments, submission-key consistency and declared comparison arithmetic. |
| `execution_projection(case)` | Only `id/task/inputs/requires/outputs`; no private evaluation or raw provenance. |
| `public_projection(record)` | Minimal allowlisted publication DTO linked by `source_record_sha256`; no recovery authority. |

Document loading alone is not execution readiness. Bundle validation accepts an
explicit in-memory map of logical resources to bytes and never opens a document's
path/URL, contacts a provider, invokes a scorer or imports a named plugin. Local
registration data declares capabilities, closed provider settings/mappings and
scorer parameters/expected-data schema. Actual live capability/pin verification is
still the future adapter/preflight's responsibility. Operator-supplied pins do not
satisfy a required-equal observed dimension.

JSON Schema 2020-12 files live in `evals/schemas/portable-v2`. The package bundles
the same local registry in its wheel. Ordinary IDs do not permit `@`; registered
versioned IDs do. Unknown versions, duplicate keys, YAML aliases/custom objects,
non-finite values, traversal refs, invalid timestamps and expanded bounds fail
with stable `FormatError.code` values. Explanations do not echo invalid private data.

## Concrete record shapes

The schemas make the specification's prose envelopes concrete. All objects are
closed except namespaced extensions and explicitly owned registration configuration.
Existing unversioned filenames and all v1 schemas/readers remain untouched.

- Plan suites use `{id, ref}`; variants retain `{id, binding}` exact refs.
  Pins are `variant -> dimension -> {value, origin}`; compound settings are pinned
  by digest rather than copied as private configuration. Unavailable values are null.
- Provenance requires exact `sources` BlobRefs; optional dataset identities, logical
  document refs and namespaced extensions retain evaluator-private context.
- Submissions carry an exact request DocumentRef, its digest, and appendable receipt
  snapshots. The request remains private; this layer does not implement the journal.
- Usage scopes name their member, execution refs, missing coverage and optional
  explicit UTC interval. Core token/call/millisecond measures are distinct.
- Source evidence locations include snapshot digest, source-relative path and
  one-based inclusive lines; item/exchange locations have distinct closed shapes.
- Assessment checks use an explicit nullable `reason`; scorer pins name `check_id`.
  Expected roles are unambiguous across ground-truth/assertion maps. Decision
  validation uses required checks only: error, fail, incomplete, pass.
- Comparison usage summaries explicitly name `variant_id` and `measure`. The
  current offline validator checks core usage and execution/quality-pass pairs;
  new domain metric comparisons require explicit registration/contract work in
  V41-005/006, not unvalidated arbitrary dimensions. Differences are candidate minus
  baseline. Quantiles use nearest rank, and missing measurements remain null.
- Public projections use `playground.public-projection/v1` plus
  `source_schema_version`, not a deceptively incomplete private record. This minimal
  DTO deliberately omits free-text failures/reasons, raw evidence paths, expected
  refs, connection/config details and extensions. It cannot be reloaded as a Plan,
  Result or Assessment. The publisher's transport and richer safe report contract
  remain V41-007.

The local format covers the specified core measures. It does not invent currency
prices or generic weighted scores. Provider registration extensions, additional
domain metrics and richer cost/report contracts must preserve these boundaries.

## Evidence and follow-up

`evals/tests/fixtures/portable-v2/worked` retains exact JSON records and blobs for
the eight-member trace example. The fixture builder is test data, not a production
planner. It includes an unsubmitted member, a failed execution, missing usage and
a failed quality check. Expected counts remain four per arm; end-to-end pass is
3/4 versus 2/4; two pairs have comparable tokens; B's 130 observed tokens cover
only two members. The conclusion is inconclusive.

Negative fixtures and tests cover missing/changed pins, duplicate membership,
invalid units/state combinations, forged assessment decisions, changed result refs,
submission conflicts, partial-output restrictions, scorer errors, source traversal
and hidden-data sentinels. These are offline contract tests, not proof of live
recovery, archive packaging, provider parity or model quality.

Verification commands from `evals/`:

```sh
uv run --extra dev pytest tests/test_formats.py
uv run --extra dev pytest
uv run --extra dev ruff check src/playground_evals/formats.py tests/test_formats.py tests/portable_fixtures.py
uv run --extra dev ruff format --check src/playground_evals/formats.py tests/test_formats.py tests/portable_fixtures.py
uv build --wheel
```

V41-002 owns v1 conversion; V41-003 execution adapters; V41-004 plan construction
and durable recovery; V41-005 scorer orchestration; V41-006 comparison generation;
V41-007 publication. V41-008 must still gate their integration before V40 live evals.
