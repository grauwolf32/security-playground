# Publish retained evaluations

`experiment publish` publishes allowlisted JSON and Markdown projections of a
frozen Plan and explicitly selected Results, Assessments and Comparisons. The
private bundle/journal remains evaluator authority; these reports cannot be
imported as executable plans or used to reconstruct lost private evidence.

```sh
playground-eval experiment publish --plan ./bundle/plan.json \
  --selection ./publication-selection.json --environment ./local/environment.json \
  --project <existing-owned-evaluation-project-id>
```

Run the same command to resume publication. It never invokes the execution runner,
scorers, target setup or cancellation. Execution connections are not resolved.
The publication policy must already be enabled in the frozen Experiment/Plan and
must match the explicitly configured publisher provider and connection ID.

The selection contains exactly `plan_sha256` and `record_refs` (exact
`{resource, sha256}` references inside the private bundle). The Plan is always
included. Select at most 128 records per batch; JSON/Markdown and journal documents
are bounded to 1 MiB. Split a larger archive into explicit batches. Selection
order and duplicate identical references do not change publication identity.
Different immutable Result/Assessment observations can coexist in an archive;
Comparison still validates its own exact selection and frozen scoring contract.
Rescored Assessments require the retained `playground:assessment-source` links,
unchanged execution-visible Case inputs and registered scorer pins. Publishing
them does not substitute them into an old Comparison.

Add a separate local `publisher_connections` map to the execution environment:

```json
{
  "publisher_connections": {
    "reports": {
      "provider": "contractor@1",
      "api_url": "https://contractor.example",
      "token_env": "CONTRACTOR_EVAL_TOKEN"
    }
  }
}
```

The rest of the environment still contains the required `schema_version`,
`connections` and `scorers`/optional `builtin_scorers` metadata described in
[portable experiments](portable-experiments.md). Credentials stay outside bundles
and are read only when resolving the selected publisher. Contractor publication
requires an existing owned evaluation Project. It uses ordinary public Project
artifacts with no new server endpoint, scheduler or global result store.

For offline filesystem publication, use
`{"provider":"local@1","root":"./reports","owner_id":"local-user"}` as the
connection entry. Relative roots resolve against the environment file. Supply
`--initialize-local` once to explicitly create this destination's immutable Project
identity. Filesystem permissions control actual access; the owner marker prevents
accidental reuse by another configured owner and is not an authentication service.
Do not use the private bundle itself as the publication destination.

## Privacy and linkage

Only the public DTO crosses the publication API: safe grouping IDs, timestamps,
source digests, execution/collection status, output digests and sizes, numeric
usage, check status/metrics, comparison counts, quality and conclusion. Opaque
execution IDs are replaced by a reference count because they can contain secret
locators. IDs, role names and metric units are declared public grouping metadata.
Free-text reasons, failures, expected paths/bytes, bindings, requests, extensions,
raw source/output artifacts and credentials are omitted. Markdown renders only
that same DTO, not the more detailed private comparison report.

Each JSON/Markdown artifact has its own content digest and links to
`source_record_sha256`. Namespaces are `eval-manifests`, `eval-results`,
`eval-assessments`, and `eval-comparisons`. Projection names are content-addressed
and create-only. An existing name is usable only after exact bytes and media type
match the retained intent; a mismatch is an explicit conflict.

## Recovery and retention

Before each write, the private journal fsyncs the exact payload, destination
identity and expected revision. Successful writes retain exact revision receipts.
After a lost response, a retry reads the same artifact head and exact revision;
identical content recovers the receipt without another logical write. An uncertain
write can remain pending after provider/storage/size errors. The caller can rerun
the same command; no model resubmission is possible on this path.

The per-experiment index lives in `eval-manifests` and advances with create-only
or strong `If-Match` CAS, only after all selected report revisions resolve and
match their bytes. Its intent pins the observed prior revision. A competing writer
causes a conflict; resume does not silently rebase onto the new head. Explicit
adjudication is required. New explicit batches link the previous index revision;
old revisions remain readable. A different frozen plan cannot replace the same
experiment identity in this destination.

If a known published revision was deleted, resume reports unavailability rather
than recreating it as if the original proof survived. Source Run artifacts are
checked by exact revision and retained content digest, never by Project
`outputs/<slot>`. Missing/changed Run artifacts produce `unavailable`; local
retained outputs produce `available_locally`. Unrecognized providers, connections
or non-artifact evidence produce `not_checked`, not an availability claim.
The index records a timestamped availability snapshot; command output also
reports the current check on resume. A frozen pending/completed index is never
rewritten just to refresh this observation. Publication does not guarantee future
retention or recreate deleted source proof.

## Offline conformance

```sh
cd evals
uv run --extra dev pytest tests/test_publication.py tests/test_contractor_v2.py
```

Tests cover both publishers, hidden sentinels, owner isolation, content/media
conflicts, lost record/index responses, stale CAS, deletion before index commit,
retained exact revisions, missing/changed Run evidence, size/deletion/storage
errors, rescore archival and publication-only CLI resume. Contractor responses
are deterministic public API fixtures, not a live server or model evaluation.
