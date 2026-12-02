# VulnBank research target

The `vulnbank` catalog project imports [Commando-X/vuln-bank](https://github.com/Commando-X/vuln-bank)
at commit `125e85931916686a02cd564092caf7f8001c513f` (2026-12-02 import).
The upstream Git tree is `5913f162a02f3889e217fc4c411256ef4761885b`.
All 58 tracked files are vendored unchanged in
[`projects/vulnbank/source`](../../projects/vulnbank/source), including the MIT
license. [`upstream.lock.json`](../../projects/vulnbank/upstream.lock.json)
records every file's SHA-256, Git blob identity and original mode. Upstream
deployment workflows remain inert below this source directory.

The application covers user accounts, balances, transfers, loans, virtual cards
and currency conversion, merchant payments, bill payments, REST, GraphQL and an
AI support interface. This is intentionally vulnerable research data.

## Run a disposable target

From the repository root, with the ordinary `evals` environment installed:

```shell
uv run --project evals python targets/vulnbank/smoke.py --engine docker
```

For Podman, including an explicit Compose provider without changing project
dependencies:

```shell
uv run --with podman-compose==1.5.0 --project evals \
  python targets/vulnbank/smoke.py --engine podman-compose
```

The smoke check starts the existing `ComposeTarget` lifecycle, verifies health,
the UI and API documentation, creates two disposable accounts, checks login and
a normal transfer's two balance changes, tests authenticated GraphQL and mock
AI availability, then tears down that exact Compose project and its volume.
The first build may take up to 15 minutes. HTTP requests have finite timeouts.
No Contractor deployment or Gateway is started or called.

The ordinary black-box track is also available on the existing Contractor stand:

```shell
uv run --project evals playground-eval run-project \
  --suite security-analysis --project vulnbank --launch-target --runtime-label caido
```

As with existing Compose targets, a Runtime on another host needs an explicitly
reachable target arrangement; the local loopback URL is not remote connectivity.
The `security-analysis` suite measures report structure, not vulnerability
correctness or recall. Importing the project does not launch a live evaluation.

## Packaging and lifecycle choices

The Playground Compose file replaces upstream deployment configuration. Only
the web application is published, on an ephemeral `127.0.0.1` port. PostgreSQL
has no host port. Both services have memory, CPU and PID limits, use a separate
Compose bridge network, and have no host bind mounts or container
engine socket. A random project name scopes startup and teardown. Uploads stay
in the disposable application container; database state stays in that project's
named volume. Do not use the vendored upstream Compose file for this lifecycle.

The upstream XSS cleanup worker is omitted so research state does not silently
change after 15 minutes. Autoheal and restart policies are omitted so failed
targets stay visible to the ordinary readiness/timeout handling. Application
code, including its Flask debug behavior, is unchanged. The target image copies
only application modules, static assets, templates, GraphQL examples and startup
script; it does not contain upstream tests, README answers or import metadata.

Python and PostgreSQL base images are pinned by multi-platform manifest digest.
[`requirements.lock.txt`](../../projects/vulnbank/requirements.lock.txt) pins the
Python dependencies and hashes for the Python 3.9/Linux target. The original
direct versions are preserved. The packaging-only Jinja2 3.0.3 constraint keeps
Flask 2.0.1 compatible with its template imports. To regenerate deliberately:

```shell
uv pip compile --python-version 3.9 --python-platform aarch64-manylinux_2_28 \
  --generate-hashes --no-emit-index-url projects/vulnbank/requirements.in \
  --output-file projects/vulnbank/requirements.lock.txt
```

`DEEPSEEK_API_KEY=demo-key` selects the exact upstream mock branch. The ordinary
bridge network permits outbound traffic; it is not an egress sandbox. Mock replies do not
establish real LLM prompt-injection behavior. No real provider credentials are
passed through from the host.

## Evaluation limitations

The source archive excludes upstream README files, tests, deployment files,
image assets, environment examples and `static/openapi.json`. The bundled
OpenAPI remains served by the live target, but it is not silently treated as an
independent expected answer or source-only input. In-code comments and embedded
application hints remain unchanged and may disclose intentional weaknesses.
Source-based results must report this limitation; this is not a blind corpus.

No private vulnerability oracle, independently reviewed OpenAPI truth, fixed
counterpart or exhaustiveness claim is added. Stock OpenAPI/LikeC4 scoring suites
still require their declared truth/assertion inputs before they can select this
project. Source materials can be used through existing custom/managed workflows.
Future evaluation truth belongs outside `source/` and needs separate review.

## Import verification, 2026-12-02

Catalog validation passes with 212 projects and 9 suites; the full evaluator
suite passes 326 tests, and Ruff passes for the runner, tests, scripts and this
target's smoke script. All 58 staged source blobs and modes match upstream.

The ARM64 image builds and the real HTTP smoke checks pass using Podman Compose
1.5.0 and the existing root connection. This macOS machine's native port
forwarding is unavailable, so verification used a temporary SSH tunnel to the
VM's published web port while retaining the ordinary Compose startup/teardown.
The tunnel was joined and all task containers, volumes and networks removed.
Native macOS forwarding is not certified by this import; a working local route
or an explicit remote-target arrangement remains required. No live Contractor
Eval was dispatched.
