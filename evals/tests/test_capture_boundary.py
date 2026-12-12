from __future__ import annotations

import pytest

from playground_evals.contractor_v2 import ContractorV2Client
from playground_evals.errors import ContractorError


@pytest.mark.parametrize("budget", ["count", "bytes"])
def test_auxiliary_evidence_limits_are_enforced_before_unbounded_collection(monkeypatch, budget):
    client = ContractorV2Client("http://unused.invalid", "fixture")
    calls = []
    rows = [
        {"artifact": {"namespace": "security", "name": name}, "mediaType": "text/plain"}
        for name in ["one", "two"]
    ]
    monkeypatch.setattr(client, "list_run_artifacts", lambda _: rows)

    def download(_run, _namespace, name):
        calls.append(name)
        return b"abc"

    monkeypatch.setattr(client, "download_run_artifact", download)
    with client, pytest.raises(ContractorError, match="budget"):
        client.collect_agent_evidence(
            "run",
            allowed_namespaces={"security"},
            max_artifacts=1 if budget == "count" else 64,
            max_bytes=3 if budget == "bytes" else 100,
        )
    assert len(calls) <= 2


def test_declared_oversized_auxiliary_evidence_is_not_downloaded(monkeypatch):
    client = ContractorV2Client("http://unused.invalid", "fixture")
    monkeypatch.setattr(
        client,
        "list_run_artifacts",
        lambda _: [
            {
                "artifact": {"namespace": "security", "name": "large"},
                "mediaType": "text/plain",
                "size": 100,
            }
        ],
    )
    monkeypatch.setattr(client, "download_run_artifact", lambda *_: pytest.fail("downloaded"))
    with client, pytest.raises(ContractorError, match="budget"):
        client.collect_agent_evidence("run", allowed_namespaces={"security"}, max_bytes=3)
