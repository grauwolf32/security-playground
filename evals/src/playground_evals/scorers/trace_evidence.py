from __future__ import annotations

import re
from collections import Counter
from pathlib import PurePosixPath
from typing import Any

from .base import Score

_DIFF_PATH = re.compile(r"^\+\+\+\s+b/(.+)$", re.MULTILINE)


def score_trace_evidence(
    diff: bytes | str,
    expected_trace: list[dict[str, Any]],
    critical_operation: dict[str, Any],
    report: bytes | str = "",
    *,
    min_recall: float = 0.5,
    require_diff: bool = True,
) -> Score:
    """Score a VulnGym trace at file granularity.

    VulnGym's human-reviewed truth identifies expression-level nodes, while the
    v2 annotation API writes above function-like declarations.  The stable
    common unit is therefore a source file: the diff proves that annotations
    were written, and the report may supply evidence for nodes that cannot be
    annotated directly (for example Svelte templates or YAML workflows).
    """

    diff_text = diff.decode("utf-8", errors="replace") if isinstance(diff, bytes) else diff
    report_text = (
        report.decode("utf-8", errors="replace") if isinstance(report, bytes) else report
    )
    evidence = f"{diff_text}\n{report_text}".replace("\\", "/").lower()
    expected_paths = _unique_paths(expected_trace)
    basename_counts = Counter(PurePosixPath(path).name for path in expected_paths)
    changed_paths = {
        _normalize_path(match.group(1))
        for match in _DIFF_PATH.finditer(diff_text.replace("\\", "/"))
    }

    matched = [
        path
        for path in expected_paths
        if _path_present(path, evidence, basename_counts[PurePosixPath(path).name] == 1)
    ]
    missing = [path for path in expected_paths if path not in matched]
    recall = len(matched) / len(expected_paths) if expected_paths else 1.0
    relevant_changes = changed_paths.intersection(expected_paths)
    precision = len(relevant_changes) / len(changed_paths) if changed_paths else 0.0

    sink_path = _normalize_path(critical_operation.get("file", ""))
    sink_present = bool(
        sink_path
        and _path_present(
            sink_path,
            evidence,
            basename_counts[PurePosixPath(sink_path).name] <= 1,
        )
    )
    value = 0.8 * recall + 0.2 * float(sink_present)
    score = Score(
        round(value, 6),
        metrics={
            "trace_file_recall": round(recall, 6),
            "changed_path_precision": round(precision, 6),
            "expected_trace_files": len(expected_paths),
            "matched_trace_files": len(matched),
            "changed_files": len(changed_paths),
            "sink_evidence": sink_present,
            "diff_nonempty": bool(diff_text.strip()),
            "diff_required": require_diff,
        },
        details={
            "matched": matched,
            "missing": missing,
            "changed_paths": sorted(changed_paths),
            "critical_operation": sink_path,
        },
    )
    if require_diff:
        score.require(bool(diff_text.strip()), "trace.diff", "workspace diff is empty")
    score.require(
        recall >= min_recall,
        "trace.recall",
        f"trace file recall is below {min_recall:.2f}",
    )
    score.require(sink_present, "trace.sink", "critical-operation file is absent from evidence")
    return score


def _unique_paths(locations: list[dict[str, Any]]) -> list[str]:
    return sorted(
        {
            path
            for location in locations
            if (path := _normalize_path(location.get("file", location.get("path", ""))))
        }
    )


def _normalize_path(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/").lstrip("/")
    if not text:
        return ""
    return PurePosixPath(text).as_posix().lower()


def _path_present(path: str, evidence: str, basename_is_unique: bool) -> bool:
    if path in evidence:
        return True
    # Reports produced by models sometimes cite only the basename.  Accept it
    # only when that basename uniquely identifies an expected file (deduping is
    # done before this function), while the diff still has to be non-empty.
    basename = PurePosixPath(path).name
    return bool(basename_is_unique and basename and basename in evidence)
