from __future__ import annotations

import copy
import json

import httpx
import pytest

from playground_evals.adapters.base import (
    Preflight,
    require_observed_pins,
    result_record,
)
from playground_evals.adapters.contractor import ContractorAdapter
from playground_evals.adapters.contractor_usage import normalize_usage
from playground_evals.adapters.recorded import RecordedAdapter, RecordedFixture
from playground_evals.compat import convert_suite
from playground_evals.contractor_v2 import ContractorV2Client
from playground_evals.formats import (
    FormatError,
    digest,
    execution_projection,
    freeze_record,
    json_bytes,
    member_id,
    resolve_bytes,
)
from playground_evals.scorers.openapi import score_openapi

MEMBER = member_id("experiment", "suite", "fixture", 1, "a")
START, END = "2026-01-01T00:00:00Z", "2026-01-01T00:00:02Z"


def metrics(total=20, complete=True, truncated=False):
    return {
        "inputTokens": total - 5,
        "outputTokens": 5,
        "totalTokens": total,
        "modelCalls": 1,
        "toolCalls": 2,
        "toolFailures": 0,
        "reportsComplete": complete,
        "truncated": truncated,
    }


def run_response(identifier="run", state="succeeded", output=True, complete=True):
    return {
        "runId": identifier,
        "state": state,
        "createdAt": START,
        **({"finishedAt": END} if state in {"succeeded", "failed", "cancelled"} else {}),
        "attempts": [{"stageExecutionId": "stage-1", "metrics": metrics(20, complete)}],
        "outputs": {"oas": {"namespace": "api", "name": "document", "revision": "r1"}}
        if output
        else {},
    }


def portable_case():
    return freeze_record(
        {
            "schema_version": "playground.case/v2",
            "id": "fixture",
            "task": {
                "kind": "api-documentation",
                "objective": "Document the API",
                "parameters": {},
            },
            "inputs": {
                "source": {
                    "resource": "inputs/source.zip",
                    "sha256": digest(b"source"),
                    "media_type": "application/zip",
                    "size_bytes": 6,
                }
            },
            "requires": ["source.archive@1", "output.openapi@1"],
            "outputs": {"document": {"media_types": ["application/yaml"], "required": True}},
            "evaluation": {
                "ground_truth": {
                    "expected": {
                        "resource": "private/EXPECTED_SENTINEL.yaml",
                        "sha256": digest(b"HIDDEN_SENTINEL"),
                        "media_type": "application/yaml",
                        "size_bytes": 15,
                    }
                },
                "assertions": {},
            },
            "provenance": {"sources": []},
        }
    )


def workflow_binding():
    return convert_suite(
        json_bytes(
            {
                "schema_version": "playground.suite/v1",
                "id": "suite",
                "adapter": "contractor-v2",
                "workflow": "fixture@1",
                "run": {"inputs": {"source": "project.source"}, "outputs": {"document": "oas"}},
                "scoring": {
                    "scorer": "openapi-coverage@1",
                    "expected": "project.ground_truth.openapi",
                },
            }
        ),
        binding_id="a",
        connection="local",
    ).binding


def recorded_binding():
    return freeze_record(
        {
            "schema_version": "playground.binding/v1",
            "id": "recorded",
            "provider": "recorded@1",
            "connection": "recorded",
            "capabilities": [],
            "settings": {"fixture": "fixture"},
            "input_mapping": {"source": "source"},
            "output_mapping": {"document": "document"},
            "normalizers": [],
        }
    )


class Server:
    def __init__(
        self, document=b"openapi: 3.0.3\ninfo: {title: fixture, version: '1'}\npaths: {}\n"
    ):
        self.document = document
        self.requests = []
        self.allowed_mutation = None
        self.lost_run_response = False
        self.run = run_response()
        self.profile = {
            "ref": {"name": "trace", "version": "3", "digest": digest(b"profile")},
            "program": {
                "schema": "contractor.audit.program.v1",
                "inputs": {"source": {"required": True, "media_types": ["application/zip"]}},
                "workflows": {"inspect": {"ref": "fixture@1"}},
            },
        }
        self.items = [
            {
                "itemId": "one",
                "itemKey": "SERVER KEY: untouched",
                "subjectKey": "GET /one",
                "ordinal": 0,
                "attempts": [{"runId": "child-1"}, {"runId": "child-2"}],
            },
            {
                "itemId": "two",
                "itemKey": "SECOND AUTHORITATIVE KEY",
                "subjectKey": "POST /two",
                "ordinal": 1,
                "attempts": [{"runId": "child-2"}],
            },
        ]

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path
        if request.method != "GET":
            assert self.allowed_mutation is not None, "mutation before caller retained an intent"
            assert b"HIDDEN_SENTINEL" not in request.content
            assert b"EXPECTED_SENTINEL" not in request.content
        if request.method == "GET" and path == "/v1/workflows/fixture/versions/1":
            return httpx.Response(
                200,
                json={
                    "ref": {"name": "fixture", "version": "1"},
                    "inputs": {"source": {"required": True, "mediaTypes": ["application/zip"]}},
                    "outputs": {"oas": {"mediaTypes": ["application/yaml"]}},
                    "parameters": {"objective": {}},
                },
            )
        if request.method == "GET" and path == "/v1/audit-profiles/trace/versions/3":
            return httpx.Response(200, json=self.profile)
        if request.method == "POST" and path == "/v1/projects":
            return httpx.Response(201, json={"projectId": "project"})
        if request.method == "PUT" and path.startswith("/v1/projects/project/artifacts/"):
            parts = path.split("/")
            return httpx.Response(
                201,
                json={
                    "artifact": {"namespace": parts[-2], "name": parts[-1], "revision": "input-r1"},
                    "mediaType": request.headers["content-type"],
                    "size": len(request.content),
                },
            )
        if request.method == "POST" and path == "/v1/projects/project/runs":
            if self.lost_run_response:
                self.lost_run_response = False
                raise httpx.ReadTimeout("response lost", request=request)
            return httpx.Response(202, json={"runId": "run", "state": "pending"})
        if request.method == "POST" and path == "/v1/projects/project/audits":
            return httpx.Response(201, json={"auditId": "audit"}, headers={"ETag": '"1"'})
        if request.method == "POST" and path == "/v1/audits/audit/start":
            assert request.headers["if-match"] == '"1"'
            return httpx.Response(
                200,
                json={"audit": {"auditId": "audit", "state": "running"}},
                headers={"ETag": '"2"'},
            )
        if request.method == "GET" and path == "/v1/audits/audit":
            return httpx.Response(
                200,
                json={
                    "auditId": "audit",
                    "state": "completed",
                    "createdAt": START,
                    "finishedAt": END,
                    "metrics": metrics(9999),
                },
                headers={"ETag": '"3"'},
            )
        if request.method == "GET" and path in {
            "/v1/audits/audit/items",
            "/v1/audits/audit/coverage",
        }:
            second = request.url.params.get("cursor") == "page2"
            return httpx.Response(
                200,
                json={
                    "items": [self.items[1 if second else 0]],
                    "page": {} if second else {"hasMore": True, "nextCursor": "page2"},
                },
            )
        if request.method == "GET" and path == "/v1/runs/run":
            return httpx.Response(200, json=self.run)
        if request.method == "GET" and path in {"/v1/runs/child-1", "/v1/runs/child-2"}:
            return httpx.Response(
                200, json=run_response(identifier=path.split("/")[-1], output=False)
            )
        if request.method == "GET" and path == "/v1/runs/run/artifacts/api/document/metadata":
            assert request.url.params["revision"] == "r1"
            return httpx.Response(
                200,
                json={
                    "artifact": {"namespace": "api", "name": "document", "revision": "r1"},
                    "mediaType": "application/yaml",
                    "size": len(self.document),
                },
            )
        if request.method == "GET" and path == "/v1/runs/run/artifacts/api/document":
            assert request.url.params["revision"] == "r1"
            return httpx.Response(200, content=self.document)
        if request.method == "POST" and path == "/v1/runs/run/cancel":
            return httpx.Response(202, json={"runId": "run", "state": "cancelling"})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")


def execute(adapter, case, binding, server=None):
    receipts = {}
    resources = {"inputs/source.zip": b"source"}
    while (
        intent := adapter.prepare(
            case,
            binding,
            member_id=MEMBER,
            resources=resources,
            receipts=receipts,
            labels={"purpose": "eval"},
        )
    ) is not None:
        # Stand-in for V41-004 durable storage: the exact request exists before mutation.
        resources[intent.ref["resource"]] = intent.raw
        if server:
            server.allowed_mutation = intent
        receipt = adapter.submit(intent, resources)
        assert receipt.status == "accepted"
        receipts[intent.operation] = receipt
    return next(reversed(receipts.values())), receipts


def test_same_case_and_real_scorer_over_contractor_and_recorded_provider(repository_paths):
    expected = (repository_paths.projects / "widget-service/ground-truth/openapi.yaml").read_bytes()
    server = Server(expected)
    case = execution_projection(portable_case())
    binding = workflow_binding()
    with ContractorV2Client(
        "https://contractor.test", "secret", transport=httpx.MockTransport(server)
    ) as client:
        adapter = ContractorAdapter(client, "local")
        preflight = adapter.preflight(case, binding)
        assert preflight.status == "supported"
        assert all(request.method == "GET" for request in server.requests)
        assert preflight.pins["model_revision"] == {"value": None, "origin": "unavailable"}
        receipt, receipts = execute(adapter, case, binding, server)
        assert list(receipts) == ["project-create", "input-0", "run-create"]
        submitted = json.loads(
            next(
                r.content
                for r in server.requests
                if r.url.path.endswith("/runs") and r.method == "POST"
            )
        )
        assert submitted["artifacts"]["source"]["revision"] == "input-r1"
        assert submitted["parameters"] == {"objective": case["task"]["objective"]}
        observation = adapter.observe(receipt, member_id=MEMBER)
        collection = adapter.collect(case, binding, observation)
        result = result_record(
            experiment_id="experiment",
            member_id=MEMBER,
            plan_sha256=digest(b"plan"),
            observed_at="2026-01-01T00:00:03Z",
            observation=observation,
            collection=collection,
        )
    assert result.data["execution"]["state"] == "succeeded"
    assert result.data["collection"] == {"status": "complete", "gaps": []}
    actual = resolve_bytes(collection.outputs["document"], collection.resources)
    score = score_openapi(actual, expected)
    assert score.passed
    recorded = RecordedAdapter(
        {
            "fixture": RecordedFixture(
                digest(json_bytes(case)),
                "succeeded",
                START,
                END,
                {"document": (actual, "application/yaml")},
            )
        }
    )
    assert recorded.preflight(case, recorded_binding()).status == "supported"
    record_receipt, _ = execute(recorded, case, recorded_binding())
    record_observation = recorded.observe(record_receipt, member_id=MEMBER)
    record_collection = recorded.collect(case, recorded_binding(), record_observation)
    recorded_score = score_openapi(
        resolve_bytes(record_collection.outputs["document"], record_collection.resources), expected
    )
    assert recorded_score == score
    assert collection.outputs == record_collection.outputs
    assert collection.evidence  # Exact provider artifact refs survive alongside bytes.


def test_lost_create_response_replays_identical_intent_and_rejects_changed_plan():
    server = Server()
    with ContractorV2Client(
        "https://contractor.test", "", transport=httpx.MockTransport(server)
    ) as client:
        adapter = ContractorAdapter(client, "local")
        case, binding = execution_projection(portable_case()), workflow_binding()
        receipts, resources = {}, {"inputs/source.zip": b"source"}
        for _ in range(2):
            intent = adapter.prepare(
                case, binding, member_id=MEMBER, resources=resources, receipts=receipts, labels={}
            )
            server.allowed_mutation = intent
            receipts[intent.operation] = adapter.submit(intent, resources)
        intent = adapter.prepare(
            case, binding, member_id=MEMBER, resources=resources, receipts=receipts, labels={}
        )
        server.allowed_mutation = intent
        server.lost_run_response = True
        uncertain = adapter.submit(intent, resources)
        assert uncertain.status == "uncertain" and uncertain.execution_refs == ()
        with pytest.raises(FormatError, match="submission_unknown"):
            adapter.prepare(
                case,
                binding,
                member_id=MEMBER,
                resources=resources,
                receipts={**receipts, intent.operation: uncertain},
                labels={},
            )
        accepted = adapter.reconcile(intent, resources)
        assert accepted.execution_refs[0]["id"] == "run"
        requests = [r for r in server.requests if r.url.path.endswith("/runs")]
        assert len(requests) == 2
        assert requests[0].content == requests[1].content
        assert requests[0].headers["idempotency-key"] == requests[1].headers["idempotency-key"]
        changed = copy.deepcopy(case)
        changed["task"]["objective"] = "changed"
        with pytest.raises(FormatError, match="submission_conflict"):
            adapter.prepare(
                changed,
                binding,
                member_id=MEMBER,
                resources=resources,
                receipts={**receipts, intent.operation: accepted},
                labels={},
            )


def test_audit_uses_real_authority_and_all_child_pages_without_double_counting():
    server = Server()
    case = execution_projection(portable_case())
    case["requires"] = ["audit.coverage@1"]
    case["outputs"] = {
        role: {"media_types": ["application/json"], "required": True}
        for role in ("audit", "items", "coverage")
    }
    binding = convert_suite(
        json_bytes(
            {
                "schema_version": "playground.suite/v1",
                "id": "audit",
                "adapter": "contractor-v2-audit",
                "profile": {"name": "trace", "version": "3"},
                "audit": {
                    "inputs": {
                        "source": {
                            "from": "project.source",
                            "namespace": "sources",
                            "media_type": "application/zip",
                        }
                    },
                    "scope": {"objective": "Trace source"},
                },
                "scoring": {"scorer": "audit-coverage@1", "expected": "project.ground_truth.audit"},
            }
        ),
        binding_id="audit",
        connection="local",
    ).binding
    with ContractorV2Client(
        "https://contractor.test", "", transport=httpx.MockTransport(server)
    ) as client:
        adapter = ContractorAdapter(client, "local")
        assert adapter.preflight(case, binding).status == "supported"
        receipt, receipts = execute(adapter, case, binding, server)
        assert list(receipts) == ["project-create", "input-0", "audit-create", "audit-start"]
        project = next(
            json.loads(r.content) for r in server.requests if r.url.path == "/v1/projects"
        )
        assert project["kind"] == "project"
        audit_body = json.loads(
            next(r.content for r in server.requests if r.url.path == "/v1/projects/project/audits")
        )
        assert set(audit_body["inputs"]) == {"source"}
        assert b"task_manifest" not in json_bytes(audit_body)
        observation = adapter.observe(receipt, member_id=MEMBER)
        collection = adapter.collect(case, binding, observation)
    assert [ref["id"] for ref in observation.execution["refs"]] == ["audit", "child-1", "child-2"]
    assert observation.usage["total_tokens"]["value"] == 40
    assert observation.usage["total_tokens"]["completeness"] == "complete"
    assert observation.usage["cached_input_tokens"]["value"] is None
    assert observation.usage["wall_ms"]["value"] == 2000
    assert (
        json.loads(resolve_bytes(collection.outputs["items"], collection.resources))["items"]
        == server.items
    )
    assert (
        json.loads(resolve_bytes(collection.outputs["coverage"], collection.resources))["items"]
        == server.items
    )
    assert len([r for r in server.requests if r.url.path == "/v1/runs/child-2"]) == 1


@pytest.mark.parametrize("state,complete", [("failed", True), ("running", False)])
def test_partial_outputs_timeout_and_cancel_never_rewrite_provider_state(state, complete):
    server = Server()
    server.run = run_response(state=state, complete=complete)
    case = execution_projection(portable_case())
    case["outputs"]["missing"] = {"media_types": ["text/plain"], "required": True}
    with ContractorV2Client(
        "https://contractor.test", "", transport=httpx.MockTransport(server)
    ) as client:
        adapter = ContractorAdapter(client, "local")
        receipt, _ = execute(adapter, case, workflow_binding(), server)
        observation = adapter.observe(receipt, member_id=MEMBER)
        collection = adapter.collect(case, workflow_binding(), observation)
        cancellation = adapter.cancel(receipt)
        server.allowed_mutation = cancellation
        assert adapter.submit(cancellation, {}).status == "accepted"
        after = adapter.observe(receipt, member_id=MEMBER)
    assert observation.execution["state"] == after.execution["state"] == state
    portable = result_record(
        experiment_id="experiment",
        member_id=MEMBER,
        plan_sha256=digest(b"plan"),
        observed_at="2026-01-01T00:00:03Z",
        observation=observation,
        collection=collection,
    )
    assert portable.data["collection"]["gaps"] == ["missing"]
    assert collection.status == "partial" and collection.gaps == ("missing",)
    assert "document" in collection.outputs
    assert observation.usage["total_tokens"]["completeness"] == (
        "complete" if complete else "partial"
    )
    if state == "running":
        assert observation.execution["finished_at"] is None
        assert observation.usage["wall_ms"]["value"] is None


def test_missing_and_changed_pins_block_strict_comparison():
    supported = Preflight(
        "supported",
        pins={
            "model": {"value": "m", "origin": "operator_supplied"},
            "tools": {"value": None, "origin": "unavailable"},
            "source": {"value": "same", "origin": "observed"},
        },
    )
    require_observed_pins(supported, {"source": "same"})
    for expected in ({"model": "m"}, {"tools": "x"}, {"source": "changed"}, {"missing": None}):
        with pytest.raises(FormatError, match="pin_mismatch"):
            require_observed_pins(supported, expected)


def test_hidden_case_data_and_unknown_capabilities_cannot_reach_execution():
    with ContractorV2Client(
        "https://contractor.test",
        "",
        transport=httpx.MockTransport(lambda _: pytest.fail("unexpected network")),
    ) as client:
        adapter = ContractorAdapter(client, "local")
        with pytest.raises(FormatError, match="execution projection"):
            adapter.preflight(portable_case().data, workflow_binding())
        case = execution_projection(portable_case())
        case["requires"].append("imaginary@1")
        assert adapter.preflight(case, workflow_binding()).status == "unsupported"


def test_usage_includes_retry_attempts_and_propagates_missing_reports():
    run = run_response()
    first = run["attempts"][0]
    run["attempts"] = [
        first,
        copy.deepcopy(first),
        {"stageExecutionId": "retry", "metrics": metrics(30, False)},
        {"stageExecutionId": "missing"},
    ]
    usage = normalize_usage(
        {"run": run}, member_id=MEMBER, execution_refs=[], source_refs=[], start=START, end=END
    )
    assert usage["total_tokens"]["value"] == 50
    assert usage["total_tokens"]["completeness"] == "partial"
    assert usage["total_tokens"]["scope"]["missing"]
    assert usage["cached_input_tokens"]["value"] is None


def test_upload_conflict_reads_the_metadata_revision_before_verifying_bytes():
    calls = []

    def handler(request):
        calls.append(request)
        if request.method == "PUT":
            return httpx.Response(412)
        if request.url.path.endswith("/metadata"):
            return httpx.Response(
                200,
                json={
                    "artifact": {"namespace": "sources", "name": "source", "revision": "exact-r2"},
                    "mediaType": "application/zip",
                    "size": 6,
                },
            )
        assert request.url.params.get("revision") == "exact-r2"
        return httpx.Response(200, content=b"source")

    with ContractorV2Client(
        "https://contractor.test", "", transport=httpx.MockTransport(handler)
    ) as client:
        artifact = client.put_exact_project_artifact(
            "project",
            namespace="sources",
            name="source",
            media_type="application/zip",
            data=b"source",
        )
    assert artifact["revision"] == "exact-r2"
    assert calls[1].url.path.endswith("/metadata")


@pytest.mark.parametrize("changed", ["bytes", "media", "identity", "missing_revision"])
def test_upload_replay_rejects_changed_content_or_unproven_identity(changed):
    def handler(request):
        if request.method == "PUT":
            return httpx.Response(409)
        if request.url.path.endswith("/metadata"):
            artifact = {"namespace": "sources", "name": "source", "revision": "r1"}
            if changed == "identity":
                artifact["name"] = "different"
            if changed == "missing_revision":
                artifact.pop("revision")
            return httpx.Response(
                200,
                json={
                    "artifact": artifact,
                    "mediaType": "text/plain" if changed == "media" else "application/zip",
                    "size": 6,
                },
            )
        return httpx.Response(200, content=b"other!" if changed == "bytes" else b"source")

    from playground_evals.errors import ContractorError

    with (
        ContractorV2Client(
            "https://contractor.test", "", transport=httpx.MockTransport(handler)
        ) as client,
        pytest.raises(ContractorError),
    ):
        client.put_exact_project_artifact(
            "project",
            namespace="sources",
            name="source",
            media_type="application/zip",
            data=b"source",
        )


@pytest.mark.parametrize("failure", [None, "loop", "missing_cursor", "bound"])
def test_run_artifact_pagination_is_complete_or_explicitly_fails(failure, monkeypatch):
    from playground_evals.errors import ContractorError

    if failure == "bound":
        monkeypatch.setattr("playground_evals.contractor_v2.MAX_COLLECTION_ITEMS", 1)
    calls = []

    def handler(request):
        calls.append(request)
        second = request.url.params.get("cursor") == "next"
        page = {"hasMore": True, "nextCursor": "next"}
        if failure == "missing_cursor":
            page = {"hasMore": True}
        elif second and failure != "loop":
            page = {"hasMore": False}
        return httpx.Response(
            200, json={"items": [{"id": "two" if second else "one"}], "page": page}
        )

    with ContractorV2Client(
        "https://contractor.test", "", transport=httpx.MockTransport(handler)
    ) as client:
        if failure:
            with pytest.raises(ContractorError):
                client.list_run_artifacts("run")
        else:
            assert client.list_run_artifacts("run") == [{"id": "one"}, {"id": "two"}]
            assert len(calls) == 2


def test_changed_exact_output_is_an_explicit_gap_and_preserves_execution_state():
    server = Server()

    def handler(request):
        if request.url.path.endswith("/api/document/metadata"):
            return httpx.Response(
                200,
                json={
                    "artifact": {"namespace": "api", "name": "document", "revision": "wrong"},
                    "mediaType": "application/yaml",
                    "size": 1,
                },
            )
        return server(request)

    with ContractorV2Client(
        "https://contractor.test", "", transport=httpx.MockTransport(handler)
    ) as client:
        adapter = ContractorAdapter(client, "local")
        case = execution_projection(portable_case())
        receipt, _ = execute(adapter, case, workflow_binding(), server)
        observation = adapter.observe(receipt, member_id=MEMBER)
        collection = adapter.collect(case, workflow_binding(), observation)
    assert observation.execution["state"] == "succeeded"
    assert collection.status == "unavailable"
    assert collection.gaps == ("document",)


def test_missing_terminal_timestamp_and_observation_timeout_are_explicit():
    server = Server()
    server.run.pop("finishedAt")
    fail_observe = False

    def handler(request):
        if fail_observe and request.url.path == "/v1/runs/run":
            raise httpx.ReadTimeout("local observation timeout", request=request)
        return server(request)

    with ContractorV2Client(
        "https://contractor.test", "", transport=httpx.MockTransport(handler)
    ) as client:
        adapter = ContractorAdapter(client, "local")
        receipt, _ = execute(
            adapter, execution_projection(portable_case()), workflow_binding(), server
        )
        observation = adapter.observe(receipt, member_id=MEMBER)
        assert observation.execution["state"] == "unknown"
        assert observation.private["remote"]["state"] == "succeeded"
        assert "terminal_timestamp_unavailable" in observation.diagnostics
        fail_observe = True
        timeout = adapter.observe(receipt, member_id=MEMBER)
        assert timeout.execution["state"] == "unknown"
        assert timeout.execution["finished_at"] is None
        assert "observation_unavailable" in timeout.diagnostics
        assert all(m["value"] is None for m in timeout.usage.values())


def test_recordings_preserve_distinct_samples_and_cancel_is_not_terminal():
    case = execution_projection(portable_case())
    adapter = RecordedAdapter(
        {"fixture": RecordedFixture(digest(json_bytes(case)), "running", START, None, {})}
    )
    first, _ = execute(adapter, case, recorded_binding())
    other_member = member_id("experiment", "suite", "fixture", 2, "a")
    intent = adapter.prepare(
        case, recorded_binding(), member_id=other_member, resources={}, receipts={}, labels={}
    )
    second = adapter.submit(intent, {})
    assert first.execution_refs != second.execution_refs
    assert adapter.reconcile(intent, {}) == second
    cancellation = adapter.cancel(first)
    assert adapter.submit(cancellation, {}).status == "accepted"
    assert adapter.observe(first, member_id=MEMBER).execution["state"] == "running"


def test_preflight_verifies_available_instruction_bytes_and_keeps_runtime_pins_unknown():
    text = "Inspect source evidence."
    template = {"templateId": "worker", "version": "2", "digest": digest(b"template")}
    calls = []

    def handler(request):
        calls.append(request)
        assert request.method == "GET"
        if request.url.path.startswith("/v1/workflows"):
            return httpx.Response(
                200,
                json={
                    "ref": {"name": "fixture", "version": "1"},
                    "inputs": {"source": {"required": True, "mediaTypes": ["application/zip"]}},
                    "outputs": {"oas": {"mediaTypes": ["application/yaml"]}},
                    "stages": {
                        "trace": {
                            "instructions": {"digest": digest(b"planner")},
                            "agents": {
                                "worker": {
                                    "template": template,
                                    "skills": [
                                        {"namespace": "skills", "name": "trace", "revision": "r1"}
                                    ],
                                }
                            },
                        }
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "template": template,
                "instructions": {"ref": "worker.md", "digest": digest(text.encode()), "text": text},
            },
        )

    with ContractorV2Client(
        "https://contractor.test", "", transport=httpx.MockTransport(handler)
    ) as client:
        preflight = ContractorAdapter(client, "local").preflight(
            execution_projection(portable_case()), workflow_binding()
        )
    assert preflight.pins["instructions"]["origin"] == "observed"
    assert preflight.pins["skill_refs"]["origin"] == "observed"
    assert preflight.pins["skills"]["value"] is None
    assert preflight.pins["tools"]["value"] is None
    assert preflight.pins["runtime_build"]["value"] is None
    assert len(calls) == 2


def test_supporting_evidence_uses_exact_revision_and_excludes_input_namespaces():
    server = Server()
    case = execution_projection(portable_case())
    binding = workflow_binding().data
    binding["settings"]["evidence_mapping"] = {
        "dependencies": {"namespace": "evidence", "name": "report"}
    }
    binding["settings"]["evidence_selection"] = {
        "scan": {"artifact_namespaces": ["evidence", "inputs"]},
        "exclude_namespaces": ["inputs"],
    }
    binding = freeze_record(binding)

    def handler(request):
        if request.url.path == "/v1/runs/run/artifacts":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"artifact": {"namespace": "inputs", "name": "private", "revision": "r1"}},
                        {"artifact": {"namespace": "evidence", "name": "report", "revision": "e1"}},
                    ],
                    "page": {},
                },
            )
        if request.url.path == "/v1/runs/run/artifacts/evidence/report/metadata":
            return httpx.Response(
                200,
                json={
                    "artifact": {"namespace": "evidence", "name": "report", "revision": "e1"},
                    "mediaType": "text/plain",
                    "size": 8,
                },
            )
        if request.url.path == "/v1/runs/run/artifacts/evidence/report":
            assert request.url.params["revision"] == "e1"
            return httpx.Response(200, content=b"evidence")
        return server(request)

    with ContractorV2Client(
        "https://contractor.test", "", transport=httpx.MockTransport(handler)
    ) as client:
        adapter = ContractorAdapter(client, "local")
        receipt, _ = execute(adapter, case, binding, server)
        observation = adapter.observe(receipt, member_id=MEMBER)
        collection = adapter.collect(case, binding, observation)
    raw_artifacts = [e for e in collection.evidence if e["kind"] == "artifact"]
    assert len(raw_artifacts) == 1
    assert resolve_bytes(raw_artifacts[0]["blob"], collection.resources) == b"evidence"
    assert collection.diagnostics == ()


def test_conflicting_attempts_do_not_choose_first_or_best_counter():
    run = run_response()
    run["attempts"].append({"stageExecutionId": "stage-1", "metrics": metrics(100)})
    usage = normalize_usage(
        {"run": run}, member_id=MEMBER, execution_refs=[], source_refs=[], start=None, end=None
    )
    assert usage["total_tokens"]["value"] is None
    assert usage["total_tokens"]["completeness"] == "unavailable"


def test_fractional_terminal_timestamp_does_not_look_reversed():
    server = Server()
    server.run["finishedAt"] = "2026-01-01T00:00:00.200Z"
    with ContractorV2Client(
        "https://contractor.test", "", transport=httpx.MockTransport(server)
    ) as client:
        adapter = ContractorAdapter(client, "local")
        receipt, _ = execute(
            adapter, execution_projection(portable_case()), workflow_binding(), server
        )
        observation = adapter.observe(receipt, member_id=MEMBER)
    assert observation.execution["state"] == "succeeded"
    assert observation.usage["wall_ms"]["value"] == 200


@pytest.mark.parametrize("matching", [True, False])
def test_target_patch_replay_requires_the_exact_existing_target(matching):
    from playground_evals.adapters.base import intent_for

    url = "http://member-target.invalid"
    requests = []

    def handle(request):
        requests.append(request)
        if request.method == "PATCH":
            assert request.headers["If-Match"] == '"created"'
            assert json.loads(request.content) == {"httpTarget": {"url": url}}
            return httpx.Response(412, json={})
        assert request.method == "GET" and request.url.path == "/v1/projects/project"
        return httpx.Response(
            200,
            json={
                "projectId": "project",
                "httpTarget": {"url": url if matching else "http://different.invalid"},
            },
            headers={"ETag": '"updated"'},
        )

    with ContractorV2Client(
        "http://contractor.invalid", "", transport=httpx.MockTransport(handle)
    ) as client:
        adapter = ContractorAdapter(client, "local")
        intent = intent_for(
            "contractor@1",
            "local",
            MEMBER,
            "project-target",
            {"project_id": "project", "etag": '"created"', "body": {"httpTarget": {"url": url}}},
        )
        receipt = adapter.reconcile(intent, {})
        assert receipt.status == ("accepted" if matching else "rejected")
        assert len(requests) == 2
