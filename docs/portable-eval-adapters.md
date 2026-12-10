# Portable execution adapters (V41-003)

`playground_evals.adapters.base` defines provider-neutral preflight, mutation
intents/receipts, observation, collection, cancellation and Result construction.
It imports no Contractor package and accepts only the exact execution projection
of a Case. Passing a full Case, including private evaluation/provenance, fails.

Concrete adapters are explicitly constructed:

- `ContractorAdapter(client, connection_id)` reuses `ContractorV2Client` and public
  Workflow/Project/Audit/artifact APIs. Workflow members create evaluation
  Projects; Audit members preserve the existing ordinary Project behavior and
  use the real Audit create/start/controller/importer path.
- `RecordedAdapter(fixtures, connection_id="recorded")` exposes the same interface
  using pinned normalized fixtures. Recordings have distinct per-member execution
  refs and replay keys; no model, target or provider traffic is needed.

## Mutation and recovery boundary

`prepare(case, binding, member_id=..., resources=..., receipts=..., labels=...)`
returns the **next** `Intent`, or null when setup/submission is complete. It has no
network side effects. The caller must durably retain its exact request bytes,
digest and key before `submit` or `reconcile`:

1. Project create, with a stable per-member key.
2. Each input upload, with exact retained bytes, content-addressed name and
   create-only semantics. Receipts contain exact Project artifact revisions.
3. Run create, or Audit create followed by a separately journaled Audit start.

Accepted prior receipts must match the original prepared request/key. Uncertain
receipts must be reconciled first; altered bodies fail with `submission_conflict`.
Lost responses remain uncertain, and reconciliation replays the same request and
key. No new UUID, sample or Audit child is manufactured. These adapter objects do
not implement the durable journal or scheduler; V41-004 owns that integration.

Cancellation returns another intent. Audit cancellation may read an authoritative
ETag first, but no mutation happens until submission. Accepted cancellation does
not rewrite observed provider state or assert termination.

## Pins and supported bindings

`bindings.py` owns closed schemas for Contractor Workflow/Audit settings, logical
input/output mappings and recorded fixtures. Unknown provider configuration and
normalizers fail. The initial implementation uses identity/raw output collection;
no document-provided import or automatic normalizer runs.

Preflight validates mappings/capabilities and reads current public config without
execution or target traffic. It retains the exact serialized API observations and
pins their digest. Available worker instruction bytes are checked against the
public instruction digest and template identity. Exact Skill refs are separately
identified as refs; they are not claimed as verified package bytes.

Audit preflight reads the current profile's exact `ref` and
`program.schema = contractor.audit.program.v1`. Shared validation checks the
selected input slots/media and required inputs before mutation. Child Workflow
selectors come from `program.workflows.*.ref`, including their instruction and
Skill reference observations. The removed `serverCompatible` flag and legacy
profile aliases are rejected. This preflight correction does not establish the
standalone Audit coverage collector's compatibility with every current Program
output; generation-only studies can use native Managed Eval submissions and
their current task/attempt APIs without that collector.

Unexposed model revisions, runtime builds, tool declarations/docstrings, complete
Skill packages and effective runtime overrides remain unavailable. A Workflow name
or authored policy is insufficient evidence of those dimensions.
`require_observed_pins` rejects missing, operator-only or changed required-equal
pins. This release can exercise adapter conformance; it cannot claim a strict live
instruction A/B when the provider evidence required by that plan is unavailable.

## Collection and usage

Run output slots resolve from the authoritative Run observation to exact artifact
refs. Metadata and bytes are read for that same revision, with media type/size
checks. Upload conflict recovery chooses metadata's exact revision **before**
reading bytes, avoiding a race between two current revisions. Public Run artifact
and Audit collection reads consume every bounded page; loops, missing continuation
cursors and evaluator bounds fail explicitly.

Collected output/evidence bytes have independent SHA-256 BlobRefs; private
provider-ref evidence retains their exact scoped origin. Missing or invalid
required output roles create collection gaps even on succeeded Runs. Available
outputs are retained on failed Runs. Optional supporting artifacts have explicit
availability diagnostics; evidence required for acceptance must be declared as
required logical output roles. No source line or finding is inferred from a tool
name, hidden expectation or missing artifact.

Audit projections preserve original item IDs, stable subjects, ordinals and keys;
no canonical operation-key algorithm is reimplemented. Every item page contributes
child receipt membership. Shared child Runs are observed once, and each stage
attempt/retry is counted once. Audit parent counters are not added to child totals.
Conflicting duplicate attempt snapshots are excluded with explicit missing scope.

`reportsComplete`, `truncated`, absent attempts/counters/children and nonterminal
observations remain explicit in usage completeness. Cached input tokens are
unavailable because the public summary does not expose them. Provider creation to
terminal completion defines wall time; evaluator time is not substituted. Invalid
or absent terminal timestamps produce an incomplete observation retaining the raw
provider state; no timestamp is invented. A local observation timeout reports
unknown state and preserves the receipt.

## Offline validation

From `evals/`:

```sh
uv run --extra dev pytest tests/test_adapters.py tests/test_contractor_v2.py tests/test_runner.py tests/test_audit.py
```

The tests run a real existing OpenAPI scorer unchanged over Contractor HTTP stubs
and recorded outputs. They cover lost create responses, exact replay, immutable
input/output refs, shared Audit children and pagination, retries/incomplete metrics,
strict pin rejection, hidden-data sentinels, failure outputs and cancellation.
No live model evaluations or target campaigns have been run.
