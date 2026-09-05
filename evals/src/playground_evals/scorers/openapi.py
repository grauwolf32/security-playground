from __future__ import annotations

from typing import Any

import yaml

from .base import Failure, Score

HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


def _document(value: bytes | str | dict[str, Any]) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    try:
        parsed = yaml.safe_load(value)
    except yaml.YAMLError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _operations(document: dict[str, Any]) -> set[tuple[str, str]]:
    result: set[tuple[str, str]] = set()
    paths = document.get("paths")
    if not isinstance(paths, dict):
        return result
    for path, item in paths.items():
        if not isinstance(path, str) or not isinstance(item, dict):
            continue
        for method, operation in item.items():
            if str(method).lower() in HTTP_METHODS and isinstance(operation, dict):
                result.add((str(method).upper(), path))
    return result


def _schemas(document: dict[str, Any]) -> set[str]:
    components = document.get("components")
    if not isinstance(components, dict) or not isinstance(components.get("schemas"), dict):
        return set()
    return {str(name) for name in components["schemas"]}


def _operation(
    document: dict[str, Any], method: str, path: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    paths = document.get("paths", {})
    path_item = paths.get(path, {}) if isinstance(paths, dict) else {}
    if not isinstance(path_item, dict):
        return {}, {}
    operation = path_item.get(method.lower(), {})
    return path_item, operation if isinstance(operation, dict) else {}


def _nonempty_list(value: Any) -> bool:
    return isinstance(value, list) and bool(value)


def _ratio(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else 1.0


def score_openapi(
    actual: bytes | str | dict[str, Any],
    expected: bytes | str | dict[str, Any],
    *,
    thresholds: dict[str, float] | None = None,
) -> Score:
    limits = {
        "endpoint_precision": 0.5,
        "endpoint_recall": 0.6,
        "schema_recall": 0.3,
        "response_recall": 0.8,
        "provenance_recall": 0.6,
        "security_recall": 0.8,
        **(thresholds or {}),
    }
    actual_document = _document(actual)
    expected_document = _document(expected)
    if actual_document is None:
        return Score(0.0, failures=[Failure("openapi.parse", "output is not valid YAML/JSON")])
    if expected_document is None:
        return Score(0.0, failures=[Failure("expected.parse", "expected OpenAPI is invalid")])

    actual_ops = _operations(actual_document)
    expected_ops = _operations(expected_document)
    matched_ops = actual_ops & expected_ops
    endpoint_precision = _ratio(len(matched_ops), len(actual_ops))
    endpoint_recall = _ratio(len(matched_ops), len(expected_ops))

    actual_schemas = _schemas(actual_document)
    expected_schemas = _schemas(expected_document)
    schema_recall = _ratio(len(actual_schemas & expected_schemas), len(expected_schemas))
    version = str(actual_document.get("openapi", ""))

    responses = 0
    provenance = 0
    secured = 0
    secured_expected = 0
    actual_global_security = _nonempty_list(actual_document.get("security"))
    expected_global_security = _nonempty_list(expected_document.get("security"))
    for method, path in expected_ops:
        actual_path, actual_operation = _operation(actual_document, method, path)
        _, expected_operation = _operation(expected_document, method, path)
        if isinstance(actual_operation.get("responses"), dict) and actual_operation["responses"]:
            responses += 1
        if _nonempty_list(actual_path.get("x-path-files")) or _nonempty_list(
            actual_operation.get("x-operation-files")
        ):
            provenance += 1
        expects_security = expected_global_security or _nonempty_list(
            expected_operation.get("security")
        )
        if expects_security:
            secured_expected += 1
            if actual_global_security or _nonempty_list(actual_operation.get("security")):
                secured += 1
    response_recall = _ratio(responses, len(expected_ops))
    provenance_recall = _ratio(provenance, len(expected_ops))
    security_recall = _ratio(secured, secured_expected)

    weighted = (
        0.30 * endpoint_recall
        + 0.20 * endpoint_precision
        + 0.15 * schema_recall
        + 0.10 * response_recall
        + 0.15 * provenance_recall
        + 0.10 * security_recall
    )
    score = Score(
        round(weighted, 6),
        metrics={
            "endpoint_precision": round(endpoint_precision, 6),
            "endpoint_recall": round(endpoint_recall, 6),
            "schema_recall": round(schema_recall, 6),
            "response_recall": round(response_recall, 6),
            "provenance_recall": round(provenance_recall, 6),
            "security_recall": round(security_recall, 6),
            "expected_endpoints": len(expected_ops),
            "actual_endpoints": len(actual_ops),
        },
        details={
            "missing_endpoints": [
                f"{method} {path}" for method, path in sorted(expected_ops - actual_ops)
            ],
            "extra_endpoints": [
                f"{method} {path}" for method, path in sorted(actual_ops - expected_ops)
            ],
            "missing_schemas": sorted(expected_schemas - actual_schemas),
        },
    )
    score.require(
        version.startswith(("3.0.", "3.1.")),
        "openapi.version",
        "output must declare OpenAPI 3.0 or 3.1",
    )
    for metric in (
        "endpoint_precision",
        "endpoint_recall",
        "schema_recall",
        "response_recall",
        "provenance_recall",
        "security_recall",
    ):
        score.require(
            float(score.metrics[metric]) >= float(limits[metric]),
            f"openapi.{metric}",
            f"{metric} is below {limits[metric]:.2f}",
        )
    return score
