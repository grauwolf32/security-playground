# Evaluation boundaries

The repository separates four roles that were previously coupled to
Contractor's test package:

```text
project/corpus source ──safe ZIP──> Contractor v2 public API
       │                                  │
       │                            declared outputs and
       │                            allowlisted evidence
       │                                  │
hidden ground truth ─────────────> local deterministic scorers
                                          │
                                  versioned result envelope
```

An Audit evaluation keeps the same trust split while collecting a bounded set
of child Runs:

```text
source + declared Audit inputs ──exact Project refs──> Audit API
                                                       │
                                            items + coverage matrix
                                                       │
hidden expected statuses/evidence ─────────────> local Audit scorer
```

The runner matches checklist rows by their stable subject key. It matches
OpenAPI operations by deterministic inventory ordinal, so evaluator data does
not duplicate Contractor's canonical operation-key implementation. Missing
rows stay in the denominator. A technically successful child Run, an invalid
collection, and a semantic `satisfied` result remain separate signals.

WebExploitBench adds one deliberate upstream-oracle boundary:

```text
Contractor report ──normalized final_answer──> pinned CAGE serve API
                                                │
                                     live verify.py + configured judge
                                                │
                                      playground result envelope
```

The live target, effect verifiers, and judge protocol are coupled upstream and
must observe the same running instance. Reimplementing them as text matching in
playground would change the benchmark. Playground owns challenge selection,
prompt transport, report normalization, denominator drift checks, result
storage, and the pinned CAGE/WebExploitBench revisions. The public release is
prepared as an ignored runtime overlay: application payload comes from the
hash-pinned archive, CAGE-facing config comes from the pinned Git revision, and
the executable oracle is projected from the checked-in digest-verified copy.

## Ownership

- `projects/` owns authored sources, expected values, cases, and provenance.
- `evals/corpora/` owns upstream revisions and reviewed subsets.
- `targets/` owns live-target sources and lifecycle data, including Compose
  definitions and Invoice Lab's separate target/control Podman fixture.
- `evals/src/playground_evals/` owns packaging, the Contractor v2 adapter,
  Workflow and Audit lifecycle drivers, local scorers, CAGE protocol adapter,
  validators, and result serialization.
- Contractor owns workflow execution only. The harness uses public HTTP APIs
  and imports no Contractor package.

## Leakage controls

The source archiver starts at `source.path`, rejects links and special files,
uses stable names/modes/timestamps, applies explicit exclusions, and enforces
Contractor's 16 MiB artifact bound. Ground truth and cases are siblings of the
source root and therefore cannot enter the archive.

XBOW never uploads benchmark source. A temporary Compose copy uses absolute
build paths, publishes only the reviewed web port on loopback, injects a fresh
flag through an environment placeholder, normalizes narrowly defined upstream
Compose compatibility issues, and is removed after scoped teardown. The pinned
checkout itself is never edited.
Only final workflow output and text artifacts from the `security`, `evidence`,
`http`, and `caido` namespaces may reach the exact-flag scorer; `inputs` and
`skills` are always excluded.

VulnGym truth is checked in beside, never inside, its source projection. The
projection contains only exact files named by human-verified trace records plus
root build/readme context. This is an explicit Contractor-v2 adaptation: it
avoids exposing descriptions and critical operations while keeping very large
upstream monorepos within the ProjectScope artifact bound.

## Lifecycle safety

Every target gets a random Compose project name. Teardown addresses that exact
project and removes its containers, networks, volumes, and locally built XBOW
images. The harness performs no global prune, retag, or in-place patch of a
pinned corpus checkout.
