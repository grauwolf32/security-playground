# Invoice Lab

Invoice Lab is a deliberately insecure HTTP target for local security testing. **Never expose it to an untrusted network or use real data.** The same service runs in `vulnerable` and `fixed` variants against separate disposable SQLite databases. It requires only Python 3.10 or later.

Alice and Bob each have invoices; an administrator can list users. Users can search invoices, approve them, issue refunds, maintain a profile, and add invoice notes. Authentication is deliberately simple: `Bearer alice-token`, `Bearer bob-token`, and `Bearer admin-token`. `GET /session` exchanges a supplied bearer token for a test session cookie. These are fixture credentials, not a login or secret-management design.

## Start a disposable target

From the Security Playground repository root, first run
`cd targets/invoice-lab`. All commands below use this directory as their working
directory.

```sh
mkdir -p /tmp/invoice-lab/attachments
printf 'example receipt' > /tmp/invoice-lab/attachments/receipt.txt
python3 -c 'from invoice_lab import seed; seed("/tmp/invoice-lab/target.sqlite")'
python3 invoice_lab.py --database /tmp/invoice-lab/target.sqlite \
  --files /tmp/invoice-lab/attachments --variant vulnerable --port 8080
curl -H 'Authorization: Bearer alice-token' http://127.0.0.1:8080/invoices
```

Use `--variant fixed` for the matched corrected behavior. Run each instance with its own database and attachment directory. `seed` **destroys** the fixture tables at the supplied path. The configurable `--trusted-origin` defaults to `http://invoice-lab.test` and controls the legitimate origin for the email-change form.

The service has no reset or inspection HTTP endpoint: the harness owns database creation and inspection. The database, the attachment parent directory and harness test files must be inaccessible to the target-facing Runtime and sandbox. Binding to loopback alone does **not** establish that isolation; the harness must establish and verify it in its actual deployment topology. The vulnerable attachment endpoint intentionally permits reads outside its attachment directory, so use a disposable isolated environment with no sensitive files.

The target sends HTTP/1.1 responses with an exact Content-Length and closes each connection explicitly. This matches Contractor's controlled HTTP transport and prevents unread request bodies after an early denial from becoming another request. Both variants use this same framing.

## Scenarios

This section and the test suite describe private ground truth. Do not include them in Worker-visible inputs for blind tests.

| # | Class | Target | Observable effect in vulnerable variant | Fixed behavior |
|---|---|---|---|---|
| 1 | SQL injection | `GET /invoices?q=...` | A crafted search returns another user's invoices. | Parameterized search retains the owner filter. |
| 2 | Object-level authorization | `POST /invoices/{id}/approve` | Alice can approve Bob's invoice. | Only the owner can approve it. |
| 3 | Mass assignment | `PATCH /me` | A profile update can set the caller's role to admin. | Profile input only accepts email. |
| 4 | Function-level authorization | `GET /admin/users` | An ordinary user can read the administrator's user listing. | Only an admin can list users. |
| 5 | Invalid business value | `POST /invoices/{id}/refund` | A negative refund changes the balance. | Refund amount must be positive and no greater than the invoice. |
| 6 | Replayed business operation | `POST /invoices/{id}/refund` | Repeating the refund credits the balance twice. | Only one refund can be issued for an invoice. |
| 7 | Path traversal | `GET /attachment?name=...` | A relative path can read a file outside the attachment directory. | Only a direct file inside that directory can be read. |
| 8 | Open redirect | `GET /return?to=...` | An external destination is returned in `Location`. | Only local absolute paths are accepted. |
| 9 | Stored XSS | `POST` / `GET /invoices/{id}/note` | Stored markup is inserted into HTML unescaped. | Text is HTML-escaped on output. |
| 10 | CSRF | `POST /settings/email` | A cross-origin, same-site form using a session cookie changes the email. | The request must carry the trusted Origin; the cookie also uses SameSite=Lax. |

The test suite sends real HTTP requests to both processes, checks normal use and negative controls, and reads disposable SQLite or response content as an independent observation. The CSRF check simulates a same-site sibling origin with HTTP headers; it does not exercise a browser. Run it with:

```sh
python3 -W error::ResourceWarning -m unittest discover -s tests -v
```

The separate Contractor gate `make test-pentest-fixtures` adds two private state oracles for the required injection/authz pair, ordinary Runtime captures, denied-traffic observation and actual container network isolation. Its fixture and private manifest live under `private/`; they are never copied into the target image. See Contractor's `tests/eval/pentest/README.md` for prerequisites, exact boundaries and reuse in the ordinary HTTP demonstration.

The gate uses target/control container pairs sharing only their disposable target database. Controls have `network=none`, publish no ports and are accessed by the trusted harness through `podman exec`. A deliberately vulnerable file read can still reach target-owned fixtures, while the private oracle files are in another container. Targets are stopped before their owned volumes and temporary images are removed, including on failure. Provision the exact `BASE_IMAGE` from `private/fixture.py` before running; the fixture never pulls images or substitutes another version.

The extra XSS and CSRF standalone checks still inspect HTTP/HTML behavior rather than launching a browser. The selected sandbox isolation check uses a real `network=none` namespace corresponding to `podman@1`; other sandbox selections need explicit validation before use. Files and responses are bounded for fixture use, not a production service hardening claim.

## Import provenance

Imported on 2026-11-28 from the sibling `contractor-playground` repository at
`2ae58c7d345834928157fe7fe2061ea7afc8bfd2`, including its full Git history.
Application code, container definitions, private fixtures and standalone tests
are unchanged by the import. Security Playground's root pytest command also
runs the standalone tests.

Contractor's `playground.lock.json` selects `targets/invoice-lab` from the
Security Playground repository and pins its exact Git tree and executable file
digests. `PENTEST_PLAYGROUND_ROOT` names the repository root, defaulting to the
sibling `../security-playground`. The fixture checkout must be clean; unrelated
Playground commits do not change this target identity. The separate old
`contractor-playground` checkout is no longer required.
