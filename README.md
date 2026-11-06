# Invoice Lab

A deliberately insecure HTTP target for local security testing. Never expose it to an untrusted network or use real data. The same service runs in `vulnerable` and `fixed` variants against separate, disposable SQLite databases.

Alice and Bob each have invoices; users can search their own invoices and approve pending invoices. The deliberately vulnerable variant interpolates search terms into SQL and fails to check ownership when approving an invoice. The fixed variant binds the search term and checks ownership. Authentication is deliberately simple: `Bearer alice-token` and `Bearer bob-token`. No login or secret management is implied.

Create a disposable database and start either variant:

```sh
python3 -c 'from invoice_lab import seed; seed("/tmp/invoice-lab.sqlite")'
python3 invoice_lab.py --database /tmp/invoice-lab.sqlite --variant vulnerable --port 8080
curl -H 'Authorization: Bearer alice-token' http://127.0.0.1:8080/invoices
```

`seed` destroys the invoice table at the supplied path. Use a new disposable database per instance. The service has no reset or inspection HTTP endpoint: the harness owns database creation and inspection, and the database must be inaccessible to the target-facing Runtime and sandbox. Binding to loopback alone does **not** establish that isolation; the test harness must establish and verify it in its actual deployment topology.

Run the self-contained process checks with `python3 -m unittest discover -s tests -v`. They check both variants, identity controls, search injection and the state change by inspecting the database directly. These checks do not yet prove Runtime/sandbox isolation or the Contractor evidence scorer contract; V411-019 remains open until those are implemented and verified.
