from __future__ import annotations

import re
from typing import Any

from .base import Score

CITATION = re.compile(r"(?m)\b[\w./-]+\.[A-Za-z0-9]+:\d+(?:-\d+)?\b")
VIEW = re.compile(r"(?m)(?:^|\{)\s*view\s+[A-Za-z_][A-Za-z0-9_]*")


def _contains_any(text: str, candidates: list[str]) -> bool:
    return any(candidate.lower() in text for candidate in candidates)


def score_likec4(actual: bytes | str, assertions: dict[str, Any]) -> Score:
    content = actual.decode("utf-8", errors="replace") if isinstance(actual, bytes) else actual
    lower = content.lower()
    predicates: list[tuple[str, bool, str]] = []
    for name, candidates in assertions.get("contains", {}).items():
        predicates.append(
            (
                f"likec4.contains.{name}",
                isinstance(candidates, list) and _contains_any(lower, candidates),
                f"LikeC4 output omits {name}",
            )
        )

    relationship_lines = [line for line in lower.splitlines() if "->" in line]
    minimum_relationships = int(assertions.get("min_relationships", 0))
    predicates.append(
        (
            "likec4.relationship_count",
            len(relationship_lines) >= minimum_relationships,
            f"LikeC4 output has fewer than {minimum_relationships} relationships",
        )
    )
    for index, relationship in enumerate(assertions.get("relationships", []), start=1):
        from_any = [str(value).lower() for value in relationship.get("from_any", [])]
        to_any = [str(value).lower() for value in relationship.get("to_any", [])]
        matched = any(
            _contains_any(line, from_any) and _contains_any(line, to_any)
            for line in relationship_lines
        )
        predicates.append(
            (
                f"likec4.relationship.{index}",
                matched,
                f"LikeC4 output omits expected relationship {index}",
            )
        )

    min_citations = int(assertions.get("min_citations", 0))
    predicates.extend(
        [
            ("likec4.view", bool(VIEW.search(content)), "LikeC4 output has no view"),
            (
                "likec4.evidence",
                len(CITATION.findall(content)) >= min_citations,
                f"LikeC4 output has fewer than {min_citations} source citations",
            ),
        ]
    )
    passed = sum(1 for _, ok, _ in predicates if ok)
    score = Score(
        round(passed / len(predicates), 6) if predicates else 1.0,
        metrics={
            "predicates_passed": passed,
            "predicates_total": len(predicates),
            "relationships": len(relationship_lines),
            "citations": len(CITATION.findall(content)),
        },
    )
    for code, condition, message in predicates:
        score.require(condition, code, message)
    return score
