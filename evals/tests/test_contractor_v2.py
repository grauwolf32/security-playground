from __future__ import annotations

import json

import httpx

from playground_evals.contractor_v2 import ContractorV2Client


def test_client_uses_only_public_v2_routes_and_filters_evidence() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/v1/projects":
            assert json.loads(request.content)["kind"] == "evaluation"
            return httpx.Response(201, json={"projectId": "project-1"})
        if request.method == "PUT" and path.endswith("/artifacts/sources/source-a"):
            return httpx.Response(
                201,
                json={
                    "artifact": {"namespace": "sources", "name": "source-a", "revision": "r1"},
                    "mediaType": "application/zip",
                    "size": len(request.content),
                },
            )
        if request.method == "POST" and path.endswith("/runs"):
            body = json.loads(request.content)
            assert body["labels"]["purpose"] == "eval"
            return httpx.Response(202, json={"runId": "run-1", "state": "running"})
        if request.method == "GET" and path == "/v1/runs/run-1/artifacts":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "artifact": {"namespace": "inputs", "name": "source"},
                            "mediaType": "application/zip",
                        },
                        {
                            "artifact": {"namespace": "security", "name": "report"},
                            "mediaType": "text/markdown",
                        },
                    ],
                    "page": {},
                },
            )
        if request.method == "GET" and path.endswith("/artifacts/security/report"):
            return httpx.Response(200, content=b"agent evidence")
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    with ContractorV2Client("https://contractor.test", "token", transport=transport) as client:
        project = client.create_evaluation_project(
            name="Example", description="Example eval", idempotency_key="project-key"
        )
        artifact = client.put_project_artifact(
            project["projectId"],
            namespace="sources",
            name="source-a",
            media_type="application/zip",
            data=b"zip",
        )
        run = client.create_project_run(
            project["projectId"],
            workflow="openapi-from-workspace@5",
            parameters={},
            artifacts={"source": artifact},
            labels={"purpose": "eval"},
            idempotency_key="run-key",
        )
        evidence = client.collect_agent_evidence(run["runId"], allowed_namespaces={"security"})
    assert evidence == [b"agent evidence"]
    assert all(request.headers.get("authorization") == "Bearer token" for request in requests)
    assert all(request.url.path.startswith("/v1/") for request in requests)
