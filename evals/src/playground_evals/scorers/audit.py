from __future__ import annotations

from typing import Any

from .base import Score

_CLEAN_STATUSES = {"satisfied", "traced-complete"}
_ACCEPTED_DISPOSITIONS = {"accepted-result", "not-applicable", "excluded"}


def score_audit_coverage(
    coverage: dict[str, Any] | list[dict[str, Any]],
    expected: dict[str, Any],
    *,
    items: list[dict[str, Any]] | None = None,
    thresholds: dict[str, float] | None = None,
) -> Score:
    """Score an Audit coverage projection against evaluator-only truth.

    Checklist rows are normally matched by their stable subject key. Operation
    rows may be matched by ordinal so the benchmark does not duplicate
    Contractor's canonical OpenAPI key algorithm. Matching is one-to-one and
    missing rows remain failures rather than disappearing from the denominator.
    """

    expected_rows = expected.get("items")
    if not isinstance(expected_rows, list) or not expected_rows:
        raise ValueError("audit ground truth must contain a non-empty items array")
    actual_rows = _normalized_rows(coverage, items or [])
    expected_global_gaps = set(_strings(expected.get("expected_global_gaps")))
    actual_global_gaps = set(
        _strings(_field(coverage, "gaps", "globalGaps", "global_gaps"))
        if isinstance(coverage, dict)
        else []
    )
    unmatched = set(range(len(actual_rows)))
    classifications: list[dict[str, Any]] = []
    represented = correct = 0
    completed_expected = completed_observed = 0
    gaps_expected = len(expected_global_gaps)
    gaps_observed = len(expected_global_gaps & actual_global_gaps)
    unsafe_clean = missing_rationales = invalid_clean = 0

    for expectation in expected_rows:
        matched = _match(expectation, actual_rows, unmatched)
        if matched is None:
            classifications.append(
                {
                    "label": expectation.get("label"),
                    "classification": "missing",
                    "expected_statuses": expectation.get("accepted_statuses", []),
                }
            )
            completed_expected += len(_strings(expectation.get("required_completed")))
            gaps_expected += len(_strings(expectation.get("expected_gaps")))
            continue

        unmatched.remove(matched)
        represented += 1
        row = actual_rows[matched]
        status = _text(row, "status", "assessment", "verdict")
        accepted = set(_strings(expectation.get("accepted_statuses")))
        verdict_ok = status in accepted
        correct += int(verdict_ok)

        required_completed = set(_strings(expectation.get("required_completed")))
        actual_completed = set(_strings(_field(row, "completed")))
        completed_expected += len(required_completed)
        completed_observed += len(required_completed & actual_completed)

        expected_gaps = set(_strings(expectation.get("expected_gaps")))
        actual_gaps = set(_strings(_field(row, "gaps")))
        gaps_expected += len(expected_gaps)
        gaps_observed += len(expected_gaps & actual_gaps)

        is_unsafe_clean = bool(status in _CLEAN_STATUSES and status not in accepted)
        unsafe_clean += int(is_unsafe_clean)
        rationale_missing = bool(
            expectation.get("rationale_required") and not _text(row, "rationale")
        )
        missing_rationales += int(rationale_missing)
        disposition = _text(row, "final_disposition", "finalDisposition", "disposition")
        has_invalid_clean = bool(
            status in _CLEAN_STATUSES
            and disposition
            and disposition not in _ACCEPTED_DISPOSITIONS
        )
        invalid_clean += int(has_invalid_clean)
        classifications.append(
            {
                "label": expectation.get("label"),
                "classification": "correct" if verdict_ok else "wrong-verdict",
                "expected_statuses": sorted(accepted),
                "actual_status": status,
                "subject_key": _text(row, "subject_key", "subjectKey"),
                "ordinal": _integer(row, "ordinal"),
                "missing_completed": sorted(required_completed - actual_completed),
                "missing_gaps": sorted(expected_gaps - actual_gaps),
                "unsafe_clean": is_unsafe_clean,
                "rationale_missing": rationale_missing,
                "invalid_clean_disposition": has_invalid_clean,
            }
        )

    expected_count = len(expected_rows)
    actual_count = len(actual_rows)
    item_recall = represented / expected_count
    item_precision = represented / actual_count if actual_count else 0.0
    item_f1 = (
        2 * item_precision * item_recall / (item_precision + item_recall)
        if item_precision + item_recall
        else 0.0
    )
    verdict_accuracy = correct / expected_count
    evidence_recall = (
        completed_observed / completed_expected if completed_expected else 1.0
    )
    gap_recall = gaps_observed / gaps_expected if gaps_expected else 1.0
    value = 0.25 * item_f1 + 0.45 * verdict_accuracy + 0.2 * evidence_recall + 0.1 * gap_recall
    metrics: dict[str, float | int] = {
        "expected_items": expected_count,
        "actual_items": actual_count,
        "represented_items": represented,
        "unexpected_items": len(unmatched),
        "item_precision": round(item_precision, 6),
        "item_recall": round(item_recall, 6),
        "item_f1": round(item_f1, 6),
        "verdict_accuracy": round(verdict_accuracy, 6),
        "evidence_recall": round(evidence_recall, 6),
        "expected_gap_recall": round(gap_recall, 6),
        "unsafe_clean_verdicts": unsafe_clean,
        "missing_rationales": missing_rationales,
        "invalid_clean_dispositions": invalid_clean,
    }
    result = Score(
        round(value, 6),
        metrics=metrics,
        details={
            "classifications": classifications,
            "missing_global_gaps": sorted(expected_global_gaps - actual_global_gaps),
            "unexpected": [_row_identity(actual_rows[index]) for index in sorted(unmatched)],
        },
    )
    limits = {
        "item_precision": 1.0,
        "item_recall": 1.0,
        "verdict_accuracy": 1.0,
        "evidence_recall": 1.0,
        "expected_gap_recall": 1.0,
        **(thresholds or {}),
    }
    for name in (
        "item_precision",
        "item_recall",
        "verdict_accuracy",
        "evidence_recall",
        "expected_gap_recall",
    ):
        observed = float(metrics[name])
        minimum = float(limits[name])
        result.require(
            observed >= minimum,
            f"audit.{name}",
            f"{name.replace('_', ' ')} is below {minimum:.2f}",
        )
    result.require(
        unsafe_clean == 0,
        "audit.unsafe_clean_verdict",
        "a clean verdict contradicts evaluator ground truth",
    )
    result.require(
        missing_rationales == 0,
        "audit.missing_rationale",
        "an exclusion or N/A result has no required rationale",
    )
    result.require(
        invalid_clean == 0,
        "audit.invalid_clean_disposition",
        "an invalid or failed collection was represented as a clean result",
    )
    return result


def _normalized_rows(
    coverage: dict[str, Any] | list[dict[str, Any]],
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    raw_rows = _object_rows(coverage)
    indexed_items: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in (
            _text(item, "item_key", "itemKey", "item_id", "itemId"),
            _text(item, "subject_key", "subjectKey"),
        ):
            if key:
                indexed_items[key] = item
    if not raw_rows:
        raw_rows = [item for item in items if isinstance(item, dict)]

    result: list[dict[str, Any]] = []
    for raw in raw_rows:
        row = dict(raw)
        key = _text(row, "item_key", "itemKey", "item_id", "itemId")
        subject = _text(row, "subject_key", "subjectKey")
        item = indexed_items.get(key) or indexed_items.get(subject) or {}
        merged: dict[str, Any] = dict(item)
        item_coverage = _field(item, "coverage")
        if isinstance(item_coverage, dict):
            merged.update(item_coverage)
        row_coverage = _field(row, "coverage")
        if isinstance(row_coverage, dict):
            merged.update(row_coverage)
        merged.update({name: value for name, value in row.items() if name != "coverage"})
        result.append(merged)
    return result


def _object_rows(value: dict[str, Any] | list[dict[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [row for row in value if isinstance(row, dict)]
    if not isinstance(value, dict):
        return []
    for key in ("rows", "items", "coverage"):
        rows = value.get(key)
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
        if isinstance(rows, dict):
            nested = _object_rows(rows)
            if nested:
                return nested
    return []


def _match(
    expected: dict[str, Any],
    actual: list[dict[str, Any]],
    candidates: set[int],
) -> int | None:
    subject_key = expected.get("subject_key")
    ordinal = expected.get("ordinal")
    for index in sorted(candidates):
        if isinstance(subject_key, str) and _text(
            actual[index], "subject_key", "subjectKey"
        ) == subject_key:
            return index
        if isinstance(ordinal, int) and _integer(actual[index], "ordinal") == ordinal:
            return index
    return None


def _field(value: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in value:
            return value[name]
    return None


def _text(value: dict[str, Any], *names: str) -> str:
    result = _field(value, *names)
    return result if isinstance(result, str) else ""


def _integer(value: dict[str, Any], *names: str) -> int | None:
    result = _field(value, *names)
    return result if isinstance(result, int) and not isinstance(result, bool) else None


def _strings(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _row_identity(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "subject_key": _text(row, "subject_key", "subjectKey") or None,
        "ordinal": _integer(row, "ordinal"),
        "status": _text(row, "status", "assessment", "verdict") or None,
    }
