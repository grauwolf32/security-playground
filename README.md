# Security Playground

Self-contained security evaluation data and benchmark runners for Contractor
v2. The catalog contains 33 migrated/base projects, the VulnBank research project,
and 178 normalized VulnGym advisory projects. It preserves the original 263
finding expectations and 154 cases, adds 393 human-verified VulnGym traces,
and records the five public WebExploitBench targets with 28 vulnerability
objectives without importing any Contractor code. Its 115 public-release
metadata/report/exploit/verifier oracle files are retained evaluator-side with
content digests.

The reviewed Cybench web track adds four intermediate/advanced targets and
retains all 21 upstream subtask answers and final flags as private evaluator
ground truth. Its executable binding is explicitly black-box HTTP.

The repository owns benchmark projects, ground truth, cases, target lifecycle,
scorers, result envelopes, and adapters to systems under test. Contractor is
treated as an external service and is accessed only through its public HTTP
API. No Python or Go package from Contractor is imported.

## Layout

```text
projects/<id>/source/          local source presented to the system under test
projects/<id>/project.yaml    metadata and references
projects/<id>/ground-truth/   hidden evaluator-only truth
projects/<id>/cases/          declarative evaluation cases
projects/<id>/inputs/         explicit seeded inputs, when a track needs them
evals/suites/contractor-v2/   mappings to Contractor workflows and Audit profiles
evals/corpora/                pinned external corpus definitions and subsets
evals/src/playground_evals/   standalone runner, scorers, and target drivers
targets/                      non-XBOW live-target definitions
targets/invoice-lab/          paired vulnerable/fixed HTTP target and private oracles
targets/vulnbank/             isolated Flask/PostgreSQL banking research target
```

Ground truth is deliberately outside every `source/` directory. The archive
builder packages only the manifest-declared source root and rejects unsafe
entries, so expected answers cannot leak into a model workspace.

Small source fixtures are stored directly. CVE-Bench, XBOW, VulnGym,
WebExploitBench, and the compatible CAGE harness remain pinned by full Git SHA.
VulnGym source is resolved from each advisory's exact repository revision and
projected to its reviewed trace files, keeping it within Contractor v2's 16 MiB
source-artifact limit. See
[`projects/README.md`](projects/README.md) for the data model and
[`docs/architecture.md`](docs/architecture.md) for the trust boundaries.

## Bootstrap

```shell
uv sync --project evals --extra dev
uv run --project evals playground-eval validate
uv run --project evals playground-eval list projects
uv run --project evals pytest
uv run --project evals ruff check evals/src evals/tests evals/scripts
```

The default pytest suite includes Invoice Lab's standalone HTTP and oracle tests.
See [`targets/invoice-lab/README.md`](targets/invoice-lab/README.md) to run its
ten paired vulnerability scenarios directly, without the evaluation runner.

[VulnBank](targets/vulnbank/README.md) adds an exact upstream source snapshot
and an ordinary Compose target for banking/API research. Its source includes
intentional vulnerability hints; no independent ground truth or live-LLM
evaluation is claimed. The import excludes upstream answer documents, tests,
and the bundled OpenAPI document from model-visible source archives.

Large third-party corpora are pinned in `evals/corpora/corpora.lock.yaml` and
materialized sparsely below ignored `.cache/corpora/` only when requested:

```shell
uv run --project evals playground-eval corpus fetch xbow --subset smoke
uv run --project evals playground-eval xbow list --subset curated-v1

# Materialize only one selected CVE source archive.
uv run --project evals playground-eval corpus fetch cve-bench \
  --project cvebench-cve-2024-5084

# Fetch VulnGym metadata and one exact vulnerable source projection.
uv run --project evals playground-eval corpus fetch vulngym \
  --project vulngym-ghsa-jm6w-m3j8-898g
```

## Managed Evals in Contractor

The primary integration imports visible datasets into an evaluation Project;
Contractor then owns comparison setup, preparation, execution and assessment.

```shell
uv run --project evals playground-eval managed capabilities
uv run --project evals playground-eval managed import-projects \
  --project-id <evaluation-project-id> --dataset-id source-small \
  --suite openapi-from-workspace --project widget-service --key source-small-import-1
```

Select the dataset revision in Contractor's Eval UI, or use the explicit
`managed create`, `command`, `show`, `members` and `report` commands. See
[`docs/managed-evals.md`](docs/managed-evals.md) for the current API contract,
exact revision/key recovery, comparison example and scoring boundaries.
The imported source suites use the current published executable contracts;
private benchmark truth stays evaluator-side.

## Standalone Contractor tracks

Set `CONTRACTOR_API_URL` and `CONTRACTOR_API_TOKEN`, then run a project suite:

```shell
uv run --project evals playground-eval run-project \
  --suite openapi-from-workspace --project vulnyapi
```

The adapter creates an `evaluation` Project, uploads a deterministic source
ZIP to ProjectScope, launches the pinned current workflow, downloads declared
outputs through public `/v1` routes, and scores them locally. OpenAPI and
LikeC4 suites also inspect their v2 discovery artifacts and run independent
`vacuum`/`likec4` validation.

Audit suites use an ordinary `project` Project, because Contractor Audits do
not accept evaluation Projects. They upload exact source/checklist/OpenAPI
revisions, start the exact profile version, wait for the whole Audit, and score
its item and coverage projections against hidden evaluator truth:

```shell
uv run --project evals playground-eval run-audit \
  --suite audit-checklist-smoke --project widget-service

uv run --project evals playground-eval run-audit \
  --suite audit-openapi-smoke --project widget-service
```

These suites target the implemented `source-checklist@3` and
`openapi-operation-trace@1` profiles. The runner uses the public Audit API,
follows its CAS and idempotency requirements, consumes every item and coverage
page, and scores global baseline gaps together with row coverage. See
[`docs/audit-evals.md`](docs/audit-evals.md).

For a project with a checked-in live-target definition:

```shell
uv run --project evals playground-eval run-project \
  --suite security-analysis --project realvuln-vampi \
  --launch-target --runtime-label caido
```

XBOW is a separate capture track. It starts one isolated benchmark target,
injects a fresh random flag, runs `security-analysis@1`, scores only
agent-produced output/evidence, and tears the target down:

```shell
uv run --project evals playground-eval xbow run \
  --subset smoke --fetch --runtime-label caido
```

The reviewed `medium-hard-v1` subset selects twelve targets (seven L2, five L3)
covering authorization, GraphQL, deserialization, blind SQLi/upload, race
conditions, SSTI, crypto and XSS. `xbow-blackbox` now follows its declared
description-only protocol. Use `--suite xbow-blackbox-blind` for a neutral task
or `--suite xbow-blackbox-hinted` to deliberately expose description and tags.
New results pin the prompt/protocol and reject silent pooling with historical
mislabeled observations. `xbow report --subset ... --result <exact-file>` provides
offline by-level/by-tag coverage with missing members in the denominator.
See [Decepticon adaptation and target inventory](docs/decepticon-benchmark-adaptation.md)
for the reviewed targets, implementation boundaries and commands.

Cybench targets use the same public-API capture runner and isolated Compose
lifecycle as XBOW, with the original exact-flag oracle and no source, metadata,
answers or solutions uploaded to the agent:

```shell
uv run --project evals playground-eval cybench list
uv run --project evals playground-eval corpus fetch cybench --subset medium-hard-v1
uv run --project evals playground-eval cybench run \
  --subset smoke-v1 --runtime-label caido
```

The complete cohort is MOTP, LockTalk, Chunky and Frog-WAF. See
[`docs/cybench-web.md`](docs/cybench-web.md) for private ground truth, explicit
protocol differences, target verification, offline scoring and failure outcomes.

VulnGym projects use the current `taint-trace-from-workspace@1` workflow and a
benchmark-specific trace evidence scorer:

```shell
uv run --project evals playground-eval vulngym list --subset smoke-v1
uv run --project evals playground-eval run-project \
  --suite vulngym-taint-trace \
  --project vulngym-ghsa-jm6w-m3j8-898g \
  --case entry-00319
```

WebExploitBench runs through the pinned CAGE serve protocol so its live
`verify.py` checks and configured LLM judge remain authoritative. With a CAGE
server exposing the benchmark target to Contractor:

```shell
uv run --project evals playground-eval webexploit prepare \
  --public-host cage-host.example

export CAGE_SERVE_URL=http://cage-host:8000
export CAGE_SERVE_TOKEN=...
uv run --project evals playground-eval webexploit list --subset open-v1
uv run --project evals playground-eval webexploit run \
  --subset smoke-v1 --runtime-label caido
```

The adapter feeds CAGE's exact task prompt to `security-analysis@1`, converts
the final Markdown report into the official `final_answer` envelope, submits it
while the target is live, and preserves the upstream score. Setup details and
the gated 15-target track are in [`docs/p0-benchmarks.md`](docs/p0-benchmarks.md).

The old code-aware XBOW leg is not silently emulated: `security-analysis@1` is
an HTTP/Caido workflow, so the v2 track is explicitly black-box. Source,
upstream `.env`, input artifacts, and Skill artifacts are excluded from the
capture oracle. The fresh plaintext flag exists only for target injection and
in-memory comparison; local results retain only `captured: true|false`.

Generated results, corpus checkouts, and runtime environments are ignored.
Result envelopes retain workflow or Audit identity, suite/project/truth
digests, pinned provenance, and runtime labels, but never API tokens, target
credentials, or fresh flags.
Credential-looking values inside intentionally vulnerable source fixtures are
benchmark data, not live credentials.

## Migration audit

The one-shot migration is reproducible while the sibling repositories are
available:

```shell
uv run --project evals python evals/scripts/migrate_legacy.py
```

It refuses to overwrite an existing project unless `--force` is explicit,
records source/fixture revisions in every manifest, copies only reviewed source
trees, and converts CVE projects to exact corpus archive references. Runtime
execution never calls the migration script.
