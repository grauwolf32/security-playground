"""Contractor coverage aliases end here; scorers consume explicit neutral rows."""

from __future__ import annotations

from ..formats import json_bytes
from ..scorers.audit import _normalized_rows
from .base import require


def normalize_coverage(coverage: dict, items: list[dict]) -> dict:
    require(isinstance(coverage, dict), "invalid Audit coverage response", "output_invalid")
    indexed = {}
    for item in items:
        for key in (
            item.get("itemKey", item.get("item_key")),
            item.get("subjectKey", item.get("subject_key")),
        ):
            if key:
                require(
                    key not in indexed or indexed[key] == json_bytes(item),
                    "conflicting Audit item snapshots",
                    "output_invalid",
                )
                indexed[key] = json_bytes(item)
    rows = _normalized_rows(coverage, items)
    subjects, ordinals = set(), set()
    normalized = []
    for row in rows:

        def field(*names, default=None, row=row):
            return next((row[name] for name in names if name in row), default)

        subject = field("subject_key", "subjectKey")
        ordinal = field("ordinal")
        require(
            bool(subject) or type(ordinal) is int, "Audit row has no identity", "output_invalid"
        )
        require(
            (not subject or subject not in subjects)
            and (ordinal is None or ordinal not in ordinals),
            "duplicate Audit coverage identity",
            "output_invalid",
        )
        if subject:
            subjects.add(subject)
        if ordinal is not None:
            ordinals.add(ordinal)
        normalized.append(
            {
                "subject_key": subject,
                "ordinal": ordinal,
                "status": field("status", "assessment", "verdict", default=""),
                "completed": field("completed", default=[]),
                "gaps": field("gaps", default=[]),
                "rationale": field("rationale", default=""),
                "final_disposition": field(
                    "final_disposition", "finalDisposition", "disposition", default=""
                ),
            }
        )
    return {
        "rows": normalized,
        "gaps": coverage.get("gaps", coverage.get("globalGaps", coverage.get("global_gaps", []))),
    }
