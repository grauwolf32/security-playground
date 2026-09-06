# Frozen experiments and recovery

`playground-eval experiment plan/run/resume` uses the portable records from
[the format handoff](portable-eval-format-handoff.md) and the existing
[execution adapters](portable-eval-adapters.md). It does not execute scorers or
publish comparisons. A `complete` runner status means that orchestration has
finished, including target cleanup; it is not an assessment of output quality.
Unsupported members stay in the matrix and produce `not_submitted` results.

## Commands

From the installed `playground-eval` CLI (or `uv run playground-eval` in `evals`):

```sh
playground-eval experiment plan --spec ./authored/experiment.json \
  --environment ./local/environment.json --out ./bundles/experiment-001
playground-eval experiment run --plan ./bundles/experiment-001/plan.json \
  --environment ./local/environment.json
playground-eval experiment resume --plan ./bundles/experiment-001/plan.json \
  --environment ./local/environment.json
```

Authoring uses `playground.experiment/v1` and exact DocumentRef/BlobRef values.
Resource keys are relative to `--resources` (default: the specification's parent).
Only referenced bytes are retained. Symlinks and path escapes fail. Documents
are limited to 1 MiB, individual authoring blobs to 128 MiB, and imported bundles
to 512 MiB; provider input limits may be smaller. Legacy suites must first be
explicitly converted and materialized as described in
[the compatibility guide](portable-eval-v1-compatibility.md).

`plan` checks the expanded member budget, capabilities, role mappings, exact
source/scorer/configuration pins and comparison requirements. It may read public
Contractor configuration metadata. It does not submit work, probe target URLs or
start targets. A changed frozen plan requires a new experiment ID and bundle;
existing bundles reject byte changes. `run` and `resume` both reconcile the same
journal, and verify that the explicitly selected plan matches its authority.
Missing connections, credentials or required pins are errors. Exit 0 means
orchestration completed, 1 means an incomplete/budget-limited run, and 2 means a
configuration or contract error. No status is a quality verdict.

## Local execution environment

The environment is an explicitly selected local allowlist. It is **not** a
portable document, is never copied into the bundle, and cannot request Python
imports. Only `contractor@1` and `recorded@1` connection constructors are enabled.
Connection IDs must match the bindings. For example:

```json
{
  "schema_version": "playground.execution-environment/v1",
  "connections": {
    "local": {
      "provider": "contractor@1",
      "api_url": "http://localhost:8080",
      "token_env": "CONTRACTOR_API_TOKEN"
    }
  },
  "scorers": {
    "report-structure@1": {
      "implementation": {
        "resource": "scorers/discovery.py",
        "sha256": "sha256:<digest of exact implementation bytes>"
      },
      "parameters_schema": {
        "type": "object",
        "properties": {},
        "additionalProperties": false
      },
      "output_media_types": {"report": ["text/markdown"]}
    }
  }
}
```

References in this local file resolve relative to its parent. The implementation
file above must be present with the stated digest; the example is intentionally
a template, not executable fixture data. An absent token environment variable is
an error; an explicitly empty variable supports unauthenticated local servers.
Scorer entries register metadata for plan validation only. Optional fields are
`expected_schema`, `accepts_partial` (default false), and `metric_units`. Assessment
execution requires the scorer implementation registry, covered by V41-005.
Changing a scorer digest cannot silently change an existing plan.

A recorded connection replaces `api_url`/`token_env` with a `fixtures` map from
fixture ID to exact local DocumentRef. Each fixture document has exactly these
fields: `case_projection_sha256`, `state`, `started_at`, `finished_at`, `outputs`
(role to BlobRef), `pins`, and `usage` (portable usage or null). A recorded binding
maps case IDs using `settings.fixtures`, or uses `settings.fixture` for one case;
its input/output role mappings remain explicit. Fixture manifests, projection
pins, and raw output hashes are verified again on resume. Separate samples get
separate execution identities even when they replay the same fixture.

## Durable authority and budgets

The bundle has one nonblocking process lock. Before every provider mutation the
runner fsyncs the exact request, operation-specific idempotency key and immutable
`playground.submission/v1`. It fsyncs receipts and result records before atomically
advancing `index.json`. Per-member index shards keep operation lists separate from
the top-level pointer. Files are private local evidence; publication is a separate
safe-projection task. The private index and target records are implementation
formats, not new portable execution APIs.

A crash before submit, after a lost response, or before selecting a result reuses
the same intent and sample. Accepted receipt history cannot be erased by a later
uncertain observation. Different accepted executions for one operation, a shared
execution across members, a changed body or a changed index membership fail with
an explicit conflict. The runner never reconstructs authority through labels.
`quarantine_unassociated` identifies label-only discoveries for a caller to keep
separate; the runner does not adopt or cancel those executions. Contractor Audit
child observations follow exact parent receipts and all API pages.

The first execution stores an absolute deadline; restart cannot extend it.
`max_in_flight` bounds member submission and active work, including target setup.
Observed cumulative token totals use a per-member high-water mark, so repeated
polls do not double count. Delayed usage and work already in flight can exceed the
threshold. Unknown usage stays null and is excluded from the covered-member count.
At the limit, dispatch stops and all owned active executions receive durable
cancellation requests. HTTP calls already in progress can finish after the
wall deadline. A cancellation receipt does not fabricate terminal state or a
finish time; a later resume observes the same executions under the same deadline.

## Targets and verification boundary

A case may reference an existing `playground.target/v1` under
`provenance.refs.target`. This is evaluator metadata, outside the execution
projection. Each member receives a separate service handle. Create and cleanup
have exact durable intents and receipts; shared/changed handles are conflicts.
After a crash and expired budget, cleanup reconciles the old target without
starting a replacement. Cleanup-requested/unknown is distinct from stopped.
Targets of still-active or uncertain executions remain pending for later recovery.

Only `RecordedTargetService` is built in for conformance. Enable it explicitly
with `"recorded_targets": true` and recorded connections in the local environment.
It uses synthetic `.invalid` addresses and makes no target traffic. Live
Compose/CAGE services need an explicit implementation of `TargetService` with
reconciliation semantics; missing support fails before dispatch. Existing legacy
live-target paths keep their existing behavior.

Offline verification:

```sh
cd evals
uv run --extra dev pytest tests/test_experiment_recovery.py tests/test_adapters.py tests/test_formats.py
```

These tests cover eight-member recovery at four crash boundaries, token/wall
budgets, unknown costs, exact target PATCH replay, lost target responses and
cleanup, cross-process exclusion, unsupported members, membership conflicts,
standalone CLI, and private expected-data separation. They use recorded fixtures
and HTTP mocks; they do not measure model quality or start benchmark targets.
