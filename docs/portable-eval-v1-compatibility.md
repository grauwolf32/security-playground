# Portable eval v1 compatibility (V41-002)

The compatibility layer is local and deterministic. It retains original bytes,
including comments and formatting, and their SHA-256. Existing project, corpus,
target, packaging, scorer and CLI paths keep their v1 behavior. Nothing is
rewritten in place and no provider, scorer, validator or target runs during
conversion.

## Suite conversion

`Catalog.legacy_suite(id, binding_id=..., connection=...)` and
`compat.convert_suite(raw, binding_id=..., connection=...)` return a `LegacySuite`:

- `source`: immutable original bytes and a content-addressed private BlobRef.
- `selection`: existing requirements, corpus/exposure, input selectors, objective,
  expected-data and supporting-assertion selectors. These stay evaluator-local.
- `scoring`: the complete original scoring configuration, including thresholds,
  validator/oracle configuration and existing expected selectors.
- `binding`: explicit `contractor@1` Workflow or Audit authoring configuration,
  preserving the exact Workflow selector or profile name/version. Input slots,
  namespaces, media types, output names, supporting artifact mappings and Audit
  scope are retained. No model/config pin or capability is inferred from names.
- `unsupported_fields` and `diagnostics`: extension fields are retained in the
  private source and reported; automatic freezing fails until explicitly handled.

`freeze_suite(ordered_cases, scorer_implementation_sha256=...)` produces a valid
`suite/v2` with exact case refs and original-suite provenance. Its required legacy
check retains scorer identity, thresholds and validator/oracle parameters. Hidden
expected data uses the `expected` role; supporting assertions use `supporting`.
Provider artifact scan/namespace rules move to binding evidence selection.

Supply actual materialized `case/v2` records from existing project/corpus loaders
and the source packager. This converter does not download a corpus, start a target,
resolve a mutable source, invent a missing scorer implementation pin or reinterpret
an upstream oracle. Case selection order is preserved; duplicate case identities
and missing expected roles fail. Case bytes and the original suite bytes must be
retained in the caller's bundle under their exact refs.

This authoring conversion is not execution readiness. V41-003 provider registration
must validate the closed binding configuration and observed capabilities; V41-004
owns frozen planning/materialization; V41-005 must register the existing scorer
composition, including supporting checks and validators, before it can execute.
A scorer that does not accept the preserved parameters must fail validation rather
than silently drop thresholds or replace its upstream protocol.

`Catalog.legacy_project(id)` and `LegacyDocument(raw)` retain existing manifests;
their domain validation remains with the current loaders/catalog. The retained
reader accepts only explicitly supported schema identities and the same bounded,
unambiguous JSON/YAML subset as the portable format.

## Result reading

`results.read_result(path, connection_id=None)` dispatches explicit versions.
`result/v2` returns a validated `FrozenRecord`. `result/v1` returns a private
`LegacyResult`; it cannot masquerade as a complete portable Result or Assessment.

Legacy outcome/scalar score, metrics, failures and details stay a **legacy
assessment**. `failed` and `harness_error` do not establish provider failure;
provider execution remains unknown. Evaluator timestamps are retained in the
source and are not relabelled as provider duration. Metrics named `total_tokens`
are still scorer metrics without proven execution scope, so usage remains
unavailable, with null values.

Run/Audit/child IDs retain their spelling and order as opaque refs. Missing
connection context stays null in this private view; supplying a local connection
allows scoped refs but proves no experiment membership. No sample, experiment,
variant, plan or required-equal pin is inferred from timestamps, ordering, labels,
legacy metadata or local result IDs. `require_paired()` rejects these records with
`legacy_unpaired`. A later receipt-backed, attributed association must be a new
record; the converter has no implicit association switch.

## Offline evidence

From `evals/`:

```sh
uv run --extra dev pytest tests/test_compat.py tests/test_catalog.py tests/test_results.py tests/test_runner.py tests/test_audit.py
```

Tests retain every existing suite, exercise Workflow and Audit mappings, package
the actual widget fixture with the existing packager, retain exact hidden expected
bytes and thresholds, and keep hidden refs out of execution projections. Failure
fixtures cover unknown versions, ambiguous YAML/JSON, unsupported extensions,
missing expected data/pins and malformed known fields. Legacy result fixtures
cover score failures, harness errors, all child refs, unknown cost, absent
connection and rejection of guessed strict pairing. Existing runner tests use
recorded clients; no model evaluation is performed.
