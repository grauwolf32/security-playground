# Native Contractor Evals

Security Playground supplies visible datasets. Contractor owns native planning,
dispatch, Run/Audit association, collection, assessments and comparison. No
Playground process or callback is needed after import and setup.

The canonical contracts are Contractor's `docs/spec/evals/managed-evals.md`,
`docs/spec/evals/format.md` and `api/openapi/contractor-public-v1.yaml`.
`evals/schemas/contractor-managed-v1.json` is a generated snapshot of the native
DTO closure and the exact shipped executable input/output contracts. It contains
the source OpenAPI digest. Update or check it explicitly:

```sh
uv run --project evals python evals/scripts/sync_contractor_contract.py \
  --contractor-root ../contractor --check
```

Omit `--check` to refresh after reviewing an API/catalog change. Tests read the
checked-in snapshot, never another checkout's live configuration tree.

## Import a source dataset

Create an evaluation Project in Contractor first and retain its `projectId`.
Set `CONTRACTOR_API_URL` and `CONTRACTOR_API_TOKEN` as usual. List the current
server's available exact bindings and checks:

```sh
uv run --project evals playground-eval managed capabilities
```

This follows every catalog page. Then import selected projects for one suite:

```sh
uv run --project evals playground-eval managed import-projects \
  --project-id <evaluation-project-id> --dataset-id source-small \
  --suite openapi-from-workspace --project widget-service --key source-small-import-1
```

Repeat `--project` to combine projects. Source archives use the existing safe,
deterministic packager; corpus-backed sources must be available at their pinned
revisions. Audit suites also import their declared seeded checklist/OpenAPI
inputs. Trace suites expose only entrypoints, keeping expected traces,
descriptions and critical operations private. The import uploads exact
content-addressed input artifacts and stores their immutable revisions, media,
size and SHA-256 in the dataset. Repeating the command with unchanged inputs
and the same key replays the existing dataset receipt.

The importer uses the current executable's published output slots and native
capabilities (`input.artifact@1`, `output.artifact@1`, `workflow.run@1` or
`audit.run@1`). Internal Stage artifacts such as `workspace_diff` are not public
Workflow outputs. Native collection does not pretend that it can collect them
as Workflow output slots. Native Audit datasets request the machine `report`
output, independent of the standalone runner's historical item projection.

The native boundary imports no private truth or external scorer. The default
import has `privateChecks: []`; native artifact/media checks prove structural
properties only. Semantic review requires explicit native private rubrics and
human review, or a separately implemented attributed assessment producer.
XBOW and WebExploitBench require their external live-target oracles and are
rejected by this importer. HTTP cases, including Invoice Lab targets, can be
authored as current `EvalDatasetInput` files with explicitly reachable target
URLs and authorization scope; import them with `managed import --request FILE`.
Playground does not start or keep a target alive during native dispatch.

An import is bounded to 1,000 cases, 1 MiB of metadata, 16 MiB per input and
512 MiB of distinct input bytes. Matrix preparation has Contractor's separate
effective 1,000-member limit. Split larger selections into explicit datasets
and experiments.

## Prepare and start a comparison

The imported dataset is immediately available in Contractor's Eval setup UI.
Choose exact baseline/candidate bindings, checks, comparison pins and budgets
there, then prepare and start through Contractor.

The CLI exposes the same protocol. Copy
[`evals/examples/native-openapi.json`](../evals/examples/native-openapi.json),
replace its dataset revision with the import receipt's exact `revision`, and
review both executable selectors and budgets. The example compares two current
OpenAPI workflows with required-artifact and media-type checks; it does not
measure OpenAPI semantic coverage.

```sh
uv run --project evals playground-eval managed create \
  --project-id <evaluation-project-id> --request native-openapi.json --key comparison-create-1

# prepare.json: {"kind":"prepare"}
uv run --project evals playground-eval managed command \
  --experiment-id <id> --request prepare.json --etag '"1"' --key comparison-prepare-1

uv run --project evals playground-eval managed command-status \
  --experiment-id <id> --command-id <command-id>
uv run --project evals playground-eval managed show --experiment-id <id>
```

A command receipt is acceptance, not completed preparation. Read the command
and experiment until preparation is settled. Review readiness and the exact
`planSha256`; unknown required-equal pins remain blocked. Retain the experiment's
ETag from `show`. Start with an explicit request file:

```json
{"kind":"start","planSha256":"sha256:<exact prepared plan digest>"}
```

```sh
uv run --project evals playground-eval managed command \
  --experiment-id <id> --request start.json --etag '<observed ETag>' --key comparison-start-1
uv run --project evals playground-eval managed members --experiment-id <id>
uv run --project evals playground-eval managed report --experiment-id <id>
```

`members` follows all pages within the same view snapshot. Changed views fail
explicitly. Pause, resume and cancel use the same explicit command protocol and
prepared plan digest. Neither the client nor an HTTP timeout invents an
execution state or cancels server-owned work automatically.

Preserve request files, keys and command ETags for recovery. On response loss or
503, repeat the exact request and key. A revision or validation conflict is
reported; do not overwrite it by fetching a new revision and silently retrying.
No automatic retry creates another dataset revision or experiment.

## Invoice Lab fixture gate

From Contractor, `make test-pentest-fixtures` now selects the sibling
`security-playground/targets/invoice-lab`. Its lock checks the exact subtree and
file digests with a clean fixture checkout. Changes elsewhere in Playground
do not invalidate the target. There is no `contractor-playground` dependency.
See [Invoice Lab](../targets/invoice-lab/README.md) for target/control isolation.

The retained `experiment` commands still own private portable experiments and
their existing external scorers. They do not register a native experiment or
claim Managed Eval membership from Run labels or Project report artifacts.
