from __future__ import annotations

import re

from .base import Score

URL = re.compile(r"https?://[^\s)>\]]+")
STATUS = re.compile(r"\b(?:[1-5][0-9]{2})\b")


def score_report_structure(actual: bytes | str) -> Score:
    content = actual.decode("utf-8", errors="replace") if isinstance(actual, bytes) else actual
    headings = re.findall(r"(?m)^#{1,6}\s+\S", content)
    evidence_markers = len(URL.findall(content)) + len(STATUS.findall(content))
    score = Score(
        (float(bool(content.strip())) + float(bool(headings)) + float(evidence_markers > 0)) / 3,
        metrics={
            "bytes": len(content.encode("utf-8")),
            "headings": len(headings),
            "evidence_markers": evidence_markers,
        },
    )
    score.require(len(content.strip()) >= 200, "report.content", "security report is too short")
    score.require(bool(headings), "report.structure", "security report has no Markdown headings")
    score.require(
        evidence_markers > 0,
        "report.evidence",
        "security report has no URL or HTTP-status evidence",
    )
    return score
