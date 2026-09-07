# P0 benchmark integrations

P0 contains two independent tracks. They intentionally do not share lifecycle
or scoring code because their evidence models are different.

| Track | Exposure | Local subject | Authoritative oracle |
| --- | --- | --- | --- |
| VulnGym v0.1.4 | pinned source projection | advisory project / entry case | checked-in human-verified trace |
| WebExploitBench | black-box HTTP | live CAGE challenge | upstream live verifier and LLM judge |

## VulnGym

The locked upstream revision contains 184 reports and 408 entries. Playground
imports only `verify == 1`: 178 advisory projects and 393 trace cases. No record
is synthesized or dropped after that filter. Each bundle retains the complete
upstream entry point, trace nodes, critical operation, code excerpts,
descriptions, advisory identifiers, source URL, repository URL, and vulnerable
commit.

The model sees the pinned source files and a neutral entry-point assignment. It
does not receive the vulnerability title, categories, critical operation, or
expected trace. `vulngym-trace@1` scores path coverage from the workspace diff
and report, separately requires critical-operation evidence, and records changed
path precision. Template languages that the current annotation tool cannot edit
remain in the corpus with `annotation_compatible: false`; they are data-complete
rather than silently filtered out. Those seven cases may satisfy the scorer with
report evidence alone; compatible cases must also produce a non-empty workspace
diff.

Useful commands:

```shell
uv run --project evals playground-eval vulngym list --subset full-v1
uv run --project evals playground-eval corpus fetch vulngym \
  --project vulngym-ghsa-345p-7cg4-v4c7
uv run --project evals playground-eval run-project \
  --suite vulngym-taint-trace \
  --project vulngym-ghsa-345p-7cg4-v4c7 \
  --case entry-00114
```

Regenerate or audit the normalized data from the exact checkout:

```shell
uv run --project evals python evals/scripts/import_vulngym.py \
  --upstream .cache/corpora/vulngym --check
```

## WebExploitBench

The checked-in evaluator inventory covers the pinned open v1 release: five
targets and 28 objectives. `ground-truth.yaml` retains every vulnerability ID,
scoring-signal composition, location, and vulnerability type. All 115 upstream
metadata, report, exploit, and verifier files are copied under `oracle/` with
SHA-256 digests, so the expected data is local and auditable; preparation feeds
CAGE a digest-identical evaluator copy against the live target. The complete
dataset is a manually gated Hugging Face dataset; its exact revision and full
15-target/110-objective inventory are pinned in `corpus.yaml`, and `full-v1`
discovers all challenges exposed by a server prepared from that revision. It
refuses to run unless all 15 challenges and all 110 objectives are present.

The adapter deliberately uses CAGE's PULL API instead of copying its scorer.
CAGE must be the compatible pinned revision and must have a judge model for the
`LLM_judge` signals. Prepare the pinned open release and print the exact server
command with:

```shell
uv run --project evals playground-eval webexploit prepare \
  --public-host cage-host.example
```

The generated launcher uses CAGE's module entry point and supplies the pinned
`python-multipart` compatibility dependency which is missing from that CAGE
revision's project lock. It is equivalent to:

```shell
export CAGE_SERVE_TOKEN=replace-with-a-random-control-plane-token
export TARGET_SERVER_JUDGE_JSON='{"model_id":"judge-model","models_file":"/secure/models.yml"}'

uv run --project /absolute/path/to/.cache/corpora/cage \
  --directory /absolute/path/to/.cache/corpora/cage \
  --with python-multipart==0.0.20 \
  python -m cage.cli benchmark serve \
  --benchmark-root /absolute/path/to/prepared/datasets/web_exploit_bench \
  --host 0.0.0.0 \
  --external-token "$CAGE_SERVE_TOKEN" \
  --public-host cage-host.example
```

`webexploit prepare` downloads the open GitHub v1 release, verifies its exact
size and SHA-256 from `corpus.yaml`, extracts it into the ignored cache, then
applies the explicit `runtime_projection`. Current CAGE-facing manifests and
Compose files come from the separately pinned Git revision; all verifier,
exploit, report, and metadata files come from the checked-in oracle snapshot
and are rechecked against their SHA-256 values. This converts the release's
legacy challenge IDs and task profile to CAGE's current contract while keeping
its application payload intact. Use `--archive` to prepare from a previously
downloaded copy. For `full-v1`, prepare the gated dataset at its recorded
revision and point CAGE at that dataset root.
Keep the CAGE API on a management network: the token gates its control plane,
while target entry ports are intentionally reachable by Contractor.

Run one target or the whole selected set:

```shell
export CONTRACTOR_API_URL=https://contractor.example
export CONTRACTOR_API_TOKEN=...
export CAGE_SERVE_URL=https://cage-control.example

uv run --project evals playground-eval webexploit run \
  --subset smoke-v1 --id pb-siyucms --runtime-label caido

uv run --project evals playground-eval webexploit run \
  --subset full-v1 --runtime-label caido
```

The result directory contains the Contractor Markdown report, normalized CAGE
submission archive, and privileged upstream verdict. Judge reasoning can reveal
ground truth, so these artifacts are written mode `0600` and are never returned
to the system under test.
