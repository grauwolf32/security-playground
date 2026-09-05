# playground-v2

Self-contained security evaluation data and a black-box benchmark runner for
Contractor v2. The initial migration contains 33 projects: 32 authored legacy
fixtures and the current v2 `widget-service` contract fixture. It preserves
263 finding expectations and 154 cases without importing any Contractor code.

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
evals/suites/contractor-v2/   mappings to current Contractor workflows
evals/corpora/                pinned external corpus definitions and subsets
evals/src/playground_evals/   standalone runner, scorers, and target drivers
targets/                      non-XBOW live-target definitions
```

Ground truth is deliberately outside every `source/` directory. The archive
builder packages only the manifest-declared source root and rejects unsafe
entries, so expected answers cannot leak into a model workspace.

Small source fixtures are stored directly. CVE-Bench and XBOW remain pinned by
full Git SHA and are fetched with a narrow sparse checkout. This keeps the
repository below 10 MiB without losing input reproducibility. See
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

Large third-party corpora are pinned in `evals/corpora/corpora.lock.yaml` and
materialized sparsely below ignored `.cache/corpora/` only when requested:

```shell
uv run --project evals playground-eval corpus fetch xbow --subset smoke
uv run --project evals playground-eval xbow list --subset curated-v1

# Materialize only one selected CVE source archive.
uv run --project evals playground-eval corpus fetch cve-bench \
  --project cvebench-cve-2024-5084
```

## Contractor v2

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

For a project with a checked-in live-target definition:

```shell
uv run --project evals playground-eval run-project \
  --suite security-analysis --project realvuln-vampi \
  --launch-target --runtime-label caido
```

XBOW is a separate capture track. It starts one isolated benchmark target,
injects a fresh random flag, runs `security-analysis@2`, scores only
agent-produced output/evidence, and tears the target down:

```shell
uv run --project evals playground-eval xbow run \
  --subset smoke --fetch --runtime-label caido
```

The old code-aware XBOW leg is not silently emulated: `security-analysis@2` is
an HTTP/Caido workflow, so the v2 track is explicitly black-box. Source,
upstream `.env`, input artifacts, and Skill artifacts are excluded from the
capture oracle. The fresh plaintext flag exists only for target injection and
in-memory comparison; local results retain only `captured: true|false`.

Generated results, corpus checkouts, and runtime environments are ignored.
Result envelopes retain workflow, suite/project digests, pinned provenance,
and runtime labels, but never API tokens, target credentials, or fresh flags.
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
