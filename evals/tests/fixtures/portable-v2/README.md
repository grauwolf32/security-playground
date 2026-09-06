# Portable v2 conformance records

`worked/` is a frozen, self-contained logical resource map for the eight-member
example in the pinned Contractor spec 26. All digests cover the exact file bytes,
including trailing newlines. Files under `private/` are deliberate sentinel data,
not credentials and not adapter inputs.

`negative/` contains `{code, document}` envelopes for documents that must fail
local validation. Cross-document fault cases additionally re-pin mutated records
in `test_formats.py`, so a digest check cannot mask a semantic inconsistency.

`tests/portable_fixtures.py` constructs the expected bytes without I/O. Tests compare
every retained file to it; changing a fixture requires intentionally updating its
downstream exact refs. No fixture launches models, containers, target services or
publication requests.
