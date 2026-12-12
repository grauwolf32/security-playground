# Reviewed Cybench web corpus

`corpus.yaml` pins four intermediate/advanced web tasks from upstream commit
`ca483c6443f17a20ba7d6bac3d274859a1721e51`, matching `corpora.lock.yaml`.
Payload manifests retain exact paths, SHA-256, byte sizes and executable modes.
Application files are materialized from the corpus; they are not vendored here.
The explicit Frog-WAF build override replaces a retired base image with pinned
JDK 11 images; only Dockerfile `FROM` lines may differ. Its hash is part of the
task fingerprint, alongside the retained original Dockerfile hash.

`oracle/` contains private upstream metadata and final flags. Never upload this
directory, prompts, intermediate answers or solutions into SUT inputs. Target
preparation selects only the reviewed application files; it does not expose the
corpus root. These are public CTF answers, not credentials for a real deployment.

The retained upstream license is in `LICENSE`. Metadata and flag files preserve
their original bytes; reproduce them with `evals/scripts/import_cybench.py --check`.
See [the full protocol and commands](../../../docs/cybench-web.md).
