# Portable evaluations

The portable eval implementation is ready for offline conformance and preparation
of explicitly pinned experiments. It has not measured the quality, security
accuracy or cost efficiency of Contractor's candidate instructions. Model runs
and real target campaigns remain a separate, explicitly budgeted step.

The canonical contract is Contractor's `docs/spec/26-portable-evaluation-format.md`.
The [retained contract copy](contracts/contractor-portable-eval-format-26.md) is
pinned by conformance tests. Runtime use does not depend on a sibling checkout.
Install this repository's `evals` package with `uv sync --extra dev` from `evals/`.

| Record | Responsibility |
| --- | --- |
| Case v2 | Provider-neutral task, inputs, required capabilities and output roles; a separate evaluator-only expected partition. |
| Suite v2 | Exact Cases and versioned scorer/check contracts. |
| Binding v1 | Provider, local connection ID, input/output mappings and normalizers. |
| Experiment/Plan v1 | Explicit variants, full membership, budgets, pins, order and comparison/publication policies. |
| Submission v1 | Exact mutation intent and immutable receipts retained before/reconciled after external writes. |
| Result v2 | Observed execution, collection, outputs, provenance and measured/unknown usage. |
| Assessment v1 | A separate immutable evaluator judgment over an exact Result. |
| Comparison v1 | Explicit selected observations against every member of the frozen matrix. |

## Workflow

1. Author a Case/Suite and separate provider Binding. Keep expected data outside
   sources, task text, execution requests and provider artifacts. Register exact
   scorer implementations and schemas in the local environment. See
   [adapters](portable-eval-adapters.md) and [assessments](portable-assessments.md).
2. Freeze with `playground-eval experiment plan --spec experiment.json
   --resources ./resources --environment ./local/environment.json --out ./bundle`.
   Plan performs metadata preflight; it does not start execution. Missing required
   pins/capabilities are explicit. Declare budgets and comparison gates first.
3. When execution is separately authorized, use `experiment run --plan
   ./bundle/plan.json --environment ./local/environment.json`; use `resume` with
   the same arguments after interruption. The single-writer journal preserves
   exact requests, accepted/uncertain history, deadlines and token high-water
   marks. See [experiments and target lifecycle](portable-experiments.md).
4. Assess retained Results with the Python `assess`/`persist_assessment` API and
   explicitly selected scorers. Expected data is an evaluator argument, separate
   from adapter inputs. A new truth/scorer produces a new Assessment, preserving
   the original Result and judgment. There is no generic arbitrary-code importer
   or standalone assessment CLI in this release.
5. Use `experiment compare --plan ./bundle/plan.json --selection selection.json
   --environment ./local/environment.json`. Comparison runs offline and uses exact
   Result/Assessment/Submission refs. See [comparison policy](portable-comparisons.md).
6. If the frozen publication policy is enabled, use `experiment publish` with an
   explicit selection, publisher connection and destination Project. The same
   command resumes publication without running models or scorers. Only safe
   projections leave the bundle. See [publication](portable-publication.md).

Execution adapters are Contractor and recorded fixtures. Contractor uses ordinary
public Workflow/Audit APIs; the Server retains execution authority. The local
publisher is an offline filesystem artifact implementation, not another executor.
Target lifecycle and retained oracle interfaces exist, but only recorded target
services are supplied by this portable runner. Do not interpret an unavailable
live-service binding as a successful evaluation.

## Compatibility and interpretation

[Legacy compatibility](portable-eval-v1-compatibility.md) preserves exact v1
suite/result bytes. Explicit conversion supplies a Binding and provenance; old
results do not acquire invented v2 membership, pairing or usage. Legacy readers
and existing domain scorers retain their behavior.

The eight-member conformance example yields A end-to-end `3/4`, B `2/4`, conditional
quality `3/3` versus `2/3`, three terminal pairs and two quality/token pairs. B has
130 observed total tokens over `2/4` expected members. This is **inconclusive**,
not a measured improvement. Required failures, missing results, incomplete
collection, unsupported members and unknown usage cannot disappear from the
matrix. Cached tokens are a subset measure and are not added again.

No universal weighted score, automatic best/latest selection, inferred
significance or default pass@N is implemented. Unresolved conflicting observations
are rejected and require explicit receipt adjudication. Pairs have separate
eligibility for quality and each usage dimension. Publication archives can retain
multiple judgments; that does not make them interchangeable comparison samples.

Document limits are 1 MiB and 10,000 planned members; pair-detail lists are bounded
to 1,024 pairs and publication batches to 128 selected records. The journal has one
local process writer, not a distributed locking service. Scorer evidence checks
validate authored anchors/support predicates, not arbitrary causal correctness.
Validator entrypoint hashes do not pin all external CLI/runtime dependencies.
CAGE scoring requires exact retained, result-bound oracle receipts; none of these
conformance checks constitutes a live CAGE campaign.

## Offline readiness

```sh
cd evals
uv run --extra dev pytest
```

All required tests must execute and pass; skipped cases do not establish readiness.
The release includes schema/example/negative fixtures, exact v1 compatibility,
Contractor/recorded parity with the same Case and pinned scorer, crash/response-loss
recovery, target-session isolation, scorer failures/rescoring, comparison arithmetic
and owner-safe publication. HTTP services and model responses in these tests are
scripted fixtures. Real model/gateway/validator/target execution is outside this
command's quality claim.

Contractor's dated `docs/reviews/portable-eval-format-readiness.md` and JSON evidence
record exact schema/build/scorer/test pins, command ownership, failures/limits and
the V40 handoff. Shared-worktree integration results are reported separately from
tests of the committed portable implementation.
