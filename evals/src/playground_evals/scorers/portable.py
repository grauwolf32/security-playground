"""Explicit scorer registrations wrapping existing domain functions.

Portable v2 wrappers correct unavailable denominators while legacy functions keep
their original scalar/threshold behavior. They do not call an LLM or live oracle.
"""

from __future__ import annotations

import importlib.metadata
from pathlib import Path

from ..adapters.base import require
from ..adapters.bindings import TEXT, obj
from ..assessments import Judgment, Scorer, ScoringInput, metric, ratio
from ..formats import FormatError, ScorerRegistration, digest, json_bytes, parse_bytes
from . import audit, base, discovery, findings, likec4, openapi, taint, trace_evidence

EMPTY = obj({})
FRACTION = {"type": "number", "minimum": 0, "maximum": 1}


def thresholds(names):
    return obj({"thresholds": obj(dict.fromkeys(names.split(), FRACTION))})


STRINGS = {"type": "array", "items": TEXT, "maxItems": 10000}
LOCATION = obj(
    {"file": TEXT, "path": TEXT, "function": TEXT, "line": {"type": "integer", "minimum": 1}}
)
TRACE_EXPECTED = obj(
    {
        "trace": {"type": "array", "items": LOCATION, "maxItems": 10000},
        "critical_operation": LOCATION,
    },
    ("trace", "critical_operation"),
)


def parsed(raw):
    # Bounded duplicate-key/alias-safe parser shared with portable documents.
    try:
        return parse_bytes(raw)
    except FormatError as error:
        raise FormatError("output_invalid", "output is not a bounded valid document") from error


def from_score(score, *, ratios=None, names=None):
    values = []
    for name, value in score.metrics.items():
        if names is not None and name not in names:
            continue
        if name in (ratios or {}):
            numerator, denominator = ratios[name]
            values.append(ratio(name, numerator, denominator))
        elif isinstance(value, (int, float, bool)):
            values.append(
                metric(
                    name,
                    int(value) if isinstance(value, bool) else value,
                    "boolean" if isinstance(value, bool) else "count",
                )
            )
    return Judgment(
        "pass" if score.passed else "fail",
        None if score.passed else "quality requirements failed",
        tuple(values),
        tuple(f.as_dict() for f in score.failures),
    )


def findings_check(data: ScoringInput):
    actual = parsed(data.outputs["findings"])
    require(
        isinstance(actual, dict)
        and isinstance(actual.get("findings"), list)
        and all(isinstance(row, dict) for row in actual["findings"]),
        "invalid normalized findings",
        "output_invalid",
    )
    score = findings.score_findings(
        actual["findings"], data.expected["findings"], **data.parameters
    )
    tp, fp, fn = (score.metrics[key] for key in ("tp", "fp", "fn"))
    ratios = {
        "precision": (tp, tp + fp),
        "recall": (tp, tp + fn),
        "f1": (2 * tp, 2 * tp + fp + fn),
        "f2": (5 * tp, 5 * tp + fp + 4 * fn),
    }
    if tp + fn == 0:
        # A clean fixture still requires zero false positives; no forced finding.
        score.failures = []
        score.require(fp == 0, "findings.false_positive", "safe fixture has reported findings")
    return from_score(score, ratios=ratios)


def openapi_check(data: ScoringInput):
    actual = parsed(data.outputs["openapi"])
    require(isinstance(actual, dict), "invalid normalized OpenAPI", "output_invalid")
    expected = data.expected
    score = openapi.score_openapi(actual, expected, thresholds=data.parameters.get("thresholds"))
    actual_ops, expected_ops = openapi._operations(actual), openapi._operations(expected)
    matched = len(actual_ops & expected_ops)
    expected_schemas = openapi._schemas(expected)
    secured = secured_expected = responses = provenance = 0
    for method, path in expected_ops:
        actual_path, operation = openapi._operation(actual, method, path)
        _, expected_operation = openapi._operation(expected, method, path)
        responses += bool(isinstance(operation.get("responses"), dict) and operation["responses"])
        provenance += bool(
            operation.get("x-operation-files") or actual_path.get("x-operation-files")
        )
        if openapi._nonempty_list(expected_operation.get("security")) or openapi._nonempty_list(
            expected.get("security")
        ):
            secured_expected += 1
            secured += bool(
                openapi._nonempty_list(operation.get("security"))
                or openapi._nonempty_list(actual.get("security"))
            )
    ratios = {
        "endpoint_precision": (matched, len(actual_ops)),
        "endpoint_recall": (matched, len(expected_ops)),
        "schema_recall": (len(openapi._schemas(actual) & expected_schemas), len(expected_schemas)),
        "response_recall": (responses, len(expected_ops)),
        "provenance_recall": (provenance, len(expected_ops)),
        "security_recall": (secured, secured_expected),
    }
    if not expected_ops:
        zero_metrics = {name for name, (_, total) in ratios.items() if total == 0}
        score.failures = [
            f for f in score.failures if f.code.removeprefix("openapi.") not in zero_metrics
        ]
        score.require(
            not actual_ops,
            "openapi.false_positive",
            "empty operation fixture has invented operations",
        )
    return from_score(score, ratios=ratios)


def likec4_check(data: ScoringInput):
    score = likec4.score_likec4(data.outputs["likec4"], data.expected)
    return from_score(score)


def trace_check(data: ScoringInput):
    score = trace_evidence.score_trace_evidence(
        data.outputs["diff"],
        data.expected["trace"],
        data.expected["critical_operation"],
        data.outputs["report"],
        **data.parameters,
    )
    expected_count = score.metrics["expected_trace_files"]
    result = from_score(
        score,
        ratios={
            "trace_file_recall": (score.metrics["matched_trace_files"], expected_count),
            "changed_path_precision": (
                len(set(score.details["changed_paths"]) & set(score.details["matched"])),
                score.metrics["changed_files"],
            ),
        },
    )
    if not expected_count:
        return Judgment("not_applicable", "fixture has no trace nodes", result.metrics)
    return result


def taint_check(data: ScoringInput):
    score = taint.score_taint_diff(
        data.outputs["diff"],
        data.expected["annotations"],
        data.outputs["report"],
        **data.parameters,
    )
    result = from_score(
        score,
        ratios={
            "annotation_recall": (
                score.metrics["matched_annotations"],
                score.metrics["expected_annotations"],
            )
        },
    )
    if not data.expected["annotations"]:
        return Judgment("not_applicable", "fixture has no expected annotations", result.metrics)
    return result


def audit_check(data: ScoringInput):
    # The adapter supplies this neutral projection. No provider naming or
    # canonical operation-key construction occurs in this check.
    coverage = parsed(data.outputs["coverage"])
    require(
        isinstance(coverage, dict) and isinstance(coverage.get("rows"), list),
        "invalid normalized coverage",
        "output_invalid",
    )
    score = audit.score_audit_coverage(
        coverage, data.expected, thresholds=data.parameters.get("thresholds")
    )
    counts = score.metrics
    expected_rows = data.expected["items"]
    completed_total = sum(len(row.get("required_completed", [])) for row in expected_rows)
    gap_total = len(data.expected.get("expected_global_gaps", [])) + sum(
        len(row.get("expected_gaps", [])) for row in expected_rows
    )
    completed_missing = sum(
        len(row.get("missing_completed", [])) for row in score.details["classifications"]
    )
    gaps_missing = len(score.details["missing_global_gaps"]) + sum(
        len(row.get("missing_gaps", [])) for row in score.details["classifications"]
    )
    for expected, actual in zip(expected_rows, score.details["classifications"], strict=True):
        if actual["classification"] == "missing":
            completed_missing += len(expected.get("required_completed", []))
            gaps_missing += len(expected.get("expected_gaps", []))
    correct = sum(row["classification"] == "correct" for row in score.details["classifications"])
    ratios = {
        "item_precision": (counts["represented_items"], counts["actual_items"]),
        "item_recall": (counts["represented_items"], counts["expected_items"]),
        "item_f1": (
            2 * counts["represented_items"],
            counts["actual_items"] + counts["expected_items"],
        ),
        "verdict_accuracy": (correct, counts["expected_items"]),
        "evidence_recall": (completed_total - completed_missing, completed_total),
        "expected_gap_recall": (gap_total - gaps_missing, gap_total),
    }
    return from_score(score, ratios=ratios)


def report_check(data: ScoringInput):
    return from_score(discovery.score_report_structure(data.outputs["report"]))


def registered(
    name, evaluate, parameters, outputs, expected, metrics, *, modules=(), accepts_partial=False
):
    root = Path(__file__).parent
    paths = {
        Path(__file__),
        Path(base.__file__),
        root.parent / "assessments.py",
        root.parent / "formats.py",
    }
    paths.update(Path(module.__file__) for module in modules)
    resources, sources = {}, {}
    for path in sorted(paths):
        raw = path.read_bytes()
        resource = f"private/scorer-sources/{digest(raw)[7:]}/{path.name}"
        resources[resource] = raw
        sources[path.name] = {"resource": resource, "sha256": digest(raw)}
    manifest = json_bytes(
        {
            "scorer": name,
            "sources": sources,
            "dependencies": {
                name: importlib.metadata.version(name) for name in ("PyYAML", "jsonschema")
            },
            "parameters_schema": parameters,
            "outputs": outputs,
            "expected_schema": expected,
            "metrics": metrics,
            "accepts_partial": accepts_partial,
        }
    )
    pin = digest(manifest)
    resources[f"private/scorers/{pin[7:]}.json"] = manifest
    return Scorer(
        ScorerRegistration(
            pin,
            parameters,
            {role: frozenset(media) for role, media in outputs.items()},
            expected,
            accepts_partial,
            metrics,
        ),
        evaluate,
        resources,
    )


def builtins():
    # Expected schemas copy the existing dataset contracts, not provider payloads.
    schemas = Path(__file__).parent / "expected_schemas"

    def schema(name):
        return parsed((schemas / name).read_bytes())

    def count(names):
        return dict.fromkeys(names.split(), "count")

    def ratio_units(names):
        return dict.fromkeys(names.split(), "ratio")

    def boolean(names):
        return dict.fromkeys(names.split(), "boolean")

    from . import evidence

    specs = {
        "evidence-support@1": (
            evidence.score_support,
            EMPTY,
            {"claims": ["application/json"]},
            evidence.EXPECTED,
            ratio_units("support_recall support_precision"),
            (evidence,),
        ),
        "findings@2": (
            findings_check,
            obj({"min_precision": FRACTION, "min_recall": FRACTION}),
            {"findings": ["application/json"]},
            schema("findings.json"),
            {**count("tp fp fn tn"), **ratio_units("precision recall f1 f2")},
            (findings,),
        ),
        "openapi-coverage@2": (
            openapi_check,
            thresholds(
                "endpoint_precision endpoint_recall schema_recall response_recall "
                "provenance_recall security_recall"
            ),
            {"openapi": ["application/json", "application/yaml"]},
            schema("openapi.json"),
            {
                **count("expected_endpoints actual_endpoints"),
                **ratio_units(
                    "endpoint_precision endpoint_recall schema_recall response_recall "
                    "provenance_recall security_recall"
                ),
            },
            (openapi,),
        ),
        "likec4-assertions@1": (
            likec4_check,
            EMPTY,
            {"likec4": ["text/plain", "text/x-likec4"]},
            schema("likec4.json"),
            count("predicates_passed predicates_total relationships citations"),
            (likec4,),
        ),
        "trace-file-coverage@2": (
            trace_check,
            obj({"min_recall": FRACTION, "require_diff": {"type": "boolean"}}),
            {"diff": ["text/plain", "text/x-diff"], "report": ["text/markdown", "text/plain"]},
            TRACE_EXPECTED,
            {
                **count("expected_trace_files matched_trace_files changed_files"),
                **ratio_units("trace_file_recall changed_path_precision"),
                **boolean("sink_evidence diff_nonempty diff_required"),
            },
            (trace_evidence,),
        ),
        "taint-diff@2": (
            taint_check,
            obj({"min_recall": FRACTION}),
            {"diff": ["text/plain", "text/x-diff"], "report": ["text/markdown", "text/plain"]},
            obj(
                {"annotations": {"type": "array", "items": LOCATION, "maxItems": 10000}},
                ("annotations",),
            ),
            {
                **count("expected_annotations matched_annotations"),
                **ratio_units("annotation_recall"),
                **boolean("diff_nonempty"),
            },
            (taint,),
        ),
        "audit-coverage@2": (
            audit_check,
            thresholds(
                "item_precision item_recall verdict_accuracy evidence_recall expected_gap_recall"
            ),
            {"coverage": ["application/json"]},
            schema("audit.json"),
            {
                **count(
                    "expected_items actual_items represented_items unexpected_items "
                    "unsafe_clean_verdicts missing_rationales invalid_clean_dispositions"
                ),
                **ratio_units(
                    "item_precision item_recall item_f1 verdict_accuracy "
                    "evidence_recall expected_gap_recall"
                ),
            },
            (audit,),
        ),
        "report-structure@1": (
            report_check,
            EMPTY,
            {"report": ["text/markdown", "text/plain"]},
            None,
            count("bytes headings evidence_markers"),
            (discovery,),
        ),
    }
    return {
        name: registered(name, fn, parameters, outputs, expected, metrics, modules=modules)
        for name, (fn, parameters, outputs, expected, metrics, modules) in specs.items()
    }
