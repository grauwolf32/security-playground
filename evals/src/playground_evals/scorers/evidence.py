"""Authored support assertions over exact source bytes, independent of execution provider."""

from __future__ import annotations

from ..adapters.base import require
from ..adapters.bindings import ID, TEXT, obj
from ..assessments import Judgment, ScoringInput, ratio
from ..formats import parse_bytes

LINE = {"type": "integer", "minimum": 1}
EXPECTED = obj(
    {
        "claims": {
            "type": "array",
            "maxItems": 10000,
            "items": obj(
                {
                    "id": ID,
                    "source_role": ID,
                    "start_line": LINE,
                    "end_line": LINE,
                    "contains_all": {
                        "type": "array",
                        "items": TEXT,
                        "minItems": 1,
                        "maxItems": 128,
                    },
                },
                ("id", "source_role", "start_line", "end_line", "contains_all"),
            ),
        }
    },
    ("claims",),
)


def score_support(data: ScoringInput) -> Judgment:
    actual = parse_bytes(data.outputs["claims"])
    require(
        isinstance(actual, dict) and isinstance(actual.get("claims"), list),
        "invalid normalized support claims",
        "output_invalid",
    )
    reported = actual["claims"]
    require(
        all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in reported),
        "invalid claim identity",
        "output_invalid",
    )
    require(
        len({row["id"] for row in reported}) == len(reported),
        "duplicate claim identity",
        "output_invalid",
    )
    wanted = data.expected["claims"]
    require(
        len({row["id"] for row in wanted}) == len(wanted),
        "duplicate expected claim",
        "scorer_error",
    )
    by_id = {row["id"]: row for row in reported}
    failures, supported = [], 0
    for expectation in wanted:
        source = data.sources.get(expectation["source_role"])
        require(source is not None, "expected support source unavailable", "scorer_error")
        lines = source.decode("utf-8").splitlines()
        start, end = expectation["start_line"], expectation["end_line"]
        require(1 <= start <= end <= len(lines), "expected source range is invalid", "scorer_error")
        expected_text = "\n".join(lines[start - 1 : end])
        require(
            all(token in expected_text for token in expectation["contains_all"]),
            "expected support predicate does not match source",
            "scorer_error",
        )
        row = by_id.get(expectation["id"], {})
        observed_start, observed_end = row.get("start_line"), row.get("end_line")
        valid = (
            row.get("source_role") == expectation["source_role"]
            and type(observed_start) is int
            and type(observed_end) is int
            and start <= observed_start <= observed_end <= end
        )
        if valid:
            cited = "\n".join(lines[observed_start - 1 : observed_end])
            valid = (
                bool(row.get("quote"))
                and row["quote"] == cited
                and all(token in cited for token in expectation["contains_all"])
            )
        if valid:
            supported += 1
        else:
            failures.append(
                {
                    "code": "evidence.unsupported",
                    "message": "claim lacks the authored source support",
                }
            )
    extra = set(by_id) - {row["id"] for row in wanted}
    failures.extend(
        {"code": "evidence.unexpected", "message": "unexpected support claim"} for _ in extra
    )
    metrics = (
        ratio("support_recall", supported, len(wanted)),
        ratio("support_precision", supported, len(reported)),
    )
    # Empty safe fixtures still check that no claims were invented.
    return Judgment(
        "fail" if failures else "pass",
        "support requirements failed" if failures else None,
        metrics,
        tuple(failures),
    )
