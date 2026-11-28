from __future__ import annotations

import json
from pathlib import Path

import pytest

from playground_evals.archive import archive_file_names, build_source_archive
from playground_evals.compat import LegacyDocument, LegacyResult, convert_result, convert_suite
from playground_evals.formats import (
    FormatError,
    digest,
    execution_projection,
    freeze_record,
    json_bytes,
    load_document,
    resolve_bytes,
)
from playground_evals.results import read_result


def result_bytes(**changes) -> bytes:
    return (
        json.dumps(
            {
                "schema_version": "playground.result/v1",
                "run_id": "20260101-random-local-id",
                "suite": "trace",
                "subject": "same-case",
                "started_at": "2026-01-01T00:00:00Z",
                "finished_at": "2026-01-01T00:00:20Z",
                "outcome": "failed",
                "score": 0.3,
                "contractor_audit_id": "opaque audit/ID@not-a-key",
                "contractor_run_ids": ["opaque/second", "opaque/first"],
                "metrics": {"total_tokens": 12},
                "failures": [{"code": "quality", "message": "missing"}],
                "meta": {"sample": 2, "experiment_id": "unproven", "state": "succeeded"},
                **changes,
            },
            indent=2,
        ).encode()
        + b"\n"
    )


def blob(resource, raw, media_type="application/json"):
    return {
        "resource": resource,
        "sha256": digest(raw),
        "size_bytes": len(raw),
        "media_type": media_type,
    }


def case_record(identifier="widget", expected=None, assertions=None, inputs=None):
    return freeze_record(
        {
            "schema_version": "playground.case/v2",
            "id": identifier,
            "task": {
                "kind": "api-documentation",
                "objective": "Document the implemented public HTTP API from source evidence.",
                "parameters": {},
            },
            "inputs": inputs or {},
            "requires": [],
            "outputs": {"document": {"media_types": ["application/yaml"], "required": True}},
            "evaluation": {"ground_truth": expected or {}, "assertions": assertions or {}},
            "provenance": {"sources": []},
        }
    )


def simple_suite(**changes) -> bytes:
    return json_bytes(
        {
            "schema_version": "playground.suite/v1",
            "id": "example",
            "adapter": "contractor-v2",
            "workflow": "example@1",
            "requires": [],
            "run": {"outputs": {"report": "report"}},
            "scoring": {"scorer": "report-structure@1"},
            **changes,
        }
    )


def test_every_existing_suite_preserves_selection_binding_and_bytes(catalog) -> None:
    for suite in catalog.suites():
        before = suite.path.read_bytes()
        converted = catalog.legacy_suite(suite.id, binding_id="legacy", connection="local")
        again = convert_suite(before, binding_id="legacy", connection="local")
        assert converted == again
        assert converted.source.raw == suite.path.read_bytes() == before
        assert converted.source.sha256 == digest(before)
        assert converted.scoring == suite.data["scoring"]
        assert converted.selection["requires"] == suite.data.get("requires", [])
        assert converted.selection.get("expected") == suite.data["scoring"].get("expected")
        assert not converted.unsupported_fields
        binding = converted.binding.data
        assert binding["provider"] == "contractor@1"
        assert binding["connection"] == "local"
        assert binding["capabilities"] == []  # Names are not proof of capability.
        assert "scoring" not in binding and "expected" not in json.dumps(binding)
        if suite.data["adapter"] == "contractor-v2":
            assert binding["settings"]["workflow"] == suite.data["workflow"]
            assert binding["settings"]["mode"] == "workflow"
            assert {
                role: item["name"]
                for role, item in binding["output_mapping"].items()
                if item["kind"] == "run_output"
            } == suite.data["run"]["outputs"]
            assert {
                role: {"namespace": item["namespace"], "name": item["name"]}
                for role, item in binding["output_mapping"].items()
                if item["kind"] == "run_artifact"
            } == suite.data["run"].get("artifacts", {})
            assert converted.selection["inputs"] == suite.data["run"].get("inputs", {})
        else:
            assert binding["settings"]["audit_profile"] == suite.data["profile"]
            assert binding["settings"]["scope"] == suite.data["audit"].get("scope", {})
            assert converted.selection["inputs"] == suite.data["audit"]["inputs"]
            for role, mapping in binding["input_mapping"].items():
                original = suite.data["audit"]["inputs"][role]
                assert mapping == {
                    "slot": role,
                    "namespace": original["namespace"],
                    "media_type": original["media_type"],
                }


def test_materialized_suite_retains_real_inputs_expected_thresholds_and_packaging(catalog) -> None:
    project = catalog.project("widget-service")
    retained = catalog.legacy_project(project.id)
    assert retained.raw == project.path.read_bytes()
    assert retained.data["source"] == project.source
    archive = build_source_archive(
        project.directory / project.source["path"], project.source["exclude"]
    )
    expected = project.referenced("ground_truth", "openapi").read_bytes()
    supporting = project.referenced("assertions", "discovery").read_bytes()
    resources = {
        "inputs/source.zip": archive.data,
        "private/expected.yaml": expected,
        "private/supporting.yaml": supporting,
    }
    converted = catalog.legacy_suite(
        "openapi-from-workspace", binding_id="workspace", connection="local"
    )
    case = case_record(
        expected={"expected": blob("private/expected.yaml", expected, "application/yaml")},
        assertions={"supporting": blob("private/supporting.yaml", supporting, "application/yaml")},
        inputs={"source": blob("inputs/source.zip", archive.data, "application/zip")},
    )
    suite = converted.freeze_suite(
        {"cases/widget.json": case}, scorer_implementation_sha256=digest(b"explicit-scorer-build")
    )
    resources["cases/widget.json"] = case.raw
    resources[converted.source.ref["resource"]] = converted.source.raw
    check = suite.data["scoring"]["checks"][0]
    assert check["scorer"] == converted.scoring["scorer"]
    assert check["parameters"]["thresholds"] == converted.scoring["thresholds"]
    assert check["parameters"]["validators"] == ["vacuum"]
    assert check["parameters"]["supporting_assertions_role"] == "supporting"
    assert check["ground_truth_role"] == "expected"
    assert resolve_bytes(suite.data["cases"][0], resources) == case.raw
    assert resolve_bytes(suite.data["provenance"]["sources"][0], resources) == converted.source.raw
    assert resolve_bytes(case.data["evaluation"]["ground_truth"]["expected"], resources) == expected
    projected = execution_projection(case)
    assert projected["task"]["objective"] == converted.selection["objective"]
    assert "private/" not in json.dumps(projected)
    assert not any(
        "ground-truth" in name or "assertions" in name for name in archive_file_names(archive.data)
    )
    assert suite == converted.freeze_suite(
        {"cases/widget.json": case}, scorer_implementation_sha256=digest(b"explicit-scorer-build")
    )


def test_portable_selection_keeps_explicit_case_order_and_rejects_missing_truth(catalog) -> None:
    converted = catalog.legacy_suite("openapi-from-workspace", binding_id="a", connection="local")
    with pytest.raises(FormatError, match="output_missing"):
        converted.freeze_suite(
            {"case.json": case_record()}, scorer_implementation_sha256=digest(b"pin")
        )
    simple = convert_suite(simple_suite(), binding_id="a", connection="local")
    first, second = case_record("b"), case_record("a")
    suite = simple.freeze_suite(
        {"b.json": first, "a.json": second}, scorer_implementation_sha256=digest(b"pin")
    )
    assert [ref["resource"] for ref in suite.data["cases"]] == ["b.json", "a.json"]
    with pytest.raises(FormatError, match="duplicate legacy case"):
        simple.freeze_suite(
            {"a.json": first, "b.json": first}, scorer_implementation_sha256=digest(b"pin")
        )
    with pytest.raises(FormatError):
        simple.freeze_suite({"b.json": first}, scorer_implementation_sha256="unknown")


def test_unknown_extensions_are_retained_privately_and_block_silent_suite_conversion() -> None:
    raw = simple_suite(
        secret_future={"value": "PRIVATE_SENTINEL"},
        run={"outputs": {"report": "report"}, "future_policy": {"token": "PRIVATE_SENTINEL"}},
    )
    converted = convert_suite(raw, binding_id="a", connection="local")
    assert converted.source.raw == raw
    assert converted.unsupported_fields == ("run.future_policy", "secret_future")
    assert converted.diagnostics == ("legacy_extension_unsupported",)
    assert b"PRIVATE_SENTINEL" not in converted.binding.raw
    with pytest.raises(FormatError, match="legacy_extension_unsupported"):
        converted.freeze_suite(
            {"case.json": case_record()}, scorer_implementation_sha256=digest(b"pin")
        )


def test_provider_scan_rules_stay_in_binding() -> None:
    scoring = {
        "scorer": "flag-capture@1",
        "scan": {"artifact_namespaces": ["security"]},
        "exclude_namespaces": ["inputs"],
    }
    converted = convert_suite(simple_suite(scoring=scoring), binding_id="a", connection="local")
    assert converted.binding.data["settings"]["evidence_selection"] == {
        key: scoring[key] for key in ("scan", "exclude_namespaces")
    }
    suite = converted.freeze_suite(
        {"case.json": case_record()}, scorer_implementation_sha256=digest(b"pin")
    )
    assert suite.data["scoring"]["checks"][0]["parameters"] == {}
    assert converted.scoring == scoring


@pytest.mark.parametrize("outcome,score", [("passed", 1), ("failed", 0.3), ("harness_error", 0)])
def test_legacy_quality_never_becomes_execution_state_usage_or_pairing(outcome, score) -> None:
    raw = result_bytes(outcome=outcome, score=score)
    result = convert_result(raw, connection_id="local")
    assert result.source.raw == raw and result.source.sha256 == digest(raw)
    assert result.assessment["outcome"] == outcome and result.assessment["score"] == score
    assert result.assessment["metrics"] == {"total_tokens": 12}
    assert result.execution["state"] == "unknown"
    assert result.execution["started_at"] is result.execution["finished_at"] is None
    assert [ref["id"] for ref in result.execution["refs"]] == [
        "opaque audit/ID@not-a-key",
        "opaque/second",
        "opaque/first",
    ]
    assert all(ref["connection_id"] == "local" for ref in result.execution["refs"])
    assert result.identity["pairing"] == "legacy-unpaired"
    assert all(value is None for name, value in result.identity.items() if name != "pairing")
    assert all(
        measure["value"] is None and measure["completeness"] == "unavailable"
        for measure in result.usage.values()
    )
    assert ("legacy_evaluator_error" in result.diagnostics) == (outcome == "harness_error")
    with pytest.raises(FormatError, match="legacy_unpaired"):
        result.require_paired()


def test_legacy_connection_and_extension_data_are_explicitly_unknown() -> None:
    result = convert_result(
        result_bytes(new_metrics={"spend": 123}, contractor_run_id="run?opaque")
    )
    assert result.source.data["new_metrics"] == {"spend": 123}
    assert result.unsupported_fields == ("new_metrics",)
    assert "legacy_extension_unsupported" in result.diagnostics
    assert "legacy_connection_unknown" in result.diagnostics
    assert result.execution["refs"][0]["connection_id"] is None
    refs = result.execution["refs"]
    refs.clear()
    assert len(result.execution["refs"]) == 4
    data = result.source.data
    data["outcome"] = "passed"
    assert result.assessment["outcome"] == "failed"


def test_result_reader_dispatches_only_explicit_versions(tmp_path: Path) -> None:
    path = tmp_path / "result.json"
    raw = result_bytes()
    path.write_bytes(raw)
    assert isinstance(read_result(path), LegacyResult)
    assert path.read_bytes() == raw
    portable = Path(__file__).parent / "fixtures/portable-v2/worked/result-0.json"
    assert read_result(portable) == load_document(portable.read_bytes())
    for version in (None, "playground.result/v9", "playground.suite/v1"):
        path.write_bytes(result_bytes(schema_version=version))
        with pytest.raises(FormatError, match="schema_version_unsupported"):
            read_result(path)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"schema_version":"playground.result/v1","score":0,"score":1}',
        b"schema_version: playground.result/v1\nx: &x [one]\ny: *x",
        b'{"schema_version":"playground.result/v1","score":NaN}',
        b'{"schema_version":[]}',
        b'{"schema_version":"playground.result/v99"}',
    ],
)
def test_legacy_reader_does_not_guess_or_silently_parse_ambiguous_data(raw) -> None:
    with pytest.raises(FormatError):
        LegacyDocument(raw)


@pytest.mark.parametrize(
    "changes", [{"score": True}, {"outcome": []}, {"score": 2}, {"contractor_run_ids": "run"}]
)
def test_invalid_known_result_fields_fail(changes) -> None:
    with pytest.raises(FormatError):
        convert_result(result_bytes(**changes))


def test_audit_conversion_preserves_profile_mapping_and_hidden_expected_without_item_guessing():
    raw = json_bytes(
        {
            "schema_version": "playground.suite/v1",
            "id": "audit",
            "adapter": "contractor-v2-audit",
            "profile": {"name": "openapi-operation-trace", "version": "3"},
            "audit": {
                "scope": {"target": "fixture"},
                "inputs": {
                    "openapi": {
                        "from": "project.inputs.audit_openapi",
                        "namespace": "eval-inputs",
                        "media_type": "application/yaml",
                    }
                },
            },
            "scoring": {
                "scorer": "audit-coverage@1",
                "expected": "project.ground_truth.audit_openapi",
                "thresholds": {"verdict_accuracy": 0.75, "item_recall": 1},
            },
        }
    )
    converted = convert_suite(raw, binding_id="audit", connection="local")
    record = case_record(
        expected={"expected": blob("private/truth.json", b'{"opaque_item":"GET /x"}')}
    )
    suite = converted.freeze_suite(
        {"case.json": record}, scorer_implementation_sha256=digest(b"scorer")
    )
    assert suite.data["scoring"]["checks"][0]["parameters"]["thresholds"] == {
        "verdict_accuracy": 0.75,
        "item_recall": 1,
    }
    assert converted.binding.data["settings"] == {
        "mode": "audit",
        "audit_profile": {"name": "openapi-operation-trace", "version": "3"},
        "scope": {"target": "fixture"},
    }
    assert b"ground_truth" not in converted.binding.raw
    assert b"GET /x" not in converted.binding.raw
    assert converted.selection["inputs"]["openapi"]["from"] == "project.inputs.audit_openapi"


def test_original_yaml_comments_and_flow_yaml_media_type_survive():
    raw = b"# retained comment\nschema_version: playground.target/v1\nid: target\n"
    retained = LegacyDocument(raw)
    assert retained.raw == raw
    assert retained.sha256 != digest(json_bytes(retained.data))
    assert retained.ref["media_type"] == "application/yaml"
    flow = LegacyDocument(b"{schema_version: playground.project/v1, id: sample}")
    assert flow.ref["media_type"] == "application/yaml"


@pytest.mark.parametrize(
    "changes",
    [
        {"adapter": "unknown"},
        {"audit": {}},
        {"requires": "source"},
        {"scoring": {"scorer": "x@1", "expected": {"bad": "selector"}}},
    ],
)
def test_unsupported_or_malformed_suite_cannot_silently_convert(changes):
    with pytest.raises(FormatError):
        convert_suite(simple_suite(**changes), binding_id="a", connection="local")
