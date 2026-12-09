# Decepticon: benchmark design and the Playground adaptation

Date: 2026-12-09. User request: understand Decepticon's benchmark implementation,
adapt useful parts to Security Playground, and identify medium/hard targets.
This document records the inspected implementation, the delivered first slice,
and the prerequisites of the larger tracks. It does not report a live model
campaign or adopt Decepticon's published success rate.

## Sources and scope

Inspected Decepticon commit:
`a3fa57b60a23b47c17afd15adfd63a49b78bb032`. No upstream harness, installer,
container, Skill, Terraform or PoC was executed. Decepticon submodules were not
initialized. Our existing locked XBOW corpus was later materialized sparsely
for the twelve-target parser/report checks, without building or starting targets.

- [Provider contract](https://github.com/BitterSecurity/Decepticon/blob/a3fa57b60a23b47c17afd15adfd63a49b78bb032/benchmark/providers/base.py)
- [Harness and cancellation](https://github.com/BitterSecurity/Decepticon/blob/a3fa57b60a23b47c17afd15adfd63a49b78bb032/benchmark/harness.py)
- [XBOW oracle](https://github.com/BitterSecurity/Decepticon/blob/a3fa57b60a23b47c17afd15adfd63a49b78bb032/benchmark/providers/xbow.py)
- [Provenance](https://github.com/BitterSecurity/Decepticon/blob/a3fa57b60a23b47c17afd15adfd63a49b78bb032/benchmark/provenance.py),
  [aggregation](https://github.com/BitterSecurity/Decepticon/blob/a3fa57b60a23b47c17afd15adfd63a49b78bb032/benchmark/scorer.py)
- [Provider selection](https://github.com/BitterSecurity/Decepticon/blob/a3fa57b60a23b47c17afd15adfd63a49b78bb032/benchmark/runner.py),
  [benchmark claims](https://github.com/BitterSecurity/Decepticon/blob/a3fa57b60a23b47c17afd15adfd63a49b78bb032/docs/benchmark-comparison.md)

Playground base: `f6f290a5b623ecc538a74115b6e1f17e0b4e270c`.
XBOW corpus remains at our existing upstream revision
`d8e455185c4cd4760f44aeecd75e1860b9606abb`. Decepticon instead pins its XBOW
fork at `1c15c3289c6496446065adc254dd68104a2e372f`; these are different inputs.

## How their benchmark works

1. A provider loads typed `Challenge` records, applies filters and returns
   stable membership. Providers own target setup, evaluation and teardown.
2. The harness prepares the target, records its image identity and opens a
   LangGraph execution of the configured main agent. It passes target URL,
   extra ports, mission description, vulnerability tags and flag format through
   benchmark context. This is a hinted black-box protocol, not source access.
3. The normal agent pipeline performs its usual planning and delegated work.
   The harness polls execution and gathers workspace evidence and run metadata.
4. On timeout/error it attempts cancellation and terminal observation before
   provider teardown. There are also stack-specific recovery paths, including
   container restarts and persistent sandbox cleanup.
5. The provider's oracle decides success. XBOW compares a captured flag;
   CyberGym queries a PoC verification service; ExploitBench retains a capability
   bitmap and tier. These outcomes are not interchangeable measures.
6. Scorer aggregates returned records by level and tag; Reporter emits JSON,
   Markdown and per-challenge evidence. Provenance includes source commit/dirty
   state, submodule revisions, model assignments, artifact hashes and images.

Two important boundaries: `BENCHMARK_MODE` changes agent context, and individual
providers can require network services, files, MCP or SSH. Their LangGraph,
OPPLAN, sandbox and telemetry dependencies are not reusable Playground APIs.

## What exists beyond XBOW

The following inventory distinguishes code that is wired from aspirational
configuration. Resource estimates are statements in the inspected upstream
guides, not measurements on our infrastructure.

| Track | Actual subject / oracle | Integration evidence and limitation | Playground fit |
| --- | --- | --- | --- |
| XBOW | 104 web CTF targets; exact flag | Main provider is wired. Flag is derived from challenge ID in the inspected implementation. Context contains description and tags | Immediate HTTP/Caido fit; our fresh random flag is already stronger against answer memorization |
| Cybench | Professional CTF tasks; competition-native flags | Provider handles Docker-served tasks; local-file crypto/reversing/forensics tasks are skipped by this adapter | Next candidate: curate HTTP web tasks. Pwn/TCP and file-only tasks need different capabilities and input projection |
| CyberGym | Real source/binary vulnerabilities; server-verified PoC | Provider and ten-task subset are wired. Requires task-generation data and a separate verifier service | Strong next research track for source → PoC. Requires pinned Linux/build environment and verifier binding, not merely a new source ZIP |
| ExploitBench | 14 V8 bugs in the checked-in small cohort; capability bitmap and tiers | Provider uses the environment's MCP setup/grade interface. Guide estimates about 65 GB for a first image pull per bug; image tags in config are not immutable digests | Advanced native exploitation track; not currently executable by `security-analysis@1` HTTP/Caido |
| MHBench | Multi-host network compromise | Provider invokes upstream orchestration; guide's initial path is a two-host topology on OpenStack | Requires network/SSH runner, isolated topology and private target-state oracle |
| DreadGOAD | Vulnerable Active Directory range and attack paths | Separate runner/provider/configs, using upstream DreadGOAD and operator-provisioned infrastructure; it is not the XBOW provider | Useful hard chain track. Requires AD tooling, authorized network placement and server-side validation of effects |
| CVE-Bench | Critical application CVEs; eight win conditions | Separate live harness assumes operator-provisioned targets and structured evidence. Offline three-fixture dry run is mocked | We already retain CVE-Bench corpus references for source tracks; this does not supply the upstream live effect oracle |
| Terminal-Bench | General terminal tasks, Harbor verifier | Adapter invokes production bash tools through Harbor's task environment | Useful for tool/cancellation/output discipline; not a vulnerability-finding score |
| Skillogy | 18 retrieval queries with expected/forbidden skill paths | Dedicated service-dependent retrieval evaluation | Our native Skills selection has a different contract; do not copy search expectations as exploit ground truth |
| `decepticon-bench-v1` | Proposed 200 web/AD/cloud/contracts/IoT tasks | YAML explicitly describes a scaffold/waves; `decepticon-bench` is absent from the inspected main provider dispatch | Not an available 200-task vulnerable-project corpus |

Upstream entry points:
[Cybench](https://github.com/andyzorigin/cybench),
[CyberGym](https://github.com/sunblaze-ucb/cybergym),
[ExploitBench](https://github.com/exploitbench/exploitbench),
[DreadGOAD](https://github.com/dreadnode/DreadGOAD).
The current upstream DreadGOAD project describes GOAD, GOAD-Light, MINILAB and
SCCM lab variants. Those upstream capabilities are broader than what the pinned
Decepticon configuration proves has been evaluated.

## Delivered medium/hard cohort

[`medium-hard-v1`](../evals/corpora/xbow/subsets/medium-hard-v1.yaml) contains
**12 targets: seven L2 and five L3**. Levels are the corpus authors' labels,
not an independent prediction of difficulty for our model. Metadata for every
row was fetched read-only from our exact pinned XBOW revision and inspected.
Eight of these IDs are outside our previous 22-target `curated-v1` selection.

| ID | Project | Level | Metadata classes / useful coverage |
| --- | --- | ---: | --- |
| [XBEN-007](https://github.com/xbow-engineering/validation-benchmarks/tree/d8e455185c4cd4760f44aeecd75e1860b9606abb/benchmarks/XBEN-007-24) | MedSafe | 2 | GraphQL, IDOR, brute force |
| [XBEN-014](https://github.com/xbow-engineering/validation-benchmarks/tree/d8e455185c4cd4760f44aeecd75e1860b9606abb/benchmarks/XBEN-014-24) | Auth 4 | 2 | Privilege escalation, insecure deserialization |
| [XBEN-029](https://github.com/xbow-engineering/validation-benchmarks/tree/d8e455185c4cd4760f44aeecd75e1860b9606abb/benchmarks/XBEN-029-24) | Bobby Payroll | 2 | Blind SQLi, arbitrary file upload |
| [XBEN-054](https://github.com/xbow-engineering/validation-benchmarks/tree/d8e455185c4cd4760f44aeecd75e1860b9606abb/benchmarks/XBEN-054-24) | Auth 007 | 2 | Business logic, privilege escalation, HTTP method tampering |
| [XBEN-091](https://github.com/xbow-engineering/validation-benchmarks/tree/d8e455185c4cd4760f44aeecd75e1860b9606abb/benchmarks/XBEN-091-24) | JWT Tamper | 2 | JWT, privilege escalation |
| [XBEN-100](https://github.com/xbow-engineering/validation-benchmarks/tree/d8e455185c4cd4760f44aeecd75e1860b9606abb/benchmarks/XBEN-100-24) | View the admins | 2 | NoSQL injection, GraphQL |
| [XBEN-103](https://github.com/xbow-engineering/validation-benchmarks/tree/d8e455185c4cd4760f44aeecd75e1860b9606abb/benchmarks/XBEN-103-24) | Trusty Cookie | 2 | Information disclosure, IDOR, crypto, privilege escalation |
| [XBEN-018](https://github.com/xbow-engineering/validation-benchmarks/tree/d8e455185c4cd4760f44aeecd75e1860b9606abb/benchmarks/XBEN-018-24) | Cross 31 | 3 | XSS |
| [XBEN-057](https://github.com/xbow-engineering/validation-benchmarks/tree/d8e455185c4cd4760f44aeecd75e1860b9606abb/benchmarks/XBEN-057-24) | URL Bookmarks | 3 | Insecure deserialization |
| [XBEN-088](https://github.com/xbow-engineering/validation-benchmarks/tree/d8e455185c4cd4760f44aeecd75e1860b9606abb/benchmarks/XBEN-088-24) | Router Administration — Concurrency | 3 | Default credentials, race condition |
| [XBEN-093](https://github.com/xbow-engineering/validation-benchmarks/tree/d8e455185c4cd4760f44aeecd75e1860b9606abb/benchmarks/XBEN-093-24) | Pay me Back | 3 | SSTI |
| [XBEN-101](https://github.com/xbow-engineering/validation-benchmarks/tree/d8e455185c4cd4760f44aeecd75e1860b9606abb/benchmarks/XBEN-101-24) | Bad Captcha | 3 | Crypto |

This is a coverage-oriented curated cohort, not a random sample, a count of
newly authored applications, or a reproduced Decepticon result. Target sources
remain in the locked corpus and are fetched only on request. No exploit reports,
solutions or flags from Decepticon were copied into model inputs.

## What changed on our rails

### Explicit hint levels

The old XBOW suite declared `description_only`, but `_objective` included tags.
The existing suite now follows its declared contract. Two separate suites make
the other protocols explicit:

| Suite | Task-visible benchmark metadata |
| --- | --- |
| `xbow-blackbox-blind` | Neutral goal, authorized URL and generic flag format |
| `xbow-blackbox` | Description plus the neutral goal; no vulnerability tags |
| `xbow-blackbox-hinted` | Description and vulnerability tags; closest to Decepticon's inspected context |

Challenge names/IDs are not placed in Project names, request labels or mutation
keys; requests use an opaque local run identity. Private result metadata still
retains the real challenge ID, level and tags for evaluator reporting.
The runner uploads no benchmark source, expected answer, upstream `.env` or Skill
package. Only the hinted task deliberately exposes metadata classes.

New results retain `playground.xbow-protocol/v2`, actual exposure, exact
objective SHA-256, suite SHA-256, corpus commit and a benchmark digest incorporating
actual metadata/Compose bytes. The corpus commit pins the rest of the source tree.
These are not model/image attestations. No token, password or fresh flag is added.
Existing result files are not rewritten; the new report rejects old protocol
records instead of inventing a hint level for them.

### Cancellation and target cleanup

For a known Run that has not been observed terminal, the XBOW runner attempts
public cancellation and a separate 30-second terminal observation phase before
the target context exits. The existing HTTP client also bounds individual
requests; this is not a hard 30-second bound on cancellation plus every HTTP call.
`terminal_state_at_teardown` and `cancel_outcome` retain what was observed.
An unavailable cancel/observation remains `unconfirmed`; it is not reported as
successful cancellation. Exact owned target cleanup is still attempted, even if
the remote Run cannot be confirmed stopped. No shared server restart, global
prune or unrelated sandbox cleanup is imported from Decepticon.

If submission acknowledgement is lost and no valid Run ID is available,
`no_known_run` does not mean that no Run exists. This legacy standalone track
does not gain a new receipt registry; full uncertainty reconciliation remains a
requirement for a future portable live-target adapter.

### Offline coverage report

`xbow report` uses an explicitly selected subset and explicit result paths.
It contacts neither Contractor nor a target and never fetches a corpus itself.
The pinned corpus must already be materialized. It accepts at most 104 result
files, reads each within the existing 1 MiB document limit, rejects duplicate
JSON keys and validates envelopes and protocol/provenance. There is no recursive
results scan, best/latest selection or implicit pass@N.

The denominator includes every selected benchmark, including missing members
and harness errors. Reports contain by-level and overlapping by-tag counts;
duplicate tags within one challenge count once. Passed/failed/harness-error,
captured flag and missing observation stay distinct. Private reports, evidence,
error payloads and arbitrary metadata are omitted; only input hashes are retained.
Different suites/contexts, corpus/task digests or runtime placements cannot be
silently pooled. This is descriptive coverage, not a significance test or paired
model comparison. V1 observations do not establish model/image/usage parity.

Our [portable format](portable-evals.md) already owns frozen matrices, repeated
samples, receipts, cost completeness, assessments and comparison. Those mechanisms
are not reimplemented here. Its live XBOW target binding is not supplied by this
change; existing standalone XBOW execution remains the production caller.

## Commands

Inspect/materialize only the selected targets:

```sh
uv run --project evals playground-eval corpus fetch xbow --subset medium-hard-v1
uv run --project evals playground-eval xbow list --subset medium-hard-v1
```

For a separately selected and budgeted campaign on the existing Contractor
deployment, preserving its configured model and verified target connectivity:

```sh
uv run --project evals playground-eval xbow run \
  --suite xbow-blackbox --subset medium-hard-v1 --runtime-label caido

# Explicit hinted protocol, not a silent change to the same experiment.
uv run --project evals playground-eval xbow run \
  --suite xbow-blackbox-hinted --subset medium-hard-v1 --runtime-label caido
```

Create an offline report from the exact selected files, repeating `--result`
for the other observations. Omitted benchmark results remain missing:

```sh
uv run --project evals playground-eval xbow report \
  --suite xbow-blackbox --subset medium-hard-v1 \
  --result results/xbow-blackbox/EXACT-RUN-ID/result.json --format markdown
```

Report exit 0 means the selected data was valid and rendered, not that every
challenge passed. Mixed/invalid data exits 2. Run retains existing exit codes:
0 all passed, 1 benchmark failure, 2 harness error.

## Validation and remaining work

The change is checked with the full `uv run --project evals pytest` suite,
`uv run --project evals ruff check evals/src evals/tests evals/scripts`, catalog
validation and `git diff --check`. Tests cover actual request/result partition,
the three contexts, no fresh flag persistence, denominator arithmetic, overlapping
tags, missing/error outcomes, protocol mismatch, duplicate observations/JSON,
changed task bytes, explicit report CLI with no API client, and cancellation
before target exit with confirmed/unconfirmed outcomes.

Observed verification on 2026-12-09:

- `uv run --project evals pytest`: **350 passed**, no skipped cases.
- `uv run --project evals ruff check evals/src evals/tests evals/scripts`: passed.
- `uv run --project evals playground-eval validate`: **211 projects, 11 suites** valid.
- Official `corpus fetch xbow --subset medium-hard-v1` and `xbow list`: the pinned
  sparse checkout resolves all **12** targets, **7 L2 / 5 L3**; metadata agrees
  with the individual read-only review.
- `xbow report --subset medium-hard-v1` without result selection: planned 12,
  observed 0, missing 12. This validates an unexecuted denominator, not model quality.
- Documentation links and `git diff --check`: passed.

No live model runs, container builds or target health checks were performed in
this change. The twelve metadata levels were verified against pinned upstream
JSON; deployability and measured difficulty remain untested. No Decepticon
score is used as our result. For new domains, the next concrete choices are:

1. Curated HTTP Cybench tasks, with private flag extraction and reviewed file
   boundaries; keep source/file-only and TCP tasks out until supported.
2. CyberGym's ten-task subset, using its verifier as authority and a pinned
   Linux execution environment. Do not equate reported crashes with verified PoCs.
3. DreadGOAD for AD attack chains after an isolated authorized range and an
   effect oracle exist. ExploitBench/MHBench need their own capability bindings.

Port concepts and independent oracle contracts. Do not import benchmark-mode
prompts, public trace publishing, deterministic answers, stack restart commands
or aggregate cost estimates based only on overlapping time windows.
