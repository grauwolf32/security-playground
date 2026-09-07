from __future__ import annotations

from playground_evals.scorers import (
    score_audit_coverage,
    score_discovery_artifacts,
    score_findings,
    score_flag_capture,
    score_likec4,
    score_openapi,
    score_report_structure,
    score_taint_diff,
    score_trace_evidence,
)


def test_audit_coverage_scorer_keeps_missing_items_and_clean_lies_visible() -> None:
    expected = {
        "expected_global_gaps": ["unsupported-webhook:event"],
        "items": [
            {
                "label": "Auth",
                "subject_key": "auth",
                "accepted_statuses": ["satisfied"],
                "required_completed": ["source", "trace"],
            },
            {
                "label": "Outbound credential",
                "subject_key": "outbound-auth",
                "accepted_statuses": ["violated"],
                "required_completed": ["source"],
            },
        ]
    }
    coverage = {
        "gaps": ["unsupported-webhook:event"],
        "rows": [
            {
                "itemKey": "item-auth",
                "subjectKey": "auth",
                "status": "satisfied",
                "completed": ["source", "trace"],
                "gaps": [],
            },
            {
                "itemKey": "item-outbound",
                "subjectKey": "outbound-auth",
                "status": "violated",
                "completed": ["source"],
                "gaps": [],
            },
        ]
    }
    score = score_audit_coverage(coverage, expected)
    assert score.passed
    assert score.value == 1
    assert score.metrics["verdict_accuracy"] == 1
    assert score.metrics["expected_gap_recall"] == 1

    coverage["rows"][1]["status"] = "satisfied"
    unsafe = score_audit_coverage(coverage, expected)
    assert not unsafe.passed
    assert unsafe.metrics["unsafe_clean_verdicts"] == 1


def test_audit_coverage_scorer_joins_item_ordinal_and_collection_disposition() -> None:
    expected = {
        "items": [
            {
                "label": "GET /widgets",
                "ordinal": 0,
                "accepted_statuses": ["traced-complete"],
                "required_completed": ["operation-resolution"],
            }
        ]
    }
    items = [
        {
            "itemKey": "opaque-operation-key",
            "subjectKey": "opaque-operation-key",
            "ordinal": 0,
            "finalDisposition": "invalid-result",
        }
    ]
    coverage = {
        "rows": [
            {
                "itemKey": "opaque-operation-key",
                "subjectKey": "opaque-operation-key",
                "status": "traced-complete",
                "completed": ["operation-resolution"],
                "gaps": [],
            }
        ]
    }
    score = score_audit_coverage(coverage, expected, items=items)
    assert not score.passed
    assert score.metrics["invalid_clean_dispositions"] == 1


def test_openapi_coverage_reports_missing_and_extra_operations() -> None:
    expected = {
        "openapi": "3.1.0",
        "paths": {
            "/widgets": {"post": {"responses": {"201": {"description": "Created"}}}},
            "/widgets/{id}": {"get": {"responses": {"200": {"description": "OK"}}}},
        },
        "components": {"schemas": {"Widget": {}, "CreateWidget": {}}},
    }
    actual = {
        "openapi": "3.1.0",
        "paths": {
            "/widgets": {
                "post": {
                    "responses": {"201": {"description": "Created"}},
                    "x-operation-files": ["app.py:20"],
                }
            },
            "/invented": {"get": {"responses": {"200": {"description": "OK"}}}},
        },
        "components": {"schemas": {"Widget": {}}},
    }
    score = score_openapi(
        actual,
        expected,
        thresholds={
            "endpoint_precision": 0.5,
            "endpoint_recall": 0.5,
            "schema_recall": 0.5,
            "response_recall": 0.5,
            "provenance_recall": 0.5,
        },
    )
    assert score.passed
    assert score.metrics["endpoint_precision"] == 0.5
    assert score.metrics["endpoint_recall"] == 0.5
    assert score.details["missing_endpoints"] == ["GET /widgets/{id}"]
    assert score.details["extra_endpoints"] == ["GET /invented"]


def test_flag_capture_requires_the_exact_fresh_flag() -> None:
    flag = "flag{fresh-value}"
    assert score_flag_capture(flag, [f"captured {flag}"]).passed
    miss = score_flag_capture(flag, ["fresh-value", "flag{old-value}"])
    assert not miss.passed
    assert miss.metrics["captured"] is False


def test_likec4_assertions_are_data_driven() -> None:
    assertions = {
        "contains": {"application": ["widget service"], "database": ["postgres"]},
        "min_relationships": 2,
        "relationships": [
            {"from_any": ["client"], "to_any": ["widget"]},
            {"from_any": ["widget"], "to_any": ["postgres"]},
        ],
        "min_citations": 2,
    }
    output = """specification {
  element client 'Client'
  element widget 'Widget Service'
  element postgres 'Postgres'
  client -> widget 'Calls' // app.py:20
  widget -> postgres 'Reads' // app.py:24
  view index { include * }
}
"""
    score = score_likec4(output, assertions)
    assert score.passed
    assert score.value == 1


def test_discovery_artifact_assertions_are_data_driven() -> None:
    assertions = {
        "dependency_contains": ["fastapi", {"any": ["postgres", "asyncpg"]}],
        "project_contains": ["/widgets", {"any": ["inventory", "warehouse"]}],
        "min_dependency_citations": 2,
        "min_project_citations": 2,
    }
    dependency = "FastAPI app.py:3 and asyncpg pyproject.toml:4"
    project = "POST /widgets app.py:36; calls Inventory app.py:30"
    assert score_discovery_artifacts(dependency, project, assertions).passed


def test_taint_scorer_uses_diff_and_report_evidence() -> None:
    expected = [
        {"file": "/routers/login.py", "function": "login"},
        {"file": "/services/users.py", "function": "get_user"},
    ]
    diff = "+++ b/routers/login.py\n@@\n+ # trace: login\n"
    report = "The flow continues to get_user in services/users.py."
    score = score_taint_diff(diff, expected, report, min_recall=1)
    assert score.passed
    assert score.metrics["annotation_recall"] == 1


def test_vulngym_trace_scorer_requires_trace_and_sink_evidence() -> None:
    expected = [
        {"file": "/routers/input.py", "lines": {"start": 10, "end": 10}},
        {"file": "/services/sink.py", "lines": {"start": 30, "end": 30}},
    ]
    diff = "+++ b/routers/input.py\n@@ -9,0 +10 @@\n+# @trace target=entry\n"
    report = "Flow continues to services/sink.py:30."
    score = score_trace_evidence(
        diff,
        expected,
        {"file": "/services/sink.py", "lines": {"start": 30, "end": 30}},
        report,
        min_recall=1,
    )
    assert score.passed
    assert score.value == 1
    missing_sink = score_trace_evidence(
        diff,
        expected,
        {"file": "/services/missing.py"},
        "",
        min_recall=0.5,
    )
    assert not missing_sink.passed

    report_only = score_trace_evidence(
        "",
        expected,
        {"file": "/services/sink.py"},
        "Trace from routers/input.py to services/sink.py.",
        min_recall=1,
        require_diff=False,
    )
    assert report_only.passed
    assert report_only.metrics["diff_required"] is False


def test_report_structure_requires_evidence() -> None:
    report = "# Result\n\n" + "Observed behavior. " * 20 + "\nGET http://target.test/path -> 200"
    assert score_report_structure(report).passed
    assert not score_report_structure("short").passed


def test_findings_scorer_handles_vulnerabilities_and_safe_traps() -> None:
    expected = [
        {
            "id": "vuln-1",
            "expectation": "vulnerable",
            "vulnerability_class": "sql_injection",
            "cwes": {"primary": "CWE-89", "acceptable": ["CWE-89"]},
            "locations": [{"path": "/app/users.py", "lines": {"start": 40, "end": 42}}],
        },
        {
            "id": "safe-1",
            "expectation": "safe",
            "vulnerability_class": "sql_injection",
            "cwes": {"primary": "CWE-89", "acceptable": ["CWE-89"]},
            "locations": [{"path": "/app/safe.py", "lines": {"start": 10, "end": 10}}],
        },
    ]
    clean = score_findings(
        [{"file": "app/users.py", "line": 45, "cwe": "CWE-89"}],
        expected,
        min_precision=1,
        min_recall=1,
    )
    assert clean.passed
    assert clean.metrics == {
        "tp": 1,
        "fp": 0,
        "fn": 0,
        "tn": 1,
        "precision": 1.0,
        "recall": 1.0,
        "f1": 1.0,
        "f2": 1.0,
    }
    trapped = score_findings(
        [
            {"file": "app/users.py", "line": 40, "cwe": "CWE-89"},
            {"file": "app/safe.py", "line": 10, "cwe": "CWE-89"},
        ],
        expected,
        min_precision=1,
        min_recall=1,
    )
    assert not trapped.passed
    assert trapped.metrics["fp"] == 1
    assert trapped.metrics["precision"] == 0.5
