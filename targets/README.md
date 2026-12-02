# Live targets

These definitions are evaluator infrastructure, not model inputs. Lifecycle files
are kept outside `projects/*/source`, and a runner must scope teardown to the
exact generated Compose project name. No target definition is bundled into a
workspace source archive.

XBOW targets are intentionally not duplicated here: their pinned upstream
Compose definitions are materialized by the XBOW corpus adapter.

## Invoice Lab

[`invoice-lab/`](invoice-lab/README.md) is a self-contained Python HTTP target
with vulnerable and fixed variants, ten vulnerability scenarios, standalone
tests, and a private Podman fixture with independent state oracles. Its
`Containerfile` and `.containerignore` keep the private harness out of the target
image. Run its commands from `targets/invoice-lab`; it is not a Compose target
or a catalog project selected by `playground-eval run-project`.

## VulnBank

[`vulnbank/`](vulnbank/README.md) connects the vendored `vulnbank` catalog project
to the ordinary Compose lifecycle. It exposes only an ephemeral loopback HTTP
port and keeps PostgreSQL in a private, disposable volume. The upstream source
and MIT license are preserved with per-file digests; Playground packaging and
the dependency lock live outside that snapshot. AI support uses mock mode.
