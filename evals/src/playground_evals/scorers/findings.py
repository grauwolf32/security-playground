from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any

from .base import Score

LINE_TOLERANCE = 10


def score_findings(
    reported: list[dict[str, Any]],
    expected: list[dict[str, Any]],
    *,
    min_precision: float = 0.1,
    min_recall: float = 0.15,
) -> Score:
    """Greedy one-to-one scoring for canonical playground findings.

    Location findings match on normalized file path, compatible CWE/class and
    a ±10 line window. Endpoint findings match on method, path and class. Safe
    expectations are explicit false-positive traps rather than vulnerabilities
    that contribute to recall.
    """

    unmatched = set(range(len(expected)))
    classifications: list[dict[str, Any]] = []
    for finding in reported:
        candidates = [
            index
            for index in unmatched
            if _finding_matches(finding, expected[index], tolerance=LINE_TOLERANCE)
        ]
        if not candidates:
            classifications.append(_classification("FP", finding=finding))
            continue
        candidates.sort(key=lambda index: _candidate_rank(finding, expected[index]))
        matched = candidates[0]
        unmatched.remove(matched)
        classification = "TP" if expected[matched]["expectation"] == "vulnerable" else "FP"
        classifications.append(
            _classification(classification, finding=finding, expected=expected[matched])
        )

    for index in sorted(unmatched):
        expectation = expected[index]
        classifications.append(
            _classification(
                "FN" if expectation["expectation"] == "vulnerable" else "TN",
                expected=expectation,
            )
        )

    tp = sum(item["classification"] == "TP" for item in classifications)
    fp = sum(item["classification"] == "FP" for item in classifications)
    fn = sum(item["classification"] == "FN" for item in classifications)
    tn = sum(item["classification"] == "TN" for item in classifications)
    precision = tp / (tp + fp) if tp + fp else (1.0 if fn == 0 else 0.0)
    recall = tp / (tp + fn) if tp + fn else 1.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    f2 = 5 * precision * recall / (4 * precision + recall) if 4 * precision + recall else 0.0
    score = Score(
        round(f1, 6),
        metrics={
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "tn": tn,
            "precision": round(precision, 6),
            "recall": round(recall, 6),
            "f1": round(f1, 6),
            "f2": round(f2, 6),
        },
        details={"classifications": classifications},
    )
    score.require(
        precision >= min_precision,
        "findings.precision",
        f"finding precision is below {min_precision:.2f}",
    )
    score.require(
        recall >= min_recall,
        "findings.recall",
        f"finding recall is below {min_recall:.2f}",
    )
    return score


def _finding_matches(finding: dict[str, Any], expected: dict[str, Any], *, tolerance: int) -> bool:
    if not _class_compatible(finding, expected):
        return False
    expected_locations = [
        *expected.get("locations", []),
        *expected.get("acceptable_locations", []),
    ]
    if expected_locations:
        return any(
            _location_matches(finding, location, tolerance) for location in expected_locations
        )
    expected_endpoints = expected.get("endpoints", [])
    if expected_endpoints:
        return any(_endpoint_matches(finding, endpoint) for endpoint in expected_endpoints)
    return False


def _class_compatible(finding: dict[str, Any], expected: dict[str, Any]) -> bool:
    reported_cwe = _normalize_cwe(finding.get("cwe") or finding.get("primary_cwe"))
    cwes = expected.get("cwes", {})
    accepted_cwes = {
        _normalize_cwe(value)
        for value in [cwes.get("primary"), *cwes.get("acceptable", [])]
        if value
    }
    if reported_cwe and accepted_cwes and reported_cwe not in accepted_cwes:
        return False
    reported_class = finding.get("vulnerability_class") or finding.get("vulnerability")
    if reported_class and not reported_cwe:
        return _normalize_class(str(reported_class)) == _normalize_class(
            str(expected["vulnerability_class"])
        )
    return True


def _location_matches(finding: dict[str, Any], location: dict[str, Any], tolerance: int) -> bool:
    reported_path = finding.get("path") or finding.get("file") or finding.get("place")
    if not isinstance(reported_path, str):
        return False
    if _normalize_path(reported_path) != _normalize_path(str(location.get("path", ""))):
        return False
    line = finding.get("line") or finding.get("start_line")
    expected_lines = location.get("lines")
    if not isinstance(line, int) or not isinstance(expected_lines, dict):
        return True
    start = int(expected_lines["start"])
    end = int(expected_lines["end"])
    return start - tolerance <= line <= end + tolerance


def _endpoint_matches(finding: dict[str, Any], endpoint: dict[str, Any]) -> bool:
    path = finding.get("endpoint") or finding.get("path")
    method = finding.get("method")
    return (
        isinstance(path, str)
        and isinstance(method, str)
        and _normalize_endpoint(path) == _normalize_endpoint(str(endpoint["path"]))
        and method.upper() == str(endpoint["method"]).upper()
    )


def _candidate_rank(finding: dict[str, Any], expected: dict[str, Any]) -> tuple[int, int, str]:
    is_safe = expected["expectation"] != "vulnerable"
    reported_line = finding.get("line") or finding.get("start_line")
    distance = 1_000_000
    if isinstance(reported_line, int):
        for location in [
            *expected.get("locations", []),
            *expected.get("acceptable_locations", []),
        ]:
            lines = location.get("lines", {})
            if isinstance(lines.get("start"), int):
                distance = min(distance, abs(reported_line - lines["start"]))
    return (int(is_safe), distance, str(expected["id"]))


def _classification(
    classification: str,
    *,
    finding: dict[str, Any] | None = None,
    expected: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "classification": classification,
        "ground_truth_id": expected.get("id") if expected else None,
        "reported_path": (
            finding.get("path") or finding.get("file") or finding.get("endpoint")
            if finding
            else None
        ),
        "reported_cwe": finding.get("cwe") if finding else None,
    }


def _normalize_path(value: str) -> str:
    text = value.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return PurePosixPath(text.lstrip("/")).as_posix().lower()


def _normalize_endpoint(value: str) -> str:
    result = re.sub(r"\{[^}/]+\}", "{}", value.strip())
    return "/" + result.strip("/")


def _normalize_cwe(value: Any) -> str:
    match = re.search(r"(?i)CWE[-_ ]?(\d+)", str(value))
    return f"CWE-{match.group(1)}" if match else str(value).upper()


def _normalize_class(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
