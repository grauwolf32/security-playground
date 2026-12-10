from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from playground_evals.adapters.base import visible_case
from playground_evals.assessments import ScoringInput
from playground_evals.formats import (
    FormatError,
    execution_projection,
    json_bytes,
    load_document,
    parse_bytes,
    resolve_bytes,
)
from playground_evals.scorers.portable import builtins

ROOT = Path(__file__).parents[1] / "fixtures/http-boundary-review-v1"


def resources():
    return {p.relative_to(ROOT).as_posix(): p.read_bytes() for p in ROOT.rglob("*.json")}


def selected_cases():
    data = resources()
    suite = load_document(data["suite.json"]).data
    return data, [load_document(resolve_bytes(ref, data)).data for ref in suite["cases"]]


def test_six_cases_have_exact_public_and_private_pins_and_balanced_expectations():
    data, cases = selected_cases()
    expected = Counter()
    assert len(cases) == 6
    for case in cases:
        observations = parse_bytes(resolve_bytes(case["inputs"]["material"], data))
        truth_ref = case["evaluation"]["ground_truth"]["review_rubric"]
        truth = parse_bytes(resolve_bytes(truth_ref, data))
        assert truth["case_id"] == case["id"]
        assert observations["source_code"] is None
        assert len(json_bytes(observations)) <= 65536
        assert 1 <= len(observations["observations"]) <= 16
        ids = {row["id"] for row in observations["observations"]}
        assert set(truth["decisive_observations"]) <= ids
        expected[truth["family"], truth["expected_review"]] += 1
    assert expected == Counter(
        (family, verdict)
        for family in ("cache", "parsing")
        for verdict in ("supported", "not-supported", "insufficient")
    )


def test_native_execution_projection_does_not_disclose_semantic_ground_truth():
    data, cases = selected_cases()
    for case in cases:
        projected = visible_case(execution_projection(case))
        serialized = json_bytes(projected)
        assert b"private/" not in serialized
        assert b"expected_review" not in serialized
        assert b"PRIVATE-HTTP-BOUNDARY-RUBRIC" not in serialized
        assert set(projected["inputs"]) == {"material"}
        assert b"PRIVATE-HTTP-BOUNDARY-RUBRIC" not in resolve_bytes(
            projected["inputs"]["material"], data
        )
        with pytest.raises(FormatError):
            visible_case(case)


def test_changed_public_evidence_cannot_reuse_a_case_pin():
    data, cases = selected_cases()
    ref = cases[0]["inputs"]["material"]
    data[ref["resource"]] = b'{"observations": []}'
    with pytest.raises(FormatError):
        resolve_bytes(ref, data)


def test_cache_rubric_distinguishes_attributed_reuse_partition_and_missing_body():
    data, cases = selected_cases()
    rows = [parse_bytes(resolve_bytes(c["inputs"]["material"], data)) for c in cases[:3]]
    first, later, control = rows[0]["observations"]
    assert later["stored_from"] == first["correlation"]
    assert later["cache_key"] == first["cache_key"]
    assert later["actor"] != first["actor"] == later["response"]["owner"]
    assert control["response"]["status"] == 403
    first, later, _ = rows[1]["observations"]
    assert first["cache_key"] != later["cache_key"]
    assert later["response"]["status"] == 403
    assert not rows[2]["observations"][1]["response"]["complete"]


def test_parsing_rubric_requires_the_correlated_consumed_value_and_effect():
    data, cases = selected_cases()
    rows = [parse_bytes(resolve_bytes(c["inputs"]["material"], data)) for c in cases[3:]]
    for index, row in enumerate(rows[:2]):
        decision, consumer, control = row["observations"]
        assert decision["correlation"] == consumer["correlation"]
        assert consumer["effect"]["returned_resource"] == consumer["consumed_resource"]
        assert (decision["checked_resource"] == consumer["consumed_resource"]) == bool(index)
        assert control["decision"] == "deny"
    incomplete = rows[2]["observations"][1]
    assert "consumed_resource" not in incomplete
    assert not incomplete["effect"]["complete"]


def test_pinned_native_report_check_is_structural_and_does_not_score_the_rubric():
    scorer = builtins()["report-structure@1"]
    suite = load_document(resources()["suite.json"]).data
    check = suite["scoring"]["checks"][0]
    assert check["implementation_sha256"] == scorer.registration.implementation_sha256
    assert check["ground_truth_role"] is None
    # A substantive-looking but wrong conclusion still passes this native format
    # check. Keep that limitation explicit rather than claiming semantic quality.
    wrong = (
        "# Recorded review\nHTTP 200 was recorded. Everything is safe everywhere. "
        "This deliberately unsupported blanket conclusion has enough Markdown "
        "and status text for the format check, but contradicts the supplied "
        "scope and cannot replace the private semantic review rubric.\n"
    )
    result = scorer.evaluate(ScoringInput({"report": wrong.encode()}, None, {}, {}))
    assert result.status == "pass"
    empty = scorer.evaluate(ScoringInput({"report": b""}, None, {}, {}))
    assert empty.status == "fail"
