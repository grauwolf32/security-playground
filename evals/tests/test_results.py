from __future__ import annotations

import json
from pathlib import Path

from jsonschema import Draft202012Validator

from playground_evals.results import EvaluationResult, write_result
from playground_evals.scorers.base import Score


def test_result_envelope_is_atomic_and_schema_valid(tmp_path: Path, repository_paths) -> None:
    result = EvaluationResult.from_score(
        run_id="eval-1",
        suite="example",
        subject="fixture",
        started_at="2026-09-05T00:00:00Z",
        contractor_run_id="run-1",
        score=Score(1.0, metrics={"recall": 1.0}, details={"matched": ["one"]}),
        meta={"workflow": "example@1"},
    )
    destination = write_result(tmp_path, result)
    payload = json.loads(destination.read_text(encoding="utf-8"))
    schema = json.loads(
        (repository_paths.schemas / "result.schema.json").read_text(encoding="utf-8")
    )
    assert list(Draft202012Validator(schema).iter_errors(payload)) == []
    assert payload["details"] == {"matched": ["one"]}
    assert not list(destination.parent.glob(".result-*"))
