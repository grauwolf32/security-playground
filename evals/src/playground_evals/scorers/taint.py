from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any

from .base import Score


def score_taint_diff(
    diff: bytes | str,
    expected_annotations: list[dict[str, Any]],
    report: bytes | str = "",
    *,
    min_recall: float = 0.5,
) -> Score:
    diff_text = diff.decode("utf-8", errors="replace") if isinstance(diff, bytes) else diff
    report_text = report.decode("utf-8", errors="replace") if isinstance(report, bytes) else report
    evidence = f"{diff_text}\n{report_text}".lower()
    matched: list[str] = []
    missing: list[str] = []
    for expected in expected_annotations:
        path = str(expected.get("file", "")).lstrip("/")
        symbol = str(expected.get("function") or "")
        basename = PurePosixPath(path).name.lower()
        present = bool(basename and basename in evidence)
        if symbol:
            present = present and symbol.lower() in evidence
        label = f"{path}:{symbol}" if symbol else path
        (matched if present else missing).append(label)
    recall = len(matched) / len(expected_annotations) if expected_annotations else 1.0
    score = Score(
        round(recall, 6),
        metrics={
            "annotation_recall": round(recall, 6),
            "expected_annotations": len(expected_annotations),
            "matched_annotations": len(matched),
            "diff_nonempty": bool(diff_text.strip()),
        },
        details={"matched": matched, "missing": missing},
    )
    score.require(bool(diff_text.strip()), "taint.diff", "workspace diff is empty")
    score.require(
        recall >= min_recall, "taint.recall", f"annotation recall is below {min_recall:.2f}"
    )
    return score
