from __future__ import annotations

import re
from typing import Any

from .base import Score

CITATION = re.compile(r"(?m)\b[\w./-]+\.[A-Za-z0-9]+:\d+(?:-\d+)?\b")


def score_discovery_artifacts(
    dependency_report: bytes | str,
    project_report: bytes | str,
    assertions: dict[str, Any],
) -> Score:
    dependency = _text(dependency_report)
    project = _text(project_report)
    predicates: list[tuple[str, bool, str]] = []
    for index, assertion in enumerate(assertions.get("dependency_contains", []), start=1):
        candidates = _candidates(assertion)
        predicates.append(
            (
                f"discovery.dependency.{index}",
                any(candidate in dependency.lower() for candidate in candidates),
                f"dependency report omits expected concept {index}",
            )
        )
    for index, assertion in enumerate(assertions.get("project_contains", []), start=1):
        candidates = _candidates(assertion)
        predicates.append(
            (
                f"discovery.project.{index}",
                any(candidate in project.lower() for candidate in candidates),
                f"project report omits expected concept {index}",
            )
        )
    dependency_citations = len(CITATION.findall(dependency))
    project_citations = len(CITATION.findall(project))
    minimum_dependency = int(assertions.get("min_dependency_citations", 0))
    minimum_project = int(assertions.get("min_project_citations", 0))
    predicates.extend(
        [
            (
                "discovery.dependency_evidence",
                dependency_citations >= minimum_dependency,
                f"dependency report has fewer than {minimum_dependency} source citations",
            ),
            (
                "discovery.project_evidence",
                project_citations >= minimum_project,
                f"project report has fewer than {minimum_project} source citations",
            ),
        ]
    )
    passed = sum(condition for _, condition, _ in predicates)
    score = Score(
        round(passed / len(predicates), 6) if predicates else 1.0,
        metrics={
            "predicates_passed": passed,
            "predicates_total": len(predicates),
            "dependency_citations": dependency_citations,
            "project_citations": project_citations,
        },
    )
    for code, condition, message in predicates:
        score.require(condition, code, message)
    return score


def _candidates(assertion: Any) -> list[str]:
    if isinstance(assertion, str):
        return [assertion.lower()]
    if isinstance(assertion, dict) and isinstance(assertion.get("any"), list):
        return [str(value).lower() for value in assertion["any"]]
    return []


def _text(value: bytes | str) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
