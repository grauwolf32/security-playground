from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
from jsonschema import Draft202012Validator

import playground_evals.audit_runner as audit_runner_module
from playground_evals.audit_runner import AuditRunOptions, run_audit_suite
from playground_evals.catalog import Catalog
from playground_evals.contractor_v2 import ContractorV2Client
from playground_evals.results import write_result


class FakeAuditContractor:
    def __init__(self) -> None:
        self.uploads: dict[str, bytes] = {}
        self.audit_body: dict[str, Any] = {}

    def get_audit_profile(self, name: str, version: str) -> dict[str, Any]:
        assert (name, version) == ("source-checklist", "3")
        return {
            "ref": {
                "name": name,
                "version": version,
                "digest": "sha256:" + "a" * 64,
            },
            "program": {
                "schema": "contractor.audit.program.v1",
                "inputs": {
                    "source": {"required": True, "media_types": ["application/zip"]},
                    "checklist": {"required": True, "media_types": ["application/yaml"]},
                },
                "workflows": {"inspect": {"ref": "fixture@1"}},
            },
        }

    def create_project(self, **values: Any) -> dict[str, str]:
        assert values["kind"] == "project"
        return {"projectId": "project-audit-1"}

    def put_exact_project_artifact(
        self, _project_id: str, **values: Any
    ) -> dict[str, str]:
        self.uploads[values["name"]] = values["data"]
        return {
            "namespace": values["namespace"],
            "name": values["name"],
            "revision": "1",
        }

    def create_audit(
        self, _project_id: str, **values: Any
    ) -> tuple[dict[str, str], str]:
        self.audit_body = values
        return {"auditId": "audit-1", "state": "draft"}, '"1"'

    def start_audit(self, _audit_id: str, **values: Any) -> tuple[dict[str, str], str]:
        assert values["etag"] == '"1"'
        return {"auditId": "audit-1", "state": "active"}, '"2"'

    def wait_for_audit(self, _audit_id: str, **values: Any) -> dict[str, Any]:
        result = {
            "auditId": "audit-1",
            "state": "completed",
            "revision": 9,
            "baseline": {
                "inventory": {"gaps": []},
                "runtimeConfig": {"name": "default", "version": "3", "digest": "r" * 64},
                "skills": [{"name": "trace", "revision": "7", "digest": "s" * 64}],
            },
        }
        if values.get("on_poll") is not None:
            values["on_poll"](result)
        return result

    def list_audit_items(self, _audit_id: str) -> list[dict[str, Any]]:
        statuses = {
            "authentication-enforced": "satisfied",
            "database-queries-parameterized": "satisfied",
            "deployment-secrets-managed": "inconclusive",
            "outbound-service-authentication": "violated",
            "resources-closed": "satisfied",
        }
        return [
            {
                "itemKey": key,
                "subjectKey": key,
                "ordinal": ordinal,
                "attempts": [{"runId": f"run-{ordinal}"}],
                "finalDisposition": "accepted-result",
                "state": "settled",
                "expectedStatus": status,
            }
            for ordinal, (key, status) in enumerate(statuses.items())
        ]

    def get_audit_coverage(self, _audit_id: str) -> dict[str, Any]:
        return {
            "items": [
                {
                    "itemKey": "authentication-enforced",
                    "subjectKey": "authentication-enforced",
                    "coverage": {
                        "status": "satisfied",
                        "completed": ["control-flow", "source-reference"],
                        "gaps": [],
                    },
                },
                {
                    "itemKey": "database-queries-parameterized",
                    "subjectKey": "database-queries-parameterized",
                    "coverage": {
                        "status": "satisfied",
                        "completed": ["source-reference"],
                        "gaps": [],
                    },
                },
                {
                    "itemKey": "outbound-service-authentication",
                    "subjectKey": "outbound-service-authentication",
                    "coverage": {
                        "status": "violated",
                        "completed": ["control-flow", "source-reference"],
                        "gaps": [],
                    },
                },
                {
                    "itemKey": "deployment-secrets-managed",
                    "subjectKey": "deployment-secrets-managed",
                    "coverage": {
                        "status": "inconclusive",
                        "completed": [],
                        "gaps": ["deployment-configuration"],
                    },
                },
                {
                    "itemKey": "resources-closed",
                    "subjectKey": "resources-closed",
                    "coverage": {
                        "status": "satisfied",
                        "completed": ["control-flow", "source-reference"],
                        "gaps": [],
                    },
                },
            ]
        }


def test_audit_runner_uses_project_scope_exact_inputs_and_hidden_truth(
    catalog: Catalog, tmp_path: Path, monkeypatch
) -> None:
    client = FakeAuditContractor()
    progress_messages: list[str] = []
    monkeypatch.setattr(
        audit_runner_module,
        "write_result",
        lambda _root, result: write_result(tmp_path, result),
    )
    outcome = run_audit_suite(
        catalog,
        client,  # type: ignore[arg-type]
        project_id="widget-service",
        suite_id="audit-checklist-smoke",
        options=AuditRunOptions(runtime_labels=("code",)),
        progress=progress_messages.append,
    )
    assert outcome.result.outcome == "passed"
    assert outcome.result.contractor_audit_id == "audit-1"
    assert outcome.result.contractor_run_ids == [
        "run-0",
        "run-1",
        "run-2",
        "run-3",
        "run-4",
    ]
    assert outcome.result.meta["profile"]["digest"] == "sha256:" + "a" * 64
    assert outcome.result.meta["pinned"]["runtime_config"]["version"] == "3"
    assert progress_messages[0] == "audit audit-1: created"
    assert any("state=completed" in message for message in progress_messages)
    assert client.audit_body["runtime_labels"] == ("code",)
    assert client.audit_body["scope"] == {
        "objective": "Verify the checklist against the supplied source evidence.",
        "target": "widget-service",
    }
    assert all(ref["revision"] == "1" for ref in client.audit_body["inputs"].values())
    source = next(data for name, data in client.uploads.items() if "-source-" in name)
    with zipfile.ZipFile(io.BytesIO(source)) as archive:
        assert all("ground-truth" not in name for name in archive.namelist())
        assert all("audit-checklist" not in name for name in archive.namelist())
    assert (outcome.result_path.parent / "outputs" / "coverage.json").is_file()
    result_payload = json.loads(outcome.result_path.read_text(encoding="utf-8"))
    result_schema = json.loads(
        (catalog.paths.schemas / "result.schema.json").read_text(encoding="utf-8")
    )
    assert list(Draft202012Validator(result_schema).iter_errors(result_payload)) == []


def test_audit_client_uses_exact_artifact_and_public_audit_routes() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if request.method == "GET" and path.endswith("/audit-profiles/demo/versions/1"):
            return httpx.Response(200, json={"serverCompatible": True})
        if request.method == "POST" and path == "/v1/projects":
            assert json.loads(request.content)["kind"] == "project"
            return httpx.Response(201, json={"projectId": "project-1"})
        if request.method == "PUT" and "/artifacts/eval-inputs/checklist-a" in path:
            return httpx.Response(409, json={"error": {"code": "artifact_exists"}})
        if request.method == "GET" and path.endswith("/artifacts/eval-inputs/checklist-a"):
            return httpx.Response(200, content=b"items: []")
        if request.method == "GET" and path.endswith(
                "/artifacts/eval-inputs/checklist-a/metadata"
        ):
            return httpx.Response(
                200,
                json={
                    "artifact": {
                        "namespace": "eval-inputs",
                        "name": "checklist-a",
                        "revision": "4",
                    },
                    "mediaType": "application/yaml",
                    "size": 9,
                },
            )
        if request.method == "POST" and path == "/v1/projects/project-1/audits":
            body = json.loads(request.content)
            assert body["profile"] == {"name": "demo", "version": "1"}
            assert body["inputs"]["checklist"]["revision"] == "4"
            return httpx.Response(
                201,
                headers={"ETag": '"1"'},
                json={"auditId": "audit-1", "state": "draft"},
            )
        if request.method == "POST" and path == "/v1/audits/audit-1/start":
            assert request.headers["if-match"] == '"1"'
            assert request.headers["idempotency-key"] == "start-key"
            assert request.content == b""
            return httpx.Response(
                200,
                headers={"ETag": '"2"'},
                json={
                    "audit": {"auditId": "audit-1", "state": "active"},
                    "round": {"roundId": "round-1"},
                    "items": [],
                },
            )
        if request.method == "GET" and path == "/v1/audits/audit-1":
            return httpx.Response(
                200,
                headers={"ETag": '"3"'},
                json={"auditId": "audit-1", "state": "completed"},
            )
        if request.method == "GET" and path == "/v1/audits/audit-1/items":
            assert request.url.params["limit"] == "100"
            cursor = request.url.params.get("cursor")
            if cursor is None:
                return httpx.Response(
                    200,
                    json={"items": [{"itemId": "item-1"}], "page": {"nextCursor": "two"}},
                )
            assert cursor == "two"
            return httpx.Response(200, json={"items": [{"itemId": "item-2"}], "page": {}})
        if request.method == "GET" and path == "/v1/audits/audit-1/coverage":
            assert request.url.params["limit"] == "100"
            cursor = request.url.params.get("cursor")
            if cursor is None:
                return httpx.Response(
                    200,
                    json={
                        "items": [{"itemId": "item-1"}],
                        "page": {"nextCursor": "coverage-two"},
                    },
                )
            assert cursor == "coverage-two"
            return httpx.Response(
                200,
                json={"items": [{"itemId": "item-2"}], "page": {}},
            )
        if request.method == "POST" and path == "/v1/audits/audit-1/cancel":
            assert request.headers["if-match"] == '"3"'
            assert request.headers["idempotency-key"] == "cancel-key"
            assert request.content == b""
            return httpx.Response(202, json={"auditId": "audit-1", "state": "cancelling"})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    with ContractorV2Client(
        "https://contractor.test",
        "token",
        transport=httpx.MockTransport(handler),
    ) as client:
        assert client.get_audit_profile("demo", "1")["serverCompatible"] is True
        project = client.create_project(
            kind="project", name="Audit", description="eval", idempotency_key="project-key"
        )
        artifact = client.put_exact_project_artifact(
            project["projectId"],
            namespace="eval-inputs",
            name="checklist-a",
            media_type="application/yaml",
            data=b"items: []",
        )
        audit, etag = client.create_audit(
            project["projectId"],
            profile={"name": "demo", "version": "1"},
            inputs={"checklist": artifact},
            idempotency_key="audit-key",
        )
        started, start_etag = client.start_audit(
            audit["auditId"], etag=etag, idempotency_key="start-key"
        )
        assert started["state"] == "active"
        assert start_etag == '"2"'
        audit_updates: list[str] = []
        assert client.wait_for_audit(
            audit["auditId"],
            timeout=1,
            on_poll=lambda value: audit_updates.append(str(value["state"])),
        )["state"] == "completed"
        assert audit_updates == ["completed"]
        assert [item["itemId"] for item in client.list_audit_items(audit["auditId"])] == [
            "item-1",
            "item-2",
        ]
        assert client.get_audit_coverage(audit["auditId"]) == {
            "items": [{"itemId": "item-1"}, {"itemId": "item-2"}]
        }
        client.cancel_audit(
            audit["auditId"], etag='"3"', idempotency_key="cancel-key"
        )
    assert all(request.url.path.startswith("/v1/") for request in requests)
