from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

import playground_evals.runner as runner_module
from playground_evals.catalog import Catalog
from playground_evals.results import write_result
from playground_evals.runner import ProjectRunOptions, run_project_suite


class FakeContractor:
    def __init__(self, expected_openapi: bytes):
        self.expected_openapi = expected_openapi
        self.uploaded_source = b""
        self.run_body: dict[str, Any] = {}

    def create_evaluation_project(self, **_: Any) -> dict[str, str]:
        return {"projectId": "project-1"}

    def put_project_artifact(self, _project_id: str, **values: Any) -> dict[str, str]:
        self.uploaded_source = values["data"]
        return {"namespace": values["namespace"], "name": values["name"], "revision": "r1"}

    def create_project_run(self, _project_id: str, **values: Any) -> dict[str, str]:
        self.run_body = values
        return {"runId": "run-1", "state": "running"}

    def wait_for_run(self, _run_id: str, **_: Any) -> dict[str, str]:
        return {"runId": "run-1", "state": "succeeded"}

    def download_output(self, _run_id: str, output: str) -> bytes:
        assert output == "openapi"
        return self.expected_openapi

    def download_run_artifact(self, _run_id: str, namespace: str, name: str) -> bytes:
        assert namespace == "analysis"
        if name == "dependencies":
            return b"FastAPI app.py:3; asyncpg pyproject.toml:4; httpx app.py:5"
        assert name == "project"
        return (
            b"GET /widgets/{widget_id}; POST /widgets; PostgreSQL; Inventory; "
            b"app.py:20 app.py:24 app.py:30 app.py:36 app.py:40"
        )


def test_project_runner_uses_v2_project_scope_and_external_truth(
    catalog: Catalog, tmp_path: Path, monkeypatch
) -> None:
    project = catalog.project("widget-service")
    expected = project.referenced("ground_truth", "openapi").read_bytes()
    client = FakeContractor(expected)
    monkeypatch.setattr(runner_module, "validate_openapi", lambda _data: [])
    monkeypatch.setattr(
        runner_module,
        "write_result",
        lambda _root, result: write_result(tmp_path, result),
    )
    outcome = run_project_suite(
        catalog,
        client,  # type: ignore[arg-type]
        project_id="widget-service",
        suite_id="openapi-from-workspace",
        options=ProjectRunOptions(),
    )
    assert outcome.result.outcome == "passed"
    assert outcome.result.score == 1
    assert client.run_body["workflow"] == "openapi-from-workspace@1"
    assert client.run_body["labels"]["purpose"] == "eval"
    assert client.run_body["artifacts"]["source"]["revision"] == "r1"
    assert len(outcome.result.meta["suite_sha256"]) == 64
    assert len(outcome.result.meta["project_manifest_sha256"]) == 64
    assert outcome.result.meta["runtime_labels"] == []
    with zipfile.ZipFile(io.BytesIO(client.uploaded_source)) as archive:
        assert sorted(archive.namelist()) == ["README.md", "app.py", "pyproject.toml"]
        assert all("ground-truth" not in name for name in archive.namelist())
    assert outcome.result_path.is_file()


def test_trace_runner_reads_the_stage_diff_as_an_artifact(catalog, tmp_path, monkeypatch):
    class TraceContractor(FakeContractor):
        def download_output(self, run_id, output):
            assert output == "taint_report"
            return b"The trace is retained in source annotations."

        def download_run_artifact(self, run_id, namespace, name):
            assert (namespace, name) == ("analysis", "workspace_diff")
            return (
                b"routers/notes.py search_notes\nservices/notes.py search\n"
                b"utils/security.py raw_query\n"
            )

    client = TraceContractor(b"")
    monkeypatch.setattr(
        runner_module, "write_result", lambda _root, result: write_result(tmp_path, result)
    )
    outcome = run_project_suite(
        catalog,
        client,
        project_id="vulnyapi",
        suite_id="taint-trace",
        options=ProjectRunOptions(case_id="notes-search-sqli"),
    )
    assert outcome.result.outcome == "passed"
    assert outcome.outputs["diff"]
    assert client.run_body["workflow"] == "taint-trace-from-workspace@1"
