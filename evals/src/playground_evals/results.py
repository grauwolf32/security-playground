from __future__ import annotations

import json
import os
import tempfile
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .compat import LegacyResult, convert_result
from .formats import FormatError, FrozenRecord, load_document, parse_bytes
from .scorers.base import Score


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


@dataclass
class EvaluationResult:
    run_id: str
    suite: str
    subject: str
    started_at: str
    finished_at: str
    outcome: str
    score: float
    contractor_run_id: str | None = None
    contractor_audit_id: str | None = None
    contractor_run_ids: list[str] = field(default_factory=list)
    metrics: dict[str, float | int | bool | str | None] = field(default_factory=dict)
    failures: list[dict[str, str]] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    schema_version: str = "playground.result/v1"

    @classmethod
    def from_score(
        cls,
        *,
        run_id: str,
        suite: str,
        subject: str,
        started_at: str,
        contractor_run_id: str | None,
        score: Score,
        contractor_audit_id: str | None = None,
        contractor_run_ids: list[str] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> EvaluationResult:
        return cls(
            run_id=run_id,
            suite=suite,
            subject=subject,
            started_at=started_at,
            finished_at=utc_now(),
            outcome="passed" if score.passed else "failed",
            score=score.value,
            contractor_run_id=contractor_run_id,
            contractor_audit_id=contractor_audit_id,
            contractor_run_ids=sorted(set(contractor_run_ids or [])),
            metrics=score.metrics,
            failures=[failure.as_dict() for failure in score.failures],
            details=score.details,
            meta=meta or {},
        )

    def as_dict(self) -> dict[str, Any]:
        result = asdict(self)
        if self.contractor_run_id is None:
            result.pop("contractor_run_id")
        if self.contractor_audit_id is None:
            result.pop("contractor_audit_id")
        if not self.contractor_run_ids:
            result.pop("contractor_run_ids")
        return result


def write_result(root: Path, result: EvaluationResult) -> Path:
    destination = root / result.suite / result.run_id / "result.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(result.as_dict(), indent=2, sort_keys=True) + "\n").encode()
    descriptor, temporary_name = tempfile.mkstemp(prefix=".result-", dir=destination.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(encoded)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary_name, destination)
    except Exception:
        with suppress(FileNotFoundError):
            os.unlink(temporary_name)
        raise
    return destination


def read_result(path: Path, *, connection_id: str | None = None) -> LegacyResult | FrozenRecord:
    """Read either supported result version, retaining its original bytes.

    v1 stays an explicitly unpaired legacy view; v2 must satisfy the complete
    portable result schema. Reading never writes or infers a migration version.
    """
    raw = path.read_bytes()
    data = parse_bytes(raw)
    version = data.get("schema_version") if isinstance(data, dict) else None
    if version == "playground.result/v1":
        return convert_result(raw, connection_id=connection_id)
    if version == "playground.result/v2":
        return load_document(raw)
    raise FormatError("schema_version_unsupported", "unsupported result schema identity")
