"""Current native DTOs, exact input imports and explicit command authority."""

import copy
import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest

from playground_evals.cli import main
from playground_evals.contractor_v2 import ContractorRequestError
from playground_evals.errors import ContractorError, ValidationError
from playground_evals.formats import FormatError, digest, parse_bytes
from playground_evals.managed import CONTRACT, ManagedClient, import_projects, validate


def native_request():
    return {
        "name": "Native source comparison",
        "controlMode": "server",
        "draft": {
            "dataset": {"id": "source-small", "revision": "r1"},
            "caseIds": ["widget-service"],
            "variants": [
                {"id": arm, "kind": "workflow", "selector": "openapi-from-workspace@1"}
                for arm in ("a", "b")
            ],
            "repetitions": 1,
            "order": {"kind": "alternating"},
            "checks": [
                {
                    "id": "document",
                    "evaluator": "required-artifact@1",
                    "required": True,
                    "parameters": {"output": "openapi"},
                }
            ],
            "comparison": {
                "baseline": "a",
                "candidate": "b",
                "gates": {"minCandidateEndToEndPass": 1, "maxQualityDrop": 0},
                "requiredEqual": ["source", "tasks", "scorers"],
                "allowedDifferences": ["instructions"],
            },
            "budgets": {
                "maxMembers": 2,
                "maxInFlight": 1,
                "wallMs": 7200000,
                "maxObservedTotalTokens": None,
            },
        },
    }


def test_import_project_uses_current_outputs_and_no_private_truth(catalog):
    requests, artifacts, imported = [], {}, []

    def server(request):
        requests.append(request)
        if request.url.path == "/v1/workflows/openapi-from-workspace/versions/1":
            return httpx.Response(
                200,
                json={
                    "ref": {"name": "openapi-from-workspace", "version": "1"},
                    "outputs": {"openapi": {"mediaTypes": ["application/yaml"], "required": True}},
                },
            )
        if request.method == "GET" and request.url.path == "/v1/projects/evaluation":
            return httpx.Response(200, json={"kind": "evaluation"})
        if request.method == "PUT":
            name = request.url.path.rsplit("/", 1)[1]
            artifacts[name] = request.content
            return httpx.Response(
                201,
                json={
                    "artifact": {"namespace": "eval-inputs", "name": name, "revision": "r-exact"}
                },
            )
        if request.url.path.endswith("/eval-datasets"):
            body = json.loads(request.content)
            validate(body, "EvalDatasetInput")
            assert request.headers["Idempotency-Key"] == "import-1"
            imported.append(body)
            return httpx.Response(
                201,
                json={
                    "datasetId": body["datasetId"],
                    "name": body["name"],
                    "projectId": "evaluation",
                    "revision": "r1",
                    "visibleSha256": digest(request.content),
                    "caseCount": 1,
                },
            )
        raise AssertionError((request.method, request.url))

    with ManagedClient(
        "http://contractor.test", "", transport=httpx.MockTransport(server)
    ) as client:
        receipt = import_projects(
            client,
            catalog,
            project_id="evaluation",
            dataset_id="source-small",
            suite_id="openapi-from-workspace",
            projects=["widget-service"],
            key="import-1",
        )
    assert receipt["caseCount"] == 1
    assert len(artifacts) == 1
    case = imported[0]["cases"][0]
    assert case["inputs"]["source"]["revision"] == "r-exact"
    assert case["outputs"] == {"openapi": {"mediaTypes": ["application/yaml"], "required": True}}
    assert imported[0]["privateChecks"] == []
    assert "evaluation" not in case
    raw = json.dumps(imported).encode()
    assert b"ground_truth" not in raw and b"assertions" not in raw
    with zipfile.ZipFile(io.BytesIO(next(iter(artifacts.values())))) as archive:
        assert archive.namelist() == ["README.md", "app.py", "pyproject.toml"]
    assert not any(request.url.path.endswith(("/runs", "/audits")) for request in requests)


def test_lost_create_response_replays_exact_request_and_key():
    observed = []

    def server(request):
        observed.append((request.content, request.headers["Idempotency-Key"]))
        if len(observed) == 1:
            raise httpx.ReadTimeout("response lost")
        return httpx.Response(
            201,
            json={"experimentId": "e1", "revision": 1, "state": "draft"},
            headers={"ETag": '"1"'},
        )

    with ManagedClient(
        "http://contractor.test", "", transport=httpx.MockTransport(server)
    ) as client:
        with pytest.raises(ContractorRequestError):
            client.create_native("evaluation", native_request(), key="create-1")
        receipt, etag = client.create_native("evaluation", native_request(), key="create-1")
    assert observed[0] == observed[1]
    assert receipt["state"] == "draft" and etag == '"1"'


@pytest.mark.parametrize("status", [409, 412, 422, 503])
def test_revision_and_storage_failures_are_explicit_without_blind_retries(status):
    observed = []

    def server(request):
        observed.append(request)
        assert request.headers["If-Match"] == '"3"'
        assert request.headers["Idempotency-Key"] == "start-1"
        return httpx.Response(status, json={"code": "eval_revision_conflict"})

    with ManagedClient(
        "http://contractor.test", "", transport=httpx.MockTransport(server)
    ) as client:
        with pytest.raises(ContractorRequestError) as caught:
            client.command(
                "e1",
                {"kind": "start", "planSha256": "sha256:" + "a" * 64},
                key="start-1",
                etag='"3"',
            )
        assert caught.value.status_code == status
    assert len(observed) == 1


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data.update(extra="PRIVATE_SENTINEL"),
        lambda data: data["draft"].update(repetitions=100),
        lambda data: data["draft"]["checks"][0].update(
            evaluator="human-review@1", parameters={"scope": "PRIVATE_SENTINEL"}
        ),
    ],
)
def test_invalid_or_oversized_authoring_fails_before_network(mutate):
    data = native_request()
    mutate(data)

    def server(request):
        raise AssertionError("invalid request reached network")

    with (
        ManagedClient(
            "http://contractor.test", "", transport=httpx.MockTransport(server)
        ) as client,
        pytest.raises(ValidationError),
    ):
        client.create_native("evaluation", data, key="create-1")


def test_capabilities_follow_every_page_and_reject_cursor_cycles():
    seen = []

    def server(request):
        cursor = request.url.params.get("cursor")
        seen.append(cursor)
        return httpx.Response(
            200,
            json={
                "controlModes": ["server", "external"],
                "executionKinds": ["workflow", "audit"],
                "checks": [],
                "importVersions": [],
                "bindings": [
                    {
                        "kind": "workflow",
                        "selector": f"workflow-{len(seen)}@1",
                        "available": True,
                        "reason": None,
                    }
                ],
                "page": {
                    "hasMore": cursor is None,
                    "nextCursor": "next" if cursor is None else None,
                },
            },
        )

    with ManagedClient(
        "http://contractor.test", "", transport=httpx.MockTransport(server)
    ) as client:
        assert len(client.capabilities()["bindings"]) == 2
    assert seen == [None, "next"]

    def cyclic(request):
        response = server(request)
        data = response.json()
        data["page"] = {"hasMore": True, "nextCursor": "next"}
        return httpx.Response(200, json=data)

    with (
        ManagedClient(
            "http://contractor.test", "", transport=httpx.MockTransport(cyclic)
        ) as client,
        pytest.raises(ContractorError, match="cursor"),
    ):
        client.capabilities()


@pytest.mark.parametrize(
    "raw", [b'{"x":"\\u0000"}', b'{"\\u0000":1}', b'{"x":"\\ud800"}', b'{"\\udfff":1}']
)
def test_current_codec_rejects_invalid_document_strings(raw):
    with pytest.raises(FormatError):
        parse_bytes(raw)


def test_cli_rejects_duplicate_keys_and_unknown_commands_without_network(tmp_path, capsys):
    request = tmp_path / "request.json"
    request.write_text('{"kind":"prepare","kind":"start"}')
    assert (
        main(
            [
                "managed",
                "command",
                "--api-url",
                "http://contractor.test",
                "--experiment-id",
                "e1",
                "--etag",
                '"1"',
                "--key",
                "prepare-1",
                "--request",
                str(request),
            ]
        )
        == 2
    )
    assert "invalid or unreadable" in capsys.readouterr().err


def test_current_request_example_matches_contract():
    validate(native_request(), "EvalCreateExperiment")
    invalid = copy.deepcopy(native_request())
    invalid["draft"]["privateChecks"] = []
    with pytest.raises(ValidationError):
        validate(invalid, "EvalCreateExperiment")
    example = Path(__file__).resolve().parents[1] / "examples/native-openapi.json"
    validate(parse_bytes(example.read_bytes()), "EvalCreateExperiment")


def test_suites_select_current_frozen_executable_contracts(catalog):
    current = json.loads(CONTRACT.read_text())["x-executables"]
    for suite in catalog.suites():
        if "profile" in suite.data:
            ref = suite.data["profile"]
            assert current[ref["name"] + "@" + ref["version"]]["kind"] == "audit"
        else:
            assert current[suite.data["workflow"]]["kind"] == "workflow"


def test_native_member_limit_with_a_realistic_matrix():
    sent = []

    def server(request):
        sent.append(request)
        return httpx.Response(201, json={"experimentId": "e1", "state": "draft", "revision": 1})

    request = native_request()
    request["draft"]["budgets"]["maxMembers"] = 1000
    request["draft"]["caseIds"] = [f"case-{i}" for i in range(500)]
    with ManagedClient(
        "http://contractor.test", "", transport=httpx.MockTransport(server)
    ) as client:
        client.create_native("evaluation", request, key="matrix-1")
        request["draft"]["caseIds"].append("case-500")
        with pytest.raises(ValidationError, match="matrix"):
            client.create_native("evaluation", request, key="matrix-2")
    assert len(sent) == 1


@pytest.mark.parametrize("name", ["nul-escape", "lone-surrogate"])
def test_shared_contractor_codec_fixtures_are_rejected(name):
    path = Path(__file__).parent / "fixtures/contractor-native" / (name + ".json")
    with pytest.raises(FormatError):
        parse_bytes(path.read_bytes())


@pytest.mark.parametrize(
    "suite_id,project",
    [
        ("audit-checklist-smoke", "widget-service"),
        ("audit-openapi-smoke", "widget-service"),
        ("taint-trace", "vulnyapi"),
    ],
)
def test_audit_and_trace_imports_keep_truth_private_and_use_native_contracts(
    catalog, suite_id, project
):
    current = json.loads(CONTRACT.read_text())["x-executables"]
    imports = []

    def server(request):
        if request.method == "GET" and "/versions/" in request.url.path:
            parts = request.url.path.split("/")
            return httpx.Response(200, json=current[parts[-3] + "@" + parts[-1]])
        if request.method == "GET":
            return httpx.Response(200, json={"kind": "evaluation"})
        if request.method == "PUT":
            return httpx.Response(
                201,
                json={
                    "artifact": {
                        "namespace": "eval-inputs",
                        "name": request.url.path.rsplit("/", 1)[-1],
                        "revision": "r1",
                    }
                },
            )
        body = json.loads(request.content)
        imports.append(body)
        return httpx.Response(
            201,
            json={
                "datasetId": body["datasetId"],
                "name": body["name"],
                "projectId": "evaluation",
                "revision": "r1",
                "visibleSha256": digest(request.content),
                "caseCount": len(body["cases"]),
            },
        )

    with ManagedClient(
        "http://contractor.test", "", transport=httpx.MockTransport(server)
    ) as client:
        import_projects(
            client,
            catalog,
            project_id="evaluation",
            dataset_id="source-small",
            suite_id=suite_id,
            projects=[project],
            key="import-1",
        )
    body = imports[0]
    validate(body, "EvalDatasetInput")
    assert body["privateChecks"] == []
    assert "expected_annotated" not in json.dumps(body)
    assert "expected_trace" not in json.dumps(body)
    assert "critical_operation" not in json.dumps(body)
    if suite_id.startswith("audit-"):
        assert len(body["cases"]) == 1
        assert body["cases"][0]["outputs"] == {
            "report": {"mediaTypes": ["application/json"], "required": True}
        }
        assert len(body["cases"][0]["inputs"]) == 2
    else:
        assert len(body["cases"]) > 1
        assert all("target" in case["task"]["parameters"] for case in body["cases"])
        assert all("workspace_diff" not in case["outputs"] for case in body["cases"])
